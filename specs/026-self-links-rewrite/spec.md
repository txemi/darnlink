# Feature Specification: rewrite web links that point at the same repository into relative links

**Feature Branch**: `026-self-links-rewrite`

**Status**: Draft

**Input**: Feature 024 reports the links of the form `https://<forge>/owner/repo/{src,raw}/branch/<ref>/<path>`
that name a file of the repository being scanned, together with the relative link each should have been.
Maintainers with hundreds of them want the tool to apply that rewrite instead of doing it by hand. This
feature adds `darnlink self-links`, which does it, dry-run by default.

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Turn self web links into relative links (Priority: P1)

A maintainer on branch `main` runs `darnlink self-links --forgejo https://forge.example --own-repo owner/repo`,
reads the list, then re-runs it with `--write`.

**Independent Test**: `docs/a.md` holds `[x](https://forge.example/owner/repo/src/branch/main/x.md)` and
`x.md` exists; the dry-run prints `docs/a.md:1: <href> -> ../x.md` and changes nothing; `--write` leaves
`[x](../x.md)`.

**Acceptance Scenarios**:

1. **Given** a link to the checked-out branch whose target exists, **Then** it is rewritable.
2. **Given** a link to another branch, **Then** it is skipped (`other-branch`) and the file is untouched.
3. **Given** a link whose target is not in the working tree, **Then** it is skipped (`target-missing`).

---

## Requirements *(mandatory)*

- **FR-001**: The command MUST find links exactly as `check` does (feature 024: `find_self_web_links`, with
  the identities of `_self_web_identities`). It adds no recognition rules of its own.
- **FR-002**: Arguments: `[path]` (default `.`), `--forgejo URL` (repeatable), `--own-repo OWNER/REPO`
  (same validation as `check`: ASCII, and an error without `--forgejo`), `--exclude`, `--ignore-block NAME` (as in `check`), `--branch NAME`
  (repeatable), `--write`, `--json`. Without `--forgejo` it is a usage error (exit 1).
- **FR-003**: A finding is **rewritable** only when its `relative` is not `null` AND its branch is a local
  one: the `--branch` values when given, otherwise the checked-out branch (`git symbolic-ref`). On a
  detached HEAD there is no local branch, so nothing is rewritable unless `--branch` is given.
- **FR-004**: Every other finding is skipped, with reason `other-branch` (a link to another branch may point
  there on purpose), `target-missing`, `no-local-branch` (detached HEAD and no `--branch`; a note on
  stderr says to pass `--branch`), `raw-url` (a `…/raw/…` link serves the file as itself, e.g. an HTML report
  as a page; a relative link would open the source view, so the rewrite would change what the link does),
  or `query-string` (the rewrite would drop it, e.g. `?display=source`). `check` keeps reporting these two
  kinds as self links: only the rewrite leaves them alone.
- **FR-005**: Dry-run (default) prints one line per finding, `file:line: <href> -> <relative>` or
  `file:line: <href> (skipped: <reason>)`, then a summary line. It never writes and exits 0 (1 only on a
  usage error).
- **FR-006**: `--write` replaces ONLY the destination text of each rewritable link, in the `[text](href)`
  form (a `<…>` destination keeps its brackets, a title keeps its place) and in a reference definition
  `[id]: href`. Other occurrences of the same href elsewhere (another line, a code span) are not touched.
  Printed lines read `file:line: rewrote <href> -> <relative>`. Exit 0.
- **FR-007**: When the link is followed on the SAME line by `<!-- web-uuid: X -->`, the comment becomes
  `<!-- uuid: X -->`, so the now-relative link stays anchored. A comment on another line is left alone.
- **FR-008**: File encoding, BOM and line endings are preserved (`read_text_keep_newlines` /
  `write_text_keep_newlines`).
- **FR-009**: `--json` prints `{written, rewritable|rewritten, skipped, findings}`, each finding
  `{file, line, href, relative, branch, action: rewrite|skip, reason}` (`reason` is `null` for a rewrite).
  With `--json` and no `--write` nothing is written.
- **FR-010**: The command is offline: it reads the working tree and local git only.
- **FR-011** (change to feature 024): the self-link axis now also recognises reference definitions
  (`[id]: https://…`, optionally `<…>`), so `check` reports what `self-links` would rewrite. Findings
  gain `href_span` / `anchor_span` on the Python object only; the `check` JSON payload is unchanged.

- **FR-012**: A reference definition is recognised only where CommonMark allows one: the previous line is
  blank, the start of the file or another definition (it cannot interrupt a paragraph), and it is not a
  footnote definition (`[^1]: url`). An optional title (`"T"`, `'T'`, `(T)`) may sit between the
  destination and the `darnlink-own-exempt` marker or the `web-uuid` comment; the rewrite covers the URL only.
  `check`'s `self_web_link` payload now includes these definitions.

### Edge cases

- **Branch name with `/`**: resolved as in feature 024 from the known branch names.
- **Same href on several lines**: each occurrence is its own finding and is judged alone.
- **Exempt links, code spans, `--ignore-block` regions, `darnlink-ignore-links` files**: not findings, so
  never rewritten.
- **No identity for the repo**: stderr note that the command is inert; nothing is reported.

### Out of scope

- Links to `commit/` or `tag/` refs, and links to other repositories.
- Re-pointing a link to another branch's copy of the file.
- Verifying anything over the network.
