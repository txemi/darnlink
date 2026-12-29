"""Tests for the `recipes/darnlink-gate` bash recipe — the create-readme axis under mode=check and
the per-axis `create_readme_excludes` key (the two changes for repos with a big `mirrors/` tree).

The recipe shells out to `uvx --from <ref> darnlink …`. To run offline (and fast) we put a tiny `uvx`
SHIM on PATH that drops the `--from <ref> darnlink` prefix and execs the locally installed `darnlink`
console script instead (the same one CI installs via `uv pip install -e .`). No network, no version pin.
"""
import json
import re
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

RECIPE = Path(__file__).resolve().parent.parent / "recipes" / "darnlink-gate"

U = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _darnlink_bin() -> str | None:
    return shutil.which("darnlink") or (
        str(Path(sys.executable).parent / "darnlink")
        if (Path(sys.executable).parent / "darnlink").exists()
        else None
    )


pytestmark = pytest.mark.skipif(
    sys.platform.startswith("win")
    or os.name == "nt"
    or shutil.which("bash") is None
    or _darnlink_bin() is None
    or shutil.which("git") is None,
    # The recipe under test is the POSIX `recipes/darnlink-gate` bash script; Windows ships the separate
    # `darnlink-gate.ps1`, which these tests do not exercise.
    reason="recipe gate tests need a POSIX shell (bash) + git + the installed darnlink console script",
)

# env keys that would otherwise leak an outer CI/user config into the recipe under test
_LEAKY_ENV = (
    "DARNLINK_REF", "DARNLINK_GATE_MODE", "DARNLINK_GATE_SCOPE", "DARNLINK_GATE_FAIL_CLOSED",
    "DARNLINK_GATE_WEB", "DARNLINK_GATE_CREATE_README", "DARNLINK_GATE_TOKEN_FILE",
    "DARNLINK_GATE_DANGLING", "DARNLINK_GATE_DANGLING_MAX", "DARNLINK_GATE_SELF_LINKS",
    "DARNLINK_GATE_SELF_LINKS_SCOPE", "DARNLINK_GATE_SELF_LINKS_INCLUDE_RAW",
    "DARNLINK_GATE_OWN_WEB_FROM_ORIGIN", "DARNLINK_GATE_OWN_WEB_MAX", "DARNLINK_GATE_OWN_WEB_VERIFIABLE",
    "DARNLINK_GATE_INCLUDE_MERMAID", "DARNLINK_GATE_REPORT", "DARNLINK_GATE_ROOT",
    # The hand-off to the pinned recipe (test_recipe_handoff.py): none of these may reach a test here.
    "DARNLINK_GATE_HANDOFF_DONE", "DARNLINK_GATE_RECIPE_BASE", "DARNLINK_GATE_CACHE",
    "DARNLINK_GATE_SYSTEM_CACHE", "DARNLINK_GATE_PS1_SHA256",
    # ⚠️ And git's own. `git` exports these to every hook it runs, so when this suite is executed
    # FROM the repo's pre-commit hook (`tools/check.sh`), an un-scrubbed `git` in a test inherits
    # GIT_DIR from the outer repo while using the sandbox as its work tree. That combination is not
    # a failing test — it is a `git add -A` against the wrong repository. It committed "delete
    # every tracked file" into a real branch here on 2026-08-09 before this scrubbing existed.
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_INDEX_VERSION",
    "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
)


def _clean_env() -> dict:
    """The ambient environment minus anything that would point a subprocess at the outer repo."""
    return {k: v for k, v in os.environ.items() if k not in _LEAKY_ENV}


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git INSIDE `repo`, never inheriting the caller's git environment (see _LEAKY_ENV)."""
    return subprocess.run(["git", *args], cwd=repo, env=_clean_env(), check=check,
                          capture_output=True, text=True)


