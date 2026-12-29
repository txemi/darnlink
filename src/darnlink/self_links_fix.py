"""Feature 026 -- `darnlink self-links`: rewrite the absolute web links that name a file of THIS
repository (the `self_web_link` axis of `check`, feature 024) into relative links.

Dry-run by default; `--write` edits in place. Offline: it only reads the working tree and local git.
"""
import argparse
import json
import re
import sys
from pathlib import Path
from typing import List, Optional, Sequence
from urllib.parse import urlsplit

#: A finding is skipped, never rewritten, for one of these reasons.
OTHER_BRANCH = "other-branch"
NO_LOCAL_BRANCH = "no-local-branch"
TARGET_MISSING = "target-missing"
# A `raw/` link is written on purpose (Forgejo serves the file as itself, e.g. an HTML report as a
# page); a relative link would open the source view instead. A query string (`?display=source`)
# would be dropped by the rewrite. Both change what the link does, so both are left alone, unless the
# caller opts in with `--include-raw` (feature 028: the repo decided relative wins, and its forge renders
# the source view as a page or the reader accepts one click on "Raw").
RAW_URL = "raw-url"
# With `--include-raw`, a `raw/` link with a fragment (`#row`) is still skipped: a forge that renders the
# source view of an HTML file in an iframe (Forgejo `[markup.html]` with `RENDER_CONTENT_MODE = iframe`) keeps
# the fragment on the outer page, so the link would stop jumping to its anchor.
RAW_FRAGMENT = "raw-fragment"
QUERY_STRING = "query-string"
_VIEW_SEGMENT_RE = re.compile(r"/(src|raw)/(?:branch|tag|commit)/")  # the FIRST one is the view kind


def _current_branch(top: Path) -> Optional[str]:
    """The checked-out branch, or None on a detached HEAD / outside git. `symbolic-ref` rather than
    `rev-parse --abbrev-ref HEAD`: it also names a branch with no commit yet, and says nothing when detached."""
    from .robustify import _git
    return (_git(top, "symbolic-ref", "--short", "-q", "HEAD") or "").strip() or None


def local_branches(top: Path, given: Sequence[str] = ()) -> "tuple[frozenset, bool]":
    """The branches whose links may be rewritten, and whether HEAD is detached. `given` (`--branch`, or the
    gate's `self_links_branches`) wins; without it, the checked-out branch. Shared by `self-links` and the
    `skip` field of `check` (feature 029), so both judge a link the same way."""
    if given:
        return frozenset(given), False
    cur = _current_branch(top)
    return (frozenset([cur]) if cur else frozenset()), cur is None


def _decide(finding, local: frozenset, detached: bool = False, include_raw: bool = False) -> Optional[str]:
    """None when the finding is rewritable, else the skip reason. `include_raw` (feature 028) lets a
    `raw/` link be rewritten like a `src/` one, unless it carries a fragment; every other rule still applies."""
    if finding.relative is None or finding.href_span is None:
        return TARGET_MISSING
    parts = urlsplit(finding.href)
    view = _VIEW_SEGMENT_RE.search(parts.path)
    if view and view.group(1) == "raw":
        if not include_raw:
            return RAW_URL
        if parts.fragment:
            return RAW_FRAGMENT
    if parts.query:
        return QUERY_STRING
    if finding.branch not in local:
        return NO_LOCAL_BRANCH if detached else OTHER_BRANCH
    return None


def _rewrite(content: str, findings: Sequence) -> str:
    """Apply the rewritable `findings` of ONE file to its text: only the href, plus the `web-uuid`
    comment turned into `uuid` when it follows the link on the same line. Edits go last-first so
    earlier offsets stay valid."""
    edits = []
    for f in findings:
        hs, he = f.href_span
        edits.append((hs, he, f.relative))
        if f.anchor_span is not None:
            a0, a1, u = f.anchor_span
            text = content[a0:a1]
            edits.append((a0, a1, re.sub(r"web-uuid", "uuid", text, count=1)))
    for start, end, repl in sorted(edits, reverse=True):
        content = content[:start] + repl + content[end:]
    return content


