"""The shipped CI examples are code, and until now nothing parsed or ran them.

This release's own *Fixed* entry is "nothing had ever parsed `recipes/darnlink-gate.ps1`" — and the
same commit put non-trivial shell into two example files with no gate at all. These are whole working
files people copy verbatim into a repo, so a syntax error or a wrong pin in them ships straight to an
adopter, and the adopter has no reason to doubt it.

The pin derivation gets the most attention because it is the piece that decides WHICH gate runs. A
derivation that quietly resolves to the wrong version is worse than a stale literal: the literal at
least tells you what it is.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

# Only the tests that EXECUTE the derivation need a POSIX shell. The text checks — no literal pin, the
# two examples agreeing, the YAML wiring, the lazy version — are the ones most likely to rot and cost
# nothing to run anywhere, so they stay live on Windows rather than being skipped with the rest. A
# module-wide skip here would have been the easy call and would have left the Windows matrix
# validating none of this.
#
# ⚠️ The platform test comes FIRST and `shutil.which` is only a fallback, because on a GitHub
# windows-latest runner `bash` IS on PATH: it is the WSL launcher, so `which` finds it and then every
# invocation exits 1 with "Windows Subsystem for Linux has no installed distributions" — a UTF-16
# message, which is how it arrived here. A `which("bash") is None` guard alone does not skip; it turns
# the whole matrix red. Measured on this very PR.
requires_bash = pytest.mark.skipif(
    sys.platform.startswith("win") or os.name == "nt" or shutil.which("bash") is None,
    reason="the derivation is POSIX shell; Windows agents run the .ps1 recipe instead",
)

EXAMPLES = Path(__file__).resolve().parent.parent / "recipes" / "examples"
# The Actions shell lives in the composite action; the example workflow only calls it.
ACTIONS_EXAMPLE = EXAMPLES / "github-actions-darnlink-gate.yml"
ACTION = EXAMPLES.parent / "action.yml"
JENKINS_STAGE = EXAMPLES / "Jenkinsfile-stage.groovy"
# The Jenkins shell lives in the shared-library step; the example stage only calls it.
JENKINS = EXAMPLES.parent.parent / "vars" / "darnlinkGate.groovy"
# Both examples are EXECUTED, not just compared. Running only the Actions one left the Jenkins file
# effectively ungated: an adversarial round sowed seven defects in it — a deleted failure guard, a
# silent `VER=v0.7.0` fallback, a `\.` that is a Groovy compile error, a curl repointed at another
# owner — and the suite stayed green on all seven, while the commit message claimed the mutations
# were killed. They were killed in the file the tests actually touched.
EXECUTED = (ACTION, JENKINS)

# Two extractions, on purpose. The python3 call is IDENTICAL in both examples and is compared as
# such; the failure branch is not — Actions wants a `::error::` annotation, Jenkins plain stderr.
# Both are extracted rather than duplicated here: a copy in the test would let the examples drift
# while the test kept passing against its own private copy.
_PY_RE = re.compile(r"(python3 -c '[^']*')")
_FULL_RE = re.compile(r"^[ \t]*(VER=\$\(python3 -c '[^']*'\)[ \t]*\\\n.*?\})", re.MULTILINE | re.DOTALL)


def _py_call(path: Path) -> str:
    m = _PY_RE.search(path.read_text(encoding="utf-8"))
    assert m, f"no `python3 -c …` derivation found in {path.name}"
    return m.group(1)


def _derivation(path: Path) -> str:
    """The WHOLE statement, guard included. Capturing only the assignment would be a test that cannot
    fail: `VER=$(false)` does not stop a script — the exit status belongs to whatever runs next — so
    the `|| { …; exit 1; }` branch IS the loudness, and a test that drops it proves nothing."""
    m = _FULL_RE.search(path.read_text(encoding="utf-8"))
    assert m, f"no guarded `VER=$(python3 -c …) || {{ … }}` statement found in {path.name}"
    return m.group(1)


def _run_derivation(cmd: str, cwd: Path):
    return subprocess.run(["bash", "-c", f"{cmd}\nprintf '%s' \"$VER\""],
                          cwd=cwd, capture_output=True, text=True)


def _cfg(tmp_path: Path, payload) -> Path:
    d = tmp_path / "repo"
    d.mkdir(exist_ok=True)
    (d / "darnlink-gate.json").write_text(
        payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return d


def test_the_two_examples_derive_the_pin_identically():
    """They diverged once already: two hand-escaped regexes doing the same job, one of which was a
    Groovy compile error away from shipping broken. Identical text is the only cheap guarantee."""
    assert _py_call(ACTION) == _py_call(JENKINS)


@pytest.mark.parametrize("path", [
    ACTION, ACTIONS_EXAMPLE, JENKINS, JENKINS_STAGE,
    EXAMPLES / "README.md",
    # The canonical recipe README too, and it is the one that proves the point: the first pass fixed
    # its `curl` and left two config blocks pinned at v0.7.0 and v0.18.0 — so "there is only one pin"
    # was documented one directory down while the page people actually copy still shipped a rotten
    # one. A check that covers only the files you remembered is a check that finds what you already
    # knew. Concrete tags are placeholders here (`vX.Y.Z`), resolved on paste.
    EXAMPLES.parent / "README.md",
], ids=lambda p: p.name)
def test_no_shipped_recipe_doc_carries_a_literal_pin(path):
    """The failure this whole approach exists to prevent: a second copy of the version number.
    Measured on the day it was replaced — one file was 3 releases stale, the other 23 — and nothing
    had ever checked, which is exactly why both drifted."""
    literal = re.findall(r"darnlink[/@]v\d+\.\d+\.\d+", path.read_text(encoding="utf-8"))
    assert not literal, f"{path.name} reintroduced a literal pin: {literal}"


def test_the_actions_example_is_valid_yaml_and_wires_the_derivation_through():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    steps = doc["runs"]["steps"]
    derive = next(s for s in steps if "python3 -c" in s.get("run", ""))
    fetch = next(s for s in steps if "curl" in s.get("run", ""))
    # Derived into GITHUB_ENV, and consumed by the fetch — a value written and never read is the
    # shape this would most plausibly break in, and it looks fine on inspection.
    assert "GITHUB_ENV" in derive["run"]
    assert "${DARNLINK_GATE_VERSION}" in fetch["run"]
    assert steps.index(derive) < steps.index(fetch)


def test_the_jenkins_example_fetches_the_version_it_derived():
    """The Actions example had this check and Jenkins did not, so the Jenkins file could derive
    `$VER` correctly and then fetch a hard-coded tag with the whole suite green — the exact failure
    this PR exists to prevent, surviving in the file it claimed to have covered. Measured: pointing
    its curl at a fixed tag left every test passing.

    Asserted on the fetch line rather than by parsing Groovy: what matters is that the URL consumes
    the derived value and nothing else, and no-literal-pin (above) is what stops it being replaced
    by a tag."""
    text = JENKINS.read_text(encoding="utf-8")
    fetch = next((l for l in text.splitlines() if "raw.githubusercontent.com" in l), None)
    assert fetch, "no curl of the recipe found in the Jenkins example"
    assert "$VER" in fetch, f"the fetch does not consume the derived version: {fetch.strip()}"
    assert "-f" in fetch, "curl must fail on a 404 rather than write '404: Not Found' to disk"
    assert text.index("VER=$(") < text.index("raw.githubusercontent.com"), "derive before fetch"


@pytest.mark.parametrize("path", [ACTION, JENKINS, EXAMPLES.parent / "README.md"],
                         ids=lambda p: p.name)
def test_every_recipe_fetch_points_at_this_repo(path):
    """These files are copy-paste templates that download a script and run it. Repointing the host
    or the owner is the highest-consequence single-token edit in the repo and nothing checked it:
    swapping `txemi/darnlink` for another owner left the whole suite green, in both examples and in
    the canonical README."""
    for line in path.read_text(encoding="utf-8").splitlines():
        if "raw.githubusercontent.com" not in line:
            continue
        assert "raw.githubusercontent.com/txemi/darnlink/" in line, (
            f"{path.name} fetches the recipe from somewhere else: {line.strip()}")


@pytest.mark.parametrize("ref,expected", [
    ("git+https://github.com/txemi/darnlink@v0.22.0", "v0.22.0"),
    ("git+https://github.com/txemi/darnlink@main", "main"),          # a branch the recipe accepts
    ("git+https://github.com/txemi/darnlink@aa529ac", "aa529ac"),    # and a SHA
    ("git+ssh://git@github.com/txemi/darnlink@v0.22.0", "v0.22.0"),  # an @ in the HOST must not win
])
@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_every_ref_shape_the_recipe_accepts_survives_the_derivation(tmp_path, example, ref, expected):
    """The first draft matched only `vX.Y.Z`, which hard-failed on a branch or a SHA — shapes both
    `uvx` and raw.githubusercontent.com accept, and that spec 016 treats as real."""
    r = _run_derivation(_derivation(example), _cfg(tmp_path, {"ref": ref}))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == expected


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_a_version_string_elsewhere_in_the_json_does_not_win(tmp_path, example):
    """The reason it reads the KEY and not the file. A grep takes the first match anywhere, so an
    excluded path that happens to contain a version silently decides which gate runs — the same
    'quietly picks a version' failure the step exists to prevent, one layer up."""
    cfg = _cfg(tmp_path, {"excludes": ["vendor/darnlink@v0.1.0"],
                          "ref": "git+https://github.com/txemi/darnlink@v0.22.0"})
    r = _run_derivation(_derivation(example), cfg)
    assert r.stdout.strip() == "v0.22.0", r.stdout + r.stderr


@pytest.mark.parametrize("payload,why", [
    ({"mode": "max"}, "no ref key at all"),
    ({"ref": "darnlink"}, "a ref with no @version"),
    ("{not json", "a file that does not parse"),
])
@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_it_fails_LOUDLY_rather_than_falling_back(tmp_path, example, payload, why):
    """Falling back to a default would be the worst outcome: a green gate at an unknown version. The
    recipe's own default is an ancient tag, so silence here would be actively misleading."""
    r = _run_derivation(_derivation(example), _cfg(tmp_path, payload))
    assert r.returncode != 0, f"{why}: expected a loud failure, got rc=0 / {r.stdout!r}"


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_a_missing_config_file_fails_too(tmp_path, example):
    empty = tmp_path / "empty"
    empty.mkdir()
    r = _run_derivation(_derivation(example), empty)
    assert r.returncode != 0, r.stdout


