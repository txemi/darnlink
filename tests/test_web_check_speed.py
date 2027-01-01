"""Feature 031: one read per destination, in parallel, and git objects kept between runs.

No test touches a forge: the API is faked over a real local git repository, so that the ids the store
verifies are the ones git computes.
"""
import base64
import json
import os
import subprocess
import threading
import time
import urllib.parse
from collections import Counter
from pathlib import Path

import pytest

import darnlink.forgejo_objects as fo
import darnlink.weblinks as wl
from darnlink.cli import _run_web_check_cli
from darnlink.weblinks import check_web_links_online, parse_forgejo_servers, parse_github_url

from gitenv import GIT_ENV

UUID = "3f9c1a2b-4d5e-6f70-8192-a3b4c5d6e7f8"
HOST = "https://forge.example.test"
SERVER = parse_forgejo_servers([HOST])
BASE = f"{HOST}/acme/handbook/src/branch/main"


@pytest.fixture(autouse=True)
def _fresh_state():
    wl._forgejo_unreachable.clear()
    wl._forgejo_repo_accessible.cache_clear()
    yield
    wl._forgejo_unreachable.clear()
    wl._forgejo_repo_accessible.cache_clear()


def _w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


# --- one read per destination, whatever the concurrency -------------------------------------------

def _tree_of_links(root: Path) -> None:
    for i in range(6):
        _w(root / f"page{i}.md", f"[a]({BASE}/docs/a.md) [a2]({BASE}/docs/a.md#part-{i})\n"
                                 f"[b]({BASE}/docs/b{i % 2}.md) [missing]({BASE}/docs/gone{i}.md)\n")


def _run(root: Path, jobs: int):
    calls, lock = [], threading.Lock()

    def fetcher(gu, token):
        with lock:
            calls.append(gu.path)
        time.sleep(0.001 * (len(gu.path) % 3))   # finish out of order
        return (404, None) if "gone" in gu.path else (200, "# no uuid\n")

    findings, _ = check_web_links_online(root, None, fetcher, forgejo=SERVER, jobs=jobs)
    return [(f.kind, f.file.name, f.href) for f in findings], calls


def test_each_destination_is_read_once_and_the_report_does_not_depend_on_jobs(tmp_path):
    _tree_of_links(tmp_path)
    serial, serial_calls = _run(tmp_path, 1)
    parallel, parallel_calls = _run(tmp_path, 8)
    assert serial == parallel
    assert len(serial_calls) == len(set(serial_calls)) == 1 + 2 + 6       # a.md, b0/b1, gone0..5
    # A destination read ahead that did not answer 200 is asked again by the serial pass; no other is.
    assert Counter(parallel_calls) == {path: 2 if "gone" in path else 1 for path in serial_calls}


def test_jobs_below_one_is_a_usage_error(tmp_path):
    assert _run_web_check_cli([str(tmp_path), "--online", "--jobs", "0"]) == 1


# --- git objects kept between runs ----------------------------------------------------------------

