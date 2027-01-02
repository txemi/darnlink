"""Feature 030: `web-check --online --urls-from FILE` verifies a given list of web links.

Every host here is under `example.test` (RFC 2606): nothing resolves, and no test touches the network — the
fetch layer is injected.
"""
import json
from pathlib import Path

import pytest

import darnlink.weblinks as wl
from darnlink.cli import _run_web_check_cli
from darnlink.urls_from import (ListedUrl, load_urls_from, render_urls_from_schema, urls_from_problems,
                                urls_from_schema)
from darnlink.weblinks import GithubUrl, check_listed_urls_online, parse_forgejo_servers

ROOT = Path(__file__).resolve().parent.parent
COMMITTED = ROOT / "src" / "darnlink" / "schemas" / "v1" / "urls_from.schema.json"
UUID = "3f9c1a2b-4d5e-6f70-8192-a3b4c5d6e7f8"
TS = "https://forge.example.test"
SERVER = parse_forgejo_servers([TS])
OK_URL = f"{TS}/acme/handbook/src/branch/main/docs/a.md"
MISSING_URL = f"{TS}/acme/handbook/src/branch/main/docs/gone.md"
PULL_URL = f"{TS}/acme/handbook/pulls/12"


@pytest.fixture(autouse=True)
def _fresh_state():
    wl._forgejo_unreachable.clear()
    wl._forgejo_repo_accessible.cache_clear()
    yield
    wl._forgejo_unreachable.clear()
    wl._forgejo_repo_accessible.cache_clear()


def _fetcher(responses, calls=None):
    """Keyed by (forge key or 'github', owner/repo, ref, path). Anything unlisted 404s."""
    def f(gu: GithubUrl, token):
        key = (gu.forge.key if gu.forge else "github", f"{gu.owner}/{gu.repo}", gu.ref, gu.path)
        if calls is not None:
            calls.append(key)
        return responses.get(key, (404, None))
    return f


OK = {(TS, "acme/handbook", "main", "docs/a.md"): (200, f"---\nuuid: {UUID}\n---\n# a\n")}


def _entry(url, file="data/a.yaml", field="/sources[0]/url"):
    return {"url": url, "file": file, "field": field}


def _write_list(tmp_path, entries, **extra):
    p = tmp_path / "urls.json"
    p.write_text(json.dumps({"urls": entries, **extra}), encoding="utf-8")
    return p


# --- the format ------------------------------------------------------------------------------

def test_the_committed_schema_is_the_generated_one():
    assert COMMITTED.read_text(encoding="utf-8") == render_urls_from_schema(), (
        "urls_from.schema.json drifted from darnlink/urls_from.py: run tools/gen_schemas.py")


def test_the_schema_is_a_valid_draft_2020_12_schema():
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.Draft202012Validator.check_schema(urls_from_schema())


GOOD = [
    {"urls": []},
    {"urls": [_entry(OK_URL)]},
    {"$schema": "./urls_from.schema.json", "urls": [_entry(OK_URL), _entry("http://x.example.test/a")]},
]
BAD = [
    [],
    {},
    {"urls": {}},
    {"urls": [], "extra": 1},
    {"$schema": 3, "urls": []},
    {"urls": ["x"]},
    {"urls": [{"url": OK_URL, "file": "a"}]},
    {"urls": [{**_entry(OK_URL), "line": 3}]},
    {"urls": [_entry("")]},
    {"urls": [_entry("ftp://x.example.test/a")]},
    {"urls": [_entry("https://")]},
    {"urls": [_entry("http://")]},
    {"urls": [_entry("docs/a.md")]},
    {"urls": [_entry(OK_URL + " and prose")]},
    {"urls": [_entry(OK_URL, file="")]},
    {"urls": [_entry(OK_URL, field="a\nb")]},
    {"urls": [_entry(OK_URL, file=3)]},
    # A trailing newline: Python's `$` would match before it, so the patterns end with a lookahead.
    {"urls": [_entry(OK_URL + "\n")]},
    {"urls": [_entry(OK_URL, file="a.yaml\n")]},
    {"urls": [_entry(OK_URL, field="/u\n")]},
]


