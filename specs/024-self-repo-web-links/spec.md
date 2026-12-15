# Feature Specification: report absolute web links that point at a file of the same repository

**Feature Branch**: `024-self-repo-web-links`

**Status**: Draft

**Input**: A document that links to a sibling file of its own repository through the forge's web URL
(`https://forge.example/owner/repo/src/branch/main/docs/x.md`) instead of a relative path has two
defects: it breaks when the branch is renamed or the forge moves, and it points at the *published*
state of the file, not the one in the clone being read. `check` sees none of it, because web links are
outside the offline core. This feature adds a read-only axis that names those links and the relative
link each should have been.

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Find the web links that should be relative (Priority: P1)

A maintainer runs `darnlink check --forgejo https://forge.example --own-repo owner/repo` and gets, for
every link of that shape, the file, the line and the relative link to use instead.

**Independent Test**: a file `docs/sub/a.md` containing
`[x](https://forge.example/owner/repo/src/branch/main/docs/x.md)` where `docs/x.md` exists; the
`--json` payload has `self_web_link.count == 1` and `relative == "../x.md"`; `exit_code` is unchanged.

**Acceptance Scenarios**:

1. **Given** a `src/branch/<b>/` or `raw/branch/<b>/` link to this repo, **Then** it is reported.
2. **Given** a `commit/` or `tag/` link, **Then** it is not reported (pinned on purpose).
3. **Given** a link to another repository or host, **Then** it is not reported.

---

## Requirements *(mandatory)*

- **FR-001**: `check` MUST add a `self_web_link` key to its `--json` payload, shaped like `dangling`:
  `{count, findings}`. The key is always present; count is 0 when the axis is off.
- **FR-002**: Each finding MUST carry `kind` (`self_web_link`), `file`, `line` (1-based), `detail`,
  `href`, `branch`, `path` (repo-relative target path, percent-DECODED) and `relative`.
- **FR-003**: `relative` is the relative link from the linking file's directory to `path`, computed
  from the repository root (`git rev-parse --show-toplevel`, not the scanned directory), with the
  href's `#fragment` kept and the path percent-encoded where a relative link needs it. It is `null`
  when the target does not exist in the working tree; the link is still reported.
- **FR-004**: The axis MUST NOT change `exit_code` (same reasoning as FR-049 for `dangling`):
  consumers opt in from their gate recipe.
- **FR-005**: Off unless `--forgejo URL[,URL...]` is given (repeatable, same parser as `web-check`,
  `match-only:` names included). On `check` the options never touch the network; they only let the
  axis recognise links. `web-check` is unchanged.
- **FR-006**: This repository's identity on a server is the `--own-repo OWNER/REPO` slug, applied to
  every declared server, plus every identity found from git remotes (`OwnRepo.forgejo_slugs`). The
  comparison is case-insensitive and ASCII only (`.lower()`, never `.casefold()`, which would fold
  U+212A to `k`), as in the pending-on-default-branch rung. `--own-repo` without `--forgejo` is a
  usage error (exit 1).
- **FR-007**: With `--forgejo` and no identity from either source, `check` MUST print one stderr note
  that the axis is INERT and why, and report nothing.
- **FR-008**: Only links the parser reads as `ref_kind == "branch"` on a declared forge are reported.
  `commit/` and `tag/` are exempt.
- **FR-009**: A link carrying `<!-- darnlink-own-exempt -->`, a link inside a code span or fenced
  block, inside an `--ignore-block` region, or in a file with `darnlink-ignore` / `darnlink-ignore-links`
  is not reported. `--only` limits findings to the linking files named, as for `dangling`.
- **FR-010**: Human output prints one line per finding: `[self-web-link] <file>:<line>: <detail>`.

### Edge cases

- **Path escapes the repo** (an absolute path or a `..` segment, also percent-encoded): the link names
  no file of this tree, so it is skipped, not reported with `relative: null`.
- **Target missing**: reported with `relative: null`.
- **Same slug on two forges**: identities are `(server, slug)` pairs, so a declared server the repo has
  no identity on never matches.
- **Identity from the git remote but no `--own-repo`**: works; remote detection never runs
  `ls-remote` on `check`.
- **Remote not named `origin`**: every remote is read; one on a declared server gives an identity.
- **Branch name with `/`** (`branch/feat/x/docs/a.md`): a URL cannot say where the branch ends, so
  the local and remote-tracking branch names settle it; the LONGEST known branch that prefixes
  `<ref>/<path>` wins. With no such branch known, the first segment is the branch.
- **Link to another branch of the same repo** (not the one checked out): reported too, on purpose. A
  link by branch to this repository is the defect, whichever branch it names; `relative` points at
  the file in the tree being scanned, and when that file differs from the other branch's copy the
  rewrite is the author's decision, not the tool's.