@pytest.fixture
def sandbox(tmp_path):
    """A git-init'd repo dir + a `run(config)` helper that writes darnlink-gate.json and runs the recipe."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")

    bindir = tmp_path / "shimbin"
    bindir.mkdir()
    shim = bindir / "uvx"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'args=("$@")\n'
        '[ "${args[0]:-}" = "--from" ] && args=("${args[@]:2}")\n'   # drop `--from <ref>`
        '[ "${args[0]:-}" = "darnlink" ] && args=("${args[@]:1}")\n'  # drop the tool name
        # Record the argv when asked. A WIRING test cannot assert on the verdict: without a token the
        # destination is unverifiable and the gate exits 0 whether or not the flag was passed — which
        # is exactly how a dropped `--own` survived mutation until this existed.
        '[ -n "${DARNLINK_ARGV_LOG:-}" ] && printf \'%s\\n\' "$*" >> "$DARNLINK_ARGV_LOG"\n'
        'exec "${DARNLINK_BIN:-darnlink}" "${args[@]}"\n'
    )
    shim.chmod(0o755)

    def run(config: dict, argv_log: Path | None = None, uvx_dir: Path | None = None,
            extra_env: dict | None = None) -> subprocess.CompletedProcess:
        (repo / "darnlink-gate.json").write_text(json.dumps(config))
        env = _clean_env()
        if argv_log is not None:
            env["DARNLINK_ARGV_LOG"] = str(argv_log)
        if extra_env:
            env.update(extra_env)
        env["PATH"] = f"{uvx_dir or bindir}{os.pathsep}" + env.get("PATH", "")
        env["DARNLINK_BIN"] = _darnlink_bin()
        return subprocess.run(
            ["bash", str(RECIPE)], cwd=repo, env=env, capture_output=True, text=True
        )

    return repo, run


def _dir_link_without_readme(repo: Path) -> None:
    """A note with a plain link to a folder that has NO README (so no uuid to anchor the dir-link to)."""
    (repo / "docs").mkdir()
    (repo / "docs" / "page.md").write_text("# page\n")
    (repo / "A.md").write_text("# A\nSee [the docs](docs/) for more.\n")


def _robustifiable_link_inside(repo: Path, folder: str) -> None:
    """A plain link (inside `folder`) to a target that already carries a uuid → a strict/robustify offender."""
    (repo / "T.md").write_text(f"---\nuuid: {U}\n---\n# T\n")
    (repo / folder / "inner.md").write_text("# inner\nsee [t](../T.md) plain\n")


# --- (a) create_readme now works under mode=check, not only mode=max --------------------------------

def test_check_alone_ignores_a_dirlink_to_a_folder_without_readme(sandbox):
    """Baseline: `mode=check` (integrity + strict) does NOT flag a dir-link to a README-less folder."""
    repo, run = sandbox
    _dir_link_without_readme(repo)
    r = run({"ref": "x", "mode": "check"})
    assert r.returncode == 0, r.stderr


def test_check_plus_create_readme_fails_on_missing_readme(sandbox):
    """The change: with create_readme=true, that same dir-link fails the gate UNDER mode=check."""
    repo, run = sandbox
    _dir_link_without_readme(repo)
    r = run({"ref": "x", "mode": "check", "create_readme": True})
    assert r.returncode != 0, "create_readme under check must fail on a README-less dir-link"
    assert "create-readme" in r.stderr.lower()


# --- (b) create_readme_excludes applies to the create-readme pass ONLY ------------------------------

def test_create_readme_excludes_suppresses_the_axis(sandbox):
    """Excluding the folder from the create-readme pass makes the gate green again."""
    repo, run = sandbox
    _dir_link_without_readme(repo)
    r = run({"ref": "x", "mode": "check", "create_readme": True, "create_readme_excludes": ["docs"]})
    assert r.returncode == 0, r.stderr
    assert "[create-readme]" not in r.stderr


def test_create_readme_excludes_do_not_disable_robustify_over_that_folder(sandbox):
    """create_readme_excludes must bite ONLY the create-readme axis — integrity/robustify must still
    validate links that live inside the excluded folder (a mirror still gets its inbound links checked)."""
    repo, run = sandbox
    _dir_link_without_readme(repo)
    _robustifiable_link_inside(repo, "docs")
    r = run({"ref": "x", "mode": "check", "create_readme": True, "create_readme_excludes": ["docs"]})
    assert r.returncode == 3, f"strict/robustify should still fire inside the excluded dir; got {r.returncode}\n{r.stdout}\n{r.stderr}"
    assert "[create-readme]" not in r.stderr  # the create-readme axis itself is suppressed for docs


# --- (b-bis) the WEB pass must not swallow the axes that come after it ------------------------------

def test_web_pass_does_not_skip_the_create_readme_axis(sandbox):
    """REGRESSION. The web pass used to end in a bare `exit "$rc"`, which left the script before the
    create-readme axis further down. In a repo with `mode=max` + `web: true` + `create_readme_excludes`
    the axis therefore NEVER RAN: the config said it was on, the gate said exit 0, and a directory link
    to a folder with no README sailed through. Measured on two consuming repos before the fix — same
    tree, same config, `web` on → 0, `web` off → 1.

    Offline-safe: the sandbox has no GitHub links, so `web-check --online` returns 0 without touching
    the network. What is under test is the FALL-THROUGH, not the web check itself.
    """
    repo, run = sandbox
    _dir_link_without_readme(repo)
    cfg = {"ref": "x", "mode": "max", "web": True,
           "create_readme": True, "create_readme_excludes": ["nothing-to-exclude"]}
    r = run(cfg)
    assert r.returncode != 0, (
        "with web on, the create-readme axis must still run and fail; "
        f"got {r.returncode}\n{r.stdout}\n{r.stderr}"
    )
    assert "no README" in r.stderr, r.stderr


def test_web_pass_verdict_survives_the_later_axes(sandbox):
    """The other half of the same change: falling through must not DOWNGRADE a web failure. A later
    axis that finds nothing must leave the web verdict intact (the axes only ever raise rc from 0)."""
    repo, run = sandbox
    (repo / "A.md").write_text("# A\nnothing to see\n")
    r = run({"ref": "x", "mode": "max", "web": True, "create_readme": True,
             "create_readme_excludes": ["nothing-to-exclude"]})
    assert r.returncode == 0, f"clean tree must stay green\n{r.stdout}\n{r.stderr}"


def test_a_127_during_the_web_pass_still_bails(tmp_path):
    """The ceiling of RC_IS_FINAL. web-check's codes are 0..4 and none means "unreachable", so a 4 is a
    final verdict — but a code ABOVE the contract (127 = tool missing, 126 = permissions) is not a verdict
    about the repo at all, and must still go through bail(): fail-open SKIPS, fail-closed exits 4.

    Caught by Copilot on PR #45: the first draft skipped the heuristic whenever RC_IS_FINAL was set, so a
    machine without `uv` would have got a hard 127 out of a gate that promises to fail open.

    The shim answers normally for every pass and dies with 127 only for `web-check`, which is exactly the
    narrow window: the core passed, then the tool became unreachable.
    """
    repo = tmp_path / "repo"; repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "A.md").write_text("# A\n")
    bindir = tmp_path / "shimbin"; bindir.mkdir()
    shim = bindir / "uvx"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'args=("$@")\n'
        '[ "${args[0]:-}" = "--from" ] && args=("${args[@]:2}")\n'
        '[ "${args[0]:-}" = "darnlink" ] && args=("${args[@]:1}")\n'
        '[ "${args[0]:-}" = "web-check" ] && { echo "boom" >&2; exit 127; }\n'
        'exec "${DARNLINK_BIN:-darnlink}" "${args[@]}"\n'
    )
    shim.chmod(0o755)
    (repo / "darnlink-gate.json").write_text(json.dumps(
        {"ref": "x", "mode": "max", "web": True, "create_readme": True,
         "create_readme_excludes": ["nothing-to-exclude"]}))
    env = _clean_env(); env["PATH"] = f"{bindir}{os.pathsep}" + env.get("PATH", "")
    env["DARNLINK_BIN"] = _darnlink_bin()

    r = subprocess.run(["bash", str(RECIPE)], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 0, f"fail-open must SKIP on an unreachable tool, not surface 127\n{r.stderr}"
    assert "SKIP" in r.stderr or "unreachable" in r.stderr, r.stderr

    env["DARNLINK_GATE_FAIL_CLOSED"] = "1"
    r2 = subprocess.run(["bash", str(RECIPE)], cwd=repo, env=env, capture_output=True, text=True)
    assert r2.returncode == 4, f"fail-closed must exit 4 (could-not-gate), got {r2.returncode}\n{r2.stderr}"


# --- (c) backward compatibility: mode=max without the new key is unchanged --------------------------

def test_backward_compat_max_without_create_readme_is_green(sandbox):
    """mode=max with create_readme OFF: a README-less dir-link is not a create-readme offender."""
    repo, run = sandbox
    _dir_link_without_readme(repo)
    assert run({"ref": "x", "mode": "max"}).returncode == 0


def test_backward_compat_max_with_folded_create_readme_still_fails(sandbox):
    """mode=max + create_readme (NO create_readme_excludes) keeps the legacy FOLDED behavior: the
    create-readme flag rides inside the max robustify pass and the README-less dir-link fails the gate,
    exactly as before this change."""
    repo, run = sandbox
    _dir_link_without_readme(repo)
    r = run({"ref": "x", "mode": "max", "create_readme": True})
    assert r.returncode != 0, "max + create_readme must still fail on a README-less dir-link"


# --- an unavailable create-readme axis must never mask a failing core gate --------------------------

def test_unavailable_create_readme_axis_does_not_mask_a_failing_core(tmp_path):
    """The OPTIONAL create-readme pass needs python3 to filter its JSON by kind. If python3 is missing,
    the pass can't run — but that must NOT turn an ALREADY-failing core gate (integrity/strict) green.
    We simulate python3-missing with a minimal PATH and assert the core strict failure (exit 3) survives."""
    needed = {}
    for t in ("bash", "git", "mktemp", "rm", "tr", "env"):
        p = shutil.which(t)
        if p is None:
            pytest.skip(f"need {t} for this test")
        needed[t] = p
    # `realpath`/`dirname` are needed by neither the recipe nor this test: they are needed by the
    # `darnlink` binary the test injects. Built by `uv run`, that binary is a Python-shebang script
    # and needs neither; built by `uvx`, it is a /bin/sh wrapper whose first lines call both. Omit
    # them and the wrapper dies with 127, the recipe takes its designed "can't run darnlink -> SKIP"
    # path, and this test fails claiming the GATE returned 0 when the FIXTURE never ran it. That
    # matters more here than it would elsewhere: `uvx` is how the tool is actually consumed, so a
    # fixture that only works under `uv run` is blind in the mode that ships.
    #
    # BEST-EFFORT ON PURPOSE, unlike the six above: a host missing them can still run this test
    # whenever its injected binary does not need them, so requiring them would trade a real failure
    # for a silent skip -- and losing coverage quietly is the failure mode this whole file exists to
    # prevent. If they are missing AND the binary needs them, the probe below says so out loud.
    for t in ("realpath", "dirname"):
        p = shutil.which(t)
        if p is not None:
            needed[t] = p
    dbin = _darnlink_bin()

    repo = tmp_path / "repo"
    repo.mkdir()
    # `env=_clean_env()`, like every other git call here: run from the repo's own pre-commit hook,
    # an inherited GIT_DIR would make this init/operate on the OUTER repository. The absolute path
    # is kept because this test deliberately builds a minimal PATH later.
    subprocess.run([needed["git"], "init", "-q"], cwd=repo, env=_clean_env(), check=True)
    # a plain link to a uuid'd target → a strict/robustify offender → the core `check` exits 3
    (repo / "T.md").write_text(f"---\nuuid: {U}\n---\n# T\n")
    (repo / "A.md").write_text("# A\n[t](T.md) plain\n")
    (repo / "darnlink-gate.json").write_text("{}")

    bindir = tmp_path / "nopybin"  # a PATH with the recipe's tools but NO python3
    bindir.mkdir()
    for t, p in needed.items():
        os.symlink(p, bindir / t)
    shim = bindir / "uvx"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        'args=("$@")\n'
        '[ "${args[0]:-}" = "--from" ] && args=("${args[@]:2}")\n'
        '[ "${args[0]:-}" = "darnlink" ] && args=("${args[@]:1}")\n'
        'exec "${DARNLINK_BIN:-darnlink}" "${args[@]}"\n'
    )
    shim.chmod(0o755)

    env = _clean_env()
    env["PATH"] = str(bindir)  # only the minimal bin → python3 is unreachable
    env["DARNLINK_BIN"] = dbin
    env["DARNLINK_GATE_MODE"] = "check"
    # With a darnlink-gate.json present and no interpreter to read it, the recipe refuses to guess the
    # pinned ref (it would silently be the old default); CI declares it through the env instead.
    env["DARNLINK_REF"] = "git+https://example.invalid/darnlink@unused-the-shim-ignores-it"
    env["DARNLINK_GATE_CREATE_README"] = "1"  # request the axis via env (no python3 to read the json)
    # sanity: python3 really is unreachable through this PATH
    assert subprocess.run([needed["bash"], "-c", "command -v python3"], env=env,
                          capture_output=True).returncode != 0
    # sanity, the other half: the injected binary must still RUN through this PATH. The premise
    # above was asserted from the start and this one was not, which is why an environment shift
    # surfaced as "the gate returned 0" -- a claim about the product -- instead of "my fixture is
    # broken". A test may narrow the world it runs in; it must not lie about which half gave way.
    # `--help` and not `--version`: darnlink has no `--version`, and a probe that fails for its
    # OWN reason would be the very confusion this assert exists to remove.
    probe = subprocess.run([dbin, "--help"], env=env, capture_output=True, text=True)
    assert probe.returncode == 0, (
        f"the injected darnlink cannot run under this minimal PATH, so the gate below would be "
        f"skipped rather than exercised:\n{probe.stderr}")

    r = subprocess.run([needed["bash"], str(RECIPE)], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == 3, (
        f"core strict failure must survive an unavailable create-readme axis; got {r.returncode}\n"
        f"STDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}"
    )


# --- the config must be READ, or the gate must say it could not ----------------------------------
#
# Found on a Windows CI agent: a venv there ships `python.exe` and no `python3`, so every read_cfg fell
# back to its default in silence and the gate ran darnlink v0.7.0 -- which predates directory links --
# reporting every correct directory link in the tree as a repair. Linux, same tree, same pin: clean.

_PINNED = "git+https://example.invalid/darnlink@pinned-by-the-config"


def _minimal_path(tmp_path: Path, with_python: bool) -> tuple[Path, dict]:
    """A PATH with the recipe's tools, NO python3, and (optionally) a `python` that is a Python 3.
    Its `uvx` records the --from ref it is asked for, then runs the injected darnlink."""
    needed = {}
    for tool in ("bash", "git", "mktemp", "rm", "tr", "env"):
        found = shutil.which(tool)
        if found is None:
            pytest.skip(f"need {tool} for this test")
        needed[tool] = found
    for tool in ("realpath", "dirname"):          # best effort, see the test above
        found = shutil.which(tool)
        if found is not None:
            needed[tool] = found
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for tool, found in needed.items():
        os.symlink(found, bindir / tool)
    if with_python:
        os.symlink(sys.executable, bindir / "python")
    shim = bindir / "uvx"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        '[ "${1:-}" = "--from" ] && printf \'%s\\n\' "$2" >> "$REF_LOG"\n'
        'args=("$@")\n'
        '[ "${args[0]:-}" = "--from" ] && args=("${args[@]:2}")\n'
        '[ "${args[0]:-}" = "darnlink" ] && args=("${args[@]:1}")\n'
        'exec "${DARNLINK_BIN:-darnlink}" "${args[@]}"\n'
    )
    shim.chmod(0o755)
    return bindir, needed


def _repo_with_pinned_config(tmp_path: Path, git: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run([git, "init", "-q"], cwd=repo, env=_clean_env(), check=True)
    (repo / "T.md").write_text(f"---\nuuid: {U}\n---\n# T\n")
    (repo / "darnlink-gate.json").write_text(json.dumps({"ref": _PINNED, "mode": "check"}))
    return repo


def test_without_python3_the_recipe_reads_its_config_through_python(tmp_path):
    bindir, needed = _minimal_path(tmp_path, with_python=True)
    repo = _repo_with_pinned_config(tmp_path, needed["git"])
    env = _clean_env()
    env["PATH"] = str(bindir)
    env["DARNLINK_BIN"] = _darnlink_bin()
    env["REF_LOG"] = str(tmp_path / "refs.log")
    assert subprocess.run([needed["bash"], "-c", "command -v python3"], env=env,
                          capture_output=True).returncode != 0, "python3 must be unreachable here"
    r = subprocess.run([needed["bash"], str(RECIPE)], cwd=repo, env=env, capture_output=True, text=True)
    asked = (tmp_path / "refs.log").read_text().split() if (tmp_path / "refs.log").exists() else []
    assert asked and set(asked) == {_PINNED}, (
        f"the recipe must run the ref pinned in darnlink-gate.json, read through `python`; it asked "
        f"uvx for {asked}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")


@pytest.mark.parametrize("fail_closed, expected_rc", [("", 0), ("1", 4)])
def test_without_any_python_a_config_file_is_a_cant_gate_not_the_default_ref(tmp_path, fail_closed, expected_rc):
    bindir, needed = _minimal_path(tmp_path, with_python=False)
    repo = _repo_with_pinned_config(tmp_path, needed["git"])
    env = _clean_env()
    env["PATH"] = str(bindir)
    env["DARNLINK_BIN"] = _darnlink_bin()
    env["REF_LOG"] = str(tmp_path / "refs.log")
    env["DARNLINK_GATE_FAIL_CLOSED"] = fail_closed
    r = subprocess.run([needed["bash"], str(RECIPE)], cwd=repo, env=env, capture_output=True, text=True)
    assert r.returncode == expected_rc and "no python3 or python" in r.stderr, (
        f"rc={r.returncode}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")
    assert not (tmp_path / "refs.log").exists(), "darnlink must not run with a ref nobody pinned"


# --- (c) the dangling axis (015) and its added-lines ratchet ----------------------------------------
#
# The rung that makes this adoptable. Every consumer already carries years of dangling links, so an
# axis that gates the whole repo on day one would be bypassed, not fixed. `added-lines` judges only
# what the commit ADDS: old debt never blocks, new debt cannot enter.

def _commit(repo: Path, msg: str) -> None:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", msg)


def _repo_with_old_debt(repo: Path) -> None:
    """A committed file that already contains a link to a path that never existed."""
    (repo / "doc.md").write_text(f"---\nuuid: {U}\n---\n\n# doc\n\n[old debt](gone.md)\n")
    _commit(repo, "base")


def test_dangling_is_off_by_default(sandbox):
    """The ratchet rule: upgrading the pin must not change any verdict for a repo that did not opt in.

    `check` still states the count on one line — a repo should learn it has dead links — but it must
    not enumerate them (a consumer measured at 2,526 would drown its real findings) and it must not
    move the exit code.
    """
    repo, run = sandbox
    _repo_with_old_debt(repo)

    r = run({})   # no `dangling` key at all
    out = r.stdout + r.stderr

    assert r.returncode == 0
    assert "gone.md" not in out          # not enumerated
    assert "does not affect the exit code" in out   # but not hidden either


def test_added_lines_lets_old_debt_through(sandbox):
    """Touching a file that carries old danglers must not block the commit."""
    repo, run = sandbox
    _repo_with_old_debt(repo)
    (repo / "doc.md").write_text((repo / "doc.md").read_text() + "\nan added line with no links\n")
    _git(repo, "add", "doc.md")

    r = run({"dangling": "added-lines", "scope": "staged"})

    assert r.returncode == 0, r.stdout + r.stderr


def test_added_lines_blocks_a_newly_added_dead_link(sandbox):
    """The other half: what the commit introduces is judged, and named with its line."""
    repo, run = sandbox
    _repo_with_old_debt(repo)
    (repo / "doc.md").write_text((repo / "doc.md").read_text() + "\n[brand new](never_existed.md)\n")
    _git(repo, "add", "doc.md")

    r = run({"dangling": "added-lines", "scope": "staged"})

    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "never_existed.md" in out
    assert "gone.md" not in out          # the old debt is still none of this commit's business


def test_warn_reports_without_failing(sandbox):
    """The honest way to see the backlog before gating it."""
    repo, run = sandbox
    _repo_with_old_debt(repo)
    (repo / "doc.md").write_text((repo / "doc.md").read_text() + "\n[brand new](never_existed.md)\n")
    _git(repo, "add", "doc.md")

    r = run({"dangling": "warn", "scope": "staged"})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "never_existed.md" in (r.stdout + r.stderr)


def test_repo_scope_fails_on_any_dangling_link(sandbox):
    """The wall, for a repo already at zero."""
    repo, run = sandbox
    _repo_with_old_debt(repo)

    r = run({"dangling": "repo"})

    assert r.returncode != 0
    assert "gone.md" in (r.stdout + r.stderr)


# --- (c-bis) `dangling_max`: the budget that makes `repo` adoptable before you reach zero ----------
#
# Without it there is no rung between `added-lines` and `repo`, and `added-lines` needs a staged diff
# — so a repo carrying old debt has NO server-side dangling wall at all until the day it hits exactly
# zero. The budget buys the wall today and ratchets down with each cleanup.

def _repo_with_n_danglers(repo: Path, n: int) -> None:
    """A committed file carrying exactly `n` links to paths that never existed."""
    body = "".join(f"[d{i}](gone{i}.md)\n\n" for i in range(n))
    (repo / "doc.md").write_text(f"---\nuuid: {U}\n---\n\n# doc\n\n{body}")
    _commit(repo, "base")


def test_budget_defaults_to_zero_so_an_upgrade_changes_no_verdict(sandbox):
    """No `dangling_max` key must behave exactly as before: `repo` fails on any finding."""
    repo, run = sandbox
    _repo_with_n_danglers(repo, 2)

    r = run({"dangling": "repo"})

    assert r.returncode != 0
    # and it must not start talking about a budget nobody set. Match the phrases, not the bare word:
    # the sandbox path carries this test's name, so "budget" appears in every line of output.
    out = r.stdout + r.stderr
    assert "the budget" not in out
    assert "dangling_max" not in out


def test_count_over_the_budget_still_fails_and_names_the_budget(sandbox):
    repo, run = sandbox
    _repo_with_n_danglers(repo, 2)

    r = run({"dangling": "repo", "dangling_max": 1})

    assert r.returncode != 0
    assert "over the budget of 1" in (r.stdout + r.stderr)


def test_count_at_the_budget_passes(sandbox):
    """The whole point: a repo with known debt gets a real wall at its current number."""
    repo, run = sandbox
    _repo_with_n_danglers(repo, 2)

    r = run({"dangling": "repo", "dangling_max": 2})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "exactly at the budget" in (r.stdout + r.stderr)


def test_coming_in_under_budget_asks_for_the_budget_to_be_lowered(sandbox):
    """A budget that is never lowered is an allowance. Nothing else would notice it went stale, so
    the gate has to say it here — in front of whoever just did the cleanup."""
    repo, run = sandbox
    _repo_with_n_danglers(repo, 2)

    r = run({"dangling": "repo", "dangling_max": 5})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "lower dangling_max to 2" in (r.stdout + r.stderr)


def test_reaching_zero_with_a_budget_still_asks_for_it_to_be_dropped(sandbox):
    """The milestone case, and the one that is easiest to get wrong.

    If the reminder lives inside `there are findings`, the gate goes SILENT exactly when the last
    dangler dies — the one moment the stale budget is both visible and free to remove. A ratchet
    whose reminder disappears on success is not a ratchet, it is an allowance with a grace period.
    """
    repo, run = sandbox
    _repo_with_n_danglers(repo, 0)   # a clean repo: the cleanup finished

    r = run({"dangling": "repo", "dangling_max": 5})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "drop dangling_max" in (r.stdout + r.stderr)


def test_a_clean_repo_without_a_budget_says_nothing(sandbox):
    """The mirror of the above: no budget set, nothing to nag about."""
    repo, run = sandbox
    _repo_with_n_danglers(repo, 0)

    r = run({"dangling": "repo"})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "dangling_max" not in (r.stdout + r.stderr)


def test_a_junk_budget_is_treated_as_zero_not_as_infinite(sandbox):
    """A typo must never silently WIDEN an allowance — it fails closed, and says why."""
    repo, run = sandbox
    _repo_with_n_danglers(repo, 2)

    r = run({"dangling": "repo", "dangling_max": "muchos"})

    assert r.returncode != 0
    assert "not a non-negative integer" in (r.stdout + r.stderr)


def test_budget_does_not_leak_into_the_warn_rung(sandbox):
    """Only `repo` has a wall, so a budget there must not turn `warn` into something that fails."""
    repo, run = sandbox
    _repo_with_n_danglers(repo, 2)

    r = run({"dangling": "warn", "dangling_max": 1})

    assert r.returncode == 0, r.stdout + r.stderr


def test_staged_scope_survives_a_payload_bigger_than_one_env_var(sandbox):
    """Regression: the payload must not travel through the environment.

    Linux caps a SINGLE env var (or argv entry) at MAX_ARG_STRLEN = 32 pages = 128 KiB — a per-string
    limit, separate from the ~2 MB ARG_MAX total. Exceeding it makes the next `exec` fail with E2BIG,
    so the gate does not report a finding, it *crashes*: `sed: Argument list too long`, exit 126. A
    gate that cannot run gates nothing.

    A whole-repo `check --json` on a real consumer measured ~200 KB. This builds a comparable payload
    from a single file so the test stays fast.
    """
    repo, run = sandbox
    links = "\n".join(f"[dead {i}](missing_target_with_a_deliberately_long_name_{i}.md)"
                      for i in range(1200))
    (repo / "big.md").write_text(f"---\nuuid: {U}\n---\n\n{links}\n")
    _commit(repo, "base")
    (repo / "big.md").write_text((repo / "big.md").read_text() + "\ntail line\n")
    _git(repo, "add", "big.md")

    # Assert the PRECONDITION, or this stops being a regression test the day the payload shrinks
    # (a shorter `detail`, a leaner JSON shape) and silently starts passing for the wrong reason.
    limit = os.sysconf("SC_PAGESIZE") * 32          # MAX_ARG_STRLEN, in bytes
    payload = subprocess.run([_darnlink_bin(), "check", str(repo), "--json"],
                             capture_output=True, text=True, env=_clean_env()).stdout
    assert len(payload) > limit, (
        f"scenario no longer reproduces the bug: payload is {len(payload)} B, "
        f"under the {limit} B per-string limit. Make it bigger or delete this test."
    )

    r = run({"dangling": "added-lines", "scope": "staged"})
    out = r.stdout + r.stderr

    assert "Argument list too long" not in out, out[:400]
    assert r.returncode == 0, out[:400]   # the added line carries no link → nothing to gate on


# --- self_links: the gate knob (025) for the self_web_link axis (024) ---------------------------------

_SELF_CFG = {"forgejo_web": ["https://forge.example"], "own_repo": "o/r"}
_SELF_URL = "https://forge.example/o/r/src/branch/main/T.md"


def _repo_with_old_self_link(repo: Path) -> None:
    (repo / "T.md").write_text("# T\n")
    (repo / "doc.md").write_text(f"# doc\n\n[old]({_SELF_URL})\n")
    _commit(repo, "base")


def test_self_links_is_off_by_default_and_asks_for_nothing(sandbox, tmp_path):
    repo, run = sandbox
    _repo_with_old_self_link(repo)
    log = tmp_path / "argv.log"

    r = run(dict(_SELF_CFG), argv_log=log)

    assert r.returncode == 0, r.stdout + r.stderr
    assert "self-link" not in r.stdout + r.stderr
    assert "--forgejo" not in log.read_text() and "--own-repo" not in log.read_text()


def test_self_links_repo_fails_and_names_the_relative_link(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)

    r = run({**_SELF_CFG, "self_links": "repo"})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "[self-link] " in r.stderr and "-> use T.md" in r.stderr


def test_self_links_warn_never_fails(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)

    r = run({**_SELF_CFG, "self_links": "warn"})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "[self-link] " in r.stderr


def test_self_links_added_lines_judges_only_what_the_commit_adds(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)
    (repo / "doc.md").write_text((repo / "doc.md").read_text() + "\nan added line with no links\n")
    _git(repo, "add", "doc.md")
    cfg = {**_SELF_CFG, "self_links": "added-lines", "scope": "staged"}
    assert run(cfg).returncode == 0

    (repo / "doc.md").write_text((repo / "doc.md").read_text() + f"\n[new]({_SELF_URL}#sec)\n")
    _git(repo, "add", "doc.md")
    r = run(cfg)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "-> use T.md#sec" in r.stdout


def test_self_links_without_forgejo_web_warns_and_is_off(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)

    r = run({"self_links": "repo", "own_repo": "o/r"})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "self_links needs forgejo_web" in r.stderr


def test_self_links_unknown_value_warns_and_is_off(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)

    r = run({**_SELF_CFG, "self_links": "sometimes"})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "unknown self_links=sometimes" in r.stderr


# --- self_links_scope (029): count only what `self-links` would rewrite -----------------------------------

_OTHER_BRANCH_URL = "https://forge.example/o/r/raw/branch/reports/R.html"


def test_self_links_scope_rewritable_keeps_a_link_to_another_branch(sandbox):
    repo, run = sandbox
    (repo / "R.html").write_text("<p>r</p>\n")
    (repo / "doc.md").write_text(f"# doc\n\n[live]({_OTHER_BRANCH_URL})\n")
    _commit(repo, "base")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_scope": "rewritable", "self_links_include_raw": True,
             "self_links_branches": ["main"]})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "[self-link, kept: other-branch] " in r.stderr and f"doc.md:3: {_OTHER_BRANCH_URL}" in r.stderr
    assert "1 self web link(s) kept" in r.stderr


def test_self_links_scope_all_still_fails_on_it(sandbox):
    repo, run = sandbox
    (repo / "doc.md").write_text(f"# doc\n\n[live]({_OTHER_BRANCH_URL})\n")
    _commit(repo, "base")

    r = run({**_SELF_CFG, "self_links": "repo"})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "kept:" not in r.stderr


def test_self_links_scope_rewritable_added_lines(sandbox):
    repo, run = sandbox
    (repo / "R.html").write_text("<p>r</p>\n")
    _repo_with_old_self_link(repo)
    cfg = {**_SELF_CFG, "self_links": "added-lines", "scope": "staged", "self_links_scope": "rewritable",
           "self_links_include_raw": True, "self_links_branches": ["main"]}
    (repo / "doc.md").write_text((repo / "doc.md").read_text() + f"\n[live]({_OTHER_BRANCH_URL})\n")
    _git(repo, "add", "doc.md")
    r = run(cfg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[self-link, kept: other-branch]" in r.stdout
    assert "(staged): 1 self web link(s) kept" in r.stdout

    (repo / "doc.md").write_text((repo / "doc.md").read_text() + f"\n[new]({_SELF_URL})\n")
    _git(repo, "add", "doc.md")
    r = run(cfg)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "-> use T.md" in r.stdout


def test_self_links_scope_knobs_reach_check(sandbox, tmp_path):
    repo, run = sandbox
    _repo_with_old_self_link(repo)
    log = tmp_path / "argv.log"

    run({**_SELF_CFG, "self_links": "warn", "self_links_branches": ["main", "master"],
         "self_links_include_raw": True}, argv_log=log)

    argv = log.read_text()
    assert "--self-links-branch main" in argv and "--self-links-branch master" in argv
    assert "--self-links-include-raw" in argv


def test_self_links_include_raw_not_a_boolean_fails(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)

    r = run({**_SELF_CFG, "self_links": "warn", "self_links_include_raw": "enabled"})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "self_links_include_raw='enabled'" in r.stderr and "is not a boolean" in r.stderr


def test_self_links_scope_rewritable_without_branches_warns(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)

    r = run({**_SELF_CFG, "self_links": "warn", "self_links_scope": "rewritable"})

    assert "without self_links_branches" in r.stderr


def test_self_links_scope_unknown_value_warns_and_is_all(sandbox):
    repo, run = sandbox
    _repo_with_old_self_link(repo)

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_scope": "maybe"})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "unknown self_links_scope=maybe" in r.stderr


# --- own_web: the feature-016 keys (a list of owners, a boolean, and a budget) ---

def _owned_web_link_without_uuid(repo: Path) -> None:
    """A plain web link to a `.md` in a repo we will claim as ours, whose destination has no uuid.
    The gate never reaches the network in these tests: `web-check` is the shimmed local darnlink, and
    without a token a destination it cannot read is `web_unverifiable`, exit 0. What is exercised here
    is the WIRING — that the keys reach the CLI at all — not the classification, which lives in
    tests/test_own_repo_web_strictness.py."""
    (repo / "A.md").write_text(
        "# A\nsee [x](https://github.com/owned/repo/blob/main/a.md) plain\n")


def test_own_web_max_without_own_web_is_a_config_error_not_a_verdict(sandbox):
    """Feature 016 makes exit 1 reachable from CONFIGURATION. Reported as a red gate it would send
    someone hunting for broken links that do not exist; routed to `bail()` it would EXIT the script
    and skip every axis after it — the bug this pass already fixed once. It warns, drops the axis, and
    lets the rest of the gate speak."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web_max": 5})

    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert "CONFIG" in out and "did NOT run" in out


