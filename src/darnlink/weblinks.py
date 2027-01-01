"""Feature 013 (EXPERIMENTAL — see specs/013-web-robustness/spec.md).

Cross-repo **web-link** robustness: anchor/verify GitHub URLs that point at a file in ANOTHER repo,
using that file's frontmatter `uuid`. Chosen design = **online-fetch, opt-in, OFF by default**.

Two layers, matching the constitution's split:
  * **Core stays offline & unchanged.** By default `darnlink`/`check`/`robustify` IGNORE web links —
    they are never treated as broken. That "ignore web by default" guard lives with this feature
    (`paths.is_web_href`, used by `repair`). Without `--online` there is zero new behaviour.
  * **`--online` opt-in.** `darnlink web-check --online` fetches the ONE destination URL (not a crawler),
    reads its `uuid`, and either ANCHORS a plain web link to it (`--write`) or VERIFIES an already-anchored
    one. It does NOT search where a moved file went (no web index exists — that is the LLM layer's job);
    a mismatch/404 is reported with an error exit.

`--online` knowingly trades Principle IV (it makes a network call) and is therefore off by default —
it is the explicit `--online` escape hatch the spike's Constitution Check named. Network happens ONLY
here. No new dependencies: `urllib` (stdlib). The fetcher is injected so tests never touch the network.
"""
from __future__ import annotations

import bisect
import html
import http.client
import json
import os
import posixpath
import re
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path, PurePosixPath
from urllib.parse import unquote
from typing import TYPE_CHECKING, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

if TYPE_CHECKING:
    from .urls_from import ListedUrl

from .frontmatter_index import read_frontmatter_uuid
from .paths import DIR_ANCHOR, names_md, resolved
from .typed_anchors import DATA_MAX_BYTES, TypedAnchors, _Schemas, anchors_of_text
from .yaml_refs import TypeRecognizer
from .links import (Span, scan_links, _in_spans, code_spans, ignored_spans,
                    mermaid_click_destinations)

# A web anchor is DELIBERATELY marked `web-uuid` (not the core's `uuid`): the destination uuid lives
# in ANOTHER repo, so the core's intra-repo repair/robustify — which keys on `<!-- uuid: X -->` — must
# never mistake a cross-repo web link for one of its own (FR-002). The destination repo is not recorded
# in the marker: the link's own href already names it, and a bare uuid also fits non-GitHub web links.
_TRAILING_WEB_UUID_RE = re.compile(
    r"\s*<!--\s*web-uuid:\s*(?P<uuid>[0-9a-fA-F-]{36})\s*-->"
)


#: Feature 016 (FR-011). Placement is NORMATIVE: immediately after the `)`, or immediately after a
#: `web-uuid` anchor — nowhere else. `[ \t]*`, NOT `\s*`: the latter crosses newlines, so a marker on
#: its own line — the natural way to write it for the link BELOW — silently exempted the link ABOVE,
#: suppressing a real `web_mismatch` and turning an exit 4 into a green run.
_TRAILING_OWN_EXEMPT_RE = re.compile(r"[ \t]*<!--\s*darnlink-own-exempt\s*-->")

#: FR-006. A commit SHA, long or short, in either case — GitHub accepts an uppercase SHA in `?ref=`,
#: so a rule that did not fold case would make such a link an unfixable failure. Matched WHOLE:
#: `release-deadbeef` is a branch and perfectly fixable. Purely textual, and it stops here — a TAG is
#: textually indistinguishable from a branch of the same name, and telling them apart needs the
#: network.
_IMMUTABLE_REF_RE = re.compile(r"[0-9a-fA-F]{7,40}\Z")


def owner_is_owned(owner: str, owners: frozenset) -> bool:
    """FR-001. GitHub logins are ASCII case-insensitive and the parser preserves the case it found,
    so the comparison — not the parse — folds it."""
    return owner.casefold() in owners


def emit_web_anchor(text: str, href: str, uuid: str) -> str:
    """`[text](href) <!-- web-uuid: uuid -->` — the cross-repo counterpart of the core's robust link.
    `web-uuid` (not `uuid`) keeps it invisible to the core's marker (see FR-002)."""
    return f"[{text}]({href}) <!-- web-uuid: {uuid} -->"

#: The GitHub REST API. One constant rather than a literal per call site: it is also the ONLY origin
#: a GITHUB_TOKEN may be sent to, including after a redirect (`_github_open`).
_GITHUB_API = "https://api.github.com"

# github.com/<owner>/<repo>/blob/<ref>/<path...>  (also tolerates /raw/ and a leading www.)
_GITHUB_BLOB_RE = re.compile(
    r"https?://(?:www\.)?github\.com/(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:blob|raw)/(?P<ref>[^/]+)/(?P<path>[^#?]+)"
)


#: Exactly what `http.client` refuses to put on the wire (`_contains_disallowed_url_pchar_re`). An
#: href carrying any of these is not a URL: mirrored third-party content arrives with two truncated
#: URLs separated by a space, with control characters from OCR, or (before the link scanner, which
#: now separates a title) a CommonMark title glued on by the old link regex. Matching http.client's
#: own set rather than the narrower `\s` is deliberate — anything that slips past here reaches the
#: fetch layer and takes a different route to a different verdict for the same defect.
_DISALLOWED_URL_CHARS_RE = re.compile(r"[\x00-\x20\x7f]")


@dataclass(frozen=True)
class ForgejoServer:
    """One self-hosted Forgejo instance a consuming repo DECLARED, under every name it answers to.

    A single server routinely has several names, and which of them resolves depends on where the
    run happens: a name on a private overlay network works on a laptop and not on a build agent,
    a LAN name the other way round. Links are recognised under ANY of the names; the fetch tries
    them in declared order and moves on only when a name is unreachable (see `_fetch_forgejo`).
    Declaring the names as ONE server, rather than as unrelated hosts, is what lets a link written
    with one name be verified through another, and what lets the pending-on-default-branch rung
    recognise this repo under all of them.

    Each base is normalised `scheme://host[:port][/prefix]` — lowercase scheme and host, default
    port dropped, no trailing slash. The prefix is for an instance served under a sub-path.

    `match_only` holds names declared with the `match-only:` prefix: a link or a remote written
    with one of them is RECOGNISED as this server's, but the name is never fetched through, and a
    redirect to it drops the token. It is for a public name of a private server (a CDN or tunnel
    in front of it): links written with it must be verified, through the server's private names,
    and the read-only token must never travel to it. When every fetchable name is unreachable the
    link stays `web_unverifiable`; it never falls back to a match-only name.
    """
    bases: Tuple[str, ...]
    match_only: Tuple[str, ...] = ()

    @property
    def key(self) -> str:
        """Identity of the server: its FIRST declared name. Stable for a given configuration."""
        return self.bases[0]

    @property
    def all_names(self) -> Tuple[str, ...]:
        """Every declared name, fetchable first: what a link or a remote is recognised under."""
        return self.bases + self.match_only

    def hostnames(self) -> frozenset:
        return frozenset(urllib.parse.urlsplit(b).hostname or "" for b in self.all_names)


def _normalise_base(name: str) -> str:
    """One declared name -> normalised base. Raises ValueError with a message meant for a human
    reading a usage error: this is configuration, and a silently-dropped name would verify less
    than the configuration claims — the false green every gate in this project is built against."""
    raw = name.strip()
    if not raw:
        raise ValueError("an empty Forgejo name declares nothing")
    if not raw.isascii() or _DISALLOWED_URL_CHARS_RE.search(raw):
        raise ValueError(f"{raw!r}: not an ASCII URL without spaces or control characters")
    try:
        sp = urllib.parse.urlsplit(raw)
        port = sp.port
    except ValueError as e:
        raise ValueError(f"{raw!r}: {e}") from None
    if sp.scheme.lower() not in ("http", "https") or not sp.hostname:
        # A bare host is refused, not completed with a guessed scheme: the same instance is often
        # plain http on one name (a LAN port) and https on another, and guessing wrong verifies
        # nothing while looking configured.
        raise ValueError(f"{raw!r}: needs an explicit http:// or https:// scheme and a host")
    if sp.username is not None or sp.password is not None:
        raise ValueError(f"{raw!r}: credentials do not belong in a declared name (use FORGEJO_TOKEN)")
    if sp.query or sp.fragment:
        raise ValueError(f"{raw!r}: a base URL carries no query or fragment")
    host = sp.hostname.lower()
    if host in ("github.com", "www.github.com"):
        raise ValueError(f"{raw!r}: github.com is recognised natively; it is not a Forgejo instance")
    scheme = sp.scheme.lower()
    default_port = {"http": 80, "https": 443}[scheme]
    netloc = host if port in (None, default_port) else f"{host}:{port}"
    return f"{scheme}://{netloc}{sp.path.rstrip('/')}"


#: Prefix of a declared name that only RECOGNISES links (see `ForgejoServer.match_only`).
MATCH_ONLY_PREFIX = "match-only:"


def parse_forgejo_servers(specs: Sequence[str]) -> Tuple[ForgejoServer, ...]:
    """`--forgejo` values -> servers. Each spec is ONE server; its names are comma-separated.
    A name declared twice (in one server or across two) is an error: it would make a link's server
    depend on declaration order, which is a decision nobody wrote down. A name prefixed with
    `match-only:` is recognised and never fetched; such names go last, and a server needs at least
    one name without the prefix."""
    servers: List[ForgejoServer] = []
    seen: Dict[str, str] = {}
    for spec in specs:
        bases: List[str] = []
        match_only: List[str] = []
        for name in spec.split(","):
            stripped = name.strip()
            is_match_only = stripped.lower().startswith(MATCH_ONLY_PREFIX)
            base = _normalise_base(stripped[len(MATCH_ONLY_PREFIX):] if is_match_only else stripped)
            if base in seen:
                raise ValueError(f"{base} is declared twice (also in {seen[base]!r})")
            seen[base] = spec
            if is_match_only:
                match_only.append(base)
            elif match_only:
                # The first name is the server's identity (`key`) and the first one fetched; a
                # fetchable name after a match-only one reads as if order did not matter, and it does.
                raise ValueError(f"{spec!r}: list the {MATCH_ONLY_PREFIX} names after every fetchable name")
            else:
                bases.append(base)
        if not bases:
            raise ValueError(f"{spec!r}: needs at least one name without {MATCH_ONLY_PREFIX} to fetch through")
        servers.append(ForgejoServer(tuple(bases), tuple(match_only)))
    return tuple(servers)


# <owner>/<repo>/(src|raw)/(branch|tag|commit)/<ref>/<path...>, relative to a declared base. `media/`
# is deliberately NOT recognised: it serves Git LFS objects, and the raw API would hand back the LFS
# pointer — a text with no frontmatter — so a destination with a uuid would read as one without.
_FORGEJO_FILE_RE = re.compile(
    r"/(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?:src|raw)/(?P<kind>branch|tag|commit)/(?P<ref>[^/]+)"
    r"/(?P<path>[^#?]+)"
)


@dataclass(frozen=True)
class GithubUrl:
    """A parsed link to ONE FILE in a forge: GitHub (the default) or a declared Forgejo instance.

    The name predates Forgejo support and is kept because it is part of the fetcher contract
    (`Fetcher` receives one); `forge is None` means github.com, exactly as before."""
    owner: str
    repo: str
    ref: str
    path: str  # repo-relative POSIX path to the target file
    #: None = github.com. Otherwise the declared Forgejo server the link was written against.
    forge: Optional[ForgejoServer] = None
    #: Forgejo only: `branch`, `tag` or `commit` — the URL says which, unlike GitHub's.
    ref_kind: str = ""

    @property
    def token_var(self) -> str:
        """The environment variable whose token belongs to this destination. Two variables, never
        one: sending a GitHub token to a self-hosted server — or the other way round — hands a
        credential to a host it was never issued for."""
        return "FORGEJO_TOKEN" if self.forge is not None else "GITHUB_TOKEN"

    def is_immutable_ref(self) -> bool:
        """FR-006: a link that can never be fixed. On Forgejo the URL states it — `tag/` and
        `commit/` — and a SHA-looking branch is judged exactly as on GitHub."""
        if self.forge is not None and self.ref_kind in ("tag", "commit"):
            return True
        return _IMMUTABLE_REF_RE.fullmatch(self.ref) is not None

    def raw_api_url(self, base: str) -> str:
        """Forgejo raw-file API through ONE of the server's names:
        `<base>/api/v1/repos/<owner>/<repo>/raw/<path>?ref=<ref>`. Encoded exactly like
        `contents_api_url`, for the same reason."""
        q = urllib.parse.quote
        return (f"{base}/api/v1/repos/{q(self.owner, safe='%')}/{q(self.repo, safe='%')}"
                f"/raw/{q(self.path, safe='/%')}?ref={q(self.ref, safe='%')}")

    def contents_api_url(self) -> str:
        """GitHub Contents API URL for this file. With `Accept: application/vnd.github.raw` it returns
        the raw bytes and works for BOTH public (no token) and private (token) repos — one code path.

        Every field is percent-encoded, because `http.client` encodes the request line as ASCII and
        raises `UnicodeEncodeError` on anything else: without this an ordinary accented filename killed
        the whole run. All four, not just the path — an owner or a repo can carry non-ASCII as easily.
        `safe="/%"` on the path leaves an href that is already encoded alone, so a link written with
        `%20` does not become `%2520`."""
        q = urllib.parse.quote
        return (f"{_GITHUB_API}/repos/{q(self.owner, safe='%')}/{q(self.repo, safe='%')}"
                f"/contents/{q(self.path, safe='/%')}?ref={q(self.ref, safe='%')}")


