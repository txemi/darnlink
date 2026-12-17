# Feature Specification: path exemptions for the self-links gate knob

**Feature Branch**: `027-self-links-excludes`

**Status**: Draft

**Input**: Feature 025 gave the gate recipes a `self_links` knob for the `self_web_link` axis. A
monorepo that carries an *imported copy of another repository* in a subfolder cannot adopt it: the
copy's Markdown links to files of the host repository with absolute web URLs, and inside the copy
that is correct, because once the copy is exported as its own repository a relative link would climb
out of it and break. The host needs to exempt that subtree from this one axis and keep every other
check on it. `excludes` is not that: it removes the subtree from every axis, and it matches directory
*names* by glob (`repo` would also hit unrelated folders called `repo`).

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Adopt `self_links: repo` with an imported copy in the tree (Priority: P1)

A maintainer sets `"self_links": "repo"` and `"self_links_excludes": ["assets/products/foo/repo"]`.
Self links in the rest of the repository fail the gate; those inside the imported copy do not, and the
gate says how many it exempted. The copy still gets every other check (integrity, strict, dangling,
...).

**Independent Test**: a self link under the prefix passes with a note; the same link elsewhere exits 1.

**Acceptance Scenarios**:

1. **Given** a self link in `a/b/x.md` and `self_links_excludes: ["a/b"]`, **Then** the gate passes
   and prints `N self web link(s) exempted by self_links_excludes`.
2. **Given** the same link in `a/bc/x.md`, **Then** it still fails (components, not string prefixes).
3. **Given** a staged commit adding a self link under the prefix, **Then** it is exempted too.

---

## Requirements *(mandatory)*

- **FR-001**: New optional key `self_links_excludes`: a list of repo-relative path prefixes. POSIX
  separators, no globs, no leading `/`, no `..` component, no backslash. Empty and `.` components are
  dropped, so a leading `./`, an inner `/./`, a doubled `/` and a trailing `/` are optional (`./a/b/`
  means `a/b`). It is read only when `self_links` is not `off`. A value that is not a list of strings
  (a lone string, a number, a list with a non-string item) is warned about and ignored as a whole: a
  lone `"docs"` is not read as `["docs"]`.
- **FR-002**: A `self_web_link` finding whose linking file is at or under one of the prefixes is
  dropped, in the whole-repo run and in the staged run (after the `added-lines` judgement). Matching is
  on whole path components: `a/b` covers `a/b` and `a/b/x.md`, not `a/bc/x.md`.
- **FR-003**: When at least one finding was dropped, one note says how many
  (`N self web link(s) exempted by self_links_excludes`). Nothing is printed when none was.
- **FR-004**: An entry that is absolute, has a backslash, a `..` component, a glob character
  (`*`, `?`, `[`) or a line break, or is empty once normalised, is warned about and ignored, as
  `own_repo` is when malformed. The warning quotes the entry as written, not as normalised.
- **FR-004a**: The linking file and the repository root are resolved the same way before the prefix
  test (`os.path.realpath` in bash, the recipe's own `Resolve-RealPath` in PowerShell), so a root
  reached through a symlink or a junction still contains its findings. Windows 8.3 short names are not
  expanded (git reports the long form; only a short-named `DARNLINK_GATE_ROOT` would miss).
- **FR-005**: Both recipes behave the same (`tests/test_recipe_parity.py`). The key is in
  `darnlink.gate_config.KEYS` (a new `paths` kind), hence in the published schema and
  `darnlink gate-config`.

## Not changed

- The core `check` output and its `self_web_link` axis are unchanged: the exemption lives in the
  recipes, like `create_readme_excludes` (a list that bites one pass only).
- `excludes` keeps its meaning: directory-name globs that remove a subtree from all axes.
- No other axis (`dangling`, integrity, strict, web) reads `self_links_excludes`.