def test_version_is_derived_and_lazy():
    """Two properties in one place because they trade off: hand-written it went seventeen minors
    stale, and eagerly derived it cost a third of the CLI's import time in a pre-commit hook."""
    import darnlink

    assert darnlink.__version__  # resolves
    # …and is discoverable. A PEP 562 `__getattr__` without `__dir__` gives an attribute that answers
    # hasattr but never shows up in dir(), so introspection says it is not there.
    assert "__version__" in dir(darnlink)
    probe = subprocess.run(
        [sys.executable, "-c",
         "import sys, darnlink; print('importlib.metadata' in sys.modules)"],
        capture_output=True, text=True)
    assert probe.stdout.strip() == "False", "importing darnlink must not pull importlib.metadata"


# ─────────────────────────────────────────────────────────────────────────────────────────────────
# The examples download a script and RUN it. Until this block existed, nothing checked that they
# verified what they downloaded — and they did not, in either file, at any released version. The
# defect shipped by copy-paste: every surface that pasted these templates inherited it, and the
# copies are not reachable from here, which is exactly why the templates must be gated.
#
# ⚠️ These tests EXECUTE the shipped shell with a stubbed `curl`, rather than grepping it. A text
# assertion ("the file mentions sha256sum") is satisfied by a comment, by a disabled branch, or by a
# comparison placed AFTER `chmod +x` — all three of which look fine on inspection and verify nothing.
# The mutation that motivated this: moving the comparison below the `chmod +x` kept every text check
# green.
RECIPE_SHA_KEY = "recipe_sha256"