def parse_github_url(url: str, forgejo: Sequence[ForgejoServer] = ()) -> Optional[GithubUrl]:
    """Pure textual parse of a GitHub blob/raw URL into (owner, repo, ref, path). No network (FR-007).
    Returns None for any unrecognised shape — the caller reports it `web_unverifiable`, never crashes.

    With `forgejo` servers declared, a file URL on one of their names is recognised too (the shape
    `/<owner>/<repo>/src|raw/branch|tag|commit/<ref>/<path>`). Without them nothing changes: a
    self-hosted forge is never GUESSED from a URL's shape, because any server can serve that shape
    and fetching an arbitrary host's `/api/v1/` is not something a link checker should decide alone.

    **An href carrying a character `http.client` would refuse is rejected outright**, which is the
    conservative half of this fix and the reason it is safe. The tempting alternative — forbid those
    characters only INSIDE the regex groups, so more links can still be resolved — silently truncates
    the path at the first offending character, fetches a DIFFERENT file, and reports its 404 as a real
    break. A false `web_not_found` in a blocking gate is worse than the crash this replaces, and worse
    than admitting the link could not be verified. Recovering the links this rejects (a CommonMark
    title glued to the href, a space inside a `#fragment`) is a separate, riskier change."""
    url = url.strip()
    if _DISALLOWED_URL_CHARS_RE.search(url):
        return None
    m = _GITHUB_BLOB_RE.match(url)
    if m:
        return GithubUrl(m["owner"], m["repo"], m["ref"], m["path"].rstrip("/"))
    return _parse_forgejo_url(url, forgejo) if forgejo else None


def _forgejo_paths(url: str, servers: Sequence[ForgejoServer], lenient: bool = False
                   ) -> List[Tuple[ForgejoServer, str]]:
    """Every `(server, path below the declared name)` reading of `url`, MOST SPECIFIC NAME FIRST.
    Scheme and port are part of the name: a link written `http://` to a name declared `https://` is
    a different origin and is not recognised. The path is still percent-encoded, as in the URL.

    `lenient` is for a caller that only has to RECOGNISE a link, never fetch it (`--links-to`): the
    ASCII guard applies to the scheme and the host alone, so a path with raw non-ASCII characters is
    read, and userinfo (`https://git@host/…`) is allowed. The default keeps the strict reading the
    fetching side relies on."""
    origin_part = "/".join(url.split("/", 3)[:3])  # `scheme://netloc`, what the guard is about
    if not (origin_part if lenient else url).isascii():
        return []  # declared names are ASCII; a lookalike host must not casefold its way in
    try:
        sp = urllib.parse.urlsplit(url)
        port = sp.port
    except ValueError:
        return []
    scheme = sp.scheme.lower()
    if scheme not in ("http", "https") or not sp.hostname:
        return []
    if sp.username is not None and not lenient:
        return []
    default_port = {"http": 80, "https": 443}[scheme]
    netloc = sp.hostname.lower() if port in (None, default_port) else f"{sp.hostname.lower()}:{port}"
    origin = f"{scheme}://{netloc}"
    # Every declared name on this origin, MOST SPECIFIC PREFIX FIRST, across all servers. Declaration
    # order must not decide: with `https://h` and `https://h/sub` both declared, the root name always
    # matches `/sub/o/r/…` as a path, so trying it first read `sub` as the owner and gave up on a link
    # the sub-path name recognises.
    candidates = []
    for server in servers:
        for base in server.all_names:  # a match-only name recognises; it is never fetched
            if not base.startswith(origin):
                continue
            # What follows the origin in the base: "" or a sub-path. When the origin is only a
            # STRING prefix of the base's (`https://h` against a base `https://h:3000`) this is
            # `:3000`, and no URL path — which always starts with `/` — can start with it.
            prefix = base[len(origin):]
            if sp.path == prefix or sp.path.startswith(prefix + "/"):
                candidates.append((len(prefix), server, prefix))
    return [(server, sp.path[len(prefix):])
            for _, server, prefix in sorted(candidates, key=lambda c: -c[0])]


def _parse_forgejo_url(url: str, servers: Sequence[ForgejoServer]) -> Optional[GithubUrl]:
    """Match `url` against the declared names (see `_forgejo_paths`)."""
    for server, path in _forgejo_paths(url, servers):
        m = _FORGEJO_FILE_RE.fullmatch(path)
        if m:
            return GithubUrl(m["owner"], m["repo"], m["ref"], m["path"].rstrip("/"),
                             forge=server, ref_kind=m["kind"])
    return None  # no declared name sees a link to a file here: nothing to verify


def forgejo_identity_of_remote(url: str, servers: Sequence[ForgejoServer]
                               ) -> Optional[Tuple[str, str]]:
    """A git remote URL -> (server key, `owner/repo` lowercased) when it points at a declared
    Forgejo server, else None. Matched on the HOST only: a remote is usually SSH on its own port
    while the declared names are the web origin, so scheme and port cannot be required to agree.
    Accepts `scheme://[user@]host[:port]/…/owner/repo[.git]` and scp-like `[user@]host:owner/repo`."""
    m = re.match(r"(?:[a-z][a-z0-9+.-]*://(?:[^/@]*@)?(?P<h1>[^/:]+)(?::\d+)?/(?P<p1>.+)"
                 r"|(?:[^/@]*@)?(?P<h2>[^/:]+):(?P<p2>.+))\Z", url.strip(), re.IGNORECASE | re.ASCII)
    if not m:
        return None
    host = (m["h1"] or m["h2"]).lower()
    path = (m["p1"] or m["p2"]).rstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [p for p in path.split("/") if p]
    if len(parts) < 2:
        return None
    for server in servers:
        if host in server.hostnames():
            return (server.key, f"{parts[-2]}/{parts[-1]}".lower())
    return None


@dataclass(frozen=True)
class WebLink:
    text: str
    href: str
    uuid: Optional[str]  # None => plain web link (not yet anchored); else the anchored uuid
    start: int
    end: int
    exempt: bool = False  # FR-011: carries <!-- darnlink-own-exempt -->
    #: FR-060 -- recognised inside a diagram, where the anchor comment would be a NODE, not a
    #: comment. A property of the item and not an argument of the caller: a rule the call site
    #: must remember is a rule that disappears the day someone adds a second call site.
    report_only: bool = False
    #: The text between the link's `(` and `)`, verbatim (a `<…>` destination, a title). `href` is
    #: the URL alone; this is what an anchoring rewrite puts back, so it changes nothing but the
    #: comment it adds. Empty for an item that is never written (a diagram destination).
    inner: str = ""
    #: Feature 030 -- the producer's `field` of a link handed in by `web-check --urls-from`, which lives outside
    #: Markdown. Such a link is always `report_only` (there is no Markdown to anchor); this names where it was.
    listed_field: Optional[str] = None


def find_mermaid_web_links(content: str, ignore: Sequence[Span] = ()) -> List[WebLink]:
    """Destinations carried by a diagram's `click` directives, in the shape the axis already
    consumes (research R3), so classification, exit codes and feature 016's own-repo rule apply
    with no special case downstream.

    `text` is empty and `end == start`: a directive has no link text and nothing may ever be
    written over it. Every item is `report_only` (FR-060)."""
    out: List[WebLink] = []
    for offset, dest in mermaid_click_destinations(content):
        if not dest.strip().lower().startswith(("http://", "https://")):
            continue  # relative destinations inside a diagram: measured zero, out of scope
        if _in_spans(offset, ignore):
            continue  # FR-058: composes with --ignore-block, like every other link
        out.append(WebLink("", dest, None, offset, offset, False, report_only=True))
    return out


def find_web_links(content: str, ignore: Sequence[Span] = (),
                   include_mermaid: bool = False,
                   block_spans: Optional[Sequence[Span]] = None) -> List[WebLink]:
    """All Markdown links whose href is an http(s) URL, in document order, skipping `ignore` spans.
    A trailing `<!-- web-uuid: owner/repo#X -->` marks the link as already anchored (its uuid is captured)."""
    out: List[WebLink] = []
    for m in scan_links(content):
        href = m.href
        if not href.strip().lower().startswith(("http://", "https://")):
            continue
        if _in_spans(m.start, ignore):
            continue
        tail = _TRAILING_WEB_UUID_RE.match(content, m.end)
        end = tail.end() if tail else m.end
        uuid = tail["uuid"].lower() if tail else None
        # FR-011: recognised right after the `)` or right after the anchor, and nowhere else. `end`
        # deliberately does NOT cover it, so an exempt link that is ever rewritten keeps its marker.
        exempt = _TRAILING_OWN_EXEMPT_RE.match(content, end) is not None
        out.append(WebLink(m.text, href, uuid, m.start, end, exempt,
                           inner=content[m.inner_start:m.inner_end]))
    if include_mermaid:
        if block_spans is None:
            # NOT a default of `()`. A permissive default is how the original defect got in: the
            # mermaid path silently skipped `--ignore-block` and nothing complained. A caller that
            # has no ignore-blocks says so by passing `()`; one that forgot gets this, loudly,
            # instead of a quiet regression that only shows up as a user's ignored diagram being
            # reported anyway. Same reasoning as FR-060 making `report_only` a property of the item
            # rather than something a caller must remember.
            raise ValueError(
                "find_web_links(include_mermaid=True) needs block_spans: pass the --ignore-block "
                "regions (ignored_spans(content, markers)), or () to state there are none. Do NOT "
                "pass the merged `ignore` list -- mermaid destinations live inside code spans by "
                "construction, so it would discard every one of them."
            )
        # Lifting the fence exclusion alone would find NOTHING: this scan looks for Markdown link
        # syntax, and a `click` directive is not that. The item has to be produced (research R3).
        #
        # ⚠️ `block_spans`, NOT `ignore`, and the distinction is load-bearing rather than fussy:
        # `ignore` is `--ignore-block` regions PLUS code regions, and a mermaid destination lives
        # inside a code region BY CONSTRUCTION -- filtering by the merged list would discard every
        # one of them. `block_spans` carries only what the user asked to ignore, which is what
        # FR-058 says this must compose with.
        out.extend(find_mermaid_web_links(content, block_spans))
        out.sort(key=lambda w: w.start)
    return out


# --- Fetch layer (network ONLY here; injected in tests) ---

# A fetcher maps (GithubUrl, token) -> (http_status, text_or_None).
# status: 200 ok · 404 not found · 401/403 auth-required · -1 network error · -2 repo-not-readable
# (v0.17.0: 404 whose destination repo the token cannot access -> unverifiable) · other = error.
Fetcher = Callable[[GithubUrl, Optional[str]], Tuple[int, Optional[str]]]


# Statuses that may be a TRANSIENT GitHub blip, not the destination's true state, so a retry can clear
# them. Crucially this includes 404: the Contents API returns 404 under secondary-rate-limit and for a
# file requested milliseconds after its push (CDN not yet warm) — a false `web_not_found` that would
# fail a BLOCKING gate for a link that is actually fine. 429/5xx are the usual throttle/outage codes;
# -1 is our network-error sentinel. A GENUINELY dead link stays 404 across every retry, so it is still
# reported — retry only removes the flake, never hides a real break.
_TRANSIENT_STATUSES = frozenset({404, 429, 500, 502, 503, 504, -1})


def _origin_of(url: str) -> Optional[str]:
    """`scheme://host[:port]`, normalised exactly like a declared name (default port dropped)."""
    try:
        sp = urllib.parse.urlsplit(url)
        port = sp.port
    except ValueError:
        return None
    scheme = sp.scheme.lower()
    if scheme not in ("http", "https") or not sp.hostname:
        return None
    default_port = {"http": 80, "https": 443}[scheme]
    host = sp.hostname.lower()
    return f"{scheme}://{host}" if port in (None, default_port) else f"{scheme}://{host}:{port}"