def test_a_junk_own_web_max_is_ignored_not_treated_as_infinite(sandbox):
    """Silently WIDENING an allowance is the one direction a config typo must not be able to go —
    the same rule `dangling_max` follows. Ignored, and said out loud."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web": ["owned"], "own_web_max": "muchos"})

    assert "not a non-negative integer" in (r.stdout + r.stderr)


def test_own_web_is_a_list_so_an_owner_called_origin_stays_expressible(sandbox):
    """`own_web_from_origin` is its own key rather than a sentinel inside the list, for the same
    reason the CLI has a flag instead of `--own auto`: an owner literally called `origin` must remain
    a legal input. Here it is passed as a plain owner and the gate accepts it."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web": ["origin", "owned"]})

    out = r.stdout + r.stderr
    assert "CONFIG error" not in out, out       # not rejected as a bad argument
    assert r.returncode == 0, out


def test_the_keys_do_nothing_when_the_web_axis_is_off(sandbox, tmp_path):
    """`own_web` rides on `web`. With the axis off the pass must not run at all — asserted on the
    INVOCATION, because the exit code cannot tell: a destination nobody can read is unverifiable and
    the gate exits 0 whether or not web-check ran."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    r = run({"mode": "max", "own_web": ["owned"], "own_web_max": 0}, argv_log=log)

    assert r.returncode == 0, r.stdout + r.stderr
    assert not [l for l in log.read_text().splitlines() if "web-check" in l], log.read_text()


def test_the_owner_keys_actually_reach_the_cli(sandbox, tmp_path):
    """The wiring itself, asserted on the INVOCATION rather than the verdict. Without a token the
    destination is unverifiable and the gate exits 0 whether or not the flags were passed, so a
    verdict-based test cannot tell — and did not: dropping the `--own` loop entirely left every other
    test in this file green."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True, "own_web": ["owned", "other"],
         "own_web_from_origin": True, "own_web_max": 3}, argv_log=log)

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web, log.read_text()
    assert "--own owned" in web[0] and "--own other" in web[0]
    assert "--own-from-origin" in web[0]
    assert "--own-max 3" in web[0]


