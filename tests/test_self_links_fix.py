"""Feature 026 -- `darnlink self-links`: rewrite self web links (feature 024) to relative links.

Dry-run by default; `--write` edits in place. Offline.
"""
import json
import subprocess
from pathlib import Path

from darnlink.cli import main
from gitenv import GIT_ENV

FORGE = "https://forge.example"
SLUG = "owner/repo"
BASE = f"{FORGE}/{SLUG}"
UUID = "123e4567-e89b-42d3-a456-426614174000"


def _w(p: Path, text: str, newline: str = "\n") -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.replace("\n", newline).encode("utf-8"))


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=GIT_ENV, capture_output=True)


def _repo(tmp_path: Path, branch: str = "main") -> Path:
    subprocess.run(["git", "init", "-q", "-b", branch, str(tmp_path)], check=True, env=GIT_ENV)
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "docs" / "y.md", "# y\n")
    return tmp_path


def _commit(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-q", "-m", "c")


def _run(tmp_path, capsys, *extra, with_forge=True):
    args = ["self-links", str(tmp_path)]
    if with_forge:
        args += ["--forgejo", FORGE, "--own-repo", SLUG]
    code = main([*args, *extra])
    cap = capsys.readouterr()
    return code, cap.out, cap.err


def test_dry_run_reports_and_leaves_files_byte_identical(tmp_path, capsys):
    _repo(tmp_path)
    _commit(tmp_path)
    text = f"a\n[x]({BASE}/src/branch/main/x.md)\n"
    _w(tmp_path / "docs" / "a.md", text)
    before = (tmp_path / "docs" / "a.md").read_bytes()
    code, out, _ = _run(tmp_path, capsys)
    assert code == 0
    assert f"a.md:2: {BASE}/src/branch/main/x.md -> ../x.md" in out
    assert "1 rewritable, 0 skipped" in out and "dry-run" in out
    assert (tmp_path / "docs" / "a.md").read_bytes() == before


def test_write_rewrites_only_the_destination(tmp_path, capsys):
    _repo(tmp_path)
    _w(tmp_path / "docs" / "a.md",
       f"[x]({BASE}/src/branch/main/x.md \"title\") and `{BASE}/src/branch/main/x.md`\n")
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0 and "rewrote" in out and "rewrote 1 link(s)" in out
    assert (tmp_path / "docs" / "a.md").read_text() == \
        f"[x](../x.md \"title\") and `{BASE}/src/branch/main/x.md`\n"


def test_other_branch_is_skipped(tmp_path, capsys):
    _repo(tmp_path)
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/dev/x.md)\n")
    before = (tmp_path / "a.md").read_bytes()
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0 and "(skipped: other-branch)" in out
    assert (tmp_path / "a.md").read_bytes() == before


def test_missing_target_is_skipped(tmp_path, capsys):
    _repo(tmp_path)
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/nope.md)\n")
    before = (tmp_path / "a.md").read_bytes()
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0 and "(skipped: target-missing)" in out
    assert (tmp_path / "a.md").read_bytes() == before


def test_branch_option_overrides_current_branch(tmp_path, capsys):
    _repo(tmp_path)
    _w(tmp_path / "a.md", f"[d]({BASE}/src/branch/dev/x.md)\n[m]({BASE}/src/branch/main/x.md)\n")
    code, out, _ = _run(tmp_path, capsys, "--branch", "dev", "--write")
    assert code == 0
    assert (tmp_path / "a.md").read_text() == f"[d](x.md)\n[m]({BASE}/src/branch/main/x.md)\n"
    assert "skipped: other-branch" in out


def test_detached_head_rewrites_nothing_without_branch(tmp_path, capsys):
    _repo(tmp_path)
    _commit(tmp_path)
    _git(tmp_path, "checkout", "-q", "--detach")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    before = (tmp_path / "a.md").read_bytes()
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0 and "skipped: no-local-branch" in out
    assert (tmp_path / "a.md").read_bytes() == before
    code, out, _ = _run(tmp_path, capsys, "--write", "--branch", "main")
    assert (tmp_path / "a.md").read_text() == "[x](x.md)\n"