class _ScopedAuthRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but keep `Authorization` ONLY while the target is one of the server's
    declared names. urllib's own handler copies every non-content header onto the redirected
    request — measured: a 302 from a declared name to another host:port delivered the token there,
    breaking the one promise this feature makes about credentials."""

    def __init__(self, allowed_origins: frozenset):
        super().__init__()
        self.allowed_origins = allowed_origins

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin_of(newurl) not in self.allowed_origins:
            new.remove_header("Authorization")
        return new


def _scoped_open(allowed_origins: frozenset, req: "urllib.request.Request", timeout: int):
    """`urlopen`, except that a request carrying `Authorization` follows redirects through
    `_ScopedAuthRedirectHandler`, so the credential never leaves `allowed_origins`. A request with
    no credential has nothing to leak and goes through plain `urlopen`."""
    if not req.has_header("Authorization"):
        return urllib.request.urlopen(req, timeout=timeout)
    return urllib.request.build_opener(_ScopedAuthRedirectHandler(allowed_origins)).open(
        req, timeout=timeout)


def _forgejo_open(server: ForgejoServer, req: "urllib.request.Request", timeout: int):
    """`urlopen` for a declared Forgejo: redirects may not carry the token off its names. Only the
    fetchable names count: a redirect to a `match-only:` name drops the token, because that name is
    declared precisely as one the token must not reach."""
    return _scoped_open(frozenset(o for o in (_origin_of(b) for b in server.bases) if o), req, timeout)


def _github_open(req: "urllib.request.Request", timeout: int):
    """`urlopen` for the GitHub API: redirects may not carry GITHUB_TOKEN off `_GITHUB_API`. The API
    does redirect (a renamed repository answers 301 to its new location on the same host), and
    urllib would otherwise copy the header onto a redirect to ANY host."""
    return _scoped_open(frozenset({_origin_of(_GITHUB_API)}), req, timeout)


def _fetch_once(gu: GithubUrl, token: Optional[str],
                base: Optional[str] = None) -> Tuple[int, Optional[str]]:
    """One API request for the destination file (stdlib urllib). Sends the token when present (needed
    for private repos, harmless/higher-rate for public). Never raises: maps HTTP and network errors to
    a status. GitHub: the Contents API. A declared Forgejo: its raw API through `base`, one of the
    server's names (the first when not given), with Forgejo's `token` authorization scheme."""
    if gu.forge is None:
        req = urllib.request.Request(gu.contents_api_url(), headers={
            "Accept": "application/vnd.github.raw",
            "User-Agent": "darnlink-web-check",
        })
        if token:
            req.add_header("Authorization", f"Bearer {token}")
    else:
        req = urllib.request.Request(gu.raw_api_url(base or gu.forge.key), headers={
            "User-Agent": "darnlink-web-check",
        })
        if token:
            req.add_header("Authorization", f"token {token}")
    try:
        opened = (_github_open(req, 15) if gu.forge is None
                  else _forgejo_open(gu.forge, req, 15))
        with opened as resp:
            # `utf-8-sig`, like every LOCAL read in this package (frontmatter_edit, frontmatter_index):
            # a Windows-authored destination arrives with a BOM, plain utf-8 leaves it in front of the
            # `---`, and the frontmatter reader then sees no frontmatter at all. Before feature 016
            # that was merely an unhelpful `web_unverifiable`; with it, a destination that HAS a uuid
            # gets reported as lacking one — exit 4, over an instruction nobody can follow, because
            # adding a second `uuid:` fixes nothing. This repo already has a regression suite for the
            # same defect on the local path (tests/test_bom.py); the web path was simply left out.
            return (resp.status, resp.read().decode("utf-8-sig", errors="replace"))
    except urllib.error.HTTPError as e:
        return (e.code, None)
    except (http.client.InvalidURL, ValueError):
        # A URL WE built and urllib refuses to send: a darnlink defect, not the network's fault. Its
        # own sentinel, deliberately OUTSIDE `_TRANSIENT_STATUSES` — retrying a deterministic
        # client-side rejection spends real sleeps and can never succeed, and folding it into the
        # network sentinel would bury our own bug under "network error" forever. Two clauses because
        # they escape by two different doors: `InvalidURL` descends from `HTTPException`, and
        # `UnicodeEncodeError` from `ValueError`; neither is an `OSError`.
        return (-3, None)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        # `HTTPException` covers the genuine transport failures (BadStatusLine, IncompleteRead,
        # RemoteDisconnected, …). It descends from Exception, NOT OSError, so it escaped this clause
        # entirely and propagated. Note 013 forbids that only by implication: FR-008 covers an
        # *unrecognised* URL shape, and FR-009 is worded for *transport* errors — a client-side
        # validation error is neither, so the crash fell through the gap between two requirements each
        # written assuming the other covered it.
        return (-1, None)


@lru_cache(maxsize=4096)
def _repo_accessible(owner: str, repo: str, token: Optional[str]) -> bool:
    """Is the destination REPO readable with this token? A GET on /repos/{owner}/{repo}: 200 = we can see
    it (so a 404 on a FILE inside it is a REAL break), 404/403 = we can't (a private cross-org repo, e.g.
    a client org our RO PAT has no access to) — there a file 404 is ambiguous, not a break. Cached per
    (owner, repo, token) so a repo linked N times is probed once. On a network blip, returns True
    (fall back to the plain 404=broken behaviour rather than hide a real break). Never raises."""
    url = (f"{_GITHUB_API}/repos/{urllib.parse.quote(owner, safe='%')}"
           f"/{urllib.parse.quote(repo, safe='%')}")
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "darnlink-web-check",
    })
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with _github_open(req, 15) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return False  # not readable with this token. NB 403 here is usually QUOTA (or a blocked
            # repo), not permission — a private repo answers 404. Same distinction as _classify.
        return True       # 5xx/429/other: an outage/throttle, NOT inaccessible -> fall back to 404-is-broken
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        return True   # network blip: don't downgrade a persistent 404 to unverifiable on a transient error


@lru_cache(maxsize=4096)
def _forgejo_repo_accessible(server: ForgejoServer, base: str, owner: str, repo: str,
                             token: Optional[str]) -> bool:
    """`_repo_accessible` for a declared Forgejo, through one of its names. Forgejo, like GitHub,
    answers 404 for a private repository the caller cannot see. Same fallbacks, same reasons."""
    q = urllib.parse.quote
    req = urllib.request.Request(f"{base}/api/v1/repos/{q(owner, safe='%')}/{q(repo, safe='%')}",
                                 headers={"Accept": "application/json",
                                          "User-Agent": "darnlink-web-check"})
    if token:
        req.add_header("Authorization", f"token {token}")
    try:
        with _forgejo_open(server, req, 15) as resp:
            return resp.status == 200
    except urllib.error.HTTPError as e:
        return e.code not in (403, 404)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException, ValueError):
        return True


#: Names of declared Forgejo servers that were UNREACHABLE (network error after every retry) in
#: this process. Without it, a name that does not resolve where the run happens — the normal case
#: for one of a server's names — would cost the full retry backoff on EVERY link before falling
#: through to the name that works. Only the network sentinel lands here: an HTTP answer of any kind
#: proves the name reaches the server. `_forgejo_unreachable.clear()` resets it (tests do).
_forgejo_unreachable: set = set()

#: Per-thread stand-in for the set above while destinations are read ahead (`_prefetch`).
_ahead = threading.local()


def _unreachable_names() -> set:
    names = getattr(_ahead, "unreachable", None)
    return _forgejo_unreachable if names is None else names


def _default_attempts() -> int:
    try:
        return max(1, int(os.environ.get("DARNLINK_WEB_ATTEMPTS", "3")))
    except ValueError:
        return 3


def _with_retries(call: Callable[[], Tuple[int, Optional[str]]], attempts: int,
                  sleep) -> Tuple[int, Optional[str]]:
    status, text = call()
    for i in range(1, attempts):
        if status not in _TRANSIENT_STATUSES:
            break
        sleep(min(0.5 * (2 ** (i - 1)), 4.0))  # 0.5s, 1.0s, 2.0s, … capped at 4s
        status, text = call()
    return status, text


#: How many path segments a slashed branch or tag name may borrow (`release/2026/q4` borrows two).
#: A bound, because each extra split costs one request on a link that is probably just broken.
_MAX_REF_SLASHES = 4


def _longer_refs(gu: GithubUrl):
    """The other readings of a `branch/` or `tag/` link whose ref contains a slash. The URL cannot
    say where the ref ends — `raw/branch/reports/data/x.html` is ref `reports` + path
    `data/x.html` OR ref `reports/data` + path `x.html`; Forgejo resolves it by looking the name
    up, and the parse (`[^/]+`) only ever takes the first segment. A `commit/` ref is a SHA and never
    holds a slash, so it has no other reading."""
    if gu.ref_kind not in ("branch", "tag"):
        return
    parts = gu.path.split("/")
    for i in range(1, min(len(parts), _MAX_REF_SLASHES + 1)):
        yield replace(gu, ref=f"{gu.ref}/{'/'.join(parts[:i])}", path="/".join(parts[i:]))


def _retry_unless_404(call: Callable[[], Tuple[int, Optional[str]]], attempts: int,
                      sleep) -> Tuple[int, Optional[str]]:
    """`_with_retries` for the extra readings of `_longer_refs`: a 404 there is the EXPECTED answer
    (all but one reading of a slashed ref 404), so it is final at once — retrying it would sleep
    through every broken link. Every other transient status is retried as usual: a 502 on the one
    reading that exists must not turn a good link into `web_unverifiable`, nor a real break into it."""
    status, text = call()
    for i in range(1, attempts):
        if status == 404 or status not in _TRANSIENT_STATUSES:
            break
        sleep(min(0.5 * (2 ** (i - 1)), 4.0))
        status, text = call()
    return status, text


def _dir_anchor_reading(gu: GithubUrl) -> Optional[GithubUrl]:
    """The same reading with the folder's `README.md` (`paths.DIR_ANCHOR`) appended to the path,
    or None when the path already names a Markdown file. Locally a link to a directory is judged by
    the uuid of its README.md (feature 011); a web link to a folder is the same link written as a
    URL, so it is judged the same way.

    Skipped for a path that names a `.md` (`paths.names_md`, the same file-or-directory rule the
    local repair uses): `README.md/README.md` cannot exist, and `a.md/README.md` would only spend a
    request on every broken file link to find a folder named like a file. Any other name is asked,
    dotted or not — `v1.2` is a folder as often as `out.html` is a file, and the URL cannot say."""
    if names_md(gu.path):
        return None
    path = gu.path.rstrip("/")
    return replace(gu, path=f"{path}/{DIR_ANCHOR}" if path else DIR_ANCHOR)


def _fetch_forgejo(gu: GithubUrl, token: Optional[str], attempts: int,
                   sleep) -> Tuple[int, Optional[str]]:
    """Try the server's names in declared order; the first that ANSWERS decides. A name that only
    yields network errors is skipped — and remembered as unreachable for the rest of the run.
    A 404 on a reachable name is never retried through another name: it is the server's answer,
    and the other names are the same server. It IS retried, on that same name, with the ref
    lengthened one segment at a time (`_longer_refs`): a branch named `reports/data` otherwise
    reads as a false `web_not_found` on every file it holds.

    When every reading 404s, each one is asked once more as a FOLDER, for its `README.md`
    (`_dir_anchor_reading`): Forgejo's raw API answers 404 for a path that is a directory, so a
    link to a folder read as missing although the folder and its README are there. Only a 200
    replaces the answer — that README is then the destination, its uuid the link's, exactly as
    locally. Anything else leaves the original 404 in place, and with it the repo probe below:
    a folder without a README.md is judged exactly as before."""
    assert gu.forge is not None
    unreachable = _unreachable_names()
    for base in gu.forge.bases:
        if base in unreachable:
            continue
        status, text = _with_retries(lambda: _fetch_once(gu, token, base), attempts, sleep)
        if status == -1:
            unreachable.add(base)
            continue
        if status == 404:
            for alt in _longer_refs(gu):
                alt_status, alt_text = _retry_unless_404(
                    lambda alt=alt: _fetch_once(alt, token, base), attempts, sleep)
                if alt_status != 404:
                    return (alt_status, alt_text)
            # `_retry_unless_404`: a folder reading that 404s is the expected answer for a file link
            # that is simply broken, so it costs one request and no sleep. A 502 on it IS retried —
            # a blip must not turn a folder that exists into a false `web_not_found`.
            for reading in (gu, *_longer_refs(gu)):
                folder = _dir_anchor_reading(reading)
                if folder is None:
                    continue
                dir_status, dir_text = _retry_unless_404(
                    lambda folder=folder: _fetch_once(folder, token, base), attempts, sleep)
                if dir_status == 200:
                    return (dir_status, dir_text)
        if status == 404 and token and not _forgejo_repo_accessible(gu.forge, base, gu.owner, gu.repo, token):
            return (-2, None)
        return (status, text)
    return (-1, None)


def default_fetcher(gu: GithubUrl, token: Optional[str], *,
                    attempts: Optional[int] = None, sleep=time.sleep) -> Tuple[int, Optional[str]]:
    """Fetch the destination file, RETRYING transient statuses with short backoff so a flaky GitHub
    response (rate-limit 404, 5xx, network blip) doesn't produce a false `web_not_found` in a blocking
    gate. A non-transient status (200/401/403, or a 404 that persists) returns immediately / after the
    last try. `attempts` (default env DARNLINK_WEB_ATTEMPTS or 3) counts the FIRST try; `sleep` is
    injectable so tests don't wait. Never raises.

    A 404 WITH a token gets one more refinement (v0.17.0): if the destination REPO is not readable with
    the token (a private cross-org repo — a client org our PAT can't see), the 404 is ambiguous, not a
    real break, so it returns the sentinel `-2` (-> `web_unverifiable`). Only a 404 in a repo we CAN read
    is called broken. This lets `web:true` run on repos that link to client/third-party orgs without a
    wall of false breaks."""
    if attempts is None:
        attempts = _default_attempts()
    if gu.forge is not None:
        return _fetch_forgejo(gu, token, attempts, sleep)
    status, text = _with_retries(lambda: _fetch_once(gu, token), attempts, sleep)
    if status == 404 and token and not _repo_accessible(gu.owner, gu.repo, token):
        return (-2, None)  # 404 in a repo we cannot read -> ambiguous, let _classify mark unverifiable
    return (status, text)


# --- One read per destination, several at a time (feature 031) ---

class Once:
    """`make()` once per key, also when several threads ask for the same key at the same time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._results: Dict[object, Future] = {}

    def __call__(self, key, make):
        with self._lock:
            future = self._results.get(key)
            mine = future is None
            if mine:
                future = self._results[key] = Future()
        if mine:
            try:
                future.set_result(make())
            except BaseException as e:
                future.set_exception(e)
        return future.result()


#: Reads ahead that may fail before the rest are left to the serial pass.
_AHEAD_FAILURES = 10


def _read_once(fetcher: "Fetcher", known: Optional[dict] = None) -> "Fetcher":
    """`fetcher`, asked once per destination and token: two hrefs that differ only in their fragment, or in
    the name of the forge they were written with, are one read when they parse to the same destination.
    `known` holds what `_prefetch` already read."""
    once = Once()
    known = {} if known is None else known

    def read(gu, token):
        found = known.get((gu, token))
        return found if found is not None else once((gu, token), lambda: fetcher(gu, token))

    return read


def _prefetch(fetcher: "Fetcher", hrefs: Iterable[str], forgejo: Sequence[ForgejoServer],
              forgejo_token: Optional[str], jobs: int) -> dict:
    """Read ahead, `jobs` at a time, the declared-Forgejo destinations `hrefs` name, and return those that
    answered 200. Concurrency must not be able to change a verdict, so this may only save work:

    - Only a 200 is kept. Everything else is asked again by the serial pass, which judges it as it always has.
    - A name that stops answering here is not remembered: a loaded server times some reads out, and one such
      name marked unreachable would leave every later link unread, which does not fail the gate.
    - After `_AHEAD_FAILURES` reads that got no answer (or 5xx), or at the first 429, reading ahead stops.

    GitHub destinations are not read ahead: concurrent reads invite its secondary rate limit, which answers
    403, and a 403 is read as "cannot look"."""
    if jobs <= 1:
        return {}
    wanted: Dict[Tuple[GithubUrl, Optional[str]], None] = {}
    for href in hrefs:
        gu = parse_github_url(href, forgejo)
        if gu is not None and gu.forge is not None:
            wanted[(gu, forgejo_token)] = None
    if not wanted:
        return {}
    known: dict = {}
    failures: list = []

    def keep(job, result) -> None:
        status = result[0]
        if status == 200:
            known[job] = result
        elif status == 429:   # a server that limits requests: stop adding to them at once
            failures.extend([status] * _AHEAD_FAILURES)
        elif status == -1 or status >= 500:
            failures.append(status)

    # One read of each server alone, first: it finds the names that do not resolve from here. A server with
    # several names is probed past any cache, because only the fetcher's own read remembers a dead one.
    first = {job[0].forge: job for job in reversed(list(wanted))}
    for forge, job in first.items():
        probe = getattr(fetcher, "plain", fetcher) if len(forge.bases) > 1 else fetcher
        keep(job, probe(*job))
    dead = frozenset(_forgejo_unreachable)

    def ahead(job) -> None:
        nonlocal dead
        if len(failures) >= _AHEAD_FAILURES:
            return
        _ahead.unreachable = set(dead)
        try:
            result = fetcher(*job)
            keep(job, result)
            if result[0] != -1:   # another name answered: the silent ones are the problem, not the load
                dead = dead | _ahead.unreachable
        finally:
            _ahead.unreachable = None

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for _ in pool.map(ahead, [job for job in wanted if job not in first.values()]):
            pass
    # A repository probe that failed in passing was cached as "readable"; ask it again when it matters.
    _forgejo_repo_accessible.cache_clear()
    return known


# --- Findings (a view over the single-URL fetch; not a new core model) ---

@dataclass(frozen=True)
class WebFinding:
    kind: str          # web_ok · web_anchor · web_mismatch · web_not_found · web_unverifiable
                       # · web_own_no_uuid · web_own_exempt (feature 016)
                       # · web_own_unverifiable (feature 021, only with --own-verifiable)
    file: Path         # the linking file in the scanned tree
    href: str
    detail: str
    anchored_uuid: Optional[str] = None  # web_anchor: the uuid we would (or did) anchor to
    # web_unverifiable has SEVEN causes and a token fixes only two of them (401/403 and 404, both
    # WITHOUT a token). The rest — a non-GitHub URL, a destination with no uuid, a malformed URL, a
    # transport error, and anything that already failed WITH a token — are not helped by credentials.
    # Without this flag the summary told operators to "export GITHUB_TOKEN" over findings the token
    # cannot touch, including in this very repo where all 14 are non-GitHub URLs and the figure is
    # identical with and without one. An alert that fires when it cannot help is learned and ignored.
    token_would_help: bool = False
    #: Which variable would help when `token_would_help`: GitHub and a declared Forgejo take
    #: DIFFERENT tokens, and advice naming the wrong one cannot be followed.
    token_var: str = "GITHUB_TOKEN"


@dataclass(frozen=True)
class OwnRepo:
    """What we must know about the repo WE ARE IN to be able to say "pending, not broken".

    The three facts travel together rather than loose because all three must come from the SAME
    reading of git: mixing one repo's slug with another's toplevel IS one of the leaks an
    adversarial review walked through — the gate supports scanning a SUBDIRECTORY, and there `root`
    stops being the repo root while `<path>` stays relative to it.
    """
    slug: str          # owner/repo of `origin` on GitHub; "" when `origin` is not on GitHub
    root: Path         # `git rev-parse --show-toplevel`, NOT the scanned directory
    default_ref: str   # the default branch of `origin`, e.g. `main` or `master`
    #: (server key, `owner/repo` lowercased) for every remote on a DECLARED Forgejo server — how
    #: this same repository is named there. Empty when no server is declared.
    forgejo_slugs: frozenset = frozenset()
    #: Branches BESIDES `default_ref` whose links are judged against this tree the same way —
    #: typically an integration branch the docs link to (`src/branch/master-linux/...`) while the
    #: default branch is another one. Declared by the repo (`--pending-branch`,
    #: `integration_branches`), never guessed. Empty: only the default branch counts.
    extra_refs: frozenset = frozenset()


def _pendiente_en_la_rama_por_defecto(gu: "GithubUrl", own: Optional["OwnRepo"]) -> Optional[str]:
    """Is this 404 "not published yet" rather than "broken"? Only if ALL of the following hold.

    Returns the tracked, repo-relative file that will answer once merged (the link's own path, or
    a folder's `README.md`), or None. A string rather than a bool so the finding can say WHICH file
    it vouched for: "`<folder>` is a tracked file" would be false about a folder.

    Each condition closes a leak MEASURED in adversarial review. An earlier draft checked only two
    — own repo, and `.exists()` — and every case below walked through it GREEN while being a link
    that no merge will ever resolve. A gate that lets a real break past is worse than one that cuts
    too much: green reads the same whether it is right or blind.
    """
    if own is None:
        return None
    # (1) ASCII SLUG, and `.lower()` rather than `.casefold()`. GitHub slugs are ASCII, so any URL
    #     carrying anything else is a permanently dead link — and `casefold()` COLLAPSES exactly
    #     those lookalikes: U+212A (KELVIN) folds to `k`, U+00DF to `ss`. The sibling helper
    #     `_github_owner_from_origin` carries an explicit comment about `re.ASCII` and U+0131 for
    #     this same reason; this comparison did not inherit that hardening.
    if not (gu.owner.isascii() and gu.repo.isascii()):
        return None
    if gu.forge is None:
        if f"{gu.owner}/{gu.repo}".lower() != own.slug.lower():
            return None
    else:
        # A declared Forgejo is this repo only when one of its REMOTES lives there under this slug
        # (`OwnRepo.forgejo_slugs`) — never merely because the slug matches the GitHub one: the same
        # `owner/repo` on two forges can be two different repositories. And only a `branch/` link
        # can be pending: `tag/` and `commit/` say in the URL that nothing will move them.
        if gu.ref_kind != "branch":
            return None
        if (gu.forge.key, f"{gu.owner}/{gu.repo}".lower()) not in own.forgejo_slugs:
            return None
    # (2) THE REF MUST BE THE DEFAULT BRANCH. It is what the message claims ("resolves when this
    #     branch merges") and what went unchecked: a `blob/<sha>/x` or `blob/v1.0.0/x` is IMMUTABLE
    #     — it will never resolve — and was forgiven all the same. This file already ships the
    #     detector (`_IMMUTABLE_REF_RE`, used for exactly this in FR-006); requiring the default
    #     branch is stronger still and does not depend on guessing what an immutable ref looks like.
    #
    #     OR A BRANCH THE REPO DECLARED (`OwnRepo.extra_refs`). Measured: a repo whose default
    #     branch is `master` links its docs to its INTEGRATION branch (`src/branch/master-linux/…`),
    #     where work lands first. A CI build of an older commit sees links that are right in its own
    #     tree but 404 on the live web (a later merge moved the file), and went red. Such a branch
    #     moves exactly like the default one, so it is judged the same way — but only when declared,
    #     and never when the ref looks immutable (a SHA), whatever the declaration says.
    on_default = bool(own.default_ref) and gu.ref == own.default_ref
    on_declared = gu.ref in own.extra_refs and not gu.is_immutable_ref()
    if not (on_default or on_declared):
        return None
    # (3) THE PATH, CONFINED TO THE TREE. URL paths are PERCENT-ENCODED, and this matters daily
    #     here: folder names carry a timezone offset (`…T104500+0200_…`), which in a URL is `%2B`.
    #     Undecoded, the rung sat silently inert on the commonest shape in the repo — it did not
    #     fail, it did nothing. And `Path(root) / "/etc/hostname"` IS `/etc/hostname` on POSIX, so
    #     an absolute path left the repo entirely and `.exists()` happily agreed.
    ruta = unquote(gu.path)
    if ruta.startswith("/") or ".." in PurePosixPath(ruta).parts:
        return None
    destino = own.root / ruta
    try:
        if not resolved(destino).is_relative_to(resolved(own.root)):
            return None
    except (OSError, ValueError):
        return None
    # (4) AND IT MUST BE A TRACKED FILE. `.exists()` accepts a DIRECTORY (which GitHub serves under
    #     `/tree/`, so `/blob/<dir>` 404s forever) and a GITIGNORED file, which no merge puts on the
    #     default branch. Neither of them is fixed by merging.
    #
    #     ONE directory is fixed by merging: a folder on a declared Forgejo whose README.md is
    #     tracked. `_fetch_forgejo` judges a folder link by that README (`_dir_anchor_reading`), as
    #     the local axis does, so once merged the link resolves — and the file vouched for is the
    #     README, through the same tracked check. Forgejo only: on GitHub nothing asks for the
    #     README, so there the merge still resolves nothing. And not a folder named like a `.md`,
    #     which `_dir_anchor_reading` never asks for either: the two rules must agree, or this rung
    #     would promise a resolution the fetch never attempts.
    if destino.is_dir() and gu.forge is not None and not names_md(ruta):
        ruta = f"{ruta.rstrip('/')}/{DIR_ANCHOR}" if ruta.rstrip("/") else DIR_ANCHOR
        destino = own.root / ruta
    if not destino.is_file():
        return None
    return ruta if _esta_versionado(own.root, ruta) else None


def _esta_versionado(root: "Path", ruta: str) -> bool:
    """`git ls-files --error-unmatch`. Fail-closed: on any doubt, do NOT forgive."""
    import os as _os
    import subprocess
    env = {k: v for k, v in _os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
    try:
        r = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", "--", ruta],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="surrogateescape", timeout=10, env=env)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _unreadable_cause(gu: GithubUrl, status: int, have_token: bool) -> Optional[Tuple[str, str]]:
    """Feature 021: why a destination COULD NOT BE READ, and what provisioning fixes it — or None
    when the status is not a read failure.

    Exactly the statuses `_classify` turns into `web_unverifiable` because nothing was learnt about
    the destination: a rejection (401/403, with or without a token), the `-2` sentinel (a 404 in a
    repository the token cannot read), a 404 WITHOUT a token, a network failure (`-1`, after the
    retries `default_fetcher` already made) and any other non-200 left after those retries.

    Deliberately NOT here: 200 (the destination WAS read, whatever its frontmatter says), a 404 WITH
    a token in a readable repository (already `web_not_found`, or pending on the default branch —
    both are answers about the destination, not failures to get one), and `-3` (the URL itself is
    malformed: a defect of the link, which no token or network access can fix)."""
    var = gu.token_var
    where = f"{gu.owner}/{gu.repo}"
    token_fix = f"export {var} with a token that can read {where} to verify"
    if status in (401, 403):
        if have_token:
            return (f"the token in {var} was rejected ({status})",
                    f"provision {var} with a token that can read {where}")
        return (f"anonymous request rejected ({status}) and {var} is not set", token_fix)
    if status == -2:
        return (f"404 in a repository the token in {var} cannot read",
                f"provision {var} with a token that can read {where}")
    if status == 404:
        if have_token:
            return None
        return (f"404 without a token ({var} is not set): a private repository cannot be told from a "
                "missing file", token_fix)
    if status in (200, -3):
        return None
    server = gu.forge.key if gu.forge is not None else _GITHUB_API
    if status == -1:
        return ("no answer from the server after the retries (network failure)",
                f"make {server} reachable from where this runs")
    return (f"fetch failed (status {status}) after the retries",
            f"make {server} answer from where this runs")


def _classify(link: WebLink, gu: Optional[GithubUrl], status: int, dest_uuid: Optional[str],
              have_token: bool, f: Path, owners: frozenset = frozenset(),
              dest_fm_status: Optional[str] = None, filtered: bool = False,
              own: Optional["OwnRepo"] = None, own_verifiable: bool = False) -> WebFinding:
    """Feature 016 adds two kinds on top of 013's five. Two axes (§Precedence): visibility first —
    `--ignore-block` and code fences never reach here, and a file carrying `darnlink-ignore-file` /
    `darnlink-ignore-links` arrives with `filtered=True`, which suppresses ONLY the new finding
    (FR-014), never `web_mismatch` or `web_not_found` (FR-007). Then classification, where **status
    decides first**: anything other than 200 keeps exactly today's kind, exempt or not — a dead link
    is dead either way. The exemption and the new finding live strictly inside the 200 branch."""
    if gu is None:
        return WebFinding("web_unverifiable", f, link.href, "not a recognised GitHub blob/raw URL")
    if own_verifiable and not filtered and owner_is_owned(gu.owner, owners):
        # Feature 021, the second rung of 016: for a destination YOU own, "could not read it" is a
        # provisioning failure, not an external limit. Decided here, before the per-status branches,
        # because every status `_unreadable_cause` accepts is one those branches turn into
        # `web_unverifiable` for every link, exempt or not — so nothing that already fails, and
        # nothing decided on a 200, can be counted twice. `filtered` (003/006 file markers) keeps
        # the link informational, by the same by-kind rule 016's FR-014 applies to its own finding.
        unreadable = _unreadable_cause(gu, status, have_token)
        if unreadable is not None:
            cause, fix = unreadable
            return WebFinding("web_own_unverifiable", f, link.href,
                              f"destination is yours ({gu.owner}/{gu.repo}, {gu.path}) but could not be "
                              f"read: {cause} — {fix}. Under --own-verifiable an owned destination "
                              "that cannot be checked fails: this is provisioning, not a broken link",
                              token_var=gu.token_var)
    if gu.forge is not None and status in (401, 403):
        # A self-hosted server has no anonymous 60/h quota story to tell: a rejection is about
        # credentials, and the variable to set is Forgejo's own.
        why = (f"anonymous request rejected ({status}) — export FORGEJO_TOKEN to verify"
               if not have_token else f"token rejected ({status})")
        return WebFinding("web_unverifiable", f, link.href, f"cannot read destination: {why}",
                          token_would_help=not have_token, token_var=gu.token_var)
    if status in (401, 403):
        # NOT "private repo": this function says so itself thirteen lines down — GitHub answers 404,
        # not 403, for a private repo we cannot see. So a tokenless 403 is essentially always the
        # ANONYMOUS RATE LIMIT (60/h per public IP, shared by every machine behind the same NAT),
        # and naming it "private repo" sent readers to look for a permissions problem they did not
        # have, on destinations that were public and returned 200 to a browser.
        why = (f"anonymous request rejected ({status}: the 60/h per-IP quota is exhausted, or the "
               "caller is blocked) — export GITHUB_TOKEN to verify" if not have_token
               else "token rejected (403/401)")
        # token_would_help ONLY when there is no token: with one, a 401/403 means it was REJECTED,
        # and telling the operator to export the token they already exported is noise.
        return WebFinding("web_unverifiable", f, link.href, f"cannot read destination: {why}",
                          token_would_help=not have_token)
    if status == -2:
        # v0.17.0: the file 404s AND the destination repo is not readable with this token (a private
        # cross-org repo — a client org our PAT can't see). A 404 there is ambiguous (could be moved, or
        # just invisible to us), so it is NOT a break. Lets web:true run on repos linking to client orgs.
        return WebFinding("web_unverifiable", f, link.href,
                          "destination repo not readable with this token (private cross-org repo?) — its "
                          "404 is ambiguous, not necessarily moved")
    if status == 404:
        if not have_token:
            # A 404 WITHOUT a token is ambiguous: GitHub returns 404 (not 403) for a PRIVATE repo we
            # cannot see, exactly as it does for a genuinely moved/deleted file — the two are
            # indistinguishable without credentials. So a tokenless run must NOT fail on it, or every
            # dev machine / clone lacking the PAT would false-break on each private cross-repo link
            # (the real-world "35 false breaks" that block pushes). Only a TOKENED read can call a 404
            # a real break (below). This is the "fail-closed ONLY when there is a token" contract.
            return WebFinding("web_unverifiable", f, link.href,
                              "destination 404s but no token — ambiguous (could be a private repo we "
                              "cannot see, not necessarily moved); a token is needed to call it broken",
                              token_would_help=True, token_var=gu.token_var)
        # PENDING-ON-DEFAULT-BRANCH, not broken. A `blob/<default-branch>/…` URL to a path that
        # EXISTS in the working tree is not a dead link: it is a link that the merge will make
        # resolve. Calling it `web_not_found` in a blocking gate creates a DEADLOCK — the red
        # blocks the merge that would fix it — and the two states are genuinely different:
        #
        #     will never resolve   -> a real break, must cut
        #     not there YET        -> resolves on merge, and cutting blocks the merge
        #
        # This repo's own doctrine already argues for it thirteen lines up in this file: *"a false
        # `web_not_found` in a blocking gate is worse than the crash this replaces"*. And it needs no
        # new kind: `web_unverifiable` is exactly the honest "cannot tell from here" bucket.
        #
        # ⚠️ TWO conditions, and the second is what makes it safe. Path-exists alone would silently
        # downgrade a REAL break whenever an unrelated repo happens to share a filename (`README.md`
        # is the obvious one). So it must also be OUR OWN repo — the only one whose working tree says
        # anything about where that URL will point after a merge.
        pending = _pendiente_en_la_rama_por_defecto(gu, own)
        if pending:
            what = (f"`{gu.path}` is a" if pending == unquote(gu.path)
                    else f"`{gu.path}` is a folder whose `{DIR_ANCHOR}` is a")
            rama = ("the default branch" if own is not None and gu.ref == own.default_ref
                    else "the declared integration branch")
            return WebFinding("web_unverifiable", f, link.href,
                              f"destination 404s on {rama} `{gu.ref}` but {what} "
                              f"TRACKED FILE in this working tree — pending on {rama}, not "
                              "broken. It resolves when this branch merges (or stays pending if the "
                              "branch is abandoned); blocking here would block that merge")
        return WebFinding("web_not_found", f, link.href,
                          "destination URL 404s; darnlink does not search where it moved (LLM layer's job)")
    if status == -3:
        return WebFinding("web_unverifiable", f, link.href,
                          "malformed URL — the client refused to send it; nothing was fetched, and it "
                          "was not retried because a client-side rejection cannot clear on a retry")
    if status != 200:
        return WebFinding("web_unverifiable", f, link.href, f"fetch failed (status {status})")
    # --- status 200 from here on ---
    if link.exempt:
        # FR-011. Exempt from FR-004, from 013's FR-005 (anchoring) and from `web_mismatch`: a
        # destination that regenerates is precisely one whose uuid drifts, so without the third the
        # hatch would not escape. Honoured with or without an owner set — it states a property of the
        # LINK, not of the run's configuration, and a marker that stopped working when someone dropped
        # `--own` would let `--write` rewrite the very files it was placed to protect.
        return WebFinding("web_own_exempt", f, link.href,
                          "carries <!-- darnlink-own-exempt -->; never anchored, never called stale")
    if link.report_only:
        # FR-060. The guard lives HERE, where the condition for writing is decided, and not in the
        # loop that happens to call this today: `web_anchor` is the only kind that produces an edit,
        # so never assigning it makes a corrupted diagram unreachable from ANY caller, present or
        # future. The destination is still watched -- 404 and mismatch were decided above, and a dead
        # link inside a drawing is exactly what this feature exists to surface.
        if link.listed_field is not None:
            return WebFinding("web_ok", f, link.href,
                              f"destination reachable; listed by --urls-from (field {link.listed_field}), "
                              "outside Markdown, so never anchored")
        return WebFinding("web_ok", f, link.href,
                          "destination reachable; inside a diagram, so never anchored — a diagram "
                          "comments with %% and the anchor is an HTML comment, which would render "
                          "as a node")
    if dest_fm_status == DEST_SCHEMA_UNREADABLE and dest_uuid is None:
        # Feature 022 (FR-006): the destination names a schema of its own repository that could not be
        # fetched, read, or that declares no darnlink type. Its anchor is unknown, not absent: calling an
        # anchored link `web_mismatch` here would be a false break, and anchoring a plain one impossible.
        return WebFinding("web_unverifiable", f, link.href,
                          "destination names a schema in its repository that could not be read, or that "
                          "declares no darnlink type — its anchor cannot be read, so the link is neither "
                          "anchored nor called stale")
    if link.uuid is None:
        # plain web link -> anchor it if the destination has a uuid
        if dest_uuid:
            return WebFinding("web_anchor", f, link.href,
                              f"plain web link; destination uuid {dest_uuid} -> would anchor",
                              anchored_uuid=dest_uuid)
        owned = gu is not None and owner_is_owned(gu.owner, owners)
        if owned and dest_fm_status == "invalid":
            # FR-004: a different defect. Telling someone to ADD a uuid to a file whose frontmatter
            # does not parse points them at the wrong thing. Gated on `owned` so FR-001 holds for the
            # message too: with the feature off this link keeps the wording it has today.
            return WebFinding("web_unverifiable", f, link.href,
                              "destination frontmatter is present but not readable (invalid YAML, or a "
                              "uuid that is not a string) — a different defect from a missing uuid")
        if (owned
                and gu.path.lower().endswith(".md")           # FR-005
                and not gu.is_immutable_ref()                 # FR-006
                and not filtered):                            # FR-014
            return WebFinding("web_own_no_uuid", f, link.href,
                              f"destination is yours ({gu.owner}/{gu.repo}) and {gu.path} has no uuid "
                              f"in its frontmatter — add one there, then this link can be anchored")
        return WebFinding("web_unverifiable", f, link.href, "destination has no uuid to anchor to")
    # already anchored -> verify
    if dest_uuid is None:
        return WebFinding("web_mismatch", f, link.href,
                          f"link is anchored to {link.uuid} but destination has NO uuid")
    if dest_uuid == link.uuid:
        return WebFinding("web_ok", f, link.href, "anchored uuid matches destination")
    return WebFinding("web_mismatch", f, link.href,
                      f"anchored uuid {link.uuid} != destination uuid {dest_uuid}")


#: Feature 022. `dest_fm_status` of a destination that names a schema whose anchor could not be read.
DEST_SCHEMA_UNREADABLE = "schema-unreadable"


def _schema_reading(gu: GithubUrl, base: str) -> Optional[GithubUrl]:
    """The URL of the schema a destination names by `base` (the path part of its modeline or `$schema`): relative
    to the destination, in the same repository and ref, so it is fetched like the link. None when the path is
    absolute or leaves the repository: no remote file corresponds to it."""
    if not base or base.startswith("/"):
        return None
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(gu.path),
                                               urllib.parse.quote(base, safe="/")))
    if joined in (".", "") or joined == ".." or joined.startswith("../") or joined.startswith("/"):
        return None
    return replace(gu, path=joined)