class Forge:
    """The three API routes, answered by git plumbing on a real repository."""

    def __init__(self, repo: Path) -> None:
        self.repo, self.calls, self.status = repo, [], 200
        self.page_size = 1000
        repo.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args) -> bytes:
        env = {**GIT_ENV, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.test"}
        return subprocess.run(["git", "-C", str(self.repo), *args], env=env, check=True,
                              capture_output=True).stdout

    def commit(self) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c")
        return self.git("rev-parse", "HEAD").decode().strip()

    def api(self, server, base, route, token):
        self.calls.append(route.split("?")[0].split("/", 2)[2])
        if self.status != 200:
            return (self.status, None)
        where, _, query = route.partition("?")
        owner, repo, *rest = where.split("/")
        try:
            if rest[0] == "tags":
                name = urllib.parse.unquote(rest[1])
                self.git("rev-parse", "--verify", f"refs/tags/{name}")
                return (200, b"{}")
            if rest[0] == "branches":
                name = urllib.parse.unquote(rest[1])
                sha = self.git("rev-parse", f"refs/heads/{name}").decode().strip()
                return (200, json.dumps({"commit": {"id": sha}}).encode())
            kind, oid = rest[1], rest[2]
            if kind == "trees":
                entries = []
                for line in self.git("ls-tree", "-z", oid).split(b"\0")[:-1]:
                    meta, name = line.split(b"\t", 1)
                    mode, _, sha = meta.decode().split()
                    entries.append({"path": name.decode(), "mode": mode, "sha": sha})
                page = int(dict(urllib.parse.parse_qsl(query))["page"])
                part = entries[(page - 1) * self.page_size:page * self.page_size]
                return (200, json.dumps({"tree": part, "total_count": len(entries),
                                         "truncated": page * self.page_size < len(entries)}).encode())
            data = self.git("cat-file", "blob", oid)
            return (200, json.dumps({"encoding": "base64", "content": base64.b64encode(data).decode()}).encode())
        except subprocess.CalledProcessError:
            return (404, None)

    def raw(self, gu, token, base=None):
        """What the raw-file endpoint answers, for `weblinks._fetch_once`: a ref resolved as git does."""
        try:
            kind = self.git("cat-file", "-t", f"{gu.ref}:{gu.path.rstrip('/')}").strip()
            if kind != b"blob":
                return (404, None)
            return (200, self.git("cat-file", "blob", f"{gu.ref}:{gu.path}").decode("utf-8-sig"))
        except subprocess.CalledProcessError:
            return (404, None)


@pytest.fixture
def forge(tmp_path):
    f = Forge(tmp_path / "forge")
    _w(f.repo / "docs" / "a.md", f"---\nuuid: {UUID}\n---\n# a\n")
    _w(f.repo / "docs" / "sub" / "b.md", "# b\n")
    _w(f.repo / "docs" / "sub" / "README.md", "# folder\n")
    _w(f.repo / "other" / "c.md", "# c\n")
    f.commit()
    return f


def _gu(path: str, ref: str = "main", kind: str = "branch"):
    return parse_github_url(f"{HOST}/acme/handbook/src/{kind}/{ref}/{path}", SERVER)


def _reader(forge, cache: Path):
    return fo.ForgejoObjects(fo.ObjectStore(cache), api=forge.api, sleep=lambda s: None)


def test_a_second_run_asks_only_for_the_head_and_the_root(forge, tmp_path):
    first = _reader(forge, tmp_path / "cache")
    assert first.read(_gu("docs/a.md"), "t")[1].startswith("---\nuuid:")
    assert first.read(_gu("docs/sub/b.md"), "t") == (200, "# b\n")
    forge.calls.clear()
    again = _reader(forge, tmp_path / "cache")
    assert again.read(_gu("docs/a.md"), "t")[0] == 200
    assert again.read(_gu("docs/sub/b.md"), "t") == (200, "# b\n")
    assert sorted(c.split("/")[0] for c in forge.calls) == ["branches", "git", "tags"]   # head, root, no such tag


def test_a_new_commit_is_seen_and_only_what_moved_is_downloaded(forge, tmp_path):
    reader = _reader(forge, tmp_path / "cache")
    reader.read(_gu("docs/a.md"), "t"), reader.read(_gu("other/c.md"), "t")
    _w(forge.repo / "other" / "c.md", "# c, changed\n")
    forge.commit()
    forge.calls.clear()
    reader = _reader(forge, tmp_path / "cache")
    assert reader.read(_gu("other/c.md"), "t") == (200, "# c, changed\n")
    assert reader.read(_gu("docs/a.md"), "t")[0] == 200
    assert len(forge.calls) == 5   # tag, head, root, the `other` tree, the new blob


def test_a_deleted_file_is_not_answered_from_the_cache(forge, tmp_path):
    _reader(forge, tmp_path / "cache").read(_gu("other/c.md"), "t")
    (forge.repo / "other" / "c.md").unlink()
    forge.commit()
    assert _reader(forge, tmp_path / "cache").read(_gu("other/c.md"), "t") is None


def test_a_token_that_lost_access_gets_nothing_from_the_cache(forge, tmp_path):
    _reader(forge, tmp_path / "cache").read(_gu("docs/a.md"), "t")
    forge.status = 404
    assert _reader(forge, tmp_path / "cache").read(_gu("docs/a.md"), "t") is None


def test_a_folder_link_and_what_is_left_to_the_fetcher(forge, tmp_path):
    head = forge.git("rev-parse", "HEAD").decode().strip()
    reader = _reader(forge, tmp_path / "cache")
    assert reader.read(_gu("docs/sub/b.md", head, "commit"), "t") is None
    assert reader.read(_gu("docs/sub"), "t") == (200, "# folder\n")
    assert reader.read(_gu("docs/sub/"), "t") == (200, "# folder\n")
    assert reader.read(_gu("other"), "t") is None            # a folder without README: the fetcher judges it
    assert reader.read(_gu("docs/missing.md"), "t") is None
    assert reader.read(_gu("docs/a.md/x"), "t") is None
    assert reader.read(_gu("docs/a.md", "nope"), "t") is None
    assert reader.read(_gu("docs/a.md", "main", "tag"), "t") is None


def test_a_symlink_is_left_to_the_fetcher(forge, tmp_path):
    os.symlink("a.md", forge.repo / "docs" / "link.md")
    forge.commit()
    assert _reader(forge, tmp_path / "cache").read(_gu("docs/link.md"), "t") is None


def test_a_damaged_entry_is_a_miss_not_an_answer(forge, tmp_path):
    cache = tmp_path / "cache"
    _reader(forge, cache).read(_gu("docs/a.md"), "t")
    stored = [p for p in (cache / "darnlink-web-objects").rglob("*") if p.is_file()]
    for p in stored:
        p.write_bytes(b"forged")
    forge.calls.clear()
    assert _reader(forge, cache).read(_gu("docs/a.md"), "t")[1].startswith("---\nuuid:")
    assert len(forge.calls) == 5                     # tag, head, root, the `docs` tree and the blob again


def test_a_listing_that_lost_an_entry_is_refused(forge, tmp_path):
    real = forge.api

    def short(server, base, route, token):
        status, body = real(server, base, route, token)
        if "/git/trees/" in route and len(forge.calls) > 3:   # a subtree, not the root
            found = json.loads(body)
            found["tree"] = found["tree"][:-1]
            body = json.dumps(found).encode()
        return status, body

    reader = fo.ForgejoObjects(fo.ObjectStore(tmp_path / "cache"), api=short)
    assert reader.read(_gu("docs/a.md"), "t") is None


def test_an_answer_of_an_unexpected_shape_is_a_miss(tmp_path):
    def odd(server, base, route, token):
        return (200, json.dumps({"commit": "not an object", "tree": [{"nope": 1}]}).encode())

    assert fo.ForgejoObjects(fo.ObjectStore(tmp_path / "cache"), api=odd).read(_gu("docs/a.md"), "t") is None


def test_prune_removes_only_old_objects_it_wrote(tmp_path):
    store = fo.ObjectStore(tmp_path / "cache")
    oid = "ce013625030ba8dba906f756967f9e9ca394464a"            # the blob "hello\n"
    assert store.put("blob", oid, b"hello\n")
    mine, theirs = store.objects / oid[:2] / oid[2:], store.objects / oid[:2] / "notes.txt"
    theirs.write_text("keep", encoding="utf-8")
    old = time.time() - fo.MAX_UNUSED_SECONDS - 60
    os.utime(theirs, (old, old))
    store.prune()
    assert mine.exists()
    os.utime(mine, (old, old))
    store.prune()
    assert not mine.exists() and theirs.exists()


def test_the_command_line_keeps_the_cache_between_runs(forge, tmp_path, monkeypatch):
    tree = tmp_path / "tree"
    _w(tree / "p.md", f"[a]({BASE}/docs/a.md) <!-- web-uuid: {UUID} -->\n")
    monkeypatch.setattr(fo, "_api_once", forge.api)
    monkeypatch.setenv("DARNLINK_WEB_CACHE", str(tmp_path / "cache"))
    asked = []
    for _ in range(2):
        forge.calls.clear()
        assert _run_web_check_cli([str(tree), "--online", "--forgejo", HOST],
                                  fetcher=lambda gu, t: pytest.fail("the store should have answered")) == 0
        asked.append(len(forge.calls))
    assert asked == [5, 3]


def test_an_unusable_cache_only_costs_the_reuse(tmp_path, capsys):
    _w(tmp_path / "file", "x")
    _w(tmp_path / "tree" / "p.md", f"[a]({BASE}/docs/a.md)\n")
    rc = _run_web_check_cli([str(tmp_path / "tree"), "--online", "--forgejo", HOST, "--cache",
                             str(tmp_path / "file")], fetcher=lambda gu, t: (200, "# x\n"))
    assert rc == 0
    assert "cannot be used" in capsys.readouterr().err


# --- the cache may only save work: same findings, same exit code ----------------------------------

def _linked_tree(tree: Path) -> None:
    _w(tree / "p.md", f"[ok]({BASE}/other/c.md)\n[anchorable]({BASE}/docs/a.md)\n[gone]({BASE}/docs/gone.md)\n"
                      f"[wrong]({BASE}/docs/a.md) <!-- web-uuid: 11111111-2222-3333-4444-555555555555 -->\n"
                      f"[folder]({BASE}/docs/sub)\n")


def _report(tree: Path, capsys, *extra):
    wl._forgejo_unreachable.clear()
    rc = _run_web_check_cli([str(tree), "--online", "--json", "--forgejo", HOST, *extra])
    out = json.loads(capsys.readouterr().out)
    return rc, [(f["kind"], f["href"], f["detail"]) for f in out["findings"]]


@pytest.mark.parametrize("failing", [None, "/git/trees/", "/git/blobs/", "/branches/", "/tags/"])
def test_the_cache_changes_no_finding_even_when_its_routes_fail(forge, tmp_path, monkeypatch, capsys, failing):
    _linked_tree(tmp_path / "tree")
    monkeypatch.setattr(wl, "_fetch_once", forge.raw)
    monkeypatch.setattr(wl, "_forgejo_repo_accessible", _Probe())
    monkeypatch.setitem(wl.default_fetcher.__kwdefaults__, "sleep", lambda s: None)

    def api(server, base, route, token):
        return (-1, None) if failing and failing in route else forge.api(server, base, route, token)

    monkeypatch.setattr(fo, "_api_once", api)
    monkeypatch.setenv("FORGEJO_TOKEN", "t")
    plain = _report(tmp_path / "tree", capsys)
    assert plain[0] == 4 and {k for k, _, _ in plain[1]} >= {"web_not_found", "web_mismatch", "web_anchor"}
    for _ in range(2):   # cold, then warm
        assert _report(tmp_path / "tree", capsys, "--cache", str(tmp_path / "cache")) == plain
        assert not wl._forgejo_unreachable


def test_a_branch_with_a_tag_of_the_same_name_is_left_to_the_fetcher(forge, tmp_path):
    forge.git("tag", "main")
    assert _reader(forge, tmp_path / "cache").read(_gu("docs/a.md"), "t") is None


def test_a_listing_is_read_through_all_its_pages(forge, tmp_path):
    forge.page_size = 1
    assert _reader(forge, tmp_path / "cache").read(_gu("docs/sub/b.md"), "t") == (200, "# b\n")


def test_a_cache_pointed_at_a_git_directory_leaves_its_objects_alone(forge, tmp_path):
    loose = [p for p in (forge.repo / ".git" / "objects").rglob("*") if p.is_file()]
    old = time.time() - fo.MAX_UNUSED_SECONDS - 60
    for p in loose:
        os.utime(p, (old, old))
    fo.ObjectStore(forge.repo / ".git").prune()
    assert loose and all(p.exists() for p in loose)


def test_forgejo_destinations_are_read_together_and_github_ones_are_not(tmp_path):
    _w(tmp_path / "p.md", "".join(f"[f{i}]({BASE}/docs/{i}.md)\n" for i in range(5))
                          + "".join(f"[g{i}](https://github.com/acme/x/blob/main/{i}.md)\n" for i in range(4)))
    together = threading.Barrier(4, timeout=10)
    lock, running, peak = threading.Lock(), [0], [0]

    def fetcher(gu, token):
        if gu.forge is not None:
            if threading.current_thread() is not threading.main_thread():
                together.wait()      # breaks, and fails the test, unless four are in flight at once
            return (200, "# x\n")
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.01)
        with lock:
            running[0] -= 1
        return (200, "# x\n")

    findings, _ = check_web_links_online(tmp_path, None, fetcher, forgejo=SERVER, jobs=4)
    assert len(findings) == 9 and peak[0] == 1


