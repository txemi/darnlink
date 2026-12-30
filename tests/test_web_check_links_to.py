"""`web-check --links-to OWNER/REPO`: the web links in a tree to one repository, classified, offline.

Every host is under `example.test` (RFC 2606): nothing resolves. The mode must never reach the
network, and `test_never_touches_the_network` makes any attempt fail loudly.
"""
import json
import socket
import urllib.request
from pathlib import Path

import pytest

import darnlink.weblinks as wl
from darnlink.cli import _run_web_check_cli
from darnlink.weblinks import classify_repo_link, parse_forgejo_servers

TS = "https://forge.example.test"
LAN = "http://forge.lan.example.test:3000"
OTHER_HOST = "https://elsewhere.example.test"
SERVERS = parse_forgejo_servers([f"{TS},{LAN}"])
R = f"{TS}/acme/handbook"


def _w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def _fixture(root: Path) -> None:
    _w(root / "docs" / "a.md", "\n".join([
        "# a",                                                              # 1
        f"A [file]({R}/src/branch/main/docs/guide.md#intro).",              # 2
        f"A [raw]({R}/raw/tag/v1.0/notes/a%20b.txt) and "                   # 3
        f"a [blob]({R}/blob/dev/src/x.py).",
        f"A [tree]({R}/tree/main/docs/).",                                  # 4
        f"A [pull]({R}/pulls/12/files).",                                   # 5
        f"A [commit]({R}/commit/0123abcd).",                                # 6
        f"An [issue]({R}/issues/3#issuecomment-9).",                        # 7
        f"The [repo]({R}) and its [wiki]({R}/wiki/Home).",                  # 8
        f"[case]({TS}/ACME/HandBook/src/branch/main/README.md)",            # 9
        f"[lan]({LAN}/acme/handbook/compare/main...dev)",                   # 10
        f"[another repo]({TS}/acme/other/src/branch/main/README.md)",       # 11
        f"[undeclared host]({OTHER_HOST}/acme/handbook/src/branch/main/a.md)",  # 12
        f"`[in code]({R}/pulls/99)`",                                       # 13
        "",                                                                 # 14
        f"[ref]: {R}/issues/4",                                             # 15
        "",
    ]))
    _w(root / "b.md", f"[first file by name]({R}/src/commit/abc123/b.md)\n")
    _w(root / "vendor" / "c.md", f"[excluded]({R}/pulls/1)\n")


def _run(root: Path, *extra: str, capsys) -> tuple:
    code = _run_web_check_cli([str(root), "--links-to", "acme/handbook",
                               "--forgejo", f"{TS},{LAN}", "--exclude", "vendor", *extra])
    return code, capsys.readouterr()


def test_lists_and_classifies_every_kind(tmp_path, capsys):
    _fixture(tmp_path)
    code, cap = _run(tmp_path, capsys=capsys)
    assert code == 0, cap.err
    out = json.loads(cap.out)
    assert out["repo"] == "acme/handbook"
    assert out["hosts"] == [TS, LAN]
    got = [(x["file"], x["line"], x["kind"], x.get("ref"), x.get("path")) for x in out["links"]]
    assert got == [
        ("b.md", 1, "file", "abc123", "b.md"),
        ("docs/a.md", 2, "file", "main", "docs/guide.md"),
        ("docs/a.md", 3, "file", "v1.0", "notes/a b.txt"),
        ("docs/a.md", 3, "file", "dev", "src/x.py"),
        ("docs/a.md", 4, "file", "main", "docs"),
        ("docs/a.md", 5, "pull", None, None),
        ("docs/a.md", 6, "commit", "0123abcd", None),
        ("docs/a.md", 7, "issue", None, None),
        ("docs/a.md", 8, "other", None, None),
        ("docs/a.md", 8, "other", None, None),
        ("docs/a.md", 9, "file", "main", "README.md"),
        ("docs/a.md", 10, "other", None, None),
        ("docs/a.md", 15, "issue", None, None),
    ]
    # The URL is reported verbatim, fragment included: it is what a rewrite has to find.
    assert out["links"][1]["url"] == f"{R}/src/branch/main/docs/guide.md#intro"
    # Absent, not null: `ref` and `path` appear only when the URL states them.
    assert "ref" not in out["links"][5] and "path" not in out["links"][5]


def test_leaves_out_other_repos_undeclared_hosts_code_and_excludes(tmp_path, capsys):
    _fixture(tmp_path)
    _, cap = _run(tmp_path, capsys=capsys)
    urls = [x["url"] for x in json.loads(cap.out)["links"]]
    assert not any("/acme/other/" in u for u in urls)
    assert not any(u.startswith(OTHER_HOST) for u in urls)
    assert f"{R}/pulls/99" not in urls      # inside a code span
    assert f"{R}/pulls/1" not in urls       # under an excluded directory
    assert not any(x["file"].startswith("vendor/") for x in json.loads(cap.out)["links"])