class _RemoteSchemas:
    """The schemas destinations name, fetched once per URL for the run with the link's fetcher and token, and
    judged by the local rules (`typed_anchors._Schemas`)."""

    def __init__(self, fetcher: "Fetcher") -> None:
        self._fetcher = fetcher
        self._texts: Dict[Tuple[GithubUrl, Optional[str]], object] = {}
        self._schemas: Dict[Optional[str], _Schemas] = {}

    def lookup(self, gu: GithubUrl, token: Optional[str]):
        """The `schema_for` of `anchors_of_text` for the destination `gu`."""
        schemas = self._schemas.get(token)
        if schemas is None:
            def read(loc):
                return self._read(loc, token)

            def recognizer(loc):
                return TypeRecognizer(load=lambda base: self._read(_schema_reading(loc, base), token))

            schemas = self._schemas[token] = _Schemas(read=read, recognizer=recognizer)
        return lambda base: schemas.get(_schema_reading(gu, base))

    def _read(self, loc: Optional[GithubUrl], token: Optional[str]) -> object:
        if loc is None:
            return None
        if (loc, token) not in self._texts:
            status, text = self._fetcher(loc, token)
            loaded = None
            if status == 200 and text is not None and len(text.encode("utf-8")) <= DATA_MAX_BYTES:
                try:
                    loaded = json.loads(text.lstrip("\ufeff"))
                except ValueError:
                    loaded = None
            self._texts[(loc, token)] = loaded
        return self._texts[(loc, token)]


