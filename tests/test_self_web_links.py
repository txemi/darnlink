"""Feature 024 — `self_web_link`: an absolute web URL on a declared Forgejo that names a file of the
SAME repository the scan runs in (branch ref), which should have been a relative link.

Informational on `check`, like `dangling`: it never moves `exit_code`. Offline: `--forgejo` here only
lets the axis recognise links.
"""
import json
import subprocess
from pathlib import Path

from darnlink.cli import main
from gitenv import GIT_ENV

FORGE = "https://forge.example"
SLUG = "owner/repo"
BASE = f"{FORGE}/{SLUG}"


def _w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _run(tmp_path, capsys, *extra):
    code = main(["check", str(tmp_path), "--json", *extra])
    cap = capsys.readouterr()
    return code, json.loads(cap.out), cap.err


def _axis(tmp_path, capsys, *extra):
    code, payload, err = _run(tmp_path, capsys, "--forgejo", FORGE, "--own-repo", SLUG, *extra)
    return code, payload["self_web_link"], err


def test_branch_link_is_flagged_with_line_path_and_relative(tmp_path, capsys):
    _w(tmp_path / "docs" / "x.md", "# x\n")
    _w(tmp_path / "docs" / "sub" / "a.md", f"intro\n\n[x]({BASE}/src/branch/main/docs/x.md)\n")
    code, axis, _ = _axis(tmp_path, capsys)
    assert code == 0 and axis["count"] == 1
    f = axis["findings"][0]
    assert f["kind"] == "self_web_link"
    assert f["line"] == 3 and f["branch"] == "main" and f["path"] == "docs/x.md"
    assert f["href"] == f"{BASE}/src/branch/main/docs/x.md"
    assert f["relative"] == "../x.md"
    assert f["file"].endswith("a.md") and f["detail"]


def test_raw_branch_link_and_fragment(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/raw/branch/main/x.md#sec)\n")
    _, axis, _ = _axis(tmp_path, capsys)
    assert axis["count"] == 1 and axis["findings"][0]["relative"] == "x.md#sec"


def test_percent_encoded_path_is_decoded(tmp_path, capsys):
    _w(tmp_path / "T10+0200_x" / "README.md", "# r\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/T10%2B0200_x/README.md)\n")
    _, axis, _ = _axis(tmp_path, capsys)
    f = axis["findings"][0]
    assert f["path"] == "T10+0200_x/README.md"
    assert f["relative"] == "T10+0200_x/README.md"


def test_commit_and_tag_refs_are_exempt(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[a]({BASE}/src/commit/abc1234/x.md)\n[b]({BASE}/src/tag/v1/x.md)\n")
    _, axis, _ = _axis(tmp_path, capsys)
    assert axis["count"] == 0


def test_other_repo_and_other_host_are_not_flagged(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[a]({FORGE}/owner/other/src/branch/main/x.md)\n"
                          "[b](https://github.com/owner/repo/blob/main/x.md)\n")
    _, axis, _ = _axis(tmp_path, capsys)
    assert axis["count"] == 0


def test_exempt_marker(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md) <!-- darnlink-own-exempt -->\n")
    _, axis, _ = _axis(tmp_path, capsys)
    assert axis["count"] == 0


def test_code_block_and_ignore_block_are_ignored(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    link = f"[x]({BASE}/src/branch/main/x.md)"
    _w(tmp_path / "a.md", f"```\n{link}\n```\n\n`{link}`\n\n<!-- gen-start -->\n{link}\n<!-- gen-end -->\n")
    _, axis, _ = _axis(tmp_path, capsys, "--ignore-block", "gen")
    assert axis["count"] == 0


def test_own_repo_is_case_insensitive(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({FORGE}/Owner/REPO/src/branch/main/x.md)\n")
    code, payload, _ = _run(tmp_path, capsys, "--forgejo", FORGE, "--own-repo", "OWNER/repo")
    assert payload["self_web_link"]["count"] == 1


def test_inert_without_identity_says_so_on_stderr(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    code, payload, err = _run(tmp_path, capsys, "--forgejo", FORGE)
    assert code == 0 and payload["self_web_link"]["count"] == 0
    assert "self-web-link axis is INERT" in err


def test_identity_from_git_remote(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=GIT_ENV)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin",
                    "ssh://git@forge.example:2222/owner/repo.git"], check=True, env=GIT_ENV)
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    _, payload, err = _run(tmp_path, capsys, "--forgejo", FORGE)
    assert payload["self_web_link"]["count"] == 1 and "INERT" not in err


def test_subdirectory_scan_relativises_from_the_repo_root(tmp_path, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=GIT_ENV)
    _w(tmp_path / "top.md", "# t\n")
    _w(tmp_path / "pkg" / "a.md", f"[x]({BASE}/src/branch/main/top.md)\n")
    code = main(["check", str(tmp_path / "pkg"), "--json", "--forgejo", FORGE, "--own-repo", SLUG])
    payload = json.loads(capsys.readouterr().out)
    assert payload["self_web_link"]["findings"][0]["relative"] == "../top.md"


def test_exit_code_is_unchanged(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    code_off, p_off, _ = _run(tmp_path, capsys)
    code_on, p_on, _ = _run(tmp_path, capsys, "--forgejo", FORGE, "--own-repo", SLUG)
    assert code_off == code_on == 0 == p_on["exit_code"]
    assert p_on["integrity"] == p_off["integrity"] and p_on["strict"] == p_off["strict"]


def test_key_present_with_zero_without_forgejo(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    _, payload, err = _run(tmp_path, capsys)
    assert payload["self_web_link"] == {"count": 0, "findings": []}
    assert "INERT" not in err


def test_missing_target_has_null_relative(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/gone.md)\n")
    _, axis, _ = _axis(tmp_path, capsys)
    assert axis["count"] == 1 and axis["findings"][0]["relative"] is None
    assert axis["findings"][0]["path"] == "gone.md"


def test_dotdot_escape_is_skipped(tmp_path, capsys):
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/../outside.md)\n"
                          f"[y]({BASE}/src/branch/main/%2e%2e/outside.md)\n")
    _, axis, _ = _axis(tmp_path, capsys)
    assert axis["count"] == 0


def test_only_scoping(tmp_path, capsys, monkeypatch):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    _w(tmp_path / "b.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    _, axis, _ = _axis(tmp_path, capsys, "--only", str(tmp_path / "a.md"))
    assert [Path(f["file"]).name for f in axis["findings"]] == ["a.md"]


def test_human_output_prints_one_line_per_finding(tmp_path, capsys):
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    code = main(["check", str(tmp_path), "--forgejo", FORGE, "--own-repo", SLUG])
    out = capsys.readouterr().out
    assert code == 0
    assert out.count("[self-web-link]") == 1 and "a.md:1:" in out and "-> x.md" in out


def test_own_repo_without_forgejo_is_a_usage_error(tmp_path, capsys):
    assert main(["check", str(tmp_path), "--own-repo", SLUG]) == 1


def test_identity_from_a_remote_not_named_origin(tmp_path, capsys):
    # Review of #72: identity used to come only through `origin`; a repo whose only remote is
    # `forgejo` was left INERT.
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, env=GIT_ENV)
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "forgejo",
                    "ssh://git@forge.example:2222/owner/repo.git"], check=True, env=GIT_ENV)
    _w(tmp_path / "x.md", "# x\n")
    _w(tmp_path / "a.md", f"[x]({BASE}/src/branch/main/x.md)\n")
    _, payload, err = _run(tmp_path, capsys, "--forgejo", FORGE)
    assert payload["self_web_link"]["count"] == 1 and "INERT" not in err


def test_branch_name_with_slash_is_split_by_known_branches(tmp_path, capsys):
    # Review of #72: `branch/feat/x/docs/t.md` read as branch `feat`, path `x/docs/t.md`.
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True, env=GIT_ENV)
    _w(tmp_path / "docs" / "t.md", "# t\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True, env=GIT_ENV)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.org",
                    "commit", "-q", "-m", "init"], check=True, env=GIT_ENV)
    subprocess.run(["git", "-C", str(tmp_path), "branch", "feat/x"], check=True, env=GIT_ENV)
    _w(tmp_path / "a.md", f"[t]({BASE}/src/branch/feat/x/docs/t.md)\n")
    _, axis, _ = _axis(tmp_path, capsys)
    (f,) = axis["findings"]
    assert (f["branch"], f["path"], f["relative"]) == ("feat/x", "docs/t.md", "docs/t.md")