def test_ignore_block_is_honoured(tmp_path, capsys):
    _w(tmp_path / "a.md", f"<!-- keep-start -->\n[x]({R}/pulls/2)\n<!-- keep-end -->\n[y]({R}/pulls/3)\n")
    code, cap = _run(tmp_path, "--ignore-block", "keep", capsys=capsys)
    assert code == 0
    assert [x["url"] for x in json.loads(cap.out)["links"]] == [f"{R}/pulls/3"]


def test_mermaid_click_links_only_with_include_mermaid(tmp_path, capsys):
    _w(tmp_path / "a.md", f'```mermaid\nflowchart LR\n  A\n  click A "{R}/issues/5"\n```\n')
    _, cap = _run(tmp_path, capsys=capsys)
    assert json.loads(cap.out)["links"] == []
    _, cap = _run(tmp_path, "--include-mermaid", capsys=capsys)
    assert [(x["line"], x["kind"]) for x in json.loads(cap.out)["links"]] == [(4, "issue")]


def test_empty_list_is_success(tmp_path, capsys):
    _w(tmp_path / "a.md", "no links here\n")
    code, cap = _run(tmp_path, capsys=capsys)
    assert code == 0
    assert json.loads(cap.out)["links"] == []


def test_match_only_names_are_recognised(tmp_path, capsys):
    _w(tmp_path / "a.md", "[x](https://public.example.test/acme/handbook/pulls/8)\n")
    code = _run_web_check_cli([str(tmp_path), "--links-to", "acme/handbook",
                               "--forgejo", f"{TS},match-only:https://public.example.test"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["hosts"] == [TS, "https://public.example.test"]
    assert [x["kind"] for x in out["links"]] == ["pull"]


@pytest.mark.parametrize("argv", [
    ["--links-to", "acme/handbook", "--forgejo", TS, "--online"],
    ["--links-to", "acme/handbook", "--forgejo", TS, "--write"],
    ["--links-to", "acme/handbook", "--forgejo", TS, "--own", "acme"],
    ["--links-to", "acme/handbook", "--forgejo", TS, "--default-branch", "main"],
    ["--links-to", "acme/handbook"],                         # no server declared
    ["--links-to", "acme", "--forgejo", TS],                 # not OWNER/REPO
    ["--links-to", "a/b/c", "--forgejo", TS],
    ["--links-to", "acme/handbook", "--forgejo", "forge.example.test"],  # a bare host
])
def test_usage_errors_exit_1(tmp_path, capsys, argv):
    _w(tmp_path / "a.md", f"[x]({R}/pulls/1)\n")
    assert _run_web_check_cli([str(tmp_path), *argv]) == 1
    assert capsys.readouterr().out == ""


def test_never_touches_the_network(tmp_path, capsys, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("--links-to must not touch the network")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket, "getaddrinfo", boom)
    monkeypatch.setattr(wl, "default_fetcher", boom)
    monkeypatch.setattr(wl, "_fetch_once", boom)
    _fixture(tmp_path)

    def explode(gu, token):
        raise AssertionError("fetcher called by --links-to")

    code = _run_web_check_cli([str(tmp_path), "--links-to", "acme/handbook", "--forgejo", f"{TS},{LAN}"],
                              fetcher=explode)
    assert code == 0
    assert json.loads(capsys.readouterr().out)["links"]


def test_classify_repo_link_unit():
    assert classify_repo_link(f"{R}.git", SERVERS, "acme/handbook") == ("other", None, None)
    assert classify_repo_link(f"{R}/", SERVERS, "Acme/HANDBOOK") == ("other", None, None)
    assert classify_repo_link(f"{R}/pulls", SERVERS, "acme/handbook") == ("other", None, None)
    assert classify_repo_link(f"{R}/src/branch/main", SERVERS, "acme/handbook") == ("file", "main", None)
    # Scheme and port are part of a declared name, as everywhere in web-check.
    assert classify_repo_link("http://forge.example.test/acme/handbook", SERVERS, "acme/handbook") is None
    # A lookalike owner (KELVIN SIGN) must not fold into an ASCII one.
    assert classify_repo_link(f"{TS}/\u212aacme/handbook", SERVERS, "kacme/handbook") is None
    assert classify_repo_link("https://github.com/acme/handbook/pull/1", SERVERS, "acme/handbook") is None
