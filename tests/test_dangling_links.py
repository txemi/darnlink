"""Feature 015 — `dangling`: a plain link whose target does not exist.

Today such a link falls out of the scan silently: it is not `unresolvable` (that is a *robust* link
whose uuid died) and not `robustify` (there is nothing to anchor). `_anchor_target` returns None both
for "the target is not anchorable" and for "the target is not there", and the caller cannot tell the
two apart. This feature names the second case.

Report-only: nothing is ever written in response to a `dangling` finding (FR-042).
"""
import sys
import pytest
from pathlib import Path

from darnlink.report import Kind
from darnlink.robustify import plan_robustify, apply_robustify

U_A = "aaaaaaaa-1111-2222-3333-444444444444"
MARK_LINKS = "<!-- darnlink-ignore-links -->"
MARK_FILE = "<!-- darnlink-ignore-file -->"


def _w(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _dangling(result, f: Path | None = None):
    return [x for x in result.findings
            if x.kind is Kind.DANGLING and (f is None or x.file == f)]


def test_acceptance_three_missing_targets_of_any_kind(tmp_path):
    """Cornerstone (FR-041/FR-043): .md, non-.md and a directory — three findings, nothing written."""
    doc = tmp_path / "doc.md"
    text = f"---\nuuid: {U_A}\n---\n\n[x](nope.md)\n[y](nope.csv)\n[z](nope/)\n"
    _w(doc, text)

    result = plan_robustify(tmp_path)
    apply_robustify(result)

    assert len(_dangling(result, doc)) == 3
    assert doc.read_text(encoding="utf-8") == text  # FR-042: report-only, byte-for-byte


def test_no_finding_once_the_targets_exist(tmp_path):
    """The other half of the acceptance test: create them and the findings disappear."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[y](there.csv)\n[z](dir/)\n")
    _w(tmp_path / "there.csv", "col\n")
    (tmp_path / "dir").mkdir()

    assert _dangling(plan_robustify(tmp_path)) == []


def test_existing_but_non_anchorable_target_is_not_dangling(tmp_path):
    """FR-044: a `.png` that IS there stays invisible — it was never anchorable, and that is fine.

    This is the distinction the feature exists to draw: 'not anchorable' and 'not there' used to be
    the same `None`.
    """
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[img](logo.png)\n")
    _w(tmp_path / "logo.png", "not really a png\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_directory_without_readme_is_not_dangling(tmp_path):
    """A real directory with no README is feature 012's business (create_readme), not a dead link."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[d](sub/)\n")
    (tmp_path / "sub").mkdir()

    assert _dangling(plan_robustify(tmp_path)) == []


def test_external_and_fragment_links_never_dangle(tmp_path):
    """FR-046: schemes, protocol-relative and bare fragments are not local paths."""
    _w(tmp_path / "doc.md",
       f"---\nuuid: {U_A}\n---\n\n[a](https://example.com/nope.md)\n[b](mailto:x@y.z)\n"
       f"[c](//example.com/nope.md)\n[d](#section)\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_fragment_is_stripped_before_resolving(tmp_path):
    """FR-046: `file.md#sec` is judged by `file.md` — present means no finding, absent means one."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[a](there.md#sec)\n[b](gone.md#sec)\n")
    _w(tmp_path / "there.md", "# there\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and "gone.md#sec" in found[0].detail


def test_percent_encoded_path_that_exists_is_not_dangling(tmp_path):
    """FR-047: `my%20file.md` denotes `my file.md`. Judging it literally would cry wolf.

    darnlink's `resolve_href` does not decode, so a naive existence check on the raw href would
    report every percent-encoded link in the fleet — the kind of false positive that gets a gate
    bypassed.
    """
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[a](my%20file.md)\n")
    _w(tmp_path / "my file.md", "# spaces\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_code_spans_and_fences_are_not_links(tmp_path):
    """FR-045: composes with the existing span handling — an example is not a link."""
    _w(tmp_path / "doc.md",
       f"---\nuuid: {U_A}\n---\n\n`[a](nope.md)`\n\n```\n[b](nope.md)\n```\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_ignore_links_marker_suppresses_dangling(tmp_path):
    """FR-045: a file that opted out as a SOURCE reports nothing about its own links."""
    _w(tmp_path / "gen.md", f"---\nuuid: {U_A}\n---\n{MARK_LINKS}\n\n[x](nope.md)\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_ignore_file_marker_suppresses_dangling(tmp_path):
    """FR-045: an opted-out file is not scanned as a source at all."""
    _w(tmp_path / "out.md", f"---\nuuid: {U_A}\n---\n{MARK_FILE}\n\n[x](nope.md)\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_stale_robust_link_is_a_repair_not_a_dangling(tmp_path):
    """FR-048: the uuid is the authority. A robust link whose path drifted is about to be fixed."""
    _w(tmp_path / "target.md", f"---\nuuid: {U_A}\n---\n# t\n")
    _w(tmp_path / "doc.md",
       f"---\nuuid: bbbbbbbb-1111-2222-3333-444444444444\n---\n\n"
       f"[t](old/where.md) <!-- uuid: {U_A} -->\n")

    # A robust link is not a plain link, so the robustify pass must not claim it.
    assert _dangling(plan_robustify(tmp_path)) == []


def test_finding_names_the_link_and_the_resolved_path(tmp_path):
    """FR-041: the report has to be actionable without opening the file."""
    _w(tmp_path / "sub" / "doc.md", f"---\nuuid: {U_A}\n---\n\n[x](../gone.md)\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1
    assert "../gone.md" in found[0].detail
    assert "gone.md" in found[0].detail
    assert found[0].file == tmp_path / "sub" / "doc.md"


def test_check_reports_dangling_without_changing_the_exit_code(tmp_path, capsys):
    """FR-049: the whole rollout depends on this.

    If `dangling` moved the exit code, every consumer repo would go red the moment it upgraded, and
    its only escape would be *lowering* its mode — turning a one-way ratchet into a relaxation. So
    the core names the finding and the gate recipe decides whether it bites.
    """
    from darnlink.cli import main

    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[x](nope.md)\n")

    code = main(["check", str(tmp_path)])
    out = capsys.readouterr().out

    assert code == 0                      # clean: nothing to repair, nothing to robustify
    assert "dangling" in out              # but not silent: the count is stated
    # …and not enumerated. On the trees this axis lands on, one line per finding would bury the
    # findings that actually gate the build. `--json` carries them for machines; the gate recipe
    # prints them when its dangling axis is switched on.
    assert "nope.md" not in out


def test_check_json_carries_dangling_on_its_own_axis(tmp_path, capsys):
    import json as _json

    from darnlink.cli import main

    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[x](nope.csv)\n")

    code = main(["check", str(tmp_path), "--json"])
    payload = _json.loads(capsys.readouterr().out)

    assert code == 0 and payload["exit_code"] == 0
    assert payload["dangling"]["count"] == 1
    assert payload["integrity"]["failed"] is False and payload["strict"]["failed"] is False


def test_image_embed_with_a_missing_target_is_reported(tmp_path):
    """FR-050: `![alt](gone.png)` is a path in a Markdown document like any other.

    The pre-#74 `MD_LINK_RE` never excluded embeds, so they always travelled the plain-link path — they just died
    silently at `_anchor_target`, a `.png` being unanchorable. Naming the dangling case makes that
    visible, so it is pinned here as a decision rather than left to a regex.
    """
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n![shot](gone.png)\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and "gone.png" in found[0].detail


def test_image_embed_that_exists_is_not_reported(tmp_path):
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n![shot](there.png)\n")
    _w(tmp_path / "there.png", "bytes\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_finding_carries_the_line_number(tmp_path):
    """FR-041: `file` alone means hunting for the link by hand in a long document."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\nfiller\n\n[x](gone.md)\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and found[0].detail.startswith("line 7:")


def test_encoded_absolute_path_does_not_escape_the_local_rule(tmp_path):
    """An encoded href can decode into something FR-046 excludes — the rule must apply to both.

    `%2Fetc%2Fpasswd` passes `is_local_relative` while encoded, so judging only the raw spelling
    would let the encoding walk around the rule: the finding would be suppressed merely because
    `/etc/passwd` happens to exist on the machine running the scan.
    """
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[x](%2Fetc%2Fpasswd)\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_encoded_scheme_is_not_reported(tmp_path):
    """The mirror case: `http%3A//example.com` decodes to a URL, which is never a dangling path."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[x](http%3A//example.com/nope.md)\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_missing_encoded_path_reports_the_decoded_target(tmp_path):
    """When it IS dangling, name the path the link denotes — that is the one to look for on disk."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[x](my%20missing%20file.md)\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1
    assert "my missing file.md" in found[0].detail   # decoded, not %20
    assert "my%20missing%20file.md" in found[0].detail  # and the link as written


def test_image_embed_with_an_empty_alt_is_reported(tmp_path):
    """FR-051: `![](gone.png)` — the shape pandoc emits for every image in a converted .docx/.odt.

    The pre-#74 `MD_LINK_RE` required at least one character of link text, so a link whose text is empty did not
    match *at all*. That is the worst failure mode a gate has: the link was not reported as bad, it
    was absent, and the axis printed `dangling: 0` over a tree full of broken embeds. Regression
    #52 — measured on one real corpus in its own gate scope: 127 links with empty text, 7 of them
    pointing at a target that does not exist, and the axis reported `dangling: 0`.
    """
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n![](gone.png)\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and "gone.png" in found[0].detail


def test_empty_alt_image_that_exists_is_not_reported(tmp_path):
    """The other half of the pin: widening the regex must not invent findings."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n![](there.png)\n")
    _w(tmp_path / "there.png", "bytes\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_pandoc_attribute_suffix_does_not_hide_the_target(tmp_path):
    """#52 reported the `{width="…"}` suffix as the cause. It is not — but it must keep working.

    `![alt](x){width="1.1in"}` was already visible: the regex stops at the `)` and never looks at
    what follows. This pins that the suffix does not hide the target; that the suffix stays OUT of
    the match span is a separate property, and it needs a separate test — see
    `test_robustify.test_write_leaves_any_pandoc_attribute_suffix_untouched`, because detection
    alone cannot tell the two apart.
    """
    _w(tmp_path / "doc.md", f'---\nuuid: {U_A}\n---\n\n![](gone.png){{width="1.1in"}}\n')

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and "gone.png" in found[0].detail


def test_a_plain_link_with_empty_text_is_reported_too(tmp_path):
    """Not an image-only bug: `[](gone.md)` was equally invisible, and is a link like any other."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[](gone.md)\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and "gone.md" in found[0].detail


def test_a_non_empty_alt_with_the_pandoc_suffix_is_still_seen(tmp_path):
    """The other half of the suffix pin: a link WITH text and a `{…}` suffix must keep working.

    The old regex already matched this one, so it guards the direction the empty-alt cases cannot:
    that widening the *text* did not disturb a link that was never affected.
    """
    _w(tmp_path / "doc.md", f'---\nuuid: {U_A}\n---\n\n![shot](gone.png){{width="1.1in"}}\n')

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and "gone.png" in found[0].detail


def test_whitespace_around_a_destination_is_stripped_now(tmp_path):
    """INVERTED by #74, as this test's earlier version said it must be (it pinned the opposite).

    `[x]( B.md )` denotes `B.md` in CommonMark. Before the link scanner, darnlink kept the spaces in
    the destination and reported a dead link while `B.md` was on disk — a false red, deliberately
    left in place until the destination was read by a real scanner instead of an edge strip. The
    scanner (`links.scan_links`) separates the destination from the whitespace around it, so the
    link resolves, and robustify anchors it while writing the spaces back exactly as they were.
    """
    u_b = "bbbbbbbb-1111-2222-3333-444444444444"
    _w(tmp_path / "B.md", f"---\nuuid: {u_b}\n---\n# B\n")
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[x]( B.md )\n")

    result = plan_robustify(tmp_path)
    assert _dangling(result) == [], "the whitespace around the destination is read as part of it again"
    # new_content keeps the file's own line endings: CRLF where Windows' write_text put them.
    written = result.new_content[tmp_path / "doc.md"].replace("\r\n", "\n")
    assert written.endswith(f"[x]( B.md ) <!-- uuid: {u_b} -->\n")


def test_a_plain_link_with_only_a_trailing_space_is_anchored_now(tmp_path):
    """INVERTED by #74, as its earlier version said it must be (sibling of the test above).

    #67 fixed this shape for `repair` and named `_anchor_target` as a site sharing the bug, deferred
    to #74: `names_md("old/B.md ")` was true (stripped) while `_anchor_target` resolved the
    UNSTRIPPED href and found nothing. The scanner no longer puts the trailing space in the href, so
    the link resolves and is anchored on every OS (on Windows it already was, because Win32 drops a
    trailing space from a path component).
    """
    _w(tmp_path / "old" / "B.md", f"---\nuuid: {U_A}\n---\n# B\n")
    _w(tmp_path / "A.md", "[x](old/B.md )\n")  # trailing space only, no uuid comment yet: plain

    result = plan_robustify(tmp_path)
    assert _dangling(result) == [], result.findings
    assert any(f.kind is Kind.ROBUSTIFY for f in result.findings), result.findings
    written = result.new_content[tmp_path / "A.md"].replace("\r\n", "\n")  # CRLF on Windows
    assert written == f"[x](old/B.md ) <!-- uuid: {U_A} -->\n"


def test_balanced_parentheses_in_a_destination_are_not_truncated(tmp_path):
    """#71: CommonMark allows balanced parentheses in a destination; `[^)]+` stopped at the first.

    The link was cut short and reported dead while the file was on disk — and the report **concealed
    the cut**, because its own `(resolves to …)` wrapper supplied the missing parenthesis, so the
    truncated path read as complete and correct. Someone checking it finds the file present and
    concludes the *gate* is broken, which is how an axis gets switched off rather than fixed.

    The shape is not exotic: it is what document systems name their attachments
    (`Log%20Analysis%20(February).docx`). Measured on the fleet: **266** links of this shape.
    """
    _w(tmp_path / "Log%20Analysis%20(February).docx", "x\n")
    _w(tmp_path / "doc.md",
       f"---\nuuid: {U_A}\n---\n\n[r](Log%20Analysis%20(February).docx)\n")

    assert _dangling(plan_robustify(tmp_path)) == []


def test_a_truncated_destination_is_still_reported_when_it_really_is_missing(tmp_path):
    """The other half: widening the grammar must not hide a genuinely dead link of the same shape."""
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[r](gone%20(Parte%201).docx)\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 1 and "gone%20(Parte%201).docx" in found[0].detail


def test_nesting_beyond_two_levels_is_read_now(tmp_path):
    """INVERTED by #74: the old regex stopped at two levels of nesting; the scanner reads 32 (cmark's
    bound), and a deeper single-line destination is still read whole by its spaced rung.

    The pattern this replaced was pinned here as truncating triple nesting at `a(b(c(d`. The scanner
    counts depth, so the destination is whole and the file on disk is found.
    """
    _w(tmp_path / "a(b(c(d)e)f).md", "x\n")
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[r](a(b(c(d)e)f).md)\n")

    assert _dangling(plan_robustify(tmp_path)) == [], "triple nesting is truncated again"


def test_an_unbalanced_paren_must_not_swallow_the_next_link(tmp_path):
    """The guard that the first version of this change did not have, and needed most.

    `[^()]` matches `[`, `]` and newlines, so an **unmatched** `(` in one destination let the
    balanced branch pair it with that link's own `)` and keep running until some later lone `)`.
    Everything between was absorbed — and `finditer` never restarts inside a match, so a healthy
    link caught in that span **ceased to exist for the tool**. A false green, produced by the very
    change whose comment forbids trading a false red for one.

    `cmark` sees exactly one link here, `t.md`. What darnlink must not do is see zero.

    The fix is CommonMark's own rule rather than a patch: a destination outside `<…>` cannot
    contain whitespace, so `[^()\\s]` makes the branch stop at the first space and the input falls
    to the `|[^)]+` fallback — i.e. back to the pre-change behaviour, which was wrong but visible.

    The link scanner (#74) keeps the property with its own rules: CommonMark rejects the
    destination (the space), and the one-line spaced rung refuses any span holding a `[`, so the
    input reaches the same `[^)]+` fallback.

    ⚠️ This replaces a test that asserted prose after a link is not swallowed. That one was a
    tautology: no variant of this pattern can cross a bare `)`, so the aside was never at risk, and
    the seed it claimed to guard against left it green.
    """
    _w(tmp_path / "t.md", "# t\n")
    _w(tmp_path / "doc.md",
       f"---\nuuid: {U_A}\n---\n\n[a](f(x.md) blah [b](t.md) tail)\n")

    found = _dangling(plan_robustify(tmp_path))
    detalles = " ".join(f.detail for f in found)
    assert "t.md) tail" not in detalles, f"the following link was swallowed: {detalles}"
    assert "f(x.md" in detalles, f"the unbalanced link should still be reported: {detalles}"


def test_an_escaped_paren_no_longer_swallows_the_next_link(tmp_path):
    """INVERTED by #74, as this test's earlier version said it must be: two findings, not one.

    `\\(` is CommonMark's own way to write a literal parenthesis. The old regex read it as an opener
    and merged the following link into one mangled destination (an under-count, pinned here as a
    known limit). The scanner honours the escape, so `docs/Log\\(Feb.md` ends at its own `)` and
    `[s](gone.md)` is a link of its own. Both are dead, and both are reported — the escaped one by
    the name it denotes on disk, `docs/Log(Feb.md`.
    """
    _w(tmp_path / "doc.md",
       f"---\nuuid: {U_A}\n---\n\n[r](docs/Log\\(Feb.md)[s](gone.md))\n")

    found = _dangling(plan_robustify(tmp_path))
    assert len(found) == 2, f"the escaped paren swallowed its neighbour again: {found}"
    # The denoted name is in the resolved path of the report; `/` there so it reads alike on Windows.
    assert "docs/Log(Feb.md" in found[0].detail.replace("\\", "/"), found[0].detail
    assert "gone.md" in found[1].detail, found[1].detail


def test_two_levels_of_nesting_are_read_whole(tmp_path):
    """Two levels of nesting resolve. The two-level bound is gone since the scanner (#74); this test
    was written when the regex had a two-level bound, which had NO test: dropping it to one level
    left the suite green.

    A one-level reading still matches `a(b).md`, which most tests here use, so it could not see such
    a regression. This one needs the second level: `a(b(c)d).md` reads whole only with it, and its
    target exists, so a reader that stopped at one level turns this into a false red. The
    unbounded case is `test_nesting_beyond_two_levels_is_read_now`.
    """
    _w(tmp_path / "a(b(c)d).md", "# x\n")
    _w(tmp_path / "doc.md", f"---\nuuid: {U_A}\n---\n\n[r](a(b(c)d).md)\n")

    assert _dangling(plan_robustify(tmp_path)) == [], "two levels of nesting are truncated again"


# --- A sparse checkout is not a broken link --------------------------------------------------------
# A path left out by a sparse checkout is still in the index (skip-worktree) and in every full clone.
# Only those are forgiven: absent-and-untracked, or tracked-but-deleted, stay dangling.

import subprocess  # noqa: E402

from gitenv import GIT_ENV  # noqa: E402


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, env=GIT_ENV)


def _sparse_repo(tmp_path: Path) -> Path:
    """A repository whose `big/` folder is tracked but left out by a sparse checkout."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _w(repo / "doc.md", f"---\nuuid: {U_A}\n---\n\n[pdf](big/report.pdf)\n[dir](big/)\n"
                        "[gone](never.pdf)\n")
    _w(repo / "big" / "report.pdf", "binary\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "sparse-checkout", "set", "--no-cone", "/*", "!/big/**")
    assert not (repo / "big" / "report.pdf").exists()
    return repo


def test_a_target_left_out_by_sparse_checkout_is_not_dangling(tmp_path):
    """The file and the folder are in the repository; only the untracked `never.pdf` is dangling."""
    repo = _sparse_repo(tmp_path)
    found = _dangling(plan_robustify(repo))
    assert [x.detail.split(": ")[1] for x in found] == ["never.pdf"]


def test_a_tracked_file_deleted_from_a_full_checkout_is_still_dangling(tmp_path):
    """Being tracked is not enough: only the skip-worktree flag says the absence is deliberate."""
    repo = _sparse_repo(tmp_path)
    _git(repo, "sparse-checkout", "disable")
    (repo / "big" / "report.pdf").unlink()
    found = sorted(x.detail.split(": ")[1] for x in _dangling(plan_robustify(repo)))
    assert found == ["big/report.pdf", "never.pdf"]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows file names are Unicode: a non-UTF-8 name cannot exist")
def test_a_sparse_index_with_a_non_utf8_file_name_does_not_crash(tmp_path):
    """A tracked name that is not UTF-8 (a Latin-1 e-acute, as in old music archives) must not crash the scan.

    `git ls-files -t -z` prints the raw bytes of every name in the index. Decoded as strict UTF-8, one
    such name raised UnicodeDecodeError and took the whole `check` down (musica, 2026-12-09).
    """
    import os
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _w(repo / "doc.md", f"---\nuuid: {U_A}\n---\n\n[song](big/song.mp3)\n[gone](never.pdf)\n")
    (repo / "big").mkdir()
    (repo / "big" / "song.mp3").write_text("binary\n", encoding="utf-8")
    with open(os.path.join(os.fsencode(repo / "big"), b"Namast\xe9.mp3"), "wb") as fh:
        fh.write(b"binary\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "sparse-checkout", "set", "--no-cone", "/*", "!/big/**")
    found = _dangling(plan_robustify(repo))
    assert [x.detail.split(": ")[1] for x in found] == ["never.pdf"]