def _destination_anchors(gu: GithubUrl, text: str, token: Optional[str],
                         schemas: _RemoteSchemas) -> Tuple[Optional[str], List[str]]:
    """(status, uuids) of a fetched destination: its whole-file anchors (element pointer `''`), read with the
    rules of a local target (feature 022). A `.md` is read from its frontmatter, as before. Any other file is
    asked first what `anchors_of_text` finds — a `#---` block, a YAML modeline or a JSON `$schema` naming a
    schema of its repository, a JSON `x-darnlink` key — and, when it finds no anchor and no schema problem, read from its frontmatter as
    before (a folder link reads its README this way)."""
    text = text.lstrip("\ufeff")
    if names_md(gu.path):
        status, uuid = read_frontmatter_uuid(text)
        return status, [uuid] if uuid else []
    found = TypedAnchors()
    key = gu.path
    try:
        anchors_of_text(key, PurePosixPath(unquote(gu.path)).name.lower(), text,
                        size=lambda: len(text.encode("utf-8")), read_all=lambda: text,
                        schema_for=schemas.lookup(gu, token), rel=gu.path, found=found)
    except Exception:
        return DEST_SCHEMA_UNREADABLE, []   # a hostile file: locally reported unreadable, never a verdict here
    uuids = [u for element, u in found.anchors.get(key, []) if element == ""]
    if uuids:
        return "valid", uuids
    if key in found.schema_problems:
        return DEST_SCHEMA_UNREADABLE, []
    status, uuid = read_frontmatter_uuid(text)
    return status, [uuid] if uuid else []


def _link_checker(token, fetcher, owners, own, forgejo, forgejo_token, own_verifiable, cache, anchors, schemas):
    """The per-link check shared by the Markdown walk and `--urls-from` (feature 030): fetch the destination once
    per URL (`cache`, `anchors` and `schemas` are the run's shared state) and classify it. One function, so a
    listed URL is judged by exactly the rules of a Markdown link, never by a copy of them."""
    def check_one(link: WebLink, f: Path, filtered: bool) -> WebFinding:
        gu = parse_github_url(link.href, forgejo)
        if gu is None:
            return _classify(link, None, 0, None, bool(token), f, owners, own=own)
        link_token = forgejo_token if gu.forge is not None else token
        have_token = bool(link_token)
        if link.href not in cache:
            cache[link.href] = fetcher(gu, link_token)
        status, text = cache[link.href]
        # `lstrip("\ufeff")` as well as the `utf-8-sig` decode in `_fetch_once`, and not instead of
        # it: the decode fixes the wire, this fixes the TEXT, whatever produced it. A BOM in front
        # of the `---` hides the frontmatter, and 016 turns that from an unhelpful
        # `web_unverifiable` into an exit 4 telling you to add a uuid the file already has.
        # Feature 022: the destination's whole-file anchors, by the rules of a local target.
        if status == 200 and text is not None:
            if link.href not in anchors:
                anchors[link.href] = _destination_anchors(gu, text, link_token, schemas)
            dest_fm_status, uuids = anchors[link.href]
            # A file may declare two whole-file anchors (a typed field and its `#---` block): either one is it.
            dest_uuid = link.uuid if link.uuid in uuids else (uuids[0] if uuids else None)
        else:
            dest_fm_status, dest_uuid = None, None
        return _classify(link, gu, status, dest_uuid, have_token, f, owners, dest_fm_status, filtered,
                         own=own, own_verifiable=own_verifiable)
    return check_one