# --- own_web_verifiable: feature 021 (an owned destination that cannot be read fails) ---

@pytest.mark.parametrize("value", [True, "yes", "ON", 1])
def test_own_web_verifiable_reaches_the_cli(sandbox, tmp_path, value):
    """Asserted on the INVOCATION, for the reason given above: the verdict cannot tell."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True, "own_web": ["owned"], "own_web_verifiable": value}, argv_log=log)

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web and "--own-verifiable" in web[0] and "--own owned" in web[0], web


@pytest.mark.parametrize("value", [False, "false", "off", 0])
def test_a_falsey_own_web_verifiable_does_not_pass_the_flag(sandbox, tmp_path, value):
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True, "own_web": ["owned"], "own_web_verifiable": value}, argv_log=log)

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web and "--own-verifiable" not in web[0], web


def test_own_web_verifiable_is_a_boolean_or_the_gate_stops(sandbox):
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web": ["owned"], "own_web_verifiable": "disabled"})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "own_web_verifiable='disabled'" in r.stderr


def test_own_web_verifiable_without_an_owner_says_so_and_is_read_as_config(sandbox):
    """Same shape as `own_web_max` without owners: web-check refuses it (exit 1), and the recipe
    reports configuration, not a verdict — plus a line naming the missing owner key."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web_verifiable": True})

    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert "own_web_verifiable is set but no owner is" in out
    assert "CONFIG" in out and "did NOT run" in out


