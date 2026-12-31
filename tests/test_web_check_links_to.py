"""`web-check --links-to OWNER/REPO`: the web links in a tree to one repository, classified, offline.

Every host is under `example.test` (RFC 2606): nothing resolves. The mode must never reach the
network, and `test_never_touches_the_network` makes any attempt fail loudly.
"""
import json
import os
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
    # The URL is rebuilt from its parts: no query or fragment, and a flag says one was there.
    assert out["links"][1]["url"] == f"{R}/src/branch/main/docs/guide.md"
    assert out["links"][1]["had_fragment"] is True and out["links"][1]["had_query"] is False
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
    ["--links-to", "acme/handbook", "--forgejo", TS, "--pending-branch", "dev"],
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


# --- Round 2: a missed link is the costly failure, so recognition is lenient and has a safety net ---

def _scan(root: Path, capsys, *extra: str) -> dict:
    code = _run_web_check_cli([str(root), "--links-to", "acme/handbook", "--forgejo", f"{TS},{LAN}",
                               *extra])
    cap = capsys.readouterr()
    assert code == 0, cap.err
    return json.loads(cap.out)


@pytest.mark.parametrize("text, kind, ref, path", [
    # 1: a raw non-ASCII path (the ASCII guard is about scheme and host only)
    (f"[a]({R}/src/branch/main/docs/A\u00f1o.md)", "file", "main", "docs/A\u00f1o.md"),
    # 2: a `<...>` destination with a space
    (f"[a](<{R}/src/branch/main/a b.md>)", "file", "main", "a b.md"),
    # 3: userinfo in front of the host
    ("[a](https://git@forge.example.test/acme/handbook.git)", "other", None, None),
    # 9: `.git` on the repository segment, with a path after it
    (f"[a]({R}.git/src/branch/main/a.md)", "file", "main", "a.md"),
])
def test_lenient_recognition(tmp_path, capsys, text, kind, ref, path):
    _w(tmp_path / "a.md", text + "\n")
    out = _scan(tmp_path, capsys)
    assert [(x["kind"], x.get("ref"), x.get("path")) for x in out["links"]] == [(kind, ref, path)]
    assert out["unparsed_mentions"] == [] and out["unreadable_files"] == []


@pytest.mark.parametrize("before", ["# Heading", "<!-- a comment -->", "Some paragraph text."])
def test_reference_definition_after_any_line(tmp_path, capsys, before):
    # 4: listed even where CommonMark would not start a definition (after a paragraph line): the
    # list over-reports rather than misses.
    _w(tmp_path / "a.md", f"{before}\n[ref]: {R}/issues/4\n")
    out = _scan(tmp_path, capsys)
    assert [(x["line"], x["kind"]) for x in out["links"]] == [(2, "issue")]


def test_plain_web_check_still_strict_on_shared_matching(tmp_path):
    # Fixes 1 and 3 live behind `lenient=True`: the fetching side keeps its strict reading.
    assert wl.parse_github_url(f"{R}/src/branch/main/docs/A\u00f1o.md", SERVERS) is None
    assert wl.parse_github_url("https://git@forge.example.test/acme/handbook/src/branch/main/a.md",
                               SERVERS) is None
    assert wl.parse_github_url(f"{R}/src/branch/main/a.md", SERVERS) is not None


def test_unreadable_and_non_utf8_files_are_listed_not_fatal(tmp_path, capsys):
    # 7
    _w(tmp_path / "good.md", f"[a]({R}/pulls/1)\n")
    (tmp_path / "latin1.md").write_bytes("caf\xe9 [a](https://forge.example.test/acme/handbook)\n"
                                         .encode("latin-1"))
    out = _scan(tmp_path, capsys)
    assert [x["file"] for x in out["links"]] == ["good.md"]
    assert [u["file"] for u in out["unreadable_files"]] == ["latin1.md"]
    assert "UTF-8" in out["unreadable_files"][0]["reason"]