def test_web_uuid_comment_becomes_uuid_comment(tmp_path, capsys):
    _repo(tmp_path)
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md) <!-- web-uuid: {UUID} -->\n"
                          f"[y]({BASE}/src/branch/main/x.md)\n<!-- web-uuid: {UUID} -->\n")
    _run(tmp_path, capsys, "--write")
    assert (tmp_path / "a.md").read_text() == (
        f"[x](x.md) <!-- uuid: {UUID} -->\n[y](x.md)\n<!-- web-uuid: {UUID} -->\n")


def test_reference_definition_is_rewritten(tmp_path, capsys):
    _repo(tmp_path)
    _w(tmp_path / "docs" / "a.md",
       f"see [the x][x]\n\n[x]: {BASE}/src/branch/main/x.md <!-- web-uuid: {UUID} -->\n"
       f"[y]: <{BASE}/src/branch/main/docs/y.md#top>\n")
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0
    assert (tmp_path / "docs" / "a.md").read_text() == (
        f"see [the x][x]\n\n[x]: ../x.md <!-- uuid: {UUID} -->\n[y]: <y.md#top>\n")


def test_identical_hrefs_rewritten_only_where_rewritable(tmp_path, capsys):
    _repo(tmp_path)
    href = f"{BASE}/src/branch/main/x.md"
    _w(tmp_path / "a.md", f"[1]({href})\n`{href}`\n[3]({href})\n")
    # the middle one is in a code span: not a finding; the two links are both rewritten
    _run(tmp_path, capsys, "--write")
    assert (tmp_path / "a.md").read_text() == f"[1](x.md)\n`{href}`\n[3](x.md)\n"
    _w(tmp_path / "b.md", f"[1]({href})\n[2]({BASE}/src/branch/dev/x.md)\n[3]({href})\n")
    _w(tmp_path / "docs" / "c.md", f"[1]({href}#s)\n")
    _run(tmp_path, capsys, "--write")
    assert (tmp_path / "b.md").read_text() == f"[1](x.md)\n[2]({BASE}/src/branch/dev/x.md)\n[3](x.md)\n"
    assert (tmp_path / "docs" / "c.md").read_text() == "[1](../x.md#s)\n"


def test_crlf_and_bom_preserved(tmp_path, capsys):
    _repo(tmp_path)
    p = tmp_path / "a.md"
    p.write_bytes(b"\xef\xbb\xbf# t\r\n[x](" + f"{BASE}/src/branch/main/x.md".encode() + b")\r\n")
    _run(tmp_path, capsys, "--write")
    assert p.read_bytes() == b"\xef\xbb\xbf# t\r\n[x](x.md)\r\n"


def test_own_repo_without_forgejo_is_usage_error(tmp_path, capsys):
    code = main(["self-links", str(tmp_path), "--own-repo", SLUG])
    assert code == 1 and "--own-repo needs --forgejo" in capsys.readouterr().err


def test_non_ascii_own_repo_is_usage_error(tmp_path, capsys):
    code = main(["self-links", str(tmp_path), "--forgejo", FORGE, "--own-repo", "ownér/repo"])
    assert code == 1 and "ASCII" in capsys.readouterr().err