def test_own_web_verifiable_where_the_pass_never_runs_says_so(sandbox):
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "check", "web": True, "own_web": ["owned"], "own_web_verifiable": True})

    assert "NOT being applied" in (r.stdout + r.stderr)


def test_absent_keys_leave_the_command_line_untouched(sandbox, tmp_path):
    """The rule every key in this recipe follows: not opting in changes nothing for you."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True}, argv_log=log)

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web and "--own" not in web[0], web


# --- forgejo_web: feature 018 (declared self-hosted Forgejo instances) ---

_FJ = "https://forge.example.test,http://forge.lan.example.test:3000"


def test_the_forgejo_key_reaches_the_cli_one_flag_per_instance(sandbox, tmp_path):
    """Asserted on the INVOCATION, for the reason given above: the verdict cannot tell."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True, "forgejo_web": [_FJ, "https://other.example.test"]},
        argv_log=log)

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web, log.read_text()
    assert f"--forgejo {_FJ}" in web[0] and "--forgejo https://other.example.test" in web[0]


def test_without_the_forgejo_key_the_command_line_is_untouched(sandbox, tmp_path):
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True}, argv_log=log)

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web and "--forgejo" not in web[0], web


def test_a_malformed_forgejo_entry_is_reported_as_config(sandbox):
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "forgejo_web": ["forge.example.test"]})

    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert "CONFIG" in out and "forgejo_web" in out


def test_a_declared_forgejo_without_a_token_says_so(sandbox, tmp_path):
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "forgejo_web": [_FJ]},
            extra_env={"FORGEJO_TOKEN": "",
                       "DARNLINK_GATE_FORGEJO_TOKEN_FILE": str(tmp_path / "absent")})

    assert "no FORGEJO_TOKEN" in r.stdout + r.stderr


def test_an_exit_1_is_NOT_swallowed_for_a_repo_that_never_opted_in(sandbox, tmp_path):
    """The blocking defect this pass shipped with: the swallow was unconditional, so ANY exit 1 —
    `uvx` failing on its own, an uncaught Python exception — turned green for every consumer with
    `web: true`, including those who never adopted 016. Worse than before the key existed."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    fake = tmp_path / "exit1bin"
    fake.mkdir()
    (fake / "uvx").write_text('#!/usr/bin/env bash\ncase " $* " in *" web-check "*) exit 1;; esac\n'
                              'args=("$@"); [ "${args[0]:-}" = "--from" ] && args=("${args[@]:2}")\n'
                              '[ "${args[0]:-}" = "darnlink" ] && args=("${args[@]:1}")\n'
                              'exec "${DARNLINK_BIN:-darnlink}" "${args[@]}"\n')
    (fake / "uvx").chmod(0o755)

    r = run({"mode": "max", "web": True}, uvx_dir=fake)   # no own_* keys at all

    assert r.returncode == 1, r.stdout + r.stderr


def test_under_fail_closed_a_config_error_is_not_a_pass(sandbox, tmp_path):
    """In CI the gate IS the wall: an axis that could not run must not read as one that ran clean.
    Fail-open drops it with a warning; fail-closed makes it 4 — and the later axes still execute,
    because bail() would exit the script and skip them."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web_max": 5, "fail_closed": True})

    assert r.returncode == 4, r.stdout + r.stderr
    assert "not a pass" in (r.stdout + r.stderr)


def test_an_explicit_zero_budget_reaches_the_cli(sandbox, tmp_path):
    """`own_web_max: 0` is the value whose distinction from "absent" is the whole point of FR-012, and
    it was the one not covered: a mutation that dropped the explicit 0 survived the suite."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True, "own_web": ["owned"], "own_web_max": 0}, argv_log=log)

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web and "--own-max 0" in web[0], web


def test_the_env_overrides_win_over_the_json(sandbox, tmp_path, monkeypatch):
    """Both new env keys were added to the leak-scrub list and then never exercised: renaming either
    one in the recipe left the whole suite green."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)
    log = tmp_path / "argv.log"

    run({"mode": "max", "web": True, "own_web": ["owned"], "own_web_max": 3}, argv_log=log,
        extra_env={"DARNLINK_GATE_OWN_WEB_MAX": "9", "DARNLINK_GATE_OWN_WEB_FROM_ORIGIN": "1"})

    web = [l for l in log.read_text().splitlines() if "web-check" in l]
    assert web and "--own-max 9" in web[0] and "--own-from-origin" in web[0], web


