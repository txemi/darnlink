"""Feature 031: read a declared Forgejo's destination as git objects, and keep those between runs.

The raw-file endpoint costs the server far more than handing out a blob, and an `If-None-Match` on it costs
the same, so neither repeating it nor revalidating it is cheap. Git objects are: their id IS their content.
Each run asks for a ref's commit and root listing (so the token and the ref are checked every time), walks
down by tree id, and reuses any tree or blob it already has under that id. Every object is hashed the way
git hashes it before it is stored and again when it is read, so the store holds nothing that can be stale
or forged into an answer: at worst it is a miss.

This only ever says "the destination exists, and this is its content". Anything else returns None and the
caller's own fetcher judges the link, exactly as without a store.
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Callable, Optional, Tuple

from . import weblinks as w
from .paths import DIR_ANCHOR

#: An object not used for this long is removed. Removing one only costs a download.
MAX_UNUSED_SECONDS = 30 * 24 * 3600

_TREE_MODE = "040000"


class ObjectStore:
    """`<root>/darnlink-web-objects/<first two hex>/<rest>`, each file the body of one git object.

    The folder has a name of its own on purpose: this is the layout of git's loose objects, so a plain
    `objects/` under a `--cache` pointing at a repository would let pruning delete that repository's."""

    def __init__(self, root: Path) -> None:
        self.objects = Path(root) / "darnlink-web-objects"
        self.objects.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.objects, 0o700)

    @staticmethod
    def _matches(kind: str, oid: str, body: bytes) -> bool:
        hasher = hashlib.sha256() if len(oid) == 64 else hashlib.sha1()
        hasher.update(b"%s %d\0" % (kind.encode("ascii"), len(body)))
        hasher.update(body)
        return hasher.hexdigest() == oid

    def _path(self, oid: str) -> Optional[Path]:
        if len(oid) not in (40, 64) or any(c not in "0123456789abcdef" for c in oid):
            return None
        return self.objects / oid[:2] / oid[2:]

    def get(self, kind: str, oid: str) -> Optional[bytes]:
        path = self._path(oid)
        if path is None:
            return None
        try:
            body = path.read_bytes()
            if not self._matches(kind, oid, body):
                return None
            os.utime(path)
        except OSError:
            return None
        return body

    def put(self, kind: str, oid: str, body: bytes) -> bool:
        """Store `body` if it really is the object `oid`; say whether it is."""
        path = self._path(oid)
        if path is None or not self._matches(kind, oid, body):
            return False
        tmp = None
        try:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")   # 0600
            with os.fdopen(fd, "wb") as out:
                out.write(body)
            os.replace(tmp, path)
        except OSError:
            # A full or read-only disk costs the reuse, never the answer.
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return True

    def prune(self, now: Optional[float] = None) -> None:
        """Remove objects (and abandoned temporaries) nobody has used for a while. Only files this class
        names are touched: the directory is the user's."""
        limit = (time.time() if now is None else now) - MAX_UNUSED_SECONDS
        for fan in self.objects.glob("[0-9a-f][0-9a-f]"):
            if fan.is_symlink() or not fan.is_dir():
                continue
            for path in fan.iterdir():
                ours = self._path(fan.name + path.name) is not None or path.name.startswith(".tmp-")
                try:
                    if ours and path.lstat().st_mtime < limit:
                        path.unlink()
                except OSError:
                    continue


def _api_once(server: "w.ForgejoServer", base: str, route: str, token: Optional[str]) -> Tuple[int, Optional[bytes]]:
    """One GET of the repository API, with the status sentinels of `weblinks._fetch_once`."""
    req = urllib.request.Request(f"{base}/api/v1/repos/{route}",
                                 headers={"Accept": "application/json", "User-Agent": "darnlink-web-check"})
    if token:
        req.add_header("Authorization", f"token {token}")
    try:
        with w._forgejo_open(server, req, 15) as resp:
            return (resp.status, resp.read())
    except urllib.error.HTTPError as e:
        return (e.code, None)
    except (http.client.InvalidURL, ValueError):
        return (-3, None)
    except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException):
        return (-1, None)


#: After this many requests of the git routes with no answer, the cache stops asking that name.
_UNANSWERED_LIMIT = 3