def check_web_links_online(
    root: Path,
    token: Optional[str] = None,
    fetcher: Fetcher = default_fetcher,
    block_markers: tuple = (),
    excludes: Optional[set] = None,
    owners: frozenset = frozenset(),
    out_of_root: Optional[List[Path]] = None,
    include_mermaid: bool = False,
    own: Optional["OwnRepo"] = None,
    forgejo: Sequence[ForgejoServer] = (),
    forgejo_token: Optional[str] = None,
    own_verifiable: bool = False,
    jobs: int = 1,
) -> Tuple[List[WebFinding], Dict[Path, str]]:
    """Fetch each web link's destination (once, cached per URL) and classify it. Returns the findings
    and the per-file rewritten content for any `web_anchor` (the caller writes it only under --write).
    Deterministic given (tree + fetcher responses). Network happens only inside `fetcher`.

    `excludes` is a set of directory-name globs to skip (same semantics as the other commands); a
    repo with vendored `clones/` of foreign repos MUST exclude them so their internal web links aren't
    fetched/anchored. Defaults to the shared `DEFAULT_EXCLUDES`.

    `forgejo` declares self-hosted Forgejo servers whose file links are verified like GitHub's;
    their destinations are fetched with `forgejo_token`, never with the GitHub `token`.

    `own_verifiable` (feature 021) turns an owned destination that could not be read into
    `web_own_unverifiable`; it changes nothing without an owner set."""
    from .frontmatter_index import iter_markdown_files, DEFAULT_EXCLUDES
    from .frontmatter_edit import read_text_keep_newlines
    from .links import file_ignores_links, file_is_ignored

    if excludes is None:
        excludes = DEFAULT_EXCLUDES
    cache: Dict[str, Tuple[int, Optional[str]]] = {}  # href -> (status, text)
    anchors: Dict[str, Tuple[Optional[str], List[str]]] = {}  # href -> what `_destination_anchors` read
    known: dict = {}
    direct, fetcher = fetcher, _read_once(fetcher, known)
    schemas = _RemoteSchemas(fetcher)
    findings: List[WebFinding] = []
    edits: Dict[Path, str] = {}

    check_one = _link_checker(token, fetcher, owners, own, forgejo, forgejo_token, own_verifiable,
                              cache, anchors, schemas)

    # `out_of_root` reaches the report: this axis walks the tree on its own, so not collecting it
    # here would leave it silent exactly where nobody reads by eye -- the round-2 failure again.
    scanned = []   # (file, content, filtered, links): read whole first, so the fetches can overlap
    for f in iter_markdown_files(root, excludes, out_of_root=out_of_root):
        try:
            content = read_text_keep_newlines(f)
        except Exception:
            continue
        # FR-014: the file-level opt-outs suppress the NEW finding only (by kind) — a third, narrower
        # semantics than the core's "removed from the graph entirely", declared rather than left to the
        # reader. `--ignore-block` is out of this and unchanged (FR-015).
        filtered = file_is_ignored(content) or file_ignores_links(content)
        blocks = ignored_spans(content, block_markers)
        ignore = blocks + code_spans(content)
        links = find_web_links(content, ignore, include_mermaid=include_mermaid, block_spans=blocks)
        if links:
            scanned.append((f, content, filtered, links))

    known.update(_prefetch(direct, (link.href for _, _, _, links in scanned for link in links),
                           forgejo, forgejo_token, jobs))

    for f, content, filtered, links in scanned:
        pieces: List[str] = []
        cursor = 0
        changed = False
        for link in links:
            fnd = check_one(link, f, filtered)
            findings.append(fnd)
            if fnd.kind == "web_anchor" and fnd.anchored_uuid:
                pieces.append(content[cursor:link.start])
                pieces.append(emit_web_anchor(link.text, link.inner or link.href, fnd.anchored_uuid))
                cursor = link.end
                changed = True
        if changed:
            pieces.append(content[cursor:])
            edits[f] = "".join(pieces)
    return findings, edits


def check_listed_urls_online(
    root: Path,
    entries: Sequence["ListedUrl"],
    token: Optional[str] = None,
    fetcher: Fetcher = default_fetcher,
    owners: frozenset = frozenset(),
    own: Optional["OwnRepo"] = None,
    forgejo: Sequence[ForgejoServer] = (),
    forgejo_token: Optional[str] = None,
    own_verifiable: bool = False,
    jobs: int = 1,
) -> List[WebFinding]:
    """Feature 030: verify the web links of a `--urls-from` list (`entries`, from `urls_from.load_urls_from`)
    instead of walking the tree. Each entry is checked like a Markdown web link (same fetcher, cache, tokens and
    classification), as a report-only link: it is never anchored and never produces an edit. Findings are
    reported against the entry's `file`, relative to `root`. Deterministic given (entries + fetcher responses)."""
    cache: Dict[str, Tuple[int, Optional[str]]] = {}
    anchors: Dict[str, Tuple[Optional[str], List[str]]] = {}
    known: dict = _prefetch(fetcher, (e.url for e in entries), forgejo, forgejo_token, jobs)
    fetcher = _read_once(fetcher, known)
    check_one = _link_checker(token, fetcher, owners, own, forgejo, forgejo_token, own_verifiable,
                              cache, anchors, _RemoteSchemas(fetcher))
    findings: List[WebFinding] = []
    for e in entries:
        fnd = check_one(WebLink("", e.url, None, 0, 0, report_only=True, listed_field=e.field), root / e.file, False)
        marker = f"(field {e.field})"
        if marker not in fnd.detail:
            # Two fields of one file may list the same URL: without the field, their findings are identical.
            # The whole marker is tested, not the bare field: a field such as `4` is a substring of most details.
            fnd = replace(fnd, detail=f"{fnd.detail}; listed by --urls-from {marker}")
        findings.append(fnd)
    return findings


@dataclass(frozen=True)
class SelfWebFinding:
    """Feature 024: one absolute web link that names a file of the repo the scan runs in."""
    file: Path
    line: int
    href: str
    branch: str
    path: str                  # repo-relative target path, percent-DECODED
    relative: Optional[str]    # relative link from the linking file's directory; None if the target is not in the tree
    detail: str
    # Feature 026: where the destination sits in the file text as `read_text_keep_newlines` returns
    # it (the href alone: no `<>`, no title), and the same-line `<!-- web-uuid: X -->` comment that
    # follows the link, as `(start, end, uuid)`. Offsets only mean something for that exact text.
    href_span: Optional[Tuple[int, int]] = None
    anchor_span: Optional[Tuple[int, int, str]] = None

    @property
    def kind(self) -> str:
        return "self_web_link"


def _split_branch_ref(ref: str, path: str, branches: frozenset) -> Tuple[str, str]:
    """Feature 024: re-split `branch/<ref>/<path>` when the branch name itself holds `/`.

    The URL regex takes the first segment as the ref, so `branch/feat/x/docs/a.md` reads as branch
    `feat`, path `x/docs/a.md`. When a known branch name (`branches`, read from git) is a longer
    prefix of `<ref>/<path>`, the LONGEST such name wins and the rest is the path."""
    full = f"{ref}/{path}" if path else ref
    best = ref
    for b in branches:
        if len(b) > len(best) and full.startswith(b + "/"):
            best = b
    if best == ref:
        return ref, path
    return best, full[len(best) + 1:]


#: Feature 026: a Markdown reference definition, `[id]: href` (optionally `<href>`), at the start of a line.
_REF_DEF_RE = re.compile(r"^[ ]{0,3}\[(?!\^)[^\]\n]+\]:[ \t]*(?P<dest><[^>\n]*>|[^\s<][^\s]*)", re.MULTILINE)
_REF_DEF_TITLE_RE = re.compile(r"[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\))")
_SAME_LINE_WEB_UUID_RE = re.compile(r"[ \t]*<!--\s*web-uuid:\s*(?P<uuid>[0-9a-fA-F-]{36})\s*-->")


def _self_link_candidates(content: str, ignore: Sequence[Span], paragraph_rule: bool = True):
    """Feature 026: every `(href, start, href_span, anchor_span, exempt)` the self-link axis looks at:
    inline links (through `find_web_links`) and reference definitions. `href_span` is the href's
    place in `content`; `anchor_span` the same-line `web-uuid` comment right after the link.

    `paragraph_rule=False` (`--links-to`) takes every definition at the start of a line, even one
    whose previous line is not blank: a list of what would break must over-report rather than miss
    a definition that follows a heading or an HTML comment."""
    out = []
    for link in find_web_links(content, ignore):
        inner_start = link.start + len(link.text) + 3
        off = link.inner.find(link.href)
        span = (inner_start + off, inner_start + off + len(link.href)) if off >= 0 else None
        anchor = None
        if link.uuid is not None:
            m = _SAME_LINE_WEB_UUID_RE.match(content, inner_start + len(link.inner) + 1)
            if m:
                anchor = (m.start(), m.end(), m["uuid"])
        out.append((link.href, link.start, span, anchor, link.exempt))
    for m in _REF_DEF_RE.finditer(content):
        if _in_spans(m.start(), ignore):
            continue
        # CommonMark: a definition cannot interrupt a paragraph. The previous line must be blank,
        # the start of the file, or another definition.
        if paragraph_rule and m.start() > 0:
            prev_start = content.rfind("\n", 0, m.start() - 1) + 1
            prev = content[prev_start:m.start() - 1]
            if prev.strip() and not _REF_DEF_RE.match(prev):
                continue
        dest = m["dest"]
        href = dest[1:-1] if dest.startswith("<") and dest.endswith(">") else dest
        if not href.lower().startswith(("http://", "https://")):
            continue
        hs = m.start("dest") + (1 if dest.startswith("<") else 0)
        after = m.end()
        title = _REF_DEF_TITLE_RE.match(content, after)
        if title:
            after = title.end()
        tail = _SAME_LINE_WEB_UUID_RE.match(content, after)
        anchor = (tail.start(), tail.end(), tail["uuid"]) if tail else None
        exempt = _TRAILING_OWN_EXEMPT_RE.match(content, tail.end() if tail else after) is not None
        out.append((href, m.start(), (hs, hs + len(href)), anchor, exempt))
    out.sort(key=lambda c: c[1])
    return out


def find_self_web_links(
    root: Path,
    forgejo: Sequence[ForgejoServer],
    identities: frozenset,
    repo_root: Optional[Path] = None,
    block_markers: tuple = (),
    excludes: Optional[set] = None,
    only: Optional[set] = None,
    out_of_root: Optional[List[Path]] = None,
    branches: frozenset = frozenset(),
) -> List[SelfWebFinding]:
    """Feature 024. Links written as `https://<declared forge>/<owner>/<repo>/{src,raw}/branch/<ref>/<path>`
    where `owner/repo` is THIS repository: they should have been relative. Offline; never fetches.

    `identities` is a set of `(server key, "owner/repo" lowercased)`: how this repo is named on each
    declared server. Empty means the axis is inert and nothing is reported.

    Not reported: `commit/` and `tag/` refs (pinned on purpose), other repositories, links carrying
    `<!-- darnlink-own-exempt -->`, anything in code spans or `--ignore-block` regions, and any link
    whose path is absolute or climbs out of the repo with `..` (it names no file of this tree).
    A target that does not exist in the working tree IS reported, with `relative=None`: the link is
    still a self link, there is just nothing to point a relative link at."""
    from .frontmatter_index import iter_markdown_files, DEFAULT_EXCLUDES
    from .frontmatter_edit import read_text_keep_newlines
    from .links import file_ignores_links, file_is_ignored
    from .scope import in_scope

    if not forgejo or not identities:
        return []
    if excludes is None:
        excludes = DEFAULT_EXCLUDES
    top = resolved(repo_root if repo_root is not None else root)
    out: List[SelfWebFinding] = []
    for f in iter_markdown_files(root, excludes, out_of_root=out_of_root):
        if not in_scope(f, only):
            continue
        try:
            content = read_text_keep_newlines(f)
        except Exception:
            continue
        if file_is_ignored(content) or file_ignores_links(content):
            continue
        blocks = ignored_spans(content, block_markers)
        for href, link_start, href_span, anchor_span, exempt in _self_link_candidates(
                content, blocks + code_spans(content)):
            if exempt:
                continue
            gu = parse_github_url(href, forgejo)
            if gu is None or gu.forge is None or gu.ref_kind != "branch":
                continue
            # ASCII only, and `.lower()` rather than `.casefold()`: same hardening as
            # `_pendiente_en_la_rama_por_defecto` (U+212A folds to `k`).
            if not (gu.owner.isascii() and gu.repo.isascii()):
                continue
            if (gu.forge.key, f"{gu.owner}/{gu.repo}".lower()) not in identities:
                continue
            ref, ruta = _split_branch_ref(gu.ref, unquote(gu.path), branches)
            if not ruta or ruta.startswith("/") or ".." in PurePosixPath(ruta).parts:
                continue
            try:
                rel_file = resolved(f).relative_to(top).as_posix()
            except ValueError:
                continue  # the linking file is not in the repo tree: nothing to relativise from
            destino = top / ruta
            try:
                inside = resolved(destino).is_relative_to(top)
            except (OSError, ValueError):
                inside = False
            relative: Optional[str] = None
            if inside and destino.exists():
                rel = posixpath.relpath(ruta, posixpath.dirname(rel_file) or ".")
                relative = urllib.parse.quote(rel, safe="/+@:,=~")
                frag = urllib.parse.urlsplit(href).fragment
                if frag:
                    relative += "#" + frag
            line = content.count("\n", 0, link_start) + 1
            detail = (f"{href} -> {relative}" if relative is not None
                      else f"{href} -> (target {ruta} is not in the working tree)")
            out.append(SelfWebFinding(f, line, href, ref, ruta, relative, detail, href_span, anchor_span))
    return out


#: The kinds `web-check --links-to` sorts a link into, in the order they are documented.
REPO_LINK_KINDS = ("file", "pull", "commit", "issue", "other")