@pytest.mark.parametrize("failing", ["every concurrent read", "one concurrent read"])
def test_reading_ahead_cannot_change_a_verdict(tmp_path, monkeypatch, failing):
    """A server that times out only under concurrent load: the serial run's findings, exactly."""
    _w(tmp_path / "p.md", "".join(f"[f{i}]({BASE}/docs/{i}.md)\n" for i in range(60)))
    ahead = []

    def fetch_once(gu, token, base=None):
        if threading.current_thread() is not threading.main_thread():
            ahead.append(gu.path)
            if failing == "every concurrent read" or gu.path == "docs/7.md":
                return (-1, None)
        missing = f"{gu.ref}/{gu.path}".startswith("main/docs/9.md")   # every reading of that one link
        return (404, None) if missing else (200, "# x\n")

    monkeypatch.setattr(wl, "_fetch_once", fetch_once)
    monkeypatch.setattr(wl, "_forgejo_repo_accessible", _Probe())
    monkeypatch.setitem(wl.default_fetcher.__kwdefaults__, "sleep", lambda s: None)
    wl._forgejo_unreachable.clear()

    def run(jobs):
        findings, _ = check_web_links_online(tmp_path, None, wl.default_fetcher, forgejo=SERVER,
                                             forgejo_token="t", jobs=jobs)
        return [(f.kind, f.href, f.detail) for f in findings]

    serial = run(1)
    assert not ahead and [k for k, _, _ in serial].count("web_not_found") == 1
    assert run(4) == serial
    assert not wl._forgejo_unreachable
    if failing == "every concurrent read":
        assert len(set(ahead)) <= wl._AHEAD_FAILURES + 4      # the server is then left alone
    else:
        assert len(set(ahead)) >= 59                          # one slow read costs only itself