# --- feature 029: each finding carries what `self-links` would do with it ---------------------------------------

def _repo_on_main(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True, env=GIT_ENV)
    _w(tmp_path / "docs" / "t.md", "# t\n")
    _w(tmp_path / "r.html", "<p>r</p>\n")


def _skips(tmp_path, capsys, *extra):
    _code, axis, _err = _axis(tmp_path, capsys, *extra)
    return {f["line"]: f["skip"] for f in axis["findings"]}


def test_skip_is_the_rewrite_decision(tmp_path, capsys):
    _repo_on_main(tmp_path)
    _w(tmp_path / "a.md", "\n".join([
        f"[1]({BASE}/src/branch/main/docs/t.md)",           # rewritable
        f"[2]({BASE}/src/branch/reports/docs/t.md)",        # another branch
        f"[3]({BASE}/raw/branch/main/r.html)",              # raw, no --include-raw
        f"[4]({BASE}/src/branch/main/gone.md)",             # missing target
        f"[5]({BASE}/src/branch/main/docs/t.md?display=source)",
    ]) + "\n")
    assert _skips(tmp_path, capsys) == {1: None, 2: "other-branch", 3: "raw-url", 4: "target-missing",
                                        5: "query-string"}


def test_skip_with_include_raw_and_branches(tmp_path, capsys):
    _repo_on_main(tmp_path)
    _w(tmp_path / "a.md", "\n".join([
        f"[1]({BASE}/raw/branch/main/r.html)",
        f"[2]({BASE}/raw/branch/main/r.html#row)",
        f"[3]({BASE}/src/branch/master/docs/t.md)",
    ]) + "\n")
    assert _skips(tmp_path, capsys, "--self-links-include-raw", "--self-links-branch", "main",
                  "--self-links-branch", "master") == {1: None, 2: "raw-fragment", 3: None}


def test_skip_does_not_change_count_or_exit_code(tmp_path, capsys):
    _repo_on_main(tmp_path)
    _w(tmp_path / "a.md", f"[1]({BASE}/src/branch/other/docs/t.md)\n")
    code, axis, _err = _axis(tmp_path, capsys)
    assert code == 0 and axis["count"] == 1 and axis["findings"][0]["skip"] == "other-branch"