def test_json_shape(tmp_path, capsys):
    _repo(tmp_path)
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md#s)\n[d]({BASE}/src/branch/dev/x.md)\n"
                          f"[n]({BASE}/src/branch/main/nope.md)\n")
    code, out, _ = _run(tmp_path, capsys, "--json")
    assert code == 0
    payload = json.loads(out)
    assert payload["written"] is False and payload["rewritable"] == 1 and payload["skipped"] == 2
    rows = payload["findings"]
    assert [set(r) for r in rows] == [{"file", "line", "href", "relative", "branch", "action", "reason"}] * 3
    assert rows[0] == {"file": "a.md", "line": 1, "href": f"{BASE}/src/branch/main/x.md#s",
                       "relative": "x.md#s", "branch": "main", "action": "rewrite", "reason": None}
    assert (rows[1]["action"], rows[1]["reason"]) == ("skip", "other-branch")
    assert (rows[2]["action"], rows[2]["reason"], rows[2]["relative"]) == ("skip", "target-missing", None)
    assert "main/x.md" in (tmp_path / "a.md").read_text()  # --json without --write never writes


def test_check_axis_also_reports_reference_definitions(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]: {BASE}/src/branch/main/x.md\n")
    code = main(["check", str(tmp_path), "--json", "--forgejo", FORGE, "--own-repo", SLUG])
    axis = json.loads(capsys.readouterr().out)["self_web_link"]
    assert code == 0 and axis["count"] == 1 and axis["findings"][0]["relative"] == "x.md"


def test_reference_definition_title_before_exempt_and_web_uuid(tmp_path, capsys):
    _repo(tmp_path)
    href = f"{BASE}/src/branch/main/x.md"
    _w(tmp_path / "a.md", f'[e]: {href} "T" <!-- darnlink-own-exempt -->\n'
                          f"[w]: <{href}> 'T' <!-- web-uuid: {UUID} -->\n")
    _run(tmp_path, capsys, "--write")
    assert (tmp_path / "a.md").read_text() == (
        f'[e]: {href} "T" <!-- darnlink-own-exempt -->\n[w]: <x.md> \'T\' <!-- uuid: {UUID} -->\n')


def test_ignore_block_is_neither_reported_nor_rewritten(tmp_path, capsys):
    _repo(tmp_path)
    link = f"[x]({BASE}/src/branch/main/x.md)"
    _w(tmp_path / "a.md", f"<!-- gen-start -->\n{link}\n<!-- gen-end -->\n")
    before = (tmp_path / "a.md").read_bytes()
    code, out, _ = _run(tmp_path, capsys, "--ignore-block", "gen", "--write")
    assert "0 link(s)" in out and (tmp_path / "a.md").read_bytes() == before


def test_reference_definition_cannot_interrupt_a_paragraph_or_be_a_footnote(tmp_path, capsys):
    _repo(tmp_path)
    href = f"{BASE}/src/branch/main/x.md"
    text = f"text\n[para]: {href}\n\n[^1]: {href}\n"
    _w(tmp_path / "a.md", text)
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert "0 link(s)" in out and (tmp_path / "a.md").read_text() == text
    _w(tmp_path / "b.md", f"[a]: {href}\n[b]: {href}\n")
    _run(tmp_path, capsys, "--write")
    assert (tmp_path / "b.md").read_text() == "[a]: x.md\n[b]: x.md\n"


def test_detached_head_reason_and_note(tmp_path, capsys):
    _repo(tmp_path)
    _commit(tmp_path)
    _git(tmp_path, "checkout", "-q", "--detach")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    code, out, err = _run(tmp_path, capsys)
    assert "(skipped: no-local-branch)" in out and "detached HEAD" in err and "--branch" in err


def test_raw_link_is_skipped(tmp_path, capsys):
    # Review of #74: a `raw/` link serves the file as itself (an HTML report as a page); a relative
    # link would open the source view instead, so the rewrite would change what the link does.
    _repo(tmp_path)
    _w(tmp_path / "informes" / "a.html", "<p>a</p>\n")
    _w(tmp_path / "docs" / "a.md", f"[r]({BASE}/raw/branch/main/informes/a.html)\n")
    before = (tmp_path / "docs" / "a.md").read_bytes()
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0 and "(skipped: raw-url)" in out
    assert (tmp_path / "docs" / "a.md").read_bytes() == before