@dataclass(frozen=True)
class RepoLink:
    """`web-check --links-to`: one link to, or mention of, the named repository.

    Nothing in it is raw input text: `url` is rebuilt from parsed components, and `ref` and `path`
    have every segment that looks like a credential replaced by `***` (`_mask_segment`)."""
    file: Path
    line: int
    url: str                   # `scheme://host[:port][/prefix]/owner/repo[/rest]`, rebuilt
    kind: str                  # one of REPO_LINK_KINDS
    ref: Optional[str] = None  # `file`: the branch, tag or commit; `commit`: the commit id
    path: Optional[str] = None  # `file`: the repo-relative path, percent-DECODED; None = the repo root
    start: int = 0             # offset in its file; orders two items on one line
    column: int = 0            # 1-based column of the URL in its line
    had_userinfo: bool = False
    had_query: bool = False
    had_fragment: bool = False


#: What makes a path segment (or a file name) look like a credential, so it is never printed:
#: `key=value` / `key:value` for the usual secret names, the token prefixes of the usual forges,
#: and anything holding `@` (userinfo).
_CREDENTIAL_SEGMENT_RES = (
    re.compile(r"(?i)(?:token|passw|pwd|secret|api[_-]?key|access[_-]?key|credential|authoriz|bearer|"
               r"private[_-]?key|session)[\w.-]*\s*[=:]"),
    re.compile(r"(?i)(?:^|[^A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr|github_pat|glpat|gldt|glptt|xox[abprs])[-_]"),
    re.compile(r"@"),
)


def _fully_unquote(text: str, rounds: int = 5) -> str:
    """Percent-decoding until it changes nothing (bounded), so a double-encoded `%253D` is judged
    as the `=` it stands for."""
    for _ in range(rounds):
        decoded = unquote(text)
        if decoded == text:
            break
        text = decoded
    return text


def _mask_segment(segment: str) -> str:
    """`***` when a segment, fully decoded, looks like a credential; the segment otherwise."""
    plain = _fully_unquote(segment)
    if any(rx.search(plain) or rx.search(segment) for rx in _CREDENTIAL_SEGMENT_RES):
        return "***"
    return segment


def mask_path(value: Optional[str]) -> Optional[str]:
    """A `/`-separated value (a ref, a repo path, a file path) with each credential-looking
    segment replaced by `***`."""
    if value is None:
        return None
    return "/".join(_mask_segment(seg) for seg in value.split("/"))


#: Schemes `url` keeps; any other (or none, as in `//host…`) is written as `https`.
_KNOWN_SCHEMES = frozenset({"http", "https", "ssh", "git", "git+ssh", "ssh+git"})


def _rebuild_url(scheme: Optional[str], host: str, port: Optional[str], prefix: str, owner: str,
                 name: str, rest: str) -> str:
    """`scheme://host[:port][/prefix]/owner/repo[/rest]` from parsed parts: no userinfo, no query,
    no fragment, and each rest segment fully decoded, masked if it looks like a credential and
    quoted again."""
    scheme = (scheme or "").lower()
    head = f"{scheme if scheme in _KNOWN_SCHEMES else 'https'}://"
    netloc = host.lower() + (f":{int(port)}" if port else "")
    prefix = re.sub(r"/{2,}", "/", prefix or "").rstrip("/")
    segments = [seg for seg in re.sub(r"/{2,}", "/", rest or "").split("/") if seg]
    tail = "".join("/" + urllib.parse.quote(_mask_segment(_fully_unquote(seg)), safe="!$&'()*+,;=:-._~")
                   for seg in segments)
    return f"{head}{netloc}{prefix}/{owner}/{name}{tail}"


def _repo_link_kind(segments: List[str]) -> Tuple[str, Optional[str], Optional[str]]:
    """What follows `/<owner>/<repo>` in a forge URL -> `(kind, ref, path)`. Pure; no network.

    `src|raw|media/(branch|tag|commit)/<ref>/<path>` (Forgejo), `src/<ref>/<path>` (its legacy form)
    and `blob|tree/<ref>/<path>` (GitHub's shape) are a `file`; `pulls|pull/<n>`, `commit/<id>` and
    `issues/<n>` are a `pull`, a `commit` and an `issue`, whatever follows them (`/files`, …).
    Everything else (the bare repository, a list such as `pulls`, `compare`, `wiki`, `releases`,
    `commits/…`) is `other`. A ref is the single segment the URL gives it: a branch whose name holds
    `/` cannot be told from its path offline, so the rest of its name is read as part of the path."""
    if not segments:
        return "other", None, None
    head, rest = segments[0], segments[1:]
    q = lambda s: unquote(s) or None  # noqa: E731
    if head in ("src", "raw", "media"):
        if rest and rest[0] in ("branch", "tag", "commit"):
            rest = rest[1:]
        ref = q(rest[0]) if rest else None
        return "file", ref, q("/".join(rest[1:]))
    if head in ("blob", "tree"):
        return "file", (q(rest[0]) if rest else None), q("/".join(rest[1:]))
    if head in ("pulls", "pull") and rest and rest[0].isdigit():
        return "pull", None, None
    if head == "issues" and rest and rest[0].isdigit():
        return "issue", None, None
    if head == "commit" and rest and rest[0]:
        return "commit", q(rest[0]), None
    return "other", None, None


#: `scheme://[userinfo@]host.` -> the host without its trailing (fully-qualified) dot.
_HOST_TRAILING_DOT_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*://(?:[^/?#]*@)?[^/?#:@\[\]]*[^/?#:@.\[\]])\.(?=[:/?#]|$)")


def _link_parts(url: str, forgejo: Sequence[ForgejoServer], repo: str) -> Optional[dict]:
    """The parsed parts of a link `url` naming `repo` (`owner/repo`, case-insensitive, ASCII only) on
    a declared server, or None. Read leniently, because a missed link is the costly mistake: a raw
    non-ASCII path, a space (a `<…>` destination), userinfo (also with two `@`), repeated slashes
    and a `.git` suffix on the repository segment, with or without a path after it, and a
    fully-qualified host with its trailing dot (`https://host./o/r`)."""
    url = _HOST_TRAILING_DOT_RE.sub(r"\1", url.strip(), count=1)
    wanted = repo.lower()
    for _server, below in _forgejo_paths(url, forgejo, lenient=True):
        path = re.sub(r"/{2,}", "/", below)  # `host//o/r` names the same page as `host/o/r`
        segments = path.split("/")[1:]  # the path starts with `/`
        while segments and not segments[-1]:
            segments.pop()  # a trailing slash names the same page
        if len(segments) < 2:
            continue  # a less specific name may still read an owner and a repo here
        owner, name = unquote(segments[0]), unquote(segments[1])
        if name.lower().endswith(".git"):
            name = name[:-4]  # the clone URL, or a page under it: Forgejo serves both
        # ASCII only, and `.lower()` rather than `.casefold()`: same hardening as the self-link axis
        # (U+212A folds to `k`, which would let a lookalike owner match).
        if not (owner.isascii() and name.isascii()):
            return None
        if f"{owner}/{name}".lower() != wanted:
            return None  # the most specific reading names another repository: not this one
        sp = urllib.parse.urlsplit(url)
        full = urllib.parse.urlsplit(url).path
        prefix = full[:len(full) - len(below)] if full.endswith(below) else ""
        before_fragment = url.split("#", 1)[0]
        return {"scheme": sp.scheme, "host": sp.hostname or "", "port": str(sp.port) if sp.port else None,
                "prefix": prefix, "owner": owner, "name": name, "segments": segments[2:],
                "had_userinfo": "@" in sp.netloc, "had_query": "?" in before_fragment,
                "had_fragment": "#" in url}
    return None


def classify_repo_link(url: str, forgejo: Sequence[ForgejoServer], repo: str
                       ) -> Optional[Tuple[str, Optional[str], Optional[str]]]:
    """`(kind, ref, path)` when `url` names `repo` on one of the declared `forgejo` servers, else
    None (see `_link_parts`). Recognised under every declared name, match-only ones too. Pure; no
    network. `ref` and `path` are NOT masked here; `find_links_to_repo` masks what it reports."""
    parts = _link_parts(url, forgejo, repo)
    return None if parts is None else _repo_link_kind(parts["segments"])


@dataclass
class RepoLinksScan:
    """What `web-check --links-to` measured. `links` is the answer; the other two say where the
    answer may be incomplete, and a consumer must read a non-empty one as "not fully measured"."""
    links: List[RepoLink]
    #: `(path, reason)`: a file or directory whose content is unknown (see `find_links_to_repo`).
    unreadable_files: List[Tuple[Path, str]]
    #: A mention of the repository that no listed link on its line accounts for, in the shape of a link.
    unparsed_mentions: List[RepoLink]


#: A file larger than this is not decoded: its raw bytes are only searched for a declared host.
SCAN_MAX_BYTES = 64 * 1024 * 1024

#: One decoding step of the safety net: a CommonMark backslash escape, an HTML entity, or a run of
#: percent-escapes (decoded together, so a multi-byte UTF-8 character comes out whole).
_DECODE_TOKEN_RE = re.compile(r"\\([!-/:-@\[-`{-~])|&(?:#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});?"
                              r"|(?:%[0-9A-Fa-f]{2})+")
#: Trailing characters that end a sentence or close emphasis, never part of what a URL names.
_MENTION_TRAILER = "_*~.,;:!?"


def _decode_line(line: str) -> Tuple[str, List[int]]:
    """The decoded copy of a line the safety net also searches, and for each of its characters the
    offset in `line` it came from. Backslash escapes, HTML entities and percent-encoding, repeated
    (at most three passes) so `&#37;40` ends as `@`. Linear in the length of the line."""
    text, origin = line, list(range(len(line)))
    for _ in range(3):
        if not _DECODE_TOKEN_RE.search(text):
            break
        out: List[str] = []
        omap: List[int] = []
        pos = 0
        for m in _DECODE_TOKEN_RE.finditer(text):
            a, b = m.span()
            out.append(text[pos:a])
            omap.extend(origin[pos:a])
            token = m.group(0)
            if m.group(1) is not None:
                rep = m.group(1)
            elif token[0] == "&":
                rep = html.unescape(token)
            else:
                rep = unquote(token)
            out.append(rep)
            omap.extend([origin[a]] * len(rep))
            pos = b
        out.append(text[pos:])
        omap.extend(origin[pos:])
        decoded = "".join(out)
        if decoded == text:
            break
        text, origin = decoded, omap
    return text, origin


def _repo_mention_res(forgejo: Sequence[ForgejoServer], repo: str) -> List["re.Pattern"]:
    """The plain-text safety net of `--links-to`: `[net, scheme_marker]`.

    `net` is anchored on the authority-and-repository part only, case-insensitive:
    `<declared host>[:<port>][/<prefix>]/<owner>/<repo>[.git]` or the scp-like
    `<declared host>:<owner>/<repo>`, followed by a boundary, WHATEVER precedes the host (a scheme,
    `//`, any userinfo and `@`, or nothing at all). So no userinfo, however long or odd (spaces,
    `/`, quotes, `${{ … }}`, `$(…)`), can hide a mention. The host must not continue a longer name
    (`x.host`, `myhost`, `old-host`), but any other character may precede it (`X=host`, `${U:-host}`), and a
    fully-qualified trailing dot may follow it (`host./o/r`). Repeated slashes are accepted; `_`, `*` and `~` right after the
    repository name are delimiters (emphasis), so `o/r_x` is not `o/r`. The only lookbehind is one
    character and every repetition is bounded or anchored on a literal, so a line costs linear
    time. `scheme_marker` finds `scheme://`, used only to name the scheme of what `net` found."""
    owner, name = repo.split("/", 1)
    hosts = sorted({h for s in forgejo for h in s.hostnames() if h}, key=len, reverse=True)
    prefixes = sorted({urllib.parse.urlsplit(b).path for s in forgejo for b in s.all_names} - {""},
                      key=len, reverse=True)
    host_alt = "|".join(re.escape(h) for h in hosts)
    pre = ("(?P<prefix>" + "|".join(re.escape(p).replace("/", "/+") for p in prefixes) + ")?"
           if prefixes else "")
    end = r"(?:\.git)?(?![A-Za-z0-9-]|\.[A-Za-z0-9_-]|[_*~]+[A-Za-z0-9])"
    rest = r"(?P<rest>/[^\s<>\"'`()\[\]{}|\\^]{0,4096})?"
    net = (r"(?<![A-Za-z0-9.])(?<![A-Za-z0-9]-)(?P<host>" + host_alt + r")\.?"
           r"(?:(?::(?P<port>\d{1,5}))?" + pre + r"/+|(?P<scp>:)/*)"
           "(?P<owner>" + re.escape(owner) + ")/+(?P<repo>" + re.escape(name) + ")" + end + rest)
    marker = r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,15})://"
    return [re.compile(net, re.IGNORECASE), re.compile(marker)]


def _mention_parts(m: "re.Match", scheme: Optional[str], had_userinfo: bool) -> dict:
    """A safety-net match -> the same parts `_link_parts` gives, plus its comparison key: host
    without scheme, port or userinfo; owner; repo without `.git`; and the rest of the path without
    query, fragment, trailing slash or trailing punctuation, fully decoded. All lowercased."""
    g = m.groupdict()
    rest = g.get("rest") or ""
    before_fragment, hash_mark, _ = rest.partition("#")
    path_part, question, _ = before_fragment.partition("?")
    if not hash_mark and not question:
        path_part = path_part.rstrip(_MENTION_TRAILER)
    path_part = re.sub(r"/{2,}", "/", path_part)
    segments = [seg for seg in path_part.split("/") if seg]
    key = (g["host"].lower(), g["owner"].lower(), g["repo"].lower(),
           _fully_unquote(path_part).rstrip("/").lower())
    return {"scheme": scheme, "host": g["host"], "port": g.get("port"),
            "prefix": g.get("prefix") or "", "owner": g["owner"], "name": g["repo"],
            "segments": segments, "had_userinfo": had_userinfo,
            "had_query": bool(question), "had_fragment": bool(hash_mark), "key": key}