def _fetch_shell(path: Path) -> str:
    """The shipped fetch-and-verify shell, with `curl` stubbed to write known bytes."""
    if path is ACTION:
        yaml = pytest.importorskip("yaml")
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        body = next(s["run"] for s in doc["runs"]["steps"]
                    if "curl" in s.get("run", "") and "sha256sum" in s.get("run", ""))
    else:
        # The step keeps its shell in gateShell(), which hands it to `sh` and to the Windows bash.
        m = re.search(r"return\s+'''(.*?)'''", path.read_text(encoding="utf-8"), re.DOTALL)
        assert m, "no gateShell() ''' … ''' block in the Jenkins step"
        body = m.group(1)
    stub = ('curl() { while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then shift; '
            'printf "%s" "$PAYLOAD" > "$1"; return 0; fi; shift; done; }\n')
    return stub + body


def _run_fetch(path: Path, cwd: Path, payload: str, sealed, only_path: str | None = None):
    cfg = {"ref": "git+https://github.com/txemi/darnlink@main"}
    if sealed is not None:
        cfg[RECIPE_SHA_KEY] = sealed
    (cwd / "darnlink-gate.json").write_text(json.dumps(cfg), encoding="utf-8")
    env = {**os.environ, "PAYLOAD": payload, "RUNNER_TEMP": str(cwd),
           "WORKSPACE": str(cwd), "DARNLINK_GATE_VERSION": "main"}
    if only_path:                        # a PATH without sha256sum: what a macOS agent looks like
        env["PATH"] = only_path
    return subprocess.run(["bash", "-c", _fetch_shell(path)],
                          cwd=cwd, capture_output=True, text=True, env=env)