def test_own_web_configured_where_the_pass_never_runs_says_so(sandbox):
    """Configured under mode=check the rule simply does not apply, and a no-op that reads like
    protection is what the CLI itself refuses to be."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "check", "web": True, "own_web": ["owned"]})

    assert "NOT being applied" in (r.stdout + r.stderr)


def _uvx_forcing_web_check_to(tmp_path, code: int) -> Path:
    """A uvx shim that makes ONLY the web pass exit with `code` and lets every other subcommand
    through — the only way to exercise the recipe's reading of a code the real tool will not produce
    on demand."""
    d = tmp_path / f"uvx{code}"
    d.mkdir()
    (d / "uvx").write_text(
        f'#!/usr/bin/env bash\ncase " $* " in *" web-check "*) exit {code};; esac\n'
        'args=("$@"); [ "${args[0]:-}" = "--from" ] && args=("${args[@]:2}")\n'
        '[ "${args[0]:-}" = "darnlink" ] && args=("${args[@]:1}")\n'
        'exec "${DARNLINK_BIN:-darnlink}" "${args[@]}"\n')
    (d / "uvx").chmod(0o755)
    return d


@pytest.mark.parametrize("cfg", [
    {"mode": "max", "web": True, "own_web": ["me"]},
    {"mode": "max", "web": True, "own_web_from_origin": True},
    {"mode": "max", "web": True, "own_web_max": 5},
])
def test_each_own_flag_on_its_own_arms_the_config_reading_of_exit_1(sandbox, tmp_path, cfg):
    """Only `own_web_max` was exercised, so a mutation that stopped `--own` or `--own-from-origin`
    from arming the swallow survived: those two repos got the pre-016 behaviour and nothing said so."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run(cfg, uvx_dir=_uvx_forcing_web_check_to(tmp_path, 1))

    assert r.returncode == 0, r.stdout + r.stderr
    assert "did NOT run" in (r.stdout + r.stderr)


def test_a_genuine_web_4_is_not_re_read_as_a_network_hiccup(sandbox, tmp_path):
    """web-check's codes are all in 0..4 and none of them means "unreachable", so its 4 — which is
    exactly how feature 016 reports an owned destination with no uuid — must survive the rc>3
    fail-open heuristic. Drop the RC_IS_FINAL immunity and this repo goes GREEN under the default."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web": ["owned"]},
            uvx_dir=_uvx_forcing_web_check_to(tmp_path, 4))

    assert r.returncode == 4, r.stdout + r.stderr


def test_after_a_fail_closed_config_error_the_later_axes_still_run(sandbox):
    """The 4 must be CARRIED, not bail()'d: bail exits the script and the create-readme / dangling
    axes never speak. Asserting only the exit code cannot tell the two apart — both give 4."""
    repo, run = sandbox
    (repo / "docs").mkdir()
    (repo / "docs" / "page.md").write_text("# page\n")
    (repo / "A.md").write_text("# A\nthe [docs](docs/)\ngone [g](nope/missing.md)\n")

    r = run({"mode": "max", "web": True, "own_web_max": 5, "fail_closed": True,
             "create_readme": True, "create_readme_excludes": ["mirrors/**"],
             "dangling": "repo"})
    out = r.stdout + r.stderr

    assert r.returncode == 4, out
    assert "create-readme axis" in out, out
    assert "dangling axis" in out, out


def test_a_single_empty_owner_is_named_not_swallowed(sandbox):
    """`["" ]` is the likeliest shape of the typo (a half-filled template line) and the one the
    joined value cannot distinguish from an absent key — it went through silently, axis running with
    no ownership at all and going green as if it had checked."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web": [""]})

    assert "every entry is empty" in (r.stdout + r.stderr), r.stdout + r.stderr