#: What can be part of a userinfo run read backwards from the `@` before a host: anything but
#: whitespace, `/` and the characters that delimit a URL in text.
_USERINFO_STOP = frozenset(" \t\r\n\f\v/<>\"'`")


def _text_mentions(text: str, res: Sequence["re.Pattern"]) -> List[Tuple[int, int, dict]]:
    """`(start, end, parts)` of every `net` match in `text`. Scheme and start come only from text
    CONTIGUOUS with the host: `scheme://` right before it, or `scheme://userinfo@` / `userinfo@`
    right before it, where the userinfo run is read backwards from the `@` up to whitespace, `/`, a
    quote or the previous mention. Never from an earlier URL on the line. The scheme is `ssh` for an
    scp-like form without one, `https` otherwise. `parts["host_at"]` is the host's offset. Markers
    are found once per text and looked up by bisection, and each backward run stops at the previous
    mention, so this stays linear."""
    net, marker = res
    ends: List[int] = []
    schemes: List[Tuple[int, str]] = []
    for mk in marker.finditer(text):
        ends.append(mk.end())
        schemes.append((mk.start(), mk.group(1).lower()))
    out = []
    prev_end = 0
    for m in net.finditer(text):
        host_at = m.start("host")
        had_userinfo = host_at > 0 and text[host_at - 1] == "@"
        contiguous = host_at  # where the scheme marker would have to end
        if had_userinfo:
            u = host_at - 1
            while u > prev_end and text[u - 1] not in _USERINFO_STOP:
                u -= 1
            contiguous = u
        scheme, start = None, contiguous
        i = bisect.bisect_right(ends, contiguous) - 1
        if i >= 0 and ends[i] == contiguous and schemes[i][0] >= prev_end:
            start, scheme = schemes[i]  # the mention starts at its scheme
        if scheme is None:
            scheme = "ssh" if m.group("scp") else "https"
        parts = _mention_parts(m, scheme, had_userinfo)
        parts["host_at"] = host_at
        out.append((start, m.end(), parts))
        prev_end = m.end()
    return out


def _line_mentions(line: str, res: Sequence["re.Pattern"]) -> List[Tuple[int, dict]]:
    """`(column, parts)` of every mention in `line`, left to right: the union of what the raw line
    and its decoded copy hold, one per place in the raw line (an overlap is the same mention, and the
    decoded reading wins). Columns are 0-based offsets in the raw line."""
    hits = []  # (raw start, preference, raw end, parts)
    if _DECODE_TOKEN_RE.search(line):
        decoded, origin = _decode_line(line)
        for start, end, parts in _text_mentions(decoded, res):
            parts["host_at"] = origin[parts["host_at"]]
            hits.append((origin[start], 0, origin[end - 1] + 1, parts))
    for start, end, parts in _text_mentions(line, res):
        hits.append((start, 1, end, parts))
    hits.sort(key=lambda h: (h[0], h[1]))
    out: List[Tuple[int, dict]] = []
    kept_end = -1
    for start, _pref, end, parts in hits:
        if start < kept_end:
            continue
        out.append((start, parts))
        kept_end = end
    return out


def _record(f: Path, line: int, column: int, start: int, parts: dict) -> RepoLink:
    """A `RepoLink` built only from parsed parts: nothing in it is raw input text."""
    kind, ref, path = _repo_link_kind(parts["segments"])
    return RepoLink(
        f, line,
        _rebuild_url(parts["scheme"], parts["host"], parts["port"], parts["prefix"], parts["owner"],
                     parts["name"], "/".join(parts["segments"])),
        kind, mask_path(ref), mask_path(path), start, column,
        parts["had_userinfo"], parts["had_query"], parts["had_fragment"])


def _read_bytes(path: Path) -> bytes:
    """Seam for tests: the one place the links-to scan reads a file."""
    with open(path, "rb") as f:
        return f.read()


def _host_in_bytes(path: Path, hosts: Sequence[str]) -> bool:
    """Whether a file's raw bytes carry a declared host in ASCII/UTF-8 or UTF-16, case-insensitive.
    Streamed, so a large binary is never held in memory."""
    needles = [n for h in hosts for n in (h.encode("ascii"), h.encode("utf-16-le"), h.encode("utf-16-be"))]
    keep = max(len(n) for n in needles) - 1
    tail = b""
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                return False
            window = (tail + chunk).lower()
            if any(n in window for n in needles):
                return True
            tail = window[-keep:] if keep else b""


def _link_text(content: str, start: int, at: int) -> Tuple[int, str]:
    """`(offset, text)` of the text of the inline link whose destination starts at `at`: what lies
    between its `[` and the `](` right before the destination, matched by bracket depth and never
    across a blank line, so a stray `[` earlier in the paragraph (`Range [0, 1)`) or in an earlier
    paragraph cannot swallow other text. `(at, "")` when there is no such text (an autolink, a
    reference definition). Linear in `at - start`."""
    close = content.rfind("](", start, at)
    if close < 0 or content[close + 2:at].strip(" <"):
        return at, ""
    depth = 0
    i = close - 1
    newline_seen = False   # a newline already passed, walking backwards
    text_on_line = False   # non-blank text since that newline
    while i >= start:
        ch = content[i]
        if ch == "]":
            depth += 1
        elif ch == "[":
            if depth == 0:
                break
            depth -= 1
        elif ch == "\n":
            if newline_seen and not text_on_line:
                return at, ""  # a blank line: the `[` is in another paragraph
            newline_seen, text_on_line = True, False
            i -= 1
            continue
        if not ch.isspace():
            text_on_line = True
        i -= 1
    if i < start:
        return at, ""
    return i + 1, content[i + 1:close]


def find_links_to_repo(
    root: Path,
    forgejo: Sequence[ForgejoServer],
    repo: str,
    block_markers: tuple = (),
    excludes: Optional[set] = None,
    include_mermaid: bool = False,
    out_of_root: Optional[List[Path]] = None,
) -> RepoLinksScan:
    """`web-check --links-to`: every web link in the tree to `repo` on a declared server, plus what
    may be missing from that list. Offline; never fetches. **Nothing it returns is raw input text**:
    each item is rebuilt from parsed parts (`_record`).

    **Links** come from `.md` files only: the links `web-check` reads (`find_web_links`, with
    `--include-mermaid` adding a diagram's `click` destinations) plus Markdown reference
    definitions wherever a line starts with one, outside `--ignore-block` regions and code spans.
    A destination is read after removing backslash escapes and decoding HTML entities, as
    CommonMark does. The file-level opt-outs are NOT a reason to leave a link out.

    **The safety net** searches EVERY file the walk sees (same excludes), line by line, both the raw
    line and its decoded copy (`_line_mentions`), for every mention of the repository on a declared
    host (`_repo_mention_res`), skipping only `--ignore-block` regions. A mention counts as
    accounted for only when a listed link on the SAME line has the same normalised URL, occurrence
    for occurrence (a link whose text shows its own destination accounts for both); every other
    one, and every mention in a non-`.md` file, goes to `unparsed_mentions`.

    **Unreadable**: a file that cannot be opened, a directory the walk cannot list, and a file that
    is not UTF-8, holds NUL bytes, or is over `SCAN_MAX_BYTES`, when its raw bytes carry a declared
    host. Without one it cannot mention the repository in any encoding this checks (ASCII, UTF-8,
    UTF-16), so it is skipped silently: binaries do not flood the list."""
    from .frontmatter_index import iter_markdown_files, DEFAULT_EXCLUDES

    scan = RepoLinksScan([], [], [])
    if not forgejo:
        return scan
    if excludes is None:
        excludes = DEFAULT_EXCLUDES
    res = _repo_mention_res(forgejo, repo)
    hosts = sorted({h for s in forgejo for h in s.hostnames() if h})

    def walk_error(e: OSError) -> None:
        scan.unreadable_files.append((Path(e.filename) if e.filename else root, "unreadable directory"))

    for f in iter_markdown_files(root, excludes, out_of_root=out_of_root, all_files=True,
                                 onerror=walk_error, dir_links_out_of_root=True):
        try:
            st = f.stat()
            if not stat.S_ISREG(st.st_mode):
                # A FIFO, socket or device would block or never end a read: never opened.
                scan.unreadable_files.append((f, "not a regular file"))
                continue
            size = st.st_size
            if size > SCAN_MAX_BYTES:
                if _host_in_bytes(f, hosts):
                    scan.unreadable_files.append((f, f"too large to scan ({size} bytes)"))
                continue
            raw = _read_bytes(f)
        except OSError as e:
            scan.unreadable_files.append((f, f"cannot be read ({e.strerror or type(e).__name__})"))
            continue
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeDecodeError as e:
            if _host_in_bytes(f, hosts):
                scan.unreadable_files.append((f, f"not UTF-8 (byte {e.start})"))
            continue
        if "\x00" in content:
            # Valid UTF-8 that holds NUL bytes is a binary, or UTF-16 without a BOM, whose text the
            # line search would not see: judged by its raw bytes, like a file that does not decode.
            if _host_in_bytes(f, hosts):
                scan.unreadable_files.append((f, f"contains NUL bytes (byte {content.index(chr(0))})"))
            continue
        line_starts = [0] + [m.end() for m in re.finditer("\n", content)]

        def line_of(offset: int) -> int:
            return bisect.bisect_right(line_starts, offset)

        blocks = ignored_spans(content, block_markers)
        listed: Dict[int, Counter] = {}
        if f.suffix.lower() == ".md":
            candidates = []  # (href, offset of the href in the file, offset of the link)
            for href, start, span, *_ in _self_link_candidates(content, blocks + code_spans(content),
                                                               paragraph_rule=False):
                at = span[0] if span else content.find(href, start)
                candidates.append((href, at if at >= 0 else start, start))
            if include_mermaid:
                candidates += [(w.href, w.start, w.start) for w in find_mermaid_web_links(content, blocks)]
            for href, at, start in candidates:
                parts = _link_parts(_BACKSLASH_ESCAPE_RE.sub(r"\1", html.unescape(href)), forgejo, repo)
                if parts is None:
                    continue
                line = line_of(at)
                scan.links.append(_record(f, line, at - line_starts[line - 1] + 1, at, parts))
                found = _line_mentions(href.strip(), res)
                if not found:
                    continue
                key = found[0][1]["key"]
                listed.setdefault(line, Counter())[key] += 1
                # `[https://h/o/r](https://h/o/r)`: the link text SHOWING its own destination is
                # part of the same link, so it accounts for that occurrence too. A different URL
                # in the text is still a mention of its own.
                text_at, text = _link_text(content, start, at)
                first = line_of(text_at)
                for i, part in enumerate(text.split("\n")):
                    same = sum(1 for _, p in _line_mentions(part, res) if p["key"] == key)
                    if same:
                        listed.setdefault(first + i, Counter())[key] += same
        for number, line_start in enumerate(line_starts, start=1):
            end = line_starts[number] - 1 if number < len(line_starts) else len(content)
            text = content[line_start:end]
            for column, parts in _line_mentions(text, res):
                if _in_spans(line_start + parts["host_at"], blocks):  # judged by its host
                    continue
                seen = listed.get(number)
                if seen is not None and seen[parts["key"]] > 0:
                    seen[parts["key"]] -= 1  # one listed link accounts for one occurrence
                    continue
                scan.unparsed_mentions.append(_record(f, number, column + 1, line_start + column, parts))
    scan.links.sort(key=lambda r: (str(r.file), r.line, r.start))
    scan.unparsed_mentions.sort(key=lambda r: (str(r.file), r.line, r.start))
    scan.unreadable_files.sort(key=lambda u: str(u[0]))
    return scan


#: A CommonMark backslash escape: a backslash before ASCII punctuation.
_BACKSLASH_ESCAPE_RE = re.compile(r"\\([!-/:-@\[-`{-~])")


class RemoteAnchorChecker:
    """Verify, online, that ONE web URL carries ONE uuid: the single-link core of `check_web_links_online`,
    for callers that do not walk Markdown (`darnlink yaml-refs --online`). It uses the same URL parsing, fetcher,
    per-URL cache, anchor reading (`_destination_anchors`) and classification (`_classify`) as `web-check`, so both
    commands agree on what "the destination carries this uuid" means."""

    def __init__(self, fetcher: Optional[Fetcher] = None, token: Optional[str] = None,
                 forgejo: Sequence[ForgejoServer] = (), forgejo_token: Optional[str] = None) -> None:
        fetcher = fetcher or default_fetcher   # looked up at call time, so a test can replace it
        self._fetcher = fetcher
        self._token = token
        self._forgejo = forgejo
        self._forgejo_token = forgejo_token
        self._cache: Dict[str, Tuple[int, Optional[str]]] = {}
        self._anchors: Dict[str, Tuple[Optional[str], List[str]]] = {}
        self._schemas = _RemoteSchemas(fetcher)

    def check(self, href: str, uuid: str, source: Path) -> Optional[WebFinding]:
        """The `WebFinding` for `{link: href, uuid}` found in `source`; None when `href` is not a file URL this
        run can fetch (not GitHub, and not on a declared Forgejo server): nothing was checked."""
        gu = parse_github_url(href, self._forgejo)
        if gu is None:
            return None
        link_token = self._forgejo_token if gu.forge is not None else self._token
        if href not in self._cache:
            self._cache[href] = self._fetcher(gu, link_token)
        status, text = self._cache[href]
        dest_fm_status, dest_uuid = None, None
        if status == 200 and text is not None:
            if href not in self._anchors:
                self._anchors[href] = _destination_anchors(gu, text, link_token, self._schemas)
            dest_fm_status, uuids = self._anchors[href]
            dest_uuid = uuid if uuid in uuids else (uuids[0] if uuids else None)
        link = WebLink(text="", href=href, uuid=uuid, start=0, end=0)
        return _classify(link, gu, status, dest_uuid, bool(link_token), source, dest_fm_status=dest_fm_status)
