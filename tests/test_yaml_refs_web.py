"""`darnlink yaml-refs` and web-URL references: never `ok` unseen; `--online` verifies the target like `web-check`.

Offline: the fetcher is monkeypatched (`weblinks.default_fetcher`), nothing touches the network."""
import json
from pathlib import Path

import pytest

import darnlink.weblinks as wl
from darnlink.cli import main

U = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
V = "11111111-2222-3333-4444-555555555555"
GH = "https://github.com/acme/handbook/blob/main/docs/a.md"
FORGE = "https://forge.example.test"
FORGE_URL = f"{FORGE}/acme/handbook/src/branch/main/docs/a.md"

SCHEMA = {
    "$defs": {"DarnlinkRef": {"type": "object"},
              "Card": {"type": "object", "properties": {"home": {"$ref": "#/$defs/DarnlinkRef"}}}},
    "$ref": "#/$defs/Card",
}


def _repo(tmp_path: Path, link: str, uuid: str = U) -> Path:
    (tmp_path / "schemas").mkdir()
    (tmp_path / "schemas" / "card.schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "card.yaml").write_text(
        f"# yaml-language-server: $schema=../schemas/card.schema.json\nhome:\n  uuid: {uuid}\n  link: {link}\n",
        encoding="utf-8")
    return tmp_path


def _fetcher(result, calls=None):
    def fetch(gu, token):
        if calls is not None:
            calls.append(gu)
        return result
    return fetch


def _run(root, capsys, *flags):
    rc = main(["yaml-refs", str(root), "--json", *flags])
    return rc, json.loads(capsys.readouterr().out)


def _dest(uuid):
    return (200, f"---\nuuid: {uuid}\n---\n# dest\n")


def test_web_ref_offline_is_unverified_and_not_a_failure(tmp_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(wl, "default_fetcher", _fetcher(_dest(U), calls))
    rc, out = _run(_repo(tmp_path, GH), capsys)
    assert rc == 0
    assert [f["kind"] for f in out["findings"]] == ["unverified-remote"]
    assert out["stats"]["ok"] == 0 and out["stats"]["unverified_remote"] == 1
    assert calls == []   # no network without --online


def test_web_ref_online_matching_uuid_is_ok(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(wl, "default_fetcher", _fetcher(_dest(U)))
    rc, out = _run(_repo(tmp_path, GH), capsys, "--online")
    assert rc == 0 and out["findings"] == [] and out["stats"]["ok"] == 1


def test_web_ref_online_mismatching_uuid_is_broken(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(wl, "default_fetcher", _fetcher(_dest(V)))
    rc, out = _run(_repo(tmp_path, GH), capsys, "--online")
    assert rc == 2
    assert [f["kind"] for f in out["findings"]] == ["remote-mismatch"]


def test_web_ref_online_fetch_error_is_unreachable_not_a_failure(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(wl, "default_fetcher", _fetcher((-1, None)))
    rc, out = _run(_repo(tmp_path, GH), capsys, "--online")
    assert rc == 0
    assert [f["kind"] for f in out["findings"]] == ["remote-unreachable"]


def test_web_ref_online_forgejo_url_needs_a_declared_server(tmp_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(wl, "default_fetcher", _fetcher(_dest(U), calls))
    root = _repo(tmp_path, FORGE_URL)
    rc, out = _run(root, capsys, "--online")
    assert rc == 0 and [f["kind"] for f in out["findings"]] == ["unverified-remote"] and calls == []
    rc, out = _run(root, capsys, "--online", "--forgejo", FORGE)
    assert rc == 0 and out["findings"] == [] and len(calls) == 1 and calls[0].forge is not None


def test_forgejo_flag_requires_online(tmp_path, capsys):
    assert main(["yaml-refs", str(_repo(tmp_path, GH)), "--forgejo", FORGE]) == 1
    capsys.readouterr()


def test_web_ref_online_reads_each_url_once(tmp_path, capsys, monkeypatch):
    calls = []
    monkeypatch.setattr(wl, "default_fetcher", _fetcher(_dest(U), calls))
    root = _repo(tmp_path, GH)
    (root / "data" / "card2.yaml").write_text((root / "data" / "card.yaml").read_text(encoding="utf-8"),
                                              encoding="utf-8")
    rc, _ = _run(root, capsys, "--online")
    assert rc == 0 and len(calls) == 1


def test_summary_line_unchanged_without_url_refs(tmp_path, capsys):
    """A run with no URL references prints the same summary line as before (no "unverified remote" suffix)."""
    from darnlink import yaml_refs
    rc = yaml_refs.run_cli([str(tmp_path)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "unverified remote" not in out
    assert out.rstrip().endswith("0 broken")