class ForgejoObjects:
    def __init__(self, store: ObjectStore, api: Optional[Callable] = None, sleep: Optional[Callable] = None) -> None:
        self._store = store
        self._api = api or _api_once
        self._sleep = sleep or time.sleep
        self._once = w.Once()
        #: Requests of THESE routes that got no answer or were rate limited, per name. Never added to the fetcher's set of
        #: unreachable names: a slow tree listing must not leave every later link unread.
        self._unanswered: Counter = Counter()

    def _get(self, server, route: str, token: Optional[str],
             absent_is_normal: bool = False) -> Tuple[int, Optional[bytes]]:
        """The first name that answers decides; -1 when none does. With `absent_is_normal`, a 404 is the
        answer expected and is not retried as the transient one the fetcher allows for."""
        for base in server.bases:
            if base in w._unreachable_names() or self._unanswered[base] >= _UNANSWERED_LIMIT:
                continue
            def ask(base=base):
                status, body = self._api(server, base, route, token)
                return (status, body) if not (absent_is_normal and status == 404) else (0, None)

            status, body = w._with_retries(ask, w._default_attempts(), self._sleep)
            if status == 0:
                return (404, None)
            if status == 429:   # rate limited: after a few of these the routes are left alone too
                self._unanswered[base] += 1
            if status != -1:
                return (status, body)
            self._unanswered[base] += 1
        return (-1, None)

    def _json(self, server, route: str, token: Optional[str]) -> Optional[dict]:
        status, body = self._get(server, route, token)
        if status != 200 or body is None:
            return None
        try:
            found = json.loads(body)
        except ValueError:
            return None
        return found if isinstance(found, dict) else None

    def _head(self, server, repo: str, name: str, token) -> Optional[str]:
        """The commit a branch points at, or None when the ref is not plainly that branch: with a tag of
        the same name, which of the two the raw-file endpoint serves is the server's business."""
        if self._get(server, f"{repo}/tags/{name}", token, absent_is_normal=True)[0] != 404:
            return None
        found = self._json(server, f"{repo}/branches/{name}", token)
        return ((found or {}).get("commit") or {}).get("id")

    def _listing(self, server, repo: str, oid: str, token) -> Optional[list]:
        """Every entry of one tree, following the API's pages."""
        entries: list = []
        page = 1
        while True:
            found = self._json(server, f"{repo}/git/trees/{oid}?per_page=1000&page={page}", token)
            if found is None or not isinstance(found.get("tree"), list):
                return None
            entries += found["tree"]
            if not found.get("truncated") or not found["tree"] or len(entries) >= found.get("total_count", 0):
                return entries
            page += 1

    def _root(self, server, repo: str, commit: str, token) -> Optional[dict]:
        """The root listing of a commit: asked on every run, never stored."""
        entries = self._listing(server, repo, commit, token)
        return None if entries is None else {e["path"]: (e["mode"], e["sha"]) for e in entries}

    def _tree(self, server, repo: str, oid: str, token) -> Optional[dict]:
        body = self._store.get("tree", oid)
        if body is None:
            entries = self._listing(server, repo, oid, token)
            if entries is None:
                return None
            # The listing back in git's own form, so that hashing it proves it is this tree and complete.
            body = b"".join(
                e["mode"].lstrip("0").encode("ascii") + b" "
                + e["path"].encode("utf-8", "surrogateescape") + b"\0" + bytes.fromhex(e["sha"])
                for e in entries)
            if not self._store.put("tree", oid, body):
                return None
        width = len(oid) // 2
        out: dict = {}
        at = 0
        while at < len(body):
            space = body.index(b" ", at)
            nul = body.index(b"\0", space)
            mode = body[at:space].decode("ascii").rjust(6, "0")
            name = body[space + 1:nul].decode("utf-8", "surrogateescape")
            out[name] = (mode, body[nul + 1:nul + 1 + width].hex())
            at = nul + 1 + width
        return out

    def _blob(self, server, repo: str, oid: str, token) -> Optional[bytes]:
        body = self._store.get("blob", oid)
        if body is not None:
            return body
        found = self._json(server, f"{repo}/git/blobs/{oid}", token)
        if found is None or found.get("encoding") != "base64":
            return None
        try:
            body = base64.b64decode(found.get("content") or "")
        except ValueError:
            return None
        return body if self._store.put("blob", oid, body) else None

    def read(self, gu: "w.GithubUrl", token: Optional[str]) -> Optional[Tuple[int, str]]:
        """(200, text) for a destination found as a file (or a folder with its README), else None."""
        try:
            return self._read(gu, token)
        except Exception:   # an answer of an unexpected shape is a miss: the fetcher never raises
            return None

    def _read(self, gu: "w.GithubUrl", token: Optional[str]) -> Optional[Tuple[int, str]]:
        if gu.forge is None or gu.ref_kind != "branch":
            return None
        q = urllib.parse.quote
        server = gu.forge
        repo = f"{q(gu.owner, safe='%')}/{q(gu.repo, safe='%')}"
        name = q(urllib.parse.unquote(gu.ref), safe="")
        commit = self._once((server, repo, "branch", name, token),
                            lambda: self._head(server, repo, name, token))
        if not commit or any(c not in "0123456789abcdef" for c in commit):
            return None

        here = self._once((server, repo, "root", commit, token),
                          lambda: self._root(server, repo, commit, token))
        path = urllib.parse.unquote(gu.path).rstrip("/")
        parts = path.split("/") if path else []
        if any(p in ("", ".", "..") for p in parts):
            return None
        entry = (_TREE_MODE, None)
        for i, part in enumerate(parts):
            if here is None or part not in here:
                return None
            entry = here[part]
            if i + 1 < len(parts) or entry[0] == _TREE_MODE:
                if entry[0] != _TREE_MODE:
                    return None
                oid = entry[1]
                here = self._once((server, repo, "tree", oid, token),
                                  lambda: self._tree(server, repo, oid, token))
        if entry[0] == _TREE_MODE:
            if w._dir_anchor_reading(gu) is None or here is None or DIR_ANCHOR not in here:
                return None
            entry = here[DIR_ANCHOR]
        if entry[0] not in ("100644", "100755"):
            return None
        oid = entry[1]
        body = self._once((server, repo, "blob", oid, token), lambda: self._blob(server, repo, oid, token))
        return None if body is None else (200, body.decode("utf-8-sig", errors="replace"))