def test_a_dead_first_name_is_learned_although_the_cache_answers_the_first_read(forge, tmp_path, monkeypatch):
    dead, live = "https://dead.example.test", HOST
    tree = tmp_path / "tree"
    _w(tree / "p.md", f"[a]({dead}/acme/handbook/src/branch/main/docs/a.md)\n" + "".join(
        f"[t{i}]({dead}/acme/handbook/src/tag/v1/docs/{i}.md)\n" for i in range(40)))
    asked = []

    def fetch_once(gu, token, base=None):
        asked.append(base)
        return (-1, None) if base == dead else (200, "# x\n")

    monkeypatch.setattr(wl, "_fetch_once", fetch_once)
    monkeypatch.setattr(wl, "_forgejo_repo_accessible", _Probe())
    monkeypatch.setitem(wl.default_fetcher.__kwdefaults__, "sleep", lambda s: None)
    monkeypatch.setattr(fo, "_api_once", lambda s, base, route, tok:
                        (-1, None) if base == dead else forge.api(s, base, route, tok))
    monkeypatch.setenv("FORGEJO_TOKEN", "t")
    assert _run_web_check_cli([str(tree), "--online", "--forgejo", f"{dead},{live}", "--jobs", "4",
                               "--cache", str(tmp_path / "cache")]) == 0
    assert asked.count(dead) == 3     # the three attempts of one read