def test_some_empty_owners_among_good_ones_are_named_too(sandbox):
    """The all-empty case was covered and this one was not, so the config could list three owners,
    enforce one, and say nothing — fewer owners than the file claims, with a clean exit."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "max", "web": True, "own_web": ["owned", "", ""]})

    assert "2 empty entry/entries out of" in (r.stdout + r.stderr), r.stdout + r.stderr


def test_own_web_of_only_empty_entries_still_trips_the_pass_never_runs_warning(sandbox):
    """F4 read presence off the JOINED value, so an owner list of empty strings looked absent to it
    too: configured under mode=check it said nothing at all."""
    repo, run = sandbox
    _owned_web_link_without_uuid(repo)

    r = run({"mode": "check", "web": True, "own_web": [""]})

    assert "NOT being applied" in (r.stdout + r.stderr), r.stdout + r.stderr


def test_a_bom_does_not_silently_turn_the_config_into_defaults(sandbox, tmp_path):
    """A config the gate CANNOT PARSE must not become a policy nobody wrote.

    `read_cfg` swallows any parse error into an empty dict, so before this test a UTF-8 BOM -- which
    `json` rejects and `jq` (and the PowerShell recipe) accept -- did not fail: it reverted EVERY key
    to its default. The gate then ran an old pinned version at mode=check with no excludes and
    reported a verdict about a file it had never read.

    Asserted on the INVOCATION, not the verdict: a silently-defaulted run is still green, which is
    precisely why this went unnoticed. Windows is the realistic source -- the repo ships a PowerShell
    recipe, and PowerShell writes a BOM by default.
    """
    repo, run = sandbox
    log = tmp_path / "argv.log"

    run({"mode": "check"}, argv_log=log)                       # baseline: what `check` looks like
    check_argv = log.read_text()
    log.unlink()

    # Same helper, then overwrite the file with the BOM'd bytes the helper cannot produce.
    run({"mode": "max"}, argv_log=log)
    cfg = repo / "darnlink-gate.json"
    cfg.write_bytes(b"\xef\xbb\xbf" + cfg.read_bytes())
    log.unlink()
    run_again = subprocess.run(["bash", str(RECIPE)], cwd=repo, env={**_clean_env(),
                               "DARNLINK_ARGV_LOG": str(log), "DARNLINK_BIN": _darnlink_bin(),
                               "PATH": f"{cfg.parent.parent / 'shimbin'}{os.pathsep}"
                                       + _clean_env().get("PATH", "")},
                               capture_output=True, text=True)
    assert log.exists(), run_again.stdout + run_again.stderr
    assert log.read_text() != check_argv, (
        "a BOM'd config reverted to the defaults instead of being honoured:\n" + log.read_text())


def test_a_bom_is_honoured_by_the_LENGTH_reader_too(sandbox, tmp_path):
    """The sibling reader, which the first BOM test did NOT gate.

    `read_cfg_len` is a second, separate python block, and mutating ONLY its encoding left the other
    test green -- a surviving mutant: a line that read as covered and was not.

    ⚠️ It cannot be asserted on the argv. `--own` reaches the CLI through `read_cfg` (which works),
    so the invocation is byte-identical whether or not `read_cfg_len` parsed. The only observable
    that depends on it is the WARNING it guards: `OWN_WEB_N` is the total the gate compares against
    the owners it actually used, so with `OWN_WEB_N = 0` the "some entries were empty" warning never
    fires -- and fewer owners get enforced than the config lists, silently, in green. Two mutants had
    to be hunted here to find an assertion that fails for the right reason.
    """
    repo, run = sandbox
    cfg = {"mode": "max", "web": True, "own_web": ["", "owned"]}   # 1 of 2 entries empty -> warns

    r = run(cfg)
    assert "empty entry/entries" in r.stderr, "el caso base ya no avisa: " + r.stderr

    run(cfg)                                                        # reescribe el config...
    f = repo / "darnlink-gate.json"
    f.write_bytes(b"\xef\xbb\xbf" + f.read_bytes())                # ...y se le antepone el BOM
    r2 = subprocess.run(["bash", str(RECIPE)], cwd=repo, capture_output=True, text=True,
                        env={**_clean_env(), "DARNLINK_BIN": _darnlink_bin(),
                             "PATH": f"{repo.parent / 'shimbin'}{os.pathsep}"
                                     + _clean_env().get("PATH", "")})
    assert "empty entry/entries" in r2.stderr, (
        "con BOM, read_cfg_len devolvio 0 y el aviso de owners vacios no salio:\n" + r2.stderr)


# --- (f) a JSON `false` must not turn a flag ON ------------------------------------------------
#
# `read_cfg` prints the raw Python value, so a JSON `false` reaches the shell as the STRING "False",
# and the guard it feeds is `[ -n "$X" ]` -- true for ANY non-empty string. Every boolean key in this
# recipe therefore needs a normalising `case` after its assignment, and two of them did not have one.
#
# ⚠️ The shape of the near-miss is worth keeping. Reading the file, five keys LOOKED guarded and two
# did not; the two that did not were the two sitting directly above a `case` belonging to a key
# assigned thirteen lines earlier. Counting `[ -n "$X" ]` occurrences gives seven "bugs"; running the
# thing gives two. These tests run it.
#
# Asserted on DARNLINK_ARGV_LOG -- the argv the tool actually receives -- because the verdict cannot
# tell you: with these flags the gate exits 0 either way, which is exactly how this survived.

def _argv(sandbox, config, tmp_path):
    repo, run = sandbox
    log = tmp_path / "argv.log"
    run(config, argv_log=log)
    return log.read_text(encoding="utf-8") if log.exists() else ""


@pytest.mark.parametrize("value", [False, "false", "False", "off", "no", 0])
def test_include_mermaid_falsey_does_not_turn_the_axis_ON(sandbox, tmp_path, value):
    """`include_mermaid: false` used to ADD `--include-mermaid`. The config said off and the gate
    read on -- the one direction a config typo must never be able to go."""
    argv = _argv(sandbox, {"ref": "x", "mode": "max", "web": True, "include_mermaid": value}, tmp_path)
    assert "--include-mermaid" not in argv, f"include_mermaid={value!r} still turned the axis on"


def test_include_mermaid_true_still_turns_the_axis_ON(sandbox, tmp_path):
    """The control. A normaliser that blanks everything would pass the test above and break the
    feature -- and no other test here would notice, because the verdict is 0 either way."""
    argv = _argv(sandbox, {"ref": "x", "mode": "max", "web": True, "include_mermaid": True}, tmp_path)
    assert "--include-mermaid" in argv, "include_mermaid: true no longer reaches the tool"


@pytest.mark.parametrize("value", [False, True])
def test_a_boolean_default_branch_is_REFUSED_not_passed_through(sandbox, tmp_path, value):
    """`default_branch` is a NAME, so the fix is not a truthiness `case`: a branch may legitimately be
    called `off` or `no`. What cannot be legitimate is a JSON boolean -- it arrives as "True"/"False"
    and was passed straight through as `--default-branch False`, a branch that exists nowhere, which
    makes every link look pending against it."""
    argv = _argv(sandbox, {"ref": "x", "mode": "max", "web": True, "default_branch": value}, tmp_path)
    assert "--default-branch" not in argv, f"default_branch={value!r} reached the tool as a branch name"


@pytest.mark.parametrize("name", ["main", "master", "off", "no", "false"])
def test_every_real_branch_name_still_survives_including_the_falsey_looking_ones(sandbox, tmp_path, name):
    """The control that stops the obvious over-fix. Blanking `off`/`no`/`false` here would be a worse
    bug than the one being fixed: a repo whose default branch is genuinely called `off` would silently
    lose the setting, and the rung would go inert exactly like the failure this key exists to prevent."""
    argv = _argv(sandbox, {"ref": "x", "mode": "max", "web": True, "default_branch": name}, tmp_path)
    assert f"--default-branch {name}" in argv, f"a branch legitimately named {name!r} was dropped"


def test_every_config_key_is_guarded_or_explicitly_exempt():
    """Every scalar that comes from `read_cfg` must be normalised, validated, or named below as a
    free string. `read_cfg` renders a JSON `false` as the string "False", and every truthiness test
    in shell is true for it, so an unguarded key can be turned ON by a config that asks for OFF.

    ⚠️ INVERTED ON PURPOSE, after two rounds of getting this wrong. The first version required the
    literal `[ -n "$VAR" ]`, and a review seeded four consumption forms that all evaded it:
    `[ -n "${VAR}" ]`, `[ "$VAR" ]`, `[ -z "$VAR" ] || …`, and `[ -n "$A$B" ]`. The last is not
    hypothetical -- this recipe ALREADY ships `[ -n "$OWN_WEB_FROM_ORIGIN$OWN_WEB_MAX" ]`, so a
    future author has a precedent right here for the spelling the guard could not see.

    Enumerating consumption forms is unwinnable: shell has too many, and the test silently shrinks
    each time someone invents one. Enumerating KEYS is finite and self-maintaining -- a new key is
    guarded or it is listed here, and listing it is a decision someone has to write down."""
    text = RECIPE.read_text(encoding="utf-8")

    # Free strings: passed through as values, never used as flags. Each is a deliberate decision.
    EXEMPT = {
        "REF":   "a package spec, handed to uvx verbatim",
        "MODE":  "compared with = / != against known words, so a boolean can only narrow, never widen",
        "SCOPE": "same as MODE",
    }

    scalars = {}
    for n, l in enumerate(text.splitlines()):
        m = re.match(r'^([A-Z_]+)="\$\{DARNLINK_[A-Z_]*:-\$\(read_cfg ', l)
        if m:
            scalars.setdefault(m.group(1), n)

    def guarded(v):
        return (re.search(r'^case "\$\{?' + v + r'[,"}]', text, re.M)      # truthiness or type case
                or re.search(r'\[\[ "\$' + v + r'" =~', text)             # regex validation
                or re.search(r'case "\$' + v + r'" in', text))             # plain case

    missing = sorted(v for v in scalars if v not in EXEMPT and not guarded(v))
    assert not missing, (
        "these keys come from JSON and nothing normalises or validates them, so a JSON `false` "
        'reaches the shell as the non-empty string "False": ' + ", ".join(missing)
        + " — guard them, or add them to EXEMPT with the reason they are safe as free strings.")

    stale = sorted(set(EXEMPT) - set(scalars))
    assert not stale, f"EXEMPT names keys that no longer exist, so it is not being maintained: {stale}"


def test_every_boolean_key_is_normalised_next_to_its_own_assignment():
    """The class, not the two instances. Both bugs existed because a `case` sat thirteen lines below
    its assignment, past two unrelated keys -- so the next person to add a key landed above a
    normaliser that looked like theirs and was not. Adjacency is the property that stops the third."""
    lines = RECIPE.read_text(encoding="utf-8").splitlines()
    assigns, guards = {}, {}
    for i, l in enumerate(lines):
        m = re.match(r'^([A-Z_]+)="\$\{DARNLINK_[A-Z_]*:-\$\(read_cfg ', l)
        if m:
            assigns.setdefault(m.group(1), i)
        m = re.match(r'^case "\$\{?([A-Z_]+)', l)
        if m:
            guards.setdefault(m.group(1), i)

    # ⚠️ Measured as "is another key ASSIGNED in between", not as a line count. A line count is the
    # wrong instrument twice over: it fires on a long explanatory comment (harmless) and it stays
    # quiet when a second key is assigned three lines below (the actual trap). What made the two
    # bugs possible was a `case` with somebody else's assignment sitting above it.
    intruders = {}
    for var, gi in guards.items():
        ai = assigns.get(var)
        if ai is None or gi < ai:
            continue
        between = [o for o, oi in assigns.items() if o != var and ai < oi < gi]
        if between:
            intruders[var] = (ai + 1, gi + 1, between)
    assert not intruders, (
        "a normaliser is separated from the key it guards by another key's assignment -- exactly the "
        "shape that let two keys ship unguarded, because the next author landed above a `case` that "
        "was not theirs: "
        + "; ".join(f"{v} assigned at line {a}, normalised at line {g}, with {b} assigned in between"
                    for v, (a, g, b) in intruders.items()))


def test_report_env_writes_the_check_json_and_keeps_the_verdict(sandbox, tmp_path):
    """DARNLINK_GATE_REPORT: the scope=repo check writes its --json document to that file (what a CI
    job archives for a fleet report) and the gate's exit code and text log do not change."""
    repo, run = sandbox
    (repo / "A.md").write_text("See [B](gone/B.md) <!-- uuid: 11111111-2222-3333-4444-555555555555 -->\n")
    out = tmp_path / "darnlink-check.json"
    r = run({"ref": "x", "mode": "check"}, extra_env={"DARNLINK_GATE_REPORT": str(out)})
    assert r.returncode == 2, r.stderr
    assert "-> exit 2" in r.stdout
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["exit_code"] == 2 and doc["integrity"]["unresolved"] == 1


def test_no_report_env_writes_no_file(sandbox, tmp_path):
    repo, run = sandbox
    (repo / "A.md").write_text("# A\n")
    before = sorted(p.name for p in repo.iterdir()) + ["darnlink-gate.json"]   # run() writes the config
    r = run({"ref": "x", "mode": "check"})
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in repo.iterdir()) == sorted(before)


# --- DARNLINK_GATE_ROOT: gate a subfolder as if it were the repository root ------------------------

def _nested_project(sandbox) -> tuple[Path, Path]:
    """An outer repo with a project in `sub/` that carries its own config; each has old debt committed."""
    repo, run = sandbox
    (repo / "sub").mkdir()
    (repo / "sub" / "darnlink-gate.json").write_text(json.dumps({"dangling": "added-lines", "scope": "staged"}))
    (repo / "sub" / "doc.md").write_text(f"---\nuuid: {U}\n---\n\n# doc\n\n[old debt](gone.md)\n")
    (repo / "outer.md").write_text("# outer\n")
    _commit(repo, "base")
    return repo, repo / "sub"