def _sha(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode()).hexdigest()


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_a_tampered_recipe_is_REFUSED_not_executed(tmp_path, example):
    """The one that matters. A sealed digest plus different bytes must stop the build."""
    r = _run_fetch(example, tmp_path, "#!/bin/sh\necho pwned\n", sealed=_sha("the original bytes"))
    assert r.returncode != 0, f"a tampered recipe was accepted: {r.stdout}{r.stderr}"


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_the_refused_recipe_is_not_left_on_disk(tmp_path, example):
    """A rejected download that stays on disk is a loaded gun for the next step that assumes the
    fetch succeeded — and for anything else sharing the workspace."""
    _run_fetch(example, tmp_path, "#!/bin/sh\necho pwned\n", sealed=_sha("the original bytes"))
    left = [p.name for p in tmp_path.iterdir() if "darnlink-gate" in p.name and p.suffix != ".json"]
    assert not left, f"the unverified script survived rejection: {left}"


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_the_genuine_recipe_passes(tmp_path, example):
    """The control. Without it, a step that always failed would satisfy the test above."""
    payload = "#!/usr/bin/env bash\n# the real thing\n"
    r = _run_fetch(example, tmp_path, payload, sealed=_sha(payload))
    assert r.returncode == 0, f"the genuine recipe was rejected: {r.stdout}{r.stderr}"


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_an_UNSEALED_download_says_so_instead_of_passing_quietly(tmp_path, example):
    """Absent key = keep working (a hard failure on arrival gets the gate deleted) but SAY IT.
    Silence at this exact spot is indistinguishable from 'verified', which is the failure the whole
    step exists to prevent, one layer up."""
    r = _run_fetch(example, tmp_path, "#!/bin/sh\n", sealed=None)
    assert r.returncode == 0, "an unsealed repo must keep working"
    assert "NOT VERIFIED" in (r.stdout + r.stderr), (
        f"an unverified download passed silently: {r.stdout!r} {r.stderr!r}")


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_the_mismatch_message_offers_the_MUNDANE_cause_first(tmp_path, example):
    """A message that lists only alarming causes ('the tag moved, or it was tampered with') turns the
    common maintenance slip — bumping `ref` without re-sealing the digest — into a suspected supply
    chain attack. That omission cost about an hour of wrong suspicion once; naming the third cause is
    the fix, and asserting it is what stops the wording drifting back."""
    r = _run_fetch(example, tmp_path, "different\n", sealed=_sha("original"))
    # ⚠️ Asserted on the MISMATCH LINE, not on the whole output. The first version of this test
    # searched all of stdout+stderr for "re-seal" and was satisfied by the *remediation hint* two
    # lines below ("re-seal with: curl … | sha256sum"), so deleting the cause from the message left
    # it green. Measured by mutation: that is the only reason this narrower assertion exists.
    line = next((l for l in (r.stdout + r.stderr).splitlines() if "checksum mismatch" in l), None)
    assert line, f"no mismatch line at all: {r.stdout!r} {r.stderr!r}"
    assert "re-sealing" in line.lower(), (
        f"the mismatch message offers only alarming causes and omits the common one: {line.strip()}")


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
def test_the_comparison_happens_BEFORE_chmod(example):
    """Order is the whole property: verifying an already-executable file verifies nothing useful.
    Comment lines are stripped first — both files *mention* `chmod +x` in prose explaining this."""
    # ⚠️ ANCHOR ON THE COMPARISON, NOT ON THE WORD "sha256sum". This test was silently defanged
    # once: it took the first non-comment line containing `sha256sum`, which used to be
    # `GOT=$(sha256sum …)` — and then the macOS fallback added `if command -v sha256sum …` ABOVE it.
    # A probe that verifies nothing became the anchor, and `chmod +x` could be moved below the probe
    # but above the comparison with the whole suite green. Seeded and confirmed by a review round.
    # The executing tests cannot cover this: they measure REJECTION, which happens either way.
    lines = example.read_text(encoding="utf-8").splitlines()
    code = [(i, l) for i, l in enumerate(lines) if not l.strip().startswith(("#", "//"))]
    compare = min(i for i, l in code if '"$GOT" != "$WANT"' in l)
    # The RECIPE's chmod: the Jenkins step also makes a temporary python3 executable (on an agent
    # with only `python`), which is not the download and must not become the anchor.
    chmod = min(i for i, l in code if "chmod +x" in l and "darnlink-gate" in l)
    assert compare < chmod, (
        f"{example.name}: the digest comparison is at line {compare+1}, AFTER chmod at {chmod+1}")