def test_a_name_that_dies_while_reading_ahead_is_left_out_by_the_later_reads(tmp_path, monkeypatch):
    first, second = "https://flaky.example.test", HOST
    _w(tmp_path / "p.md", "".join(f"[f{i}]({first}/acme/handbook/src/branch/main/docs/{i}.md)\n" for i in range(40)))
    asked = []

    def fetch_once(gu, token, base=None):
        if threading.current_thread() is not threading.main_thread():
            asked.append(base)
        elif base == first:
            return (200, "# x\n")   # alive when probed
        return (-1, None) if base == first else (404, None)

    monkeypatch.setattr(wl, "_fetch_once", fetch_once)
    monkeypatch.setattr(wl, "_forgejo_repo_accessible", _Probe())
    monkeypatch.setitem(wl.default_fetcher.__kwdefaults__, "sleep", lambda s: None)
    servers = parse_forgejo_servers([f"{first},{second}"])
    known = wl._prefetch(wl.default_fetcher, [f"{first}/acme/handbook/src/branch/main/docs/{i}.md" for i in range(40)],
                         servers, "t", 4)
    assert len(known) == 1          # only the probe answered 200
    assert asked.count(first) <= 3 * 4 * 2      # the reads in flight, not all thirty-nine


def test_reading_ahead_stops_at_the_first_rate_limit(tmp_path, monkeypatch):
    _w(tmp_path / "p.md", "".join(f"[f{i}]({BASE}/docs/{i}.md)\n" for i in range(60)))
    ahead = []

    def fetcher(gu, token):
        if threading.current_thread() is not threading.main_thread():
            ahead.append(gu.path)
            return (429, None)
        return (200, "# x\n")

    check_web_links_online(tmp_path, None, fetcher, forgejo=SERVER, jobs=4)
    assert 1 <= len(ahead) <= 4     # those already in flight, and no more


def test_the_cache_routes_are_left_alone_once_rate_limited(forge, tmp_path):
    forge.status = 429
    reader = _reader(forge, tmp_path / "cache")
    for i in range(10):   # ten repositories: one destination's failed head is remembered and asks once
        gu = parse_github_url(f"{HOST}/acme/repo{i}/src/branch/main/docs/a.md", SERVER)
        assert reader.read(gu, "t") is None
    assert len(forge.calls) <= 3 * wl._default_attempts()


def test_a_cache_of_an_unknown_user_never_fails_the_run(tmp_path, capsys):
    _w(tmp_path / "p.md", f"[a]({BASE}/docs/a.md)\n")
    rc = _run_web_check_cli([str(tmp_path), "--online", "--forgejo", HOST, "--cache", "~no-such-user-x/c"],
                            fetcher=lambda gu, t: (200, "# x\n"))
    assert rc == 0 and "cannot be used" in capsys.readouterr().err


class _Probe:
    """A repository probe that always answers "readable", with the cache API of the real one."""

    def __call__(self, *a):
        return True

    def cache_clear(self):
        pass
