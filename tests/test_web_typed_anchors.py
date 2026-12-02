"""Feature 022: `web-check` reads a remote destination's whole-file anchor with the rules of a local target.

One test per scenario of `specs/022-web-check-typed-anchors/spec.md`. The fetch layer is injected, as in the
other web suites: no test touches the network, and every forge host is github.com (never contacted) or under
`example.test`.
"""
import json
from pathlib import Path

import pytest

import darnlink
import darnlink.weblinks as wl
from darnlink.typed_anchors import collect
from darnlink.weblinks import (GithubUrl, _destination_anchors, _RemoteSchemas, check_web_links_online,
                               parse_forgejo_servers, parse_github_url)

PINNED_TEXT = (Path(darnlink.__file__).parent / "schemas" / "v1" / "darnlink_types.schema.json").read_text(
    encoding="utf-8")
H1 = "aaaaaaaa-1111-4111-8111-111111111111"
J1 = "bbbbbbbb-2222-4222-8222-222222222222"
C1 = "cccccccc-3333-4333-8333-333333333333"
M1 = "dddddddd-4444-4444-8444-444444444444"
OTHER = "eeeeeeee-5555-4555-8555-555555555555"

BASE = "https://github.com/someone/data/blob/main"
HOST_SCHEMA = json.dumps({"type": "object", "properties": {
    "uuid": {"$ref": "darnlink_types.schema.json#/$defs/DarnlinkAnchor"}, "name": {"type": "string"}}})
PLAIN_SCHEMA = json.dumps({"type": "object", "properties": {"uuid": {"type": "string"}}})

FILES = {
    "inv/host.yaml": f"# yaml-language-server: $schema=../schemas/host.schema.json\nuuid: {H1}\nname: web\n",
    "inv/host.json": json.dumps({"$schema": "../schemas/host.schema.json", "uuid": J1, "name": "db"}),
    "tools/deploy.sh": f"#!/bin/sh\n# Deploys.\n#---\n# uuid: {C1}\n#---\nset -eu\n",
    "docs/a.md": f"---\nuuid: {M1}\n---\n# A\n",
    "schemas/host.schema.json": HOST_SCHEMA,
    "schemas/darnlink_types.schema.json": PINNED_TEXT,
}