@pytest.mark.parametrize("doc", [
    Path(__file__).resolve().parent.parent / "recipes" / "darnlink-gate",
    Path(__file__).resolve().parent.parent / "recipes" / "README.md",
], ids=lambda p: p.name)
def test_the_checksum_key_is_DOCUMENTED_not_only_used(doc):
    """`recipe_sha256` existed in consumer configs for months while appearing nowhere in this repo —
    every consumer that verified had invented the key locally. A key that lives only in the examples
    is a key nobody knows to set, and one no reader can look up."""
    assert RECIPE_SHA_KEY in doc.read_text(encoding="utf-8"), (
        f"{doc.name} does not document {RECIPE_SHA_KEY}")


# ─────────────────────────────────────────────────────────────────────────────────────────────────
# THE JENKINS EXAMPLE IS GROOVY, AND GROOVY EATS BACKSLASHES BEFORE THE SHELL EVER SEES THEM.
#
# Escape sequences ARE processed inside a Groovy ''' … ''' string. A backslash that is not a valid
# Groovy escape is a COMPILE error — and it takes down the adopter's entire Jenkinsfile at CPS
# compile time, before any stage runs, not just this stage.
#
# ⚠️ Measured on this PR: `\`ref\`` (backslash-backtick, meant as a shell backtick) shipped here and
# `main` parsed while this branch did not, on Groovy 2.4.21 and 4.0.22 alike. The whole suite stayed
# GREEN on it, because `_fetch_shell` reads the RAW FILE TEXT and hands it to bash — bash is happy
# with `\``, Groovy is not. The repo had already written this failure down twice (the `ps1-syntax`
# CI job exists for the identical reason on the PowerShell side, and this file's own header records
# an adversarial round where "a `\.` that is a Groovy compile error" survived the suite) and it
# happened anyway.
#
# There is no Groovy parser in this test environment, so this asserts the INVARIANT THAT MAKES THE
# CLASS IMPOSSIBLE instead of parsing: no backslash at all, except a line continuation. That is
# strictly stronger than "it happens to parse today", and it is checkable everywhere.
#
# It is also what makes `_fetch_shell` honest. Precisely: the only transformation either side applies
# is joining a backslash-newline, and both apply it, so bash's reading of the raw text and Groovy's
# output are BEHAVIOURALLY identical. (Not byte-identical -- measured, they differ by four bytes and
# two lines, because Groovy has already joined the continuations. The stronger word was in an earlier
# draft and was false, and it is the sentence a maintainer leans on to judge a new construct.)
# Without this invariant, those tests measure a string Jenkins never sees.

