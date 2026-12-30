# Feature Specification: let the self_links gate judge like the rewrite

**Feature Branch**: `029-self-links-gate-rewritable`

**Status**: Draft

**Input**: The `self_web_link` axis of `check` (feature 024) reports every absolute link to this repository on a
`branch/` ref: any branch, with or without a fragment, to an existing file or not. `self-links` (features 026 and
028) rewrites only part of them and skips the rest with a reason (`other-branch`, `raw-url`, `raw-fragment`,
`query-string`, `target-missing`). In a repository that has already rewritten everything it can, what is left are
links that cannot be relative: a page on another branch (a live report published on a data branch) or a `raw/`
link with an anchor. With `self_links: added-lines` (feature 025), a commit that adds one more of those is refused
and told to `use` a relative link that does not exist. So that repository stays on `warn`, and new rewritable links
creep in unnoticed. Measured in txnet1 (darnlink v0.45.0, 29-Dec-2026): 0 rewritable links outside an exempt copy,
46 skipped (19 `raw-fragment` to its integration branch, 27 to its report branch), all reported by `check`.

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Ratchet only what can be fixed (Priority: P1)

A maintainer sets `"self_links": "added-lines"`, `"self_links_scope": "rewritable"`,
`"self_links_branches": ["main"]` and `"self_links_include_raw": true` in `darnlink-gate.json`. A commit that adds
`[x](https://forge/O/R/src/branch/main/docs/x.md)` (with `docs/x.md` present) is refused, as today. A commit that
adds `[r](https://forge/O/R/raw/branch/reports/r.html)` passes: the gate lists it as kept, with its reason
(`other-branch`), and does not count it.

**Independent Test**: the same two staged commits through the bash and the PowerShell recipe: the first exits 1
and prints `[self-link] …: <href> -> use <relative>`; the second exits 0 and prints
`[self-link, kept: other-branch] …: <href>`.

### User Story 2 - Nothing changes unless asked (Priority: P1)

Without `self_links_scope`, or with `"all"`, the gate behaves exactly as in feature 025/027: every finding counts.

---

## Requirements *(mandatory)*

- **FR-001**: `check` accepts `--self-links-branch NAME` (repeatable) and `--self-links-include-raw`. Each
  `self_web_link` finding in the JSON payload gains `"skip"`: the reason `self-links` would give for it with the
  same branches and `--include-raw` (the same `_decide`, not a copy), or `null` when it would rewrite it. Without
  `--self-links-branch`, the branches are the checked-out branch, as in `self-links`; on a detached HEAD, every
  finding is `no-local-branch`. `count` is unchanged (all findings), so the payload stays compatible.
- **FR-002**: New gate key `self_links_scope`, values `all` (default) | `rewritable`; env override
  `DARNLINK_GATE_SELF_LINKS_SCOPE`. An unknown value is warned about and read as `all`.
- **FR-003**: New gate keys `self_links_branches` (list of branch names, default empty: the checked-out branch)
  and `self_links_include_raw` (boolean, default false). The recipe hands them to `check` as FR-001 options only
  when `self_links` is not `off`.
- **FR-004**: With `self_links_scope: rewritable`, a finding whose `skip` is not null never fails the gate
  (`added-lines` or `repo`): it is printed as `[self-link, kept: <reason>] <file>:<line>: <href>` and counted
  apart (`darnlink-gate: N self web link(s) kept (cannot be relative: …)`). Findings with `skip` null behave as
  today.
- **FR-005**: `self_links_excludes` (feature 027) applies first, as today.
- **FR-006**: Both recipes behave the same (`tests/test_recipe_parity.py`). The three keys are in
  `darnlink.gate_config.KEYS`, hence in the published schema and `darnlink gate-config`.

## Success Criteria *(mandatory)*

- **SC-001**: FR-001 is covered in `tests/test_self_web_links.py` (one finding per skip reason, plus a rewritable
  one), FR-002 to FR-005 in the recipe tests of feature 025, for both recipes.
- **SC-002**: txnet1, on the release that carries this feature, can set `self_links: added-lines` with
  `self_links_scope: rewritable` and its 46 kept links do not fail any commit.

## Review follow-ups (PR #81)

- `self_links_include_raw` is read like every other boolean key: the closed list of spellings, any case, and the
  environment override `DARNLINK_GATE_SELF_LINKS_INCLUDE_RAW`. While `self_links` is on, any other value stops the
  gate (exit 1) in both recipes, so a typo can never quietly judge `raw/` links as kept; with `self_links: off` the
  key is not read.
- With `self_links_scope: rewritable` and no `self_links_branches`, both recipes warn: on a detached checkout (CI)
  there is no checked-out branch, so every finding would be kept and the ratchet would never bite.
- The staged pass prints the `N self web link(s) kept` summary too (FR-004).
- Known limit: a recipe that passes the new keys to a pinned `ref` older than 029 makes `check` exit 2 (unknown
  option), which the recipe reads as unreachable. Pin the recipe and the `ref` together, as the hand-off digests
  already require.