def test_link_with_query_string_is_skipped(tmp_path, capsys):
    # Review of #74: `?display=source` would be dropped by the rewrite; the fragment alone is fine.
    _repo(tmp_path)
    _w(tmp_path / "docs" / "a.md",
       f"[q]({BASE}/src/branch/main/x.md?display=source#L3)\n[f]({BASE}/src/branch/main/x.md#top)\n")
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0 and "(skipped: query-string)" in out
    assert (tmp_path / "docs" / "a.md").read_text() == \
        f"[q]({BASE}/src/branch/main/x.md?display=source#L3)\n[f](../x.md#top)\n"


def test_directory_named_raw_inside_a_src_link_is_still_rewritten(tmp_path, capsys):
    # Only the view segment right after owner/repo decides: a folder called `raw/branch` deeper in
    # the path does not make a `src/` link a raw one.
    _repo(tmp_path)
    _w(tmp_path / "raw" / "branch" / "z.md", "# z\n")
    _w(tmp_path / "a.md", f"[z]({BASE}/src/branch/main/raw/branch/z.md)\n")
    code, out, _ = _run(tmp_path, capsys, "--write")
    assert code == 0 and "rewrote 1 link(s)" in out
    assert (tmp_path / "a.md").read_text() == "[z](raw/branch/z.md)\n"


def test_include_raw_rewrites_a_raw_link(tmp_path, capsys):
    # Feature 028: the repo chose relative links everywhere; `--include-raw` rewrites `raw/` links too.
    _repo(tmp_path)
    _w(tmp_path / "informes" / "a.html", "<p>a</p>\n")
    _w(tmp_path / "docs" / "a.md", f"[r]({BASE}/raw/branch/main/informes/a.html)\n")
    code, out, _ = _run(tmp_path, capsys, "--include-raw", "--write")
    assert code == 0 and "rewrote" in out
    assert (tmp_path / "docs" / "a.md").read_text() == "[r](../informes/a.html)\n"


def test_include_raw_keeps_the_other_rules(tmp_path, capsys):
    # A `raw/` link to another branch, with a query string, or to a missing file, is still skipped
    # with --include-raw.
    _repo(tmp_path)
    _w(tmp_path / "informes" / "a.html", "<p>a</p>\n")
    _w(tmp_path / "docs" / "a.md", f"[r]({BASE}/raw/branch/other/informes/a.html)\n"
                                    f"[q]({BASE}/raw/branch/main/informes/a.html?x=1)\n"
                                    f"[m]({BASE}/raw/branch/main/informes/missing.html)\n")
    before = (tmp_path / "docs" / "a.md").read_bytes()
    code, out, _ = _run(tmp_path, capsys, "--include-raw", "--write")
    assert code == 0 and "(skipped: other-branch)" in out and "(skipped: query-string)" in out
    assert "(skipped: target-missing)" in out
    assert (tmp_path / "docs" / "a.md").read_bytes() == before


def test_include_raw_skips_a_raw_link_with_a_fragment(tmp_path, capsys):
    # An iframe-rendered HTML page does not get the outer page's #fragment: keep anchored raw links absolute.
    # A `src/` link with a fragment is still rewritten, keeping it.
    _repo(tmp_path)
    _w(tmp_path / "informes" / "a.html", "<p id='x'>a</p>\n")
    _w(tmp_path / "docs" / "a.md", f"[f]({BASE}/raw/branch/main/informes/a.html#x)\n"
                                    f"[s]({BASE}/src/branch/main/informes/a.html#x)\n")
    code, out, _ = _run(tmp_path, capsys, "--include-raw", "--write")
    assert code == 0 and "(skipped: raw-fragment)" in out
    assert (tmp_path / "docs" / "a.md").read_text() == \
        f"[f]({BASE}/raw/branch/main/informes/a.html#x)\n[s](../informes/a.html#x)\n"