def test_the_jenkins_example_contains_no_groovy_escape_the_shell_would_not_see():
    # ⚠️ THE WHOLE FILE, not just the `sh` block. The first version scanned only the block, and a
    # review seeded a backslash into the `environment` stanza: the suite passed and BOTH Groovy engines
    # refused to parse. A compile error does not care which line it is on, so neither can this.
    # (Scanning only the FIRST sh block had a second hole: a file with two left one unscanned.)
    text = JENKINS.read_text(encoding="utf-8")
    assert "return " + "'" * 3 in text, "no shell block in the Jenkins step"
    offenders = []
    for n, line in enumerate(text.splitlines(), 1):
        # A trailing backslash is a line continuation: Groovy drops backslash+newline, and so does
        # the shell, so both agree. Every other backslash is an escape only ONE of them resolves.
        stripped = line[:-1] if line.endswith("\\") else line
        if "\\" in stripped:
            offenders.append(f"line {n}: {line.strip()[:90]}")
    assert not offenders, (
        "backslash escapes in the Jenkins example — Groovy resolves these before the shell sees "
        "them, so at best the shell gets different text and at worst the adopter's whole Jenkinsfile "
        "fails to compile:\n  " + "\n  ".join(offenders))


def test_both_examples_carry_the_same_verification_contract():
    """The two templates drifted once already (the Jenkins one shipped without the fetch-version
    check the Actions one had, and the suite was green). The checksum wall must not drift the same
    way: whatever one verifies, the other verifies."""
    a = ACTION.read_text(encoding="utf-8")
    j = JENKINS.read_text(encoding="utf-8")
    for token, what in [("recipe_sha256", "reads the digest key"),
                        ("tr 'A-F' 'a-f'", "accepts an uppercase digest"),
                        ("sha256sum", "computes a digest"),
                        ("shasum -a 256", "has the macOS fallback"),
                        ("NOT VERIFIED", "warns when the key is absent"),
                        ("re-sealing", "names the mundane cause first"),
                        ("64 lowercase hex", "rejects a non-digest before crying mismatch")]:
        assert token in a, f"the Actions example no longer {what}"
        assert token in j, f"the Jenkins example no longer {what}"


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_the_README_placeholder_is_refused_as_a_PLACEHOLDER_not_as_tampering(tmp_path, example):
    """The shape guard, EXECUTED. It shipped in round 1 covered only by a grep for the string
    "64 lowercase hex" — and a review seeded it by deleting the whole guard while leaving the comment
    that contains that phrase: 117 passed. A text assertion satisfied by a comment is not a test.

    The value below is copied from the README's own config block, which is the realistic first-contact
    mistake: non-empty, so without this guard it becomes a checksum MISMATCH whose first named cause
    is an unsealed `ref` bump — sending the reader to hunt a tampered download they never had."""
    r = _run_fetch(example, tmp_path, "#!/bin/sh\n",
                   sealed="<64 hex chars — RESOLVE THIS, see below; do not paste it as-is>")
    assert r.returncode != 0, "the placeholder was accepted as a digest"
    out = r.stdout + r.stderr
    assert "not a sha256 digest" in out, f"refused, but not as a placeholder: {out!r}"
    assert "checksum mismatch" not in out, f"a placeholder was reported as tampering: {out!r}"


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_an_UPPERCASE_digest_is_accepted(tmp_path, example):
    """PowerShell's `Get-FileHash` returns A-F, and the page tells Windows agents to fetch the recipe.
    Rejecting uppercase would call a CORRECT value "not a digest" and tell the reader to replace it."""
    payload = "#!/usr/bin/env bash\n# the real thing\n"
    r = _run_fetch(example, tmp_path, payload, sealed=_sha(payload).upper())
    assert r.returncode == 0, f"a legitimate uppercase digest was rejected: {r.stdout}{r.stderr}"


