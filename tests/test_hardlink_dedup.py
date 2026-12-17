"""A hardlink is another directory entry for the same inode, not another file (#91).

`Path.resolve(strict=True)` collapses symlinks (#85), but two hardlinked paths are both fully
resolved and distinct. Without inode-based deduplication (`st_dev`, `st_ino`), hardlinking one
Markdown file under two names (for example `CLAUDE.md` and `AGENTS.md`) indexes the same `uuid`
twice and triggers a false-positive integrity failure.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from darnlink.cli import main
from darnlink.frontmatter_index import build_index, iter_markdown_files
from darnlink.repair import plan_repairs
from darnlink.report import Kind
from darnlink.robustify import apply_robustify, plan_robustify
from darnlink.typed_anchors import collect as collect_typed_anchors, iter_data_files, with_typed_anchors
from darnlink.yaml_refs import plan as plan_yaml_refs

UUID = "11111111-2222-3333-4444-555555555555"
OTHER_UUID = "22222222-3333-4444-5555-666666666666"
DOC = f"---\nuuid: {UUID}\n---\n\n# Instructions\n"
OTHER_DOC = f"---\nuuid: {OTHER_UUID}\n---\n\n# Other\n"


def _hardlink(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except (OSError, NotImplementedError):
        pytest.skip("hardlinks are not supported on this filesystem")


def _symlink(link: Path, target: str | Path) -> None:
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not supported on this filesystem")


def _rel_paths(root: Path) -> list[str]:
    resolved_root = root.resolve()
    return [p.relative_to(resolved_root).as_posix() for p in iter_markdown_files(root)]


def test_hardlink_to_indexed_md_is_not_a_second_file(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text(DOC, encoding="utf-8")
    _hardlink(tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md")

    assert _rel_paths(tmp_path) == ["AGENTS.md"]


def test_hardlink_does_not_make_the_uuid_ambiguous(tmp_path: Path) -> None:
    """Direct regression for #91: three hardlinked names, one inode, zero duplicates."""
    (tmp_path / "CLAUDE.md").write_text(DOC, encoding="utf-8")
    _hardlink(tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md")
    (tmp_path / ".github").mkdir()
    _hardlink(tmp_path / "CLAUDE.md", tmp_path / ".github" / "copilot-instructions.md")

    index = build_index(tmp_path)

    assert index.duplicates == {}
    assert not index.is_ambiguous(UUID)
    assert index.get(UUID) == (tmp_path / "AGENTS.md").resolve()


def test_separate_copied_md_files_with_same_uuid_are_still_duplicates(tmp_path: Path) -> None:
    """Two distinct files carrying the same uuid must still be flagged as ambiguous."""
    (tmp_path / "CLAUDE.md").write_text(DOC, encoding="utf-8")
    shutil.copyfile(tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md")

    assert _rel_paths(tmp_path) == ["AGENTS.md", "CLAUDE.md"]

    index = build_index(tmp_path)

    assert index.get(UUID) is None
    assert index.is_ambiguous(UUID)
    assert index.duplicates == {
        UUID: [(tmp_path / "AGENTS.md").resolve(), (tmp_path / "CLAUDE.md").resolve()]
    }


def test_hardlink_selection_is_deterministic_regardless_of_creation_order(tmp_path: Path) -> None:
    """Sorted walk order picks the same canonical path across creation orders and subdirs."""
    d1 = tmp_path / "first"
    d1.mkdir()
    (d1 / "zzz.md").write_text(DOC, encoding="utf-8")
    _hardlink(d1 / "zzz.md", d1 / "aaa.md")

    d2 = tmp_path / "second"
    d2.mkdir()
    (d2 / "aaa.md").write_text(DOC, encoding="utf-8")
    _hardlink(d2 / "aaa.md", d2 / "zzz.md")

    assert _rel_paths(d1) == ["aaa.md"]
    assert _rel_paths(d2) == ["aaa.md"]

    d3 = tmp_path / "subdirs"
    (d3 / "b_dir").mkdir(parents=True)
    (d3 / "a_dir").mkdir(parents=True)
    (d3 / "b_dir" / "doc.md").write_text(DOC, encoding="utf-8")
    _hardlink(d3 / "b_dir" / "doc.md", d3 / "a_dir" / "doc.md")

    assert _rel_paths(d3) == ["a_dir/doc.md"]


def test_mixed_symlink_and_hardlink_to_same_inode_yields_once(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text(DOC, encoding="utf-8")
    _symlink(tmp_path / "AGENTS.md", "CLAUDE.md")
    _hardlink(tmp_path / "CLAUDE.md", tmp_path / "COPILOT.md")

    assert _rel_paths(tmp_path) == ["CLAUDE.md"]
    index = build_index(tmp_path)
    assert index.duplicates == {}
    assert index.get(UUID) == (tmp_path / "CLAUDE.md").resolve()


def test_out_of_root_symlink_is_still_reported_when_hardlink_exists_inside_root(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "shared.md").write_text(DOC, encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    _hardlink(outside / "shared.md", root / "aaa_local.md")
    _symlink(root / "zzz_escape.md", outside / "shared.md")

    index = build_index(root)

    assert index.duplicates == {}
    assert index.get(UUID) == (root / "aaa_local.md").resolve()
    assert [p.name for p in index.out_of_root] == ["zzz_escape.md"]


def test_zero_inode_does_not_collapse_distinct_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Filesystems that report `st_ino == 0` fall back to resolved-path dedup only."""
    (tmp_path / "a.md").write_text(DOC, encoding="utf-8")
    (tmp_path / "b.md").write_text(DOC, encoding="utf-8")
    _symlink(tmp_path / "c.md", "a.md")

    real_stat = Path.stat

    def fake_stat(self: Path, *args, **kwargs):
        st = real_stat(self, *args, **kwargs)
        if self.suffix.lower() == ".md":
            return os.stat_result((
                st.st_mode, 0, st.st_dev, st.st_nlink, st.st_uid,
                st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
            ))
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)

    assert _rel_paths(tmp_path) == ["a.md", "b.md"]
    index = build_index(tmp_path)
    assert index.is_ambiguous(UUID)


def test_stat_oserror_skips_file_without_raising(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "good.md").write_text(DOC, encoding="utf-8")
    (tmp_path / "vanished.md").write_text(OTHER_DOC, encoding="utf-8")

    real_stat = Path.stat

    def flaky_stat(self: Path, *args, **kwargs):
        if self.name == "vanished.md":
            raise OSError("simulated vanish between resolve and stat")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", flaky_stat)

    assert _rel_paths(tmp_path) == ["good.md"]


def test_cli_and_repair_accept_links_to_either_hardlink_name(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text(DOC, encoding="utf-8")
    _hardlink(tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md")
    (tmp_path / "OTHER.md").write_text(OTHER_DOC, encoding="utf-8")
    (tmp_path / "README.md").write_text(
        f"---\nuuid: 33333333-4444-5555-6666-777777777777\n---\n\n"
        f"- [agents](AGENTS.md) <!-- uuid: {UUID} -->\n"
        f"- [claude](CLAUDE.md) <!-- uuid: {UUID} -->\n",
        encoding="utf-8",
    )

    assert main([str(tmp_path)]) == 0
    assert main(["check", str(tmp_path)]) == 0

    # A link whose path points at a genuinely different file still triggers CONFLICT.
    (tmp_path / "README.md").write_text(
        f"---\nuuid: 33333333-4444-5555-6666-777777777777\n---\n\n"
        f"- [wrong](OTHER.md) <!-- uuid: {UUID} -->\n",
        encoding="utf-8",
    )
    index = build_index(tmp_path)
    rep = plan_repairs(tmp_path, index)
    assert [f.kind for f in rep.findings] == [Kind.CONFLICT]


def test_robustify_anchors_plain_link_to_skipped_hardlink_name(tmp_path: Path) -> None:
    """A plain link targeting the non-canonical hardlink name still anchors to the shared file."""
    (tmp_path / "CLAUDE.md").write_text("# Instructions\n", encoding="utf-8")
    _hardlink(tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md")
    (tmp_path / "README.md").write_text(
        "---\nuuid: 33333333-4444-5555-6666-777777777777\n---\n\n[guide](CLAUDE.md)\n",
        encoding="utf-8",
    )

    plan = plan_robustify(tmp_path, create_frontmatter=True)
    assert [f.kind for f in plan.findings] == [Kind.ROBUSTIFY]
    apply_robustify(plan)

    assert "uuid:" in (tmp_path / "CLAUDE.md").read_text(encoding="utf-8")
    assert (tmp_path / "CLAUDE.md").read_text(encoding="utf-8") == (
        tmp_path / "AGENTS.md"
    ).read_text(encoding="utf-8")
    assert "<!-- uuid:" in (tmp_path / "README.md").read_text(encoding="utf-8")
    assert main(["check", str(tmp_path)]) == 0


def test_hardlinked_non_markdown_file_is_deduplicated_by_iter_data_files(tmp_path: Path) -> None:
    """`iter_data_files` follows `iter_markdown_files` rules for hardlinked typed-anchor files."""
    script = f"#!/bin/sh\n#---\n# uuid: {UUID}\n#---\necho ok\n"
    (tmp_path / "deploy.sh").write_text(script, encoding="utf-8")
    _hardlink(tmp_path / "deploy.sh", tmp_path / "alias.sh")

    data_paths = [p.relative_to(tmp_path.resolve()).as_posix() for p in iter_data_files(tmp_path)]
    assert data_paths == ["alias.sh"]

    found = collect_typed_anchors(tmp_path)
    assert found.count == 1
    merged = with_typed_anchors(build_index(tmp_path), found)
    assert merged.duplicates == {}
    assert merged.get(UUID) == (tmp_path / "alias.sh").resolve()

    # A separate copy with the same uuid is still flagged as a duplicate.
    shutil.copyfile(tmp_path / "deploy.sh", tmp_path / "copy.sh")
    merged_dup = with_typed_anchors(build_index(tmp_path), collect_typed_anchors(tmp_path))
    assert merged_dup.is_ambiguous(UUID)


def test_yaml_refs_accepts_link_to_skipped_hardlink_md_name(tmp_path: Path) -> None:
    (tmp_path / "CLAUDE.md").write_text(DOC, encoding="utf-8")
    _hardlink(tmp_path / "CLAUDE.md", tmp_path / "AGENTS.md")
    schema = {
        "type": "object",
        "properties": {
            "guide": {
                "$ref": "https://github.com/txemi/darnlink/schemas/v1/darnlink_types#/$defs/DarnlinkRef"
            }
        },
    }
    (tmp_path / "card.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    (tmp_path / "card.yaml").write_text(
        f"# yaml-language-server: $schema=card.schema.json\n"
        f"guide:\n  uuid: {UUID}\n  link: CLAUDE.md\n",
        encoding="utf-8",
    )

    findings, stats = plan_yaml_refs(tmp_path)
    assert findings == []
    assert stats["ok"] == 1
