# Feature Specification: gate-recipe knob for self web links

**Feature Branch**: `025-self-links-gate-knob`

**Status**: Draft

**Input**: Feature 024 added the informational `self_web_link` axis to `check`. It never moves
`exit_code`, so a repository can only act on it by wiring it into its gate. This feature gives both
gate recipes (`recipes/darnlink-gate`, `recipes/darnlink-gate.ps1`) that wiring, shaped exactly like
the `dangling` axis (feature 015).

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Stop new absolute links to the repo's own files (Priority: P1)

A maintainer sets `"self_links": "added-lines"`, `"forgejo_web": ["https://forge.example"]` and
`"own_repo": "owner/repo"` in `darnlink-gate.json`. A commit that adds
`[x](https://forge.example/owner/repo/src/branch/main/docs/x.md)` is refused, and the message says
which relative link to use; a commit that leaves an older such link alone passes.

**Independent Test**: a staged commit that adds one self link exits 1 and prints
`[self-link] A.md:3: <href> -> use T.md`; the same link already committed, with the commit adding
another line, exits 0.

**Acceptance Scenarios**:

1. **Given** no `self_links` key, **Then** `check` is never given `--forgejo` or `--own-repo` and the
   verdict is unchanged.
2. **Given** `self_links: warn`, **Then** findings are listed and the gate never fails on them.
3. **Given** `self_links: repo`, **Then** any finding fails the gate (exit 1).

---

## Requirements *(mandatory)*

- **FR-001**: New key `self_links`, values `off` (default) | `warn` | `added-lines` | `repo`, with the
  synonyms and case rules of `dangling`; env override `DARNLINK_GATE_SELF_LINKS`. An unknown value is
  warned about and read as `off`.
- **FR-002**: New optional key `own_repo` (`OWNER/REPO`, ASCII letters, digits, `.`, `_`, `-`). A
  value of another shape is warned about and ignored.
- **FR-003**: Only when `self_links` is not `off`, the JSON-producing `check` run carries
  `--forgejo <entry>` for each non-empty `forgejo_web` entry (`match-only:` names included) and
  `--own-repo <own_repo>` when set. The plain `check` of the core gate never carries them. No network.
- **FR-004**: `self_links` on with no `forgejo_web` entry prints one warning and counts as `off`.
- **FR-005**: `added-lines` (staged scope) keeps a finding only when its `line` is among the lines
  the commit adds, through the same code as `dangling` (one shared helper). In a whole-repo run it
  reads as `warn`.
- **FR-006**: Each finding prints `[self-link] <file>:<line>: <href> -> use <relative>`, or
  `-> that file is not in this tree` when `relative` is null.
- **FR-007**: Both recipes behave the same (`tests/test_recipe_parity.py`). The keys are in
  `darnlink.gate_config.KEYS`, hence in the published schema and `darnlink gate-config`.
- **FR-008**: No `self_links_max` budget: `added-lines` is the adoption rung, and a budget would be a
  second knob for the same thing.