@pytest.mark.parametrize("example", EXECUTED, ids=lambda p: p.name)
@requires_bash
def test_the_macOS_fallback_actually_works(tmp_path, example):
    """`sha256sum` does not exist on macOS, so both templates fall back to `shasum -a 256`. Round 1
    shipped that branch measured by nothing but a grep for the string `shasum -a 256`: a review seeded
    it by dropping the branch's `| cut -d" " -f1` — so it would yield `<digest>  <path>` and never
    match — and 117 tests passed.

    ⚠️ A stub that merely FAILS does not work: the templates branch on `command -v sha256sum`, which
    a non-executable-but-present stub still satisfies — the run then takes the sha256sum branch and
    dies. `sha256sum` has to be genuinely ABSENT from PATH, which is what a macOS agent looks like.
    So PATH is replaced with a directory holding only the tools the block needs, sha256sum excluded."""
    if shutil.which("shasum") is None:
        pytest.skip("no shasum here; this asserts the fallback a macOS agent would take")
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    for tool in ("bash", "shasum", "cut", "tr", "rm", "chmod", "python3", "env", "sh", "cat", "uname",
                 "mktemp"):
        src = shutil.which(tool)
        if src:
            (fakebin / tool).symlink_to(src)
    assert not (fakebin / "sha256sum").exists()
    payload = "#!/usr/bin/env bash\n# genuine\n"
    r = _run_fetch(example, tmp_path, payload, sealed=_sha(payload), only_path=str(fakebin))
    assert r.returncode == 0, (
        f"the shasum fallback did not produce a matching digest: {r.stdout}{r.stderr}")
    assert "checksum OK" in (r.stdout + r.stderr), (
        f"the fallback ran but did not confirm a match: {r.stdout}{r.stderr}")


def test_the_actions_example_calls_the_composite_action_and_carries_no_shell():
    """Same property as the Jenkins stage: the shell lives once (recipes/action.yml). A `run:` here
    would be a copy that drifts."""
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(ACTIONS_EXAMPLE.read_text(encoding="utf-8"))
    steps = doc["jobs"]["gate"]["steps"]
    assert not [s for s in steps if "run" in s], "the Actions example carries a run: step again"
    assert any(str(s.get("uses", "")).startswith("txemi/darnlink/recipes@") for s in steps)


def test_every_run_step_of_the_composite_action_declares_a_shell():
    """A composite `run:` step without `shell:` is rejected by GitHub at load time."""
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(ACTION.read_text(encoding="utf-8"))
    assert doc["runs"]["using"] == "composite"
    runs = [s for s in doc["runs"]["steps"] if "run" in s]
    assert runs
    assert all(s.get("shell") == "bash" for s in runs)


def test_the_jenkins_example_stage_calls_the_library_and_carries_no_shell():
    """The example used to carry the whole fetch-verify-run shell, and every adopter copied it. Now the
    shell lives once, in vars/darnlinkGate.groovy: a second copy here would drift exactly like the
    seventeen Jenkinsfiles did."""
    text = JENKINS_STAGE.read_text(encoding="utf-8")
    assert "darnlinkGate()" in text
    for shell_only in ("curl", "sha256sum", "sh '" + "''"):
        assert shell_only not in text, f"the example stage carries shell again: {shell_only!r}"
    # It is Groovy too: a backslash that is not a line continuation is a compile error in the
    # adopter's whole Jenkinsfile (see the scan of the step above).
    assert not [l for l in text.splitlines() if "\\" in (l[:-1] if l.endswith("\\") else l)]