def test_os_error_is_listed(tmp_path, capsys, monkeypatch):
    _w(tmp_path / "a.md", "x\n")
    def denied(path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(wl, "_read_bytes", denied)
    out = _scan(tmp_path, capsys)
    assert out["unreadable_files"] == [{"file": "a.md", "reason": "cannot be read (Permission denied)"}]


@pytest.mark.parametrize("text", [
    # 5: a badge inside a link (the scanner yields only the image), nested brackets in the text
    f"[![badge](https://img.example.test/b.svg)]({R})",
    f"[see [1]]({R}/pulls/1)",
    # 6: two stray backticks in different paragraphs hide what is between them
    f"a ` tick\n\n[x]({R}/issues/2)\n\nanother ` tick",
    # 8: autolink, bare URL, HTML
    f"<{R}/pulls/3>",
    f"see {R}/issues/4 here.",
    f'<a href="{R}/src/branch/main/a.md">a</a>',
    # a scheme the declared name does not use
    "[x](http://forge.example.test/acme/handbook)",
])
def test_every_mention_is_listed_or_unparsed(tmp_path, capsys, text):
    _w(tmp_path / "a.md", text + "\n")
    out = _scan(tmp_path, capsys)
    assert out["links"] or out["unparsed_mentions"], out
    for m in out["unparsed_mentions"]:
        assert "acme/handbook" in m["url"].lower() and "text" not in m


def test_listed_links_are_not_repeated_as_mentions(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[x]({R}/pulls/1) and [y]({TS}/Acme/Handbook.git)\n\n[r]: {R}/issues/2\n")
    out = _scan(tmp_path, capsys)
    assert len(out["links"]) == 3
    assert out["unparsed_mentions"] == []


def test_link_text_showing_its_own_destination_is_covered(tmp_path, capsys):
    # `[URL](URL)`: one listed link covers both occurrences, also across a wrapped text and with
    # spellings that normalise to the same URL.
    _w(tmp_path / "a.md", f"[{R}]({R}) and [{TS}/ACME/handbook.git/]({R})\n\n"
                          f"[see\n{R}/pulls/1]({R}/pulls/1)\n")
    out = _scan(tmp_path, capsys)
    assert len(out["links"]) == 3
    assert out["unparsed_mentions"] == []


def test_occurrences_are_counted(tmp_path, capsys):
    # A: the URL twice on one line outside the link text, listed once -> one is unaccounted for.
    _w(tmp_path / "a.md", f"see {R} or [here]({R})\n")
    out = _scan(tmp_path, capsys)
    assert len(out["links"]) == 1
    assert [m["line"] for m in out["unparsed_mentions"]] == [1]


def test_a_different_url_in_the_link_text_is_still_a_mention(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[see {R}/src/branch/main/a.md]({R}/issues/1)\n")
    out = _scan(tmp_path, capsys)
    assert [x["kind"] for x in out["links"]] == ["issue"]
    assert [(m["kind"], m["ref"], m["path"]) for m in out["unparsed_mentions"]] == [("file", "main", "a.md")]


def test_mentions_respect_excludes_and_ignore_blocks_but_not_other_repos(tmp_path, capsys):
    _w(tmp_path / "vendor" / "a.md", f"see {R}\n")
    _w(tmp_path / "b.md", f"<!-- keep-start -->\nsee {R}\n<!-- keep-end -->\n"
                          f"see {TS}/acme/handbook-two and {TS}/acme/handbook.io and "
                          f"{OTHER_HOST}/acme/handbook\n")
    out = _scan(tmp_path, capsys, "--exclude", "vendor", "--ignore-block", "keep")
    assert out["unparsed_mentions"] == [] and out["links"] == []


def test_mention_shape_has_a_column_and_no_raw_text(tmp_path, capsys):
    _w(tmp_path / "a.md", "x" * 500 + f" {R}/pulls/4?x=1#y " + "y" * 500 + "\n")
    m = _scan(tmp_path, capsys)["unparsed_mentions"]
    assert m == [{"file": "a.md", "line": 1, "column": 502, "kind": "pull", "url": f"{R}/pulls/4",
                  "had_userinfo": False, "had_query": True, "had_fragment": True}]


# --- Round 3: same-line, same-URL accounting; normalised search; every file; unreadable directories ---

@pytest.mark.parametrize("text", [
    # 1: a `[` paragraphs earlier must not stretch a listed link over an autolink
    f"Range [0, 1) applies.\n\nSee <{R}/src/branch/main/a.md>\n\n[doc]({R}/pulls/1)",
    # 1: a URL in the link text that is not the destination
    f"[see {R}/src/branch/main/a.md]({R}/issues/1)",
])
def test_a_listed_link_accounts_only_for_its_own_url(tmp_path, capsys, text):
    _w(tmp_path / "a.md", text + "\n")
    out = _scan(tmp_path, capsys)
    assert [m for m in out["unparsed_mentions"] if m["url"] == f"{R}/src/branch/main/a.md"]


@pytest.mark.parametrize("text", [
    f"_{R}_",                                      # 2: emphasis with `_`
    f"__{R}/pulls/1__",
    f"*{R}* and ~~{R}/issues/2~~",
    f"//forge.example.test/acme/handbook",          # B: protocol-relative
    "git@forge.example.test:acme/handbook.git",    # B: scp-like SSH
    "ssh://git@forge.example.test:2222/acme/handbook.git",
    f"{TS}/acme/hand&#98;ook/pulls/1",              # B: an HTML entity
    f"{TS}/acme/hand%62ook",                        # B: percent-encoding
])
def test_normalised_forms_are_found(tmp_path, capsys, text):
    _w(tmp_path / "a.md", text + "\n")
    out = _scan(tmp_path, capsys)
    assert out["unparsed_mentions"] or out["links"], out


def test_backslash_escaped_repo_name(tmp_path, capsys):
    # 3: `my\_repo`, as a link and bare
    _w(tmp_path / "a.md", f"[x]({TS}/acme/my\\_repo/pulls/1)\n\nbare {TS}/acme/my\\_repo here\n")
    code = _run_web_check_cli([str(tmp_path), "--links-to", "acme/my_repo", "--forgejo", TS])
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert [(x["line"], x["kind"]) for x in out["links"]] == [(1, "pull")]
    assert [m["line"] for m in out["unparsed_mentions"]] == [3]


def test_emphasis_delimiter_does_not_swallow_a_longer_name(tmp_path, capsys):
    _w(tmp_path / "a.md", f"see {TS}/acme/handbook_two and *{TS}/acme/handbook~x*\n")
    assert _scan(tmp_path, capsys)["unparsed_mentions"] == []


def test_non_markdown_files_are_searched(tmp_path, capsys):
    # C: every text file, same excludes; a mention there is always unparsed
    _w(tmp_path / "ci" / "Jenkinsfile", f"git url: '{R}.git'\n")
    _w(tmp_path / "conf.yaml", f"repo: {R}/src/branch/main/a.md\n")
    _w(tmp_path / "build" / "x.txt", f"{R}\n")               # a default exclude
    out = _scan(tmp_path, capsys)
    assert sorted((m["file"], m["line"]) for m in out["unparsed_mentions"]) == [
        ("ci/Jenkinsfile", 1), ("conf.yaml", 1)]
    assert out["links"] == []


def test_binary_files_are_listed_only_when_they_carry_the_host(tmp_path, capsys):
    # C: a binary without the host is skipped silently; with it (ASCII or UTF-16), it is unreadable
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00 nothing here")
    (tmp_path / "dump.bin").write_bytes(b"\xff\xfe\x00 FORGE.example.test/acme/handbook")
    (tmp_path / "notes.txt").write_bytes("forge.example.test/acme/handbook".encode("utf-16"))
    out = _scan(tmp_path, capsys)
    assert sorted(u["file"] for u in out["unreadable_files"]) == ["dump.bin", "notes.txt"]


def test_a_valid_utf8_text_file_is_never_hidden_by_the_binary_rule(tmp_path, capsys):
    # C: an odd extension does not make a decodable file "binary"; one with NUL bytes that holds
    # the host is reported unreadable, never dropped
    _w(tmp_path / "data.bin", f"\x01 {R}/pulls/9\n")
    _w(tmp_path / "nul.dat", f"\x00\x01 {R}/pulls/9\n")
    out = _scan(tmp_path, capsys)
    assert [m["file"] for m in out["unparsed_mentions"]] == ["data.bin"]
    assert [u["file"] for u in out["unreadable_files"]] == ["nul.dat"]


def test_large_file_is_unreadable_only_with_the_host(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(wl, "SCAN_MAX_BYTES", 10)
    _w(tmp_path / "big.md", f"[x]({R}/pulls/1)\n")
    _w(tmp_path / "big2.md", "nothing to see in this file\n")
    out = _scan(tmp_path, capsys)
    assert [u["file"] for u in out["unreadable_files"]] == ["big.md"]
    assert "too large" in out["unreadable_files"][0]["reason"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0,
                    reason="needs a non-root POSIX user for an unreadable directory")
def test_unreadable_directory_is_listed(tmp_path, capsys):
    # D
    locked = tmp_path / "locked"
    _w(locked / "a.md", f"[x]({R}/pulls/1)\n")
    locked.chmod(0)
    try:
        out = _scan(tmp_path, capsys)
    finally:
        locked.chmod(0o755)
    assert out["unreadable_files"] == [{"file": "locked", "reason": "unreadable directory"}]


def test_walk_error_hook_is_only_on_the_links_to_path(tmp_path, monkeypatch):
    # D: the plain walk keeps os.walk's default (no onerror)
    import darnlink.frontmatter_index as fi
    calls = []
    real_walk = os.walk

    def spy(top, *a, **k):
        calls.append(k.get("onerror"))
        return real_walk(top, *a, **k)

    monkeypatch.setattr(fi.os, "walk", spy)
    list(fi.iter_markdown_files(tmp_path))
    assert calls == [None]


# --- Round 4: nothing the option prints may carry a credential ---

SECRET = "SECRETTOKEN0123456789"


@pytest.mark.parametrize("name, text", [
    (".env", f"url = https://bot:{SECRET}@forge.example.test/acme/handbook.git\n"),
    ("ci.yaml", f"remote: https://{SECRET}@forge.example.test/acme/handbook\n"),
    ("deploy.sh", f"git clone {SECRET}@forge.example.test:acme/handbook.git\n"),
    ("a.md", f"[x](https://bot:{SECRET}@forge.example.test/acme/handbook/pulls/1)\n"),
    ("b.md", f"see {R}/pulls/2 with token={SECRET} and password: {SECRET}\n"),
    ("c.txt", f"Authorization: Bearer {SECRET} for {R}\n"),
    ("d.txt", f"{R}/issues/3 ghp_{SECRET} glpat-{SECRET}\n"),
    ("e.md", f"[x]({R}/raw/branch/main/a.md?access_token={SECRET})\n"),
    ("f.txt", "x" * 300 + f" token={SECRET} " + "y" * 30 + f" {R}\n"),   # cut to a window
    ("g.txt", f"https://bot:{SECRET.replace('0', '%30')}@forge.example.test/acme/handbook\n"),
])
def test_no_credential_is_ever_printed(tmp_path, capsys, name, text):
    _w(tmp_path / name, text)
    out = _scan(tmp_path, capsys)
    printed = json.dumps(out)
    assert out["links"] or out["unparsed_mentions"], out
    assert SECRET not in printed and SECRET.replace("0", "%30") not in printed
    assert '"text"' not in printed


def test_utf16_without_bom_is_unreadable_when_it_holds_the_host(tmp_path, capsys):
    # 2: NUL bytes decode as UTF-8, so they are judged by the raw bytes
    (tmp_path / "notes.txt").write_bytes(f"see {R}/pulls/1\n".encode("utf-16-le"))
    (tmp_path / "blob.bin").write_bytes(b"\x00\x01\x02 nothing")
    out = _scan(tmp_path, capsys)
    assert [u["file"] for u in out["unreadable_files"]] == ["notes.txt"]
    assert "NUL" in out["unreadable_files"][0]["reason"]


def test_repeated_slashes_after_the_host(tmp_path, capsys):
    # 3
    _w(tmp_path / "a.md", f"[a]({TS}//acme//handbook/pulls/1)\n\nbare {TS}//acme/handbook here\n")
    out = _scan(tmp_path, capsys)
    assert [(x["line"], x["kind"]) for x in out["links"]] == [(1, "pull")]
    assert [m["line"] for m in out["unparsed_mentions"]] == [3]


def test_directory_symlink_out_of_root_is_named(tmp_path, capsys):
    # 4: on the links-to path only
    outside = tmp_path / "outside"
    _w(outside / "a.md", f"[x]({R}/pulls/1)\n")
    root = tmp_path / "root"
    _w(root / "b.md", "x\n")
    try:
        (root / "linked").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not available")
    out = json.loads((_run_web_check_cli([str(root), "--links-to", "acme/handbook", "--forgejo", TS]),
                      capsys.readouterr().out)[1])
    assert out["out_of_root_links"] == [str(root / "linked")]
    # The plain walk is unchanged: it does not name directory links.
    from darnlink.frontmatter_index import iter_markdown_files
    plain: list = []
    list(iter_markdown_files(root, out_of_root=plain))
    assert plain == []


# --- Round 5: the output never echoes raw input text ---

S3 = "S3CRET"


@pytest.mark.parametrize("name, text", [
    ("a.txt", f"https://bot%40corp.com:{S3}@forge.example.test/acme/handbook\n"),
    ("b.sh", f"curl -u bot:{S3} {R}/raw/branch/main/a.md\n"),
    ("c.txt", f"{R}/pulls/1?token=ab%26{S3}\n"),
    ("d.md", f"[x](https://bot@corp.com:{S3}@forge.example.test/acme/handbook/pulls/2)\n"),
    ("e.md", f"[x]({R}/raw/branch/main/token={S3}/a.md)\n"),
    ("f.txt", f"{R}/src/branch/main/token%253D{S3}/a.md\n"),
    ("g.md", f"[x]({R}/src/branch/ghp_{S3}/a.md)\n"),
    (f"token={S3}.md", f"[x]({R}/pulls/3)\n"),
    ("h.txt", f"https://bot@corp.com:{S3}@forge.example.test/acme/handbook/issues/5\n"),
])
def test_no_secret_from_any_leak_case(tmp_path, capsys, name, text):
    _w(tmp_path / name, text)
    out = _scan(tmp_path, capsys)
    printed = json.dumps(out)
    assert out["links"] or out["unparsed_mentions"], out
    assert S3 not in printed and S3.lower() not in printed.lower()


def test_percent_encoded_at_in_userinfo_is_not_missed(tmp_path, capsys):
    # Decoding `%40` makes a second `@`; the raw line still holds the mention.
    _w(tmp_path / "remote.cfg", "https://bot%40corp.com:pw@forge.example.test/acme/handbook.git\n")
    out = _scan(tmp_path, capsys)
    assert [(m["file"], m["url"], m["had_userinfo"]) for m in out["unparsed_mentions"]] == [
        ("remote.cfg", R, True)]


def test_scp_and_ssh_forms_are_rebuilt(tmp_path, capsys):
    _w(tmp_path / "a.sh", "git@forge.example.test:acme/handbook.git\n"
                          "ssh://git@forge.example.test:2222/acme/handbook\n")
    urls = [m["url"] for m in _scan(tmp_path, capsys)["unparsed_mentions"]]
    assert urls == ["ssh://forge.example.test/acme/handbook", "ssh://forge.example.test:2222/acme/handbook"]


def test_many_mentions_on_one_line_is_linear(tmp_path, capsys):
    import time
    line = " ".join(f"{R}/pulls/{i}?t=%41&amp;x" for i in range(4000))
    _w(tmp_path / "big.txt", line + "\n")
    t0 = time.perf_counter()
    out = _scan(tmp_path, capsys)
    assert time.perf_counter() - t0 < 2.0
    assert len(out["unparsed_mentions"]) == 4000


# --- Round 6: the net is anchored on the host, so no userinfo can hide a mention ---

H = "forge.example.test"
JWT = "eyJ" + "a" * 300 + ".eyJ" + "b" * 200 + ".sig"
USERINFOS = ["ghp_tok0123456789", "x:${{ secrets.T }}", "x:$(cat /run/t)", "x:pa'ss", f"x:{JWT}"]


@pytest.mark.parametrize("name, text", [
    ("a.md", f"```\ngit clone https://ghp_tok0123456789@{H}/acme/handbook.git\n```\n"),
    ("b.md", f"run `git clone https://ghp_tok0123456789@{H}/acme/handbook.git` once\n"),
    ("ci.yml", f"url: https://x:${{{{ secrets.T }}}}@{H}/acme/handbook.git\n"),
    ("c.sh", f"git push https://x:$(cat /run/t)@{H}/acme/handbook.git\n"),
    ("d.txt", f"https://x:pa'ss@{H}/acme/handbook\n"),
    ("e.txt", f"https://x:{JWT}@{H}/acme/handbook.git\n"),
])
def test_any_userinfo_still_yields_a_mention(tmp_path, capsys, name, text):
    _w(tmp_path / name, text)
    out = _scan(tmp_path, capsys)
    m = out["unparsed_mentions"]
    assert [(x["url"], x["had_userinfo"], x["kind"]) for x in m] == [(f"https://{H}/acme/handbook", True, "other")]
    printed = json.dumps(out)
    for secret in ("ghp_tok", "secrets.T", "cat /run/t", "pa'ss", "pa\\u0027ss", "eyJ", "x:"):
        assert secret not in printed


def test_bare_and_scp_host_forms_are_mentions(tmp_path, capsys):
    _w(tmp_path / "a.txt", f"see {H}/acme/handbook/pulls/7 and {H}:acme/handbook.git\n")
    m = _scan(tmp_path, capsys)["unparsed_mentions"]
    assert [(x["url"], x["kind"], x["had_userinfo"]) for x in m] == [
        (f"https://{H}/acme/handbook/pulls/7", "pull", False), (f"ssh://{H}/acme/handbook", "other", False)]


def test_longer_repo_or_host_names_are_not_mentions(tmp_path, capsys):
    _w(tmp_path / "a.txt", f"{H}/acme/handbookx {H}/acme/handbook-old https://{H}/acme/handbook-old "
                           f"my{H}/acme/handbook x.{H}/acme/handbook {H}.evil/acme/handbook\n")
    assert _scan(tmp_path, capsys)["unparsed_mentions"] == []


def test_no_userinfo_ever_reaches_the_output(tmp_path, capsys):
    lines = [f"[l{i}](https://{u}@{H}/acme/handbook/pulls/{i}) and https://{u}@{H}/acme/handbook/issues/{i}"
             for i, u in enumerate(USERINFOS)]
    _w(tmp_path / "a.md", "\n".join(lines) + "\n")
    _w(tmp_path / "b.txt", "\n".join(lines) + "\n")
    out = _scan(tmp_path, capsys)
    # A destination with spaces is not a Markdown link, so it is a mention instead: nothing is lost.
    assert len(out["links"]) >= len(USERINFOS) - 1
    assert len(out["links"]) + len(out["unparsed_mentions"]) == 4 * len(USERINFOS)
    assert all(x["had_userinfo"] for x in out["links"] + out["unparsed_mentions"])
    printed = json.dumps(out)
    assert "@" not in printed and "eyJ" not in printed and "ghp_" not in printed


def test_long_runs_before_the_host_stay_linear(tmp_path, capsys):
    import time
    line = ("https://" + "u" * 200_000 + "@" + f"{H}/acme/handbook "
            + " ".join(f"x{'/' * 50}{H}//acme//handbook/{i}" for i in range(4000))
            + " " + "/" * 100_000 + H + "/" * 100_000 + "acme")
    _w(tmp_path / "big.txt", line + "\n")
    t0 = time.perf_counter()
    out = _scan(tmp_path, capsys)
    assert time.perf_counter() - t0 < 2.0
    assert len(out["unparsed_mentions"]) == 4001


# --- Round 7: residual edge cases ---

def test_scheme_and_column_come_only_from_text_next_to_the_host(tmp_path, capsys):
    line = f"see http://docs.test/a then git@{H}:acme/handbook and https://x@{H}/acme/handbook/pulls/2"
    _w(tmp_path / "a.txt", line + "\n")
    m = _scan(tmp_path, capsys)["unparsed_mentions"]
    assert [(x["column"], x["url"]) for x in m] == [
        (line.index("git@") + 1, f"ssh://{H}/acme/handbook"),
        (line.index("https://x@") + 1, f"https://{H}/acme/handbook/pulls/2")]


def test_ignore_block_judges_a_mention_by_its_host(tmp_path, capsys):
    _w(tmp_path / "a.md", f"<!-- keep-start -->see http://docs.test/a<!-- keep-end --> then git@{H}:acme/handbook\n")
    m = _scan(tmp_path, capsys, "--ignore-block", "keep")["unparsed_mentions"]
    assert [x["url"] for x in m] == [f"ssh://{H}/acme/handbook"]


def test_trailing_dot_after_the_host(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[x](https://{H}./acme/handbook/pulls/3)\n")
    _w(tmp_path / "b.txt", f"https://{H}./acme/handbook/issues/4\n")
    out = _scan(tmp_path, capsys)
    assert [x["url"] for x in out["links"]] == [f"https://{H}/acme/handbook/pulls/3"]
    assert [x["url"] for x in out["unparsed_mentions"]] == [f"https://{H}/acme/handbook/issues/4"]


@pytest.mark.parametrize("before", ["${URL:-", "X=", "a:", "(", "{", "'", '"', "-"])
def test_punctuation_before_a_bare_host_is_accepted(tmp_path, capsys, before):
    _w(tmp_path / "a.sh", f"{before}{H}/acme/handbook\n")
    assert [x["url"] for x in _scan(tmp_path, capsys)["unparsed_mentions"]] == [f"https://{H}/acme/handbook"]


@pytest.mark.parametrize("before", ["my", "x.", "0"])
def test_a_longer_host_name_is_still_rejected(tmp_path, capsys, before):
    _w(tmp_path / "a.sh", f"{before}{H}/acme/handbook\n")
    assert _scan(tmp_path, capsys)["unparsed_mentions"] == []


@pytest.mark.parametrize("name, text", [
    ("a.txt", f"https://old-{H}/acme/handbook and old-{H}/acme/handbook and x1-{H}:acme/handbook\n"),
    ("b.md", f"[x](https://old-{H}/acme/handbook/pulls/1)\n"),
])
def test_a_hyphenated_longer_host_is_not_the_host(tmp_path, capsys, name, text):
    _w(tmp_path / name, text)
    out = _scan(tmp_path, capsys)
    assert out["links"] == [] and out["unparsed_mentions"] == []


def test_shell_default_before_a_bare_host_still_matches(tmp_path, capsys):
    _w(tmp_path / "a.sh", f"${{U:-{H}/acme/handbook}}\n")
    assert [x["url"] for x in _scan(tmp_path, capsys)["unparsed_mentions"]] == [f"https://{H}/acme/handbook"]


# --- #85 review: argument shape, link text bounds, relative root, non-regular files ---

@pytest.mark.parametrize("arg", ["acme/handbook.git", "acme/handbook/", "acme/handbook.git/", " acme/handbook ",
                                 "acme/HandBook.GIT", "acme/handbook.git.git", "acme/handbook.git/.git//"])
def test_links_to_argument_is_normalised(tmp_path, capsys, arg):
    _w(tmp_path / "a.md", f"[x]({R}/pulls/1)\n")
    code = _run_web_check_cli([str(tmp_path), "--links-to", arg, "--forgejo", TS])
    cap = capsys.readouterr()
    assert code == 0, cap.err
    out = json.loads(cap.out)
    assert out["repo"].lower() == "acme/handbook" and [x["kind"] for x in out["links"]] == ["pull"]


@pytest.mark.parametrize("arg", [f"git@{H}:acme/handbook", f"{R}", f"{R}.git", f"//{H}/acme/handbook",
                                 "acme", "acme/handbook/pulls", "acme/hand book", "acme/händ", "../x",
                                 "acme/..", "acme/.git", "acme/", ""])
def test_links_to_malformed_argument_is_a_usage_error(tmp_path, capsys, arg):
    _w(tmp_path / "a.md", f"[x]({R}/pulls/1)\n")
    code = _run_web_check_cli([str(tmp_path), "--links-to", arg, "--forgejo", TS])
    cap = capsys.readouterr()
    assert code == 1 and cap.out == "" and "OWNER/REPO" in cap.err


def test_a_stray_bracket_does_not_swallow_an_earlier_mention(tmp_path, capsys):
    _w(tmp_path / "a.md", f"Range [0, 1) applies.\n\nSee <{R}>\n\n[doc]({R})\n")
    out = _scan(tmp_path, capsys)
    # Every mention lands in exactly one list: line 3 (the autolink) is no longer covered by line 5.
    lines = sorted([x["line"] for x in out["links"]] + [x["line"] for x in out["unparsed_mentions"]])
    assert lines == [3, 5] and [x["line"] for x in out["links"]][-1] == 5
    _w(tmp_path / "a.md", f"Range [0, 1) applies.\n\nSee `{R}`\n\n[doc]({R})\n")
    out = _scan(tmp_path, capsys)
    assert [x["line"] for x in out["links"]] == [5] and [x["line"] for x in out["unparsed_mentions"]] == [3]
    _w(tmp_path / "a.md", f"Range [0, 1) see `{R}` and [doc]({R})\n")
    out = _scan(tmp_path, capsys)
    assert len(out["links"]) == 1 and len(out["unparsed_mentions"]) == 1


def test_file_paths_are_relative_to_a_relative_root(tmp_path, capsys, monkeypatch):
    (tmp_path / "docs").mkdir()
    _w(tmp_path / "docs" / "a.md", f"[x]({R}/pulls/1)\n")
    _w(tmp_path / "b.txt", f"{R}/issues/2\n")
    monkeypatch.chdir(tmp_path)
    for root in (".", "./", "docs/.."):
        out = _scan(Path(root), capsys)
        assert [x["file"] for x in out["links"]] == ["docs/a.md"]
        assert [x["file"] for x in out["unparsed_mentions"]] == ["b.txt"]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs os.mkfifo")
def test_a_fifo_is_reported_never_read(tmp_path, capsys):
    os.mkfifo(tmp_path / "pipe.md")
    _w(tmp_path / "a.md", f"[x]({R})\n")
    out = _scan(tmp_path, capsys)
    assert out["unreadable_files"] == [{"file": "pipe.md", "reason": "not a regular file"}]
    assert len(out["links"]) == 1


@pytest.mark.parametrize("arg", [f"{H}/acme", f"{H.upper()}/acme", "forge.lan.example.test/acme",
                                 f"{H}:3000/acme"])
def test_links_to_owner_that_is_a_declared_host_is_a_usage_error(tmp_path, capsys, arg):
    _w(tmp_path / "a.md", f"[x]({R}/pulls/1)\n")
    code = _run_web_check_cli([str(tmp_path), "--links-to", arg, "--forgejo", f"{TS},{LAN}"])
    cap = capsys.readouterr()
    assert code == 1 and cap.out == "" and "the host goes in --forgejo" in cap.err


def test_a_dotted_owner_that_is_not_a_declared_host_is_accepted(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[x]({TS}/john.doe/handbook/pulls/1)\n")
    code = _run_web_check_cli([str(tmp_path), "--links-to", "john.doe/handbook", "--forgejo", TS])
    cap = capsys.readouterr()
    assert code == 0 and [x["kind"] for x in json.loads(cap.out)["links"]] == ["pull"]