def _run_at_root(repo: Path, sandbox_run, gate_root: str | None) -> subprocess.CompletedProcess:
    """Run the recipe from the outer repo's top level, with DARNLINK_GATE_ROOT set or not (the outer
    config is written by `sandbox_run`, which needs one; the subfolder keeps its own)."""
    extra = {"DARNLINK_GATE_ROOT": gate_root} if gate_root is not None else None
    return sandbox_run({}, extra_env=extra)


def test_gate_root_judges_the_staged_files_of_the_subfolder_with_its_own_config(sandbox):
    """With the variable, the subfolder's config (added-lines, staged) judges the subfolder's staged
    files, named relative to it: a dead link the commit adds there is blocked."""
    repo, run = sandbox
    _, sub = _nested_project(sandbox)
    (sub / "doc.md").write_text((sub / "doc.md").read_text() + "\n[brand new](never_existed.md)\n")
    _git(repo, "add", "sub/doc.md")

    r = _run_at_root(repo, run, "sub")

    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "never_existed.md" in out
    assert "gone.md" not in out


def test_gate_root_ignores_what_is_staged_outside_the_subfolder(sandbox):
    """A dead link added OUTSIDE the gated folder is none of its business."""
    repo, run = sandbox
    _nested_project(sandbox)
    (repo / "outer.md").write_text("# outer\n[brand new](never_existed.md)\n")
    _git(repo, "add", "outer.md")

    r = _run_at_root(repo, run, "sub")

    assert r.returncode == 0, r.stdout + r.stderr
    assert "never_existed.md" not in (r.stdout + r.stderr)
    assert "gating only" in r.stderr and "DARNLINK_GATE_ROOT" in r.stderr   # never narrowed unseen


def test_without_gate_root_nothing_is_said_about_it(sandbox):
    repo, run = sandbox
    _nested_project(sandbox)

    r = _run_at_root(repo, run, None)

    assert "DARNLINK_GATE_ROOT" not in r.stderr


def test_gate_root_absolute_path_works_too(sandbox):
    repo, run = sandbox
    _, sub = _nested_project(sandbox)
    (sub / "doc.md").write_text((sub / "doc.md").read_text() + "\n[brand new](never_existed.md)\n")
    _git(repo, "add", "sub/doc.md")

    r = _run_at_root(repo, run, str(sub))

    assert r.returncode != 0, r.stdout + r.stderr


def test_gate_root_that_is_not_a_directory_is_a_usage_error(sandbox):
    repo, run = sandbox
    _nested_project(sandbox)

    r = _run_at_root(repo, run, "no_such_folder")

    assert r.returncode == 1
    assert "DARNLINK_GATE_ROOT" in r.stderr



# --- self_links_excludes (027): path prefixes exempt from the self_links axis only --------------------

def _repo_with_self_links_under(repo: Path, folder: str) -> None:
    (repo / "T.md").write_text("# T\n")
    (repo / folder).mkdir(parents=True)
    (repo / folder / "x.md").write_text(f"# x\n\n[t]({_SELF_URL})\n")
    _commit(repo, "base")


def test_self_links_excludes_exempts_the_prefix_and_says_so(sandbox):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a/b")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": ["a/b"]})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 self web link(s) exempted by self_links_excludes" in r.stderr
    assert "[self-link]" not in r.stderr


def test_self_links_excludes_trailing_slash_is_optional(sandbox):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a/b")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": ["a/"]})

    assert r.returncode == 0, r.stdout + r.stderr


def test_self_links_excludes_does_not_exempt_a_link_outside_the_prefix(sandbox):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "other")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": ["a/b"]})

    assert r.returncode == 1, r.stdout + r.stderr
    assert re.search(r"\[self-link\] \S*other/x\.md", r.stderr)
    assert "exempted" not in r.stderr


def test_self_links_excludes_matches_whole_path_components(sandbox):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a/bc")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": ["a/b"]})

    assert r.returncode == 1, r.stdout + r.stderr
    assert re.search(r"\[self-link\] \S*a/bc/x\.md", r.stderr)


def _other_axes(r: subprocess.CompletedProcess) -> list:
    """The output lines of every axis but self_links (whose own lines and note are what differ)."""
    return [ln for ln in (r.stdout + r.stderr).splitlines() if "self" not in ln.lower()]


def test_self_links_excludes_only_bites_the_self_links_axis(sandbox):
    """A broken robust link and a dangling link under the exempt prefix are still reported, word for
    word: the exemption changes neither the verdict nor the findings of any other axis."""
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a/b")
    (repo / "a/b/y.md").write_text("---\nuuid: 11111111-1111-4111-8111-111111111111\n---\n# y\n"
                                   "[gone](../../T.md <!-- uuid: 22222222-2222-4222-8222-222222222222 -->)\n"
                                   "[dead](never_existed.md)\n")
    cfg = {**_SELF_CFG, "dangling": "warn"}
    base = run({**cfg, "self_links": "off"})
    r = run({**cfg, "self_links": "warn", "self_links_excludes": ["a/b"]})

    assert r.returncode == base.returncode, r.stdout + r.stderr
    assert "1 self web link(s) exempted by self_links_excludes" in r.stderr
    assert re.search(r"a/b/y\.md", base.stdout + base.stderr), base.stdout + base.stderr  # findings exist
    assert "never_existed.md" in base.stdout + base.stderr
    assert _other_axes(r) == _other_axes(base)


def test_self_links_excludes_staged_added_lines(sandbox):
    repo, run = sandbox
    (repo / "T.md").write_text("# T\n")
    (repo / "a").mkdir()
    (repo / "a/x.md").write_text("# x\n")
    (repo / "z.md").write_text("# z\n")
    _commit(repo, "base")
    (repo / "a/x.md").write_text(f"# x\n\n[n]({_SELF_URL})\n")
    (repo / "z.md").write_text(f"# z\n\n[n]({_SELF_URL})\n")
    _git(repo, "add", "a/x.md")
    cfg = {**_SELF_CFG, "self_links": "added-lines", "scope": "staged", "self_links_excludes": ["a"]}

    r = run(cfg)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 self web link(s) exempted by self_links_excludes" in r.stdout

    _git(repo, "add", "z.md")
    r = run(cfg)
    assert r.returncode == 1, r.stdout + r.stderr
    assert re.search(r"\[self-link\] \S*z\.md", r.stdout)


@pytest.mark.parametrize("entry", ["/abs/a", "../a", "a/../b", "a/*", "a\\b", "", ".", "./", "a\nb"])
def test_self_links_excludes_invalid_entries_are_ignored_with_a_warning(sandbox, entry):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": [entry]})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "self_links_excludes entry" in r.stderr and "ignoring it" in r.stderr


def test_self_links_excludes_warning_quotes_the_entry_as_written(sandbox):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": ["./a/../b/"]})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "self_links_excludes entry './a/../b/'" in r.stderr


@pytest.mark.parametrize("entry", ["./a/b", "a/./b", "a//b", "a/b/", "./a/b/"])
def test_self_links_excludes_normalises_dot_and_empty_components(sandbox, entry):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a/b")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": [entry]})

    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 self web link(s) exempted by self_links_excludes" in r.stderr
    assert "ignoring it" not in r.stderr


@pytest.mark.parametrize("value", ["a", 3, ["a", 3], {"a": 1}])
def test_self_links_excludes_that_is_not_a_list_of_strings_is_ignored_with_a_warning(sandbox, value):
    """A lone string is NOT flattened into a one-element list: the whole key is ignored, out loud."""
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": value})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "self_links_excludes is not a list of strings" in r.stderr
    assert "exempted" not in r.stderr


def test_self_links_excludes_null_reads_as_absent(sandbox):
    repo, run = sandbox
    _repo_with_self_links_under(repo, "a")

    r = run({**_SELF_CFG, "self_links": "repo", "self_links_excludes": None})

    assert r.returncode == 1, r.stdout + r.stderr
    assert "darnlink-gate: self_links_excludes" not in r.stderr   # (`gate-config` may still mention it)


def test_self_links_excludes_with_the_root_reached_through_a_symlink(sandbox, tmp_path):
    """The prefix test resolves the root and the finding the same way: gating a folder reached through
    a symlink (DARNLINK_GATE_ROOT) still exempts the files under the prefix."""
    repo, run = sandbox
    (repo / "T.md").write_text("# T\n")
    real = repo / "real"
    (real / "a").mkdir(parents=True)
    (real / "T.md").write_text("# T\n")
    (real / "a" / "x.md").write_text(f"# x\n\n[t]({_SELF_URL})\n")
    (real / "darnlink-gate.json").write_text(json.dumps(
        {**_SELF_CFG, "self_links": "repo", "self_links_excludes": ["a"]}))
    (repo / "lnk").symlink_to(real, target_is_directory=True)
    _commit(repo, "base")

    r = run({}, extra_env={"DARNLINK_GATE_ROOT": "lnk"})

    assert "1 self web link(s) exempted by self_links_excludes" in r.stderr, r.stdout + r.stderr
    assert "[self-link]" not in r.stderr