@pytest.fixture(autouse=True)
def _no_ambient_tokens(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("FORGEJO_TOKEN", raising=False)
    wl._forgejo_unreachable.clear()
    yield
    wl._forgejo_unreachable.clear()


def _w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def _fetcher(files, calls=None):
    """Serves `files` (repo path -> text) for any repository; unlisted -> 404. Records (path, token) in `calls`."""
    def f(gu: GithubUrl, token):
        if calls is not None:
            calls.append((gu.path, token))
        text = files.get(gu.path)
        return (200, text) if text is not None else (404, None)
    return f


def _run(tmp_path, links, files=FILES, token="t", calls=None, **kw):
    body = "".join(f"- [x]({href})" + (f" <!-- web-uuid: {u} -->" if u else "") + "\n" for href, u in links)
    _w(tmp_path / "README.md", f"# Links\n\n{body}")
    findings, edits = check_web_links_online(tmp_path, token, _fetcher(files, calls), **kw)
    return findings, edits


def _kinds(tmp_path, links, **kw):
    findings, _ = _run(tmp_path, links, **kw)
    return [f.kind for f in findings]


# --- the three typed kinds match --------------------------------------------------------------------------------

def test_an_anchored_link_to_a_typed_yaml_matches(tmp_path):
    assert _kinds(tmp_path, [(f"{BASE}/inv/host.yaml", H1)]) == ["web_ok"]


def test_an_anchored_link_to_a_typed_json_matches(tmp_path):
    assert _kinds(tmp_path, [(f"{BASE}/inv/host.json", J1)]) == ["web_ok"]


def test_an_anchored_link_to_a_code_block_matches(tmp_path):
    assert _kinds(tmp_path, [(f"{BASE}/tools/deploy.sh", C1)]) == ["web_ok"]


def test_a_plain_link_to_a_typed_yaml_is_anchored_with_its_uuid(tmp_path):
    findings, edits = _run(tmp_path, [(f"{BASE}/inv/host.yaml", None)])
    assert [(f.kind, f.anchored_uuid) for f in findings] == [("web_anchor", H1)]
    assert f"<!-- web-uuid: {H1} -->" in edits[tmp_path / "README.md"]


def test_a_wrong_uuid_is_a_mismatch(tmp_path):
    findings, _ = _run(tmp_path, [(f"{BASE}/inv/host.yaml", OTHER), (f"{BASE}/inv/host.json", OTHER),
                                  (f"{BASE}/tools/deploy.sh", OTHER)])
    assert [f.kind for f in findings] == ["web_mismatch"] * 3
    assert all("destination uuid" in f.detail for f in findings)


# --- a schema whose anchor cannot be read is never a false mismatch -----------------------------------------------

def test_a_schema_that_404s_is_unverifiable_not_a_mismatch(tmp_path):
    files = {k: v for k, v in FILES.items() if k != "schemas/host.schema.json"}
    findings, edits = _run(tmp_path, [(f"{BASE}/inv/host.yaml", H1), (f"{BASE}/inv/host.json", J1),
                                      (f"{BASE}/inv/host.yaml", None)], files=files)
    assert [f.kind for f in findings] == ["web_unverifiable"] * 3
    assert all("schema" in f.detail for f in findings)
    assert edits == {}


def test_an_unparsable_or_untyped_schema_is_unverifiable(tmp_path):
    for schema in ("{not json", PLAIN_SCHEMA):
        files = dict(FILES, **{"schemas/host.schema.json": schema})
        assert _kinds(tmp_path, [(f"{BASE}/inv/host.yaml", H1)], files=files) == ["web_unverifiable"]


def test_a_schema_path_that_leaves_the_repository_is_unverifiable(tmp_path):
    files = dict(FILES, **{"inv/host.yaml": f"# yaml-language-server: $schema=../../x.schema.json\nuuid: {H1}\n"})
    assert _kinds(tmp_path, [(f"{BASE}/inv/host.yaml", H1)], files=files) == ["web_unverifiable"]


def test_a_code_block_still_anchors_a_yaml_whose_schema_cannot_be_read(tmp_path):
    """As locally (`_one_file`): the block is read first, and an unreadable schema does not hide it."""
    files = {"inv/host.yaml": f"# yaml-language-server: $schema=../schemas/gone.schema.json\n#---\n# uuid: {C1}\n"
                              f"#---\nuuid: {H1}\n"}
    assert _kinds(tmp_path, [(f"{BASE}/inv/host.yaml", C1)], files=files) == ["web_ok"]


# --- fetching the schema ------------------------------------------------------------------------------------------

def test_the_schema_is_fetched_once_per_url_with_the_links_token(tmp_path):
    calls = []
    _run(tmp_path, [(f"{BASE}/inv/host.yaml", H1), (f"{BASE}/inv/host.json", J1)], calls=calls, token="tok")
    schema_calls = [c for c in calls if c[0].startswith("schemas/")]
    assert sorted(schema_calls) == [("schemas/darnlink_types.schema.json", "tok"), ("schemas/host.schema.json", "tok")]


def test_a_forgejo_destination_fetches_its_schema_from_the_same_server_with_its_own_token(tmp_path):
    forge = "https://forge.example.test"
    calls = []
    findings, _ = _run(tmp_path, [(f"{forge}/someone/data/src/branch/main/inv/host.yaml", H1)], token="gh-token",
                       calls=calls, forgejo=parse_forgejo_servers([forge]), forgejo_token="fj-token")
    assert [f.kind for f in findings] == ["web_ok"]
    assert ("schemas/host.schema.json", "fj-token") in calls
    assert all(token == "fj-token" for _, token in calls)


# --- Markdown unchanged -------------------------------------------------------------------------------------------

def test_a_markdown_destination_is_read_from_its_frontmatter_as_before(tmp_path):
    findings, _ = _run(tmp_path, [(f"{BASE}/docs/a.md", M1), (f"{BASE}/docs/a.md", OTHER)])
    assert [f.kind for f in findings] == ["web_ok", "web_mismatch"]


def test_a_non_markdown_file_with_a_frontmatter_keeps_being_read_from_it(tmp_path):
    files = {"page.html": f"---\nuuid: {M1}\n---\n<p>hi</p>\n"}
    assert _kinds(tmp_path, [(f"{BASE}/page.html", M1)], files=files) == ["web_ok"]


# --- one rule for both sides --------------------------------------------------------------------------------------

def test_the_shared_rule_gives_the_same_whole_file_anchor_as_the_local_scan(tmp_path):
    for rel, text in FILES.items():
        _w(tmp_path / rel, text)
    local = collect(tmp_path)
    schemas = _RemoteSchemas(_fetcher(FILES))
    for rel in ("inv/host.yaml", "inv/host.json", "tools/deploy.sh"):
        local_whole = [u for e, u in local.anchors[(tmp_path / rel).resolve()] if e == ""]
        gu = parse_github_url(f"{BASE}/{rel}")
        status, web_whole = _destination_anchors(gu, FILES[rel], "t", schemas)
        assert (status, web_whole) == ("valid", local_whole), rel
        assert local_whole


# --- feature 023: the `x-darnlink` root key ----------------------------------------------------------------------

def test_an_anchored_link_to_a_json_with_an_x_darnlink_key_matches(tmp_path):
    files = {"schemas/gen.schema.json": json.dumps({"$schema": "https://json-schema.org/draft/2020-12/schema",
                                                    "x-darnlink": {"uuid": OTHER}, "type": "object"})}
    findings, _ = _run(tmp_path, [(f"{BASE}/schemas/gen.schema.json", OTHER),
                                  (f"{BASE}/schemas/gen.schema.json", H1)], files=files)
    assert [f.kind for f in findings] == ["web_ok", "web_mismatch"]