def run_cli(argv: List[str]) -> int:
    from .cli import _self_web_identities, parse_own_repo
    from .frontmatter_index import DEFAULT_EXCLUDES
    from .frontmatter_edit import read_text_keep_newlines, write_text_keep_newlines
    from .weblinks import find_self_web_links, parse_forgejo_servers

    parser = argparse.ArgumentParser(
        prog="darnlink self-links",
        description="rewrite absolute web links that point at THIS repository into relative links "
        "(the self_web_link axis of `check`). Dry-run unless --write. Never touches the network.")
    parser.add_argument("path", nargs="?", default=".", help="root directory to scan (default: .)")
    parser.add_argument("--forgejo", action="append", default=[], metavar="URL[,URL...]",
                        help="a self-hosted Forgejo instance, as in `check` (repeatable)")
    parser.add_argument("--own-repo", default=None, metavar="OWNER/REPO",
                        help="how this repo is named on every --forgejo server, as in `check`")
    parser.add_argument("--exclude", action="append", default=[], metavar="PATTERN",
                        help="directory-name glob to skip (repeatable)")
    parser.add_argument("--ignore-block", action="append", default=[], metavar="NAME",
                        help="leave links inside <!-- NAME-start --> ... <!-- NAME-end --> blocks alone (repeatable)")
    parser.add_argument("--branch", action="append", default=[], metavar="NAME",
                        help="a branch whose links may be rewritten (repeatable). Default: the "
                        "checked-out branch. Links to any other branch are skipped")
    parser.add_argument("--include-raw", action="store_true",
                        help="also rewrite `raw/` links (by default skipped: a relative link opens the "
                        "source view instead of serving the file as itself); one with a #fragment is still "
                        "skipped (raw-fragment)")
    parser.add_argument("--write", action="store_true", help="rewrite in place (default: dry-run)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1
    try:
        forgejo = parse_forgejo_servers(args.forgejo)
    except ValueError as e:
        print(f"error: --forgejo: {e}", file=sys.stderr)
        return 1
    own_repo, bad = parse_own_repo(args.own_repo, forgejo)
    if bad:
        print(f"error: {bad}", file=sys.stderr)
        return 1
    if not forgejo:
        print("error: self-links needs --forgejo (it names the servers whose links to rewrite)",
              file=sys.stderr)
        return 1

    identities, top, branches = _self_web_identities(root, forgejo, own_repo)
    if not identities:
        print("darnlink: note: self-links is INERT: no git remote points at a --forgejo server "
              "and no --own-repo was given", file=sys.stderr)
    found = find_self_web_links(root, forgejo, identities, repo_root=top, excludes=set(DEFAULT_EXCLUDES) | set(args.exclude),
                                branches=branches, block_markers=tuple(args.ignore_block))
    local, detached = local_branches(top, args.branch or ())
    if detached:
        print("darnlink: note: detached HEAD: no local branch; pass --branch to rewrite", file=sys.stderr)

    rows = []
    by_file: dict = {}
    for f in found:
        reason = _decide(f, local, detached, include_raw=args.include_raw)
        try:
            shown = f.file.resolve().relative_to(root).as_posix()
        except ValueError:
            shown = str(f.file)
        rows.append({"file": shown, "line": f.line, "href": f.href, "relative": f.relative,
                     "branch": f.branch, "action": "skip" if reason else "rewrite", "reason": reason})
        if reason is None:
            by_file.setdefault(f.file, []).append(f)

    n_rewrite = sum(1 for r in rows if r["action"] == "rewrite")
    n_skip = len(rows) - n_rewrite
    if args.write:
        for path, fs in by_file.items():
            original = read_text_keep_newlines(path)
            write_text_keep_newlines(path, _rewrite(original, fs))

    if args.json:
        print(json.dumps({"written": bool(args.write), "rewritten" if args.write else "rewritable": n_rewrite,
                          "skipped": n_skip, "findings": rows}, indent=2))
        return 0
    for r in rows:
        if r["action"] == "rewrite":
            verb = "rewrote " if args.write else ""
            print(f"{r['file']}:{r['line']}: {verb}{r['href']} -> {r['relative']}")
        else:
            print(f"{r['file']}:{r['line']}: {r['href']} (skipped: {r['reason']})")
    if args.write:
        print(f"self-links: rewrote {n_rewrite} link(s), skipped {n_skip}")
    else:
        print(f"self-links: {n_rewrite} rewritable, {n_skip} skipped "
              "(dry-run: nothing written. Re-run with --write to apply.)")
    return 0