@pytest.mark.parametrize("doc", GOOD)
def test_a_valid_document_passes_both_checks(doc):
    assert urls_from_problems(doc) == []
    jsonschema = pytest.importorskip("jsonschema")
    assert list(jsonschema.Draft202012Validator(urls_from_schema()).iter_errors(doc)) == []


@pytest.mark.parametrize("doc", BAD)
def test_an_invalid_document_fails_both_checks(doc):
    """The run-time check and the published schema agree: neither accepts what the other rejects."""
    assert urls_from_problems(doc) != []
    jsonschema = pytest.importorskip("jsonschema")
    assert list(jsonschema.Draft202012Validator(urls_from_schema()).iter_errors(doc)) != []


def test_load_reads_the_entries_or_says_why_not(tmp_path):
    p = _write_list(tmp_path, [_entry(OK_URL)])
    assert load_urls_from(p) == ([ListedUrl(OK_URL, "data/a.yaml", "/sources[0]/url")], [])
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    entries, problems = load_urls_from(bad)
    assert entries == [] and "not valid JSON" in problems[0]
    entries, problems = load_urls_from(tmp_path / "absent.json")
    assert entries == [] and "cannot read" in problems[0]


# --- the check -------------------------------------------------------------------------------

def test_each_entry_is_judged_like_a_markdown_link_and_reported_against_its_file(tmp_path):
    entries = [ListedUrl(OK_URL, "data/a.yaml", "/a"), ListedUrl(MISSING_URL, "data/b.yaml", "/b"),
               ListedUrl(PULL_URL, "data/c.yaml", "/c")]
    findings = check_listed_urls_online(tmp_path, entries, fetcher=_fetcher(OK), forgejo=SERVER,
                                        forgejo_token="fj")
    assert [(f.kind, f.file) for f in findings] == [
        ("web_ok", tmp_path / "data/a.yaml"), ("web_not_found", tmp_path / "data/b.yaml"),
        ("web_unverifiable", tmp_path / "data/c.yaml")]
    assert all("--urls-from" in f.detail for f in findings)
    assert ["(field /a)" in findings[0].detail, "(field /b)" in findings[1].detail,
            "(field /c)" in findings[2].detail] == [True] * 3


def test_two_fields_listing_one_missing_url_give_distinct_findings(tmp_path):
    """A short field is a substring of most details (`4` in `404s`): the whole marker is what is tested."""
    entries = [ListedUrl(MISSING_URL, "a.yaml", "4"), ListedUrl(MISSING_URL, "a.yaml", "40")]
    one, two = check_listed_urls_online(tmp_path, entries, fetcher=_fetcher(OK), forgejo=SERVER, forgejo_token="fj")
    assert (one.kind, two.kind) == ("web_not_found", "web_not_found")
    assert "(field 4)" in one.detail and "(field 40)" in two.detail and one.detail != two.detail


def test_a_listed_url_is_never_anchored_even_without_a_uuid_in_its_destination(tmp_path):
    plain = {(TS, "acme/handbook", "main", "docs/a.md"): (200, "# no frontmatter\n")}
    (f,) = check_listed_urls_online(tmp_path, [ListedUrl(OK_URL, "a.yaml", "/u")], fetcher=_fetcher(plain),
                                    forgejo=SERVER, forgejo_token="fj")
    assert f.kind == "web_ok" and f.anchored_uuid is None


def test_a_repeated_url_is_fetched_once(tmp_path):
    calls = []
    entries = [ListedUrl(OK_URL, "a.yaml", "/1"), ListedUrl(OK_URL, "b.yaml", "/2")]
    findings = check_listed_urls_online(tmp_path, entries, fetcher=_fetcher(OK, calls), forgejo=SERVER,
                                        forgejo_token="fj")
    assert [f.kind for f in findings] == ["web_ok", "web_ok"] and len(calls) == 1


# --- through the command line ----------------------------------------------------------------

def _args(tmp_path, listing, *more):
    return [str(tmp_path), "--online", "--forgejo", TS, "--urls-from", str(listing), "--json", *more]


