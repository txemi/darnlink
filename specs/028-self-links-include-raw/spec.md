# Feature Specification: rewrite `raw/` self links on request

**Feature Branch**: `028-self-links-include-raw`

**Status**: Draft

**Input**: Feature 026 skips `raw/` links (`raw-url`) on purpose: Forgejo serves the file as itself, so an HTML
report opens as a page, and a relative link would open the source view instead. A repository can decide that
every internal link is relative anyway (links that name a branch break when files move between branches, and the
`self_links` gate of feature 025 wants none of them), and make HTML pages viewable another way, for example by
having its forge render `.html` files in the source view. That repository needs `self-links` to rewrite its
`raw/` links too, without a second tool.

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Make every internal link relative, HTML pages included (Priority: P1)

A maintainer runs `darnlink self-links --forgejo URL --own-repo O/R --include-raw --write`. The `raw/` links to
files of the checked-out branch become relative links, like the `src/` ones.

**Acceptance**: a `[r](https://forge/O/R/raw/branch/main/informes/a.html)` in `docs/a.md`, with
`informes/a.html` present, becomes `[r](../informes/a.html)`.

### User Story 2 - Nothing else changes (Priority: P1)

Without `--include-raw`, `raw/` links are skipped as before (`raw-url`). With it, a `raw/` link to another
branch, to a missing file or with a query string is still skipped with its usual reason. A `raw/` link with a
`#fragment` is skipped as `raw-fragment`: a forge that renders an HTML file's source view in an iframe keeps the
fragment on the outer page, so the rewritten link would stop jumping to its anchor (found rewriting txnet1, whose
Forgejo uses `RENDER_CONTENT_MODE = iframe`).

---

## Requirements *(mandatory)*

- **FR-001**: `self-links` accepts `--include-raw` (a flag, off by default).
- **FR-002**: With the flag, a finding whose first view segment is `raw` is decided exactly like a `src` one
  (FR-003/FR-004 of feature 026), except that one with a fragment is skipped as `raw-fragment`; without the
  flag, it is skipped as `raw-url`.
- **FR-003**: `check` and the gate recipes are unchanged: they already report `raw/` self links.

## Success Criteria *(mandatory)*

- **SC-001**: The two stories are covered by tests in `tests/test_self_links_fix.py`.