def test_the_jenkins_step_archives_the_check_report_even_on_a_red_build():
    """darnlinkGate() hands the recipe a report path and archives it in a `finally`, so the build a
    fleet report most needs (a red one) still leaves its counts; an older pin leaves no file, and
    allowEmptyArchive keeps that from failing the build."""
    text = JENKINS.read_text(encoding="utf-8")
    assert '"DARNLINK_GATE_REPORT=${env.WORKSPACE}/darnlink-check.json"' in text
    assert "} finally {" in text
    assert "archiveArtifacts artifacts: 'darnlink-check.json', allowEmptyArchive: true" in text
    # a reused workspace must not hand the previous build's counts to this one
    assert 'rm -f "$DARNLINK_GATE_REPORT"' in text


def test_every_agent_family_runs_the_ONE_shell():
    """The Windows branch must not grow a second copy of the shell: a copy is how the seventeen
    Jenkinsfiles drifted. Linux/macOS hand gateShell() to `sh`, Windows to windowsBash(); there is one
    shell block in the file, and the Windows runner uses the bash of Git for Windows without the
    agent's profile."""
    text = JENKINS.read_text(encoding="utf-8")
    assert "if (isUnix()) {" in text
    assert "sh gateShell()" in text
    assert "windowsBash(gateShell())" in text
    assert text.count("'" * 3) == 2, "one shell block, opened and closed once"
    assert "--noprofile --norc" in text
    assert "%ProgramFiles%/Git/bin/bash.exe" in text and "DARNLINK_GATE_BASH" in text
    # the step file it writes is removed even when the gate fails
    win = text[text.index("def windowsBash("):]
    assert "} finally {" in win and "rm -f .darnlink-gate-step.sh" in win


def _python3_is_broken(tmp_path, python_works):
    """A PATH whose `python3` runs nothing (the Windows Store stub) and whose `python` is either the
    real interpreter or broken too."""
    fake = tmp_path / "fakepy"
    fake.mkdir()
    stub = "#!/usr/bin/env bash\nexit 49\n"
    (fake / "python3").write_text(stub, encoding="utf-8")
    (fake / "python3").chmod(0o755)
    if python_works:
        (fake / "python").symlink_to(sys.executable)
    else:
        (fake / "python").write_text(stub, encoding="utf-8")
        (fake / "python").chmod(0o755)
    return f"{fake}:{os.environ['PATH']}"


@requires_bash
def test_a_python3_that_runs_nothing_falls_back_to_python(tmp_path):
    """Windows agents often have only `python`, and `python3` is the Store stub. The step makes a
    temporary python3 that runs python, and the whole verify-and-run path then works."""
    payload = "#!/usr/bin/env bash\n# genuine\n"
    r = _run_fetch(JENKINS, tmp_path, payload, sealed=_sha(payload),
                   only_path=_python3_is_broken(tmp_path, python_works=True))
    assert r.returncode == 0, f"the python fallback did not run the gate: {r.stdout}{r.stderr}"
    assert "python runs as python3" in r.stdout
    assert "checksum OK" in (r.stdout + r.stderr)


@requires_bash
def test_no_python_3_at_all_FAILS_instead_of_running_defaults(tmp_path):
    """Without any Python 3 the recipe cannot read darnlink-gate.json and would run an old darnlink with
    every default: the step stops first, and says why."""
    payload = "#!/usr/bin/env bash\necho RAN\n"
    r = _run_fetch(JENKINS, tmp_path, payload, sealed=_sha(payload),
                   only_path=_python3_is_broken(tmp_path, python_works=False))
    assert r.returncode != 0
    assert "no Python 3 on this agent" in r.stderr
    assert "RAN" not in r.stdout