def test_the_cli_checks_only_the_list_and_fails_on_a_missing_destination(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FORGEJO_TOKEN", "fj")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    # A Markdown link in the tree that would 404: not walked, so it cannot fail the run.
    (tmp_path / "x.md").write_text(f"[gone]({MISSING_URL})\n", encoding="utf-8")
    listing = _write_list(tmp_path, [_entry(OK_URL)])
    assert _run_web_check_cli(_args(tmp_path, listing), fetcher=_fetcher(OK)) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["web_ok"], out["web_not_found"], out["listed"], out["urls_from"]) == (1, 0, 1, str(listing))
    listing = _write_list(tmp_path, [_entry(OK_URL), _entry(MISSING_URL, file="data/b.yaml")])
    assert _run_web_check_cli(_args(tmp_path, listing), fetcher=_fetcher(OK)) == 4
    out = json.loads(capsys.readouterr().out)
    assert [(x["kind"], Path(x["file"]).name) for x in out["findings"]] == [
        ("web_ok", "a.yaml"), ("web_not_found", "b.yaml")]


def test_write_changes_nothing_for_a_listed_url(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FORGEJO_TOKEN", "fj")
    listing = _write_list(tmp_path, [_entry(OK_URL)])
    before = listing.read_bytes()
    assert _run_web_check_cli(_args(tmp_path, listing, "--write"), fetcher=_fetcher(OK)) == 0
    assert json.loads(capsys.readouterr().out)["wrote"] == 0 and listing.read_bytes() == before


def test_the_cli_refuses_the_list_without_online(tmp_path, capsys):
    listing = _write_list(tmp_path, [_entry(OK_URL)])
    assert _run_web_check_cli([str(tmp_path), "--urls-from", str(listing)]) == 1
    assert "--urls-from requires --online" in capsys.readouterr().err


def test_an_invalid_list_exits_1_before_any_fetch(tmp_path, capsys):
    calls = []
    listing = _write_list(tmp_path, [_entry("docs/a.md")])
    assert _run_web_check_cli(_args(tmp_path, listing), fetcher=_fetcher(OK, calls)) == 1
    assert calls == [] and "urls[0].url must start with http:// or https://" in capsys.readouterr().err


def test_links_to_refuses_a_list_instead_of_ignoring_it(tmp_path, capsys):
    listing = _write_list(tmp_path, [_entry(OK_URL)])
    assert _run_web_check_cli([str(tmp_path), "--links-to", "acme/handbook", "--forgejo", TS,
                               "--urls-from", str(listing)]) == 1
    assert "--urls-from" in capsys.readouterr().err


def test_own_max_is_refused_with_a_list(tmp_path, capsys):
    listing = _write_list(tmp_path, [_entry(OK_URL)])
    assert _run_web_check_cli(_args(tmp_path, listing, "--own", "acme", "--own-max", "5"), fetcher=_fetcher(OK)) == 1
    assert "--own-max cannot be combined with --urls-from" in capsys.readouterr().err


@pytest.mark.parametrize("file", ["/etc/passwd", "\\srv\\share\\a.yaml", "C:/a.yaml", "C:a.yaml", "..", "../a.yaml",
                                  "data/../../a.yaml", "data\\..\\a.yaml", "data/..",
                                  "1:x", "\u00e9:x", "::x", "\u2028:x"])
def test_a_file_outside_the_repository_is_rejected_by_code_and_schema(file):
    jsonschema = pytest.importorskip("jsonschema")
    doc = {"urls": [_entry(OK_URL, file=file)]}
    assert urls_from_problems(doc)
    assert not jsonschema.Draft202012Validator(urls_from_schema()).is_valid(doc)


@pytest.mark.parametrize("file", ["a.yaml", "data/a.yaml", "data/a..b.yaml", "..hidden/a.yaml", "data/.../a.yaml"])
def test_a_relative_file_is_accepted_by_code_and_schema(file):
    jsonschema = pytest.importorskip("jsonschema")
    doc = {"urls": [_entry(OK_URL, file=file)]}
    assert urls_from_problems(doc) == []
    assert jsonschema.Draft202012Validator(urls_from_schema()).is_valid(doc)


@pytest.mark.parametrize("flags", [["--exclude", "vendor"], ["--ignore-block", "toc"], ["--include-mermaid"]])
def test_walk_options_are_refused_with_a_list(tmp_path, capsys, flags):
    listed = _write_list(tmp_path, [_entry(OK_URL)])
    assert _run_web_check_cli([str(tmp_path), "--online", "--urls-from", str(listed), *flags]) == 1
    assert f"{flags[0]} cannot be combined with --urls-from" in capsys.readouterr().err

