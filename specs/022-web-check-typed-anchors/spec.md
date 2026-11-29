# Feature Specification: `web-check` reads typed anchors (YAML, JSON, `#---` blocks)

**Feature Branch**: `022-web-check-typed-anchors`

**Created**: 2026-11-29

**Status**: Implemented

**Input**: feature 020 made three kinds of non-Markdown file link targets for the local `check`: a YAML
file whose modeline names a local JSON Schema that types a field as `DarnlinkAnchor`, a JSON file whose
`$schema` names such a schema, and any file whose leading comment lines carry a `#---` block with a
`uuid`. `web-check` never learned them. It read the destination's uuid with `read_frontmatter_uuid`
only, so a web link to the very same file in another repository could not be anchored, and an anchored
one always came out `web_mismatch` ("destination has NO uuid"). The same file was a valid target
locally and a broken one on the web.

This feature makes the web side read a destination's **whole-file** anchor with the rules of the local
side, through one shared function.

---

## User story

As the maintainer of a repository that links to a script, an inventory YAML or a JSON record in
another of my repositories, I want `web-check --online` to anchor and verify those links exactly as
`check` does for the same files locally, so that moving a link from a local path to a URL does not turn
a green link into a red one.

### Acceptance scenarios

1. A plain web link to a remote YAML whose modeline names a schema (in the same repository) that types
   its top-level `uuid` as `DarnlinkAnchor` is reported `web_anchor` with that uuid, and `--write`
   anchors it.
2. An anchored web link to that YAML, to a JSON file whose `$schema` names such a schema, or to a script
   with a `#---` block carrying the same uuid, is `web_ok`.
3. The same links anchored to another uuid are `web_mismatch`.
4. If the schema the destination names answers 404 (or anything but 200), does not parse as a JSON
   object, or declares no darnlink type, the link is `web_unverifiable`, never `web_mismatch`.
5. A link to a `.md` destination is classified exactly as before.

## Functional requirements

- **FR-001** For a destination whose path names a `.md` file (`paths.names_md`), the uuid MUST be read
  from its frontmatter exactly as before. Every finding about such a link is unchanged.
- **FR-002** For any other destination fetched with a 200, the whole-file anchors MUST be decided by
  `typed_anchors.anchors_of_text`, the same function the local scan uses (`typed_anchors._one_file`
  calls it), with the destination's file name (decoded from the URL path) deciding the kind:
  - a `#---` block among the leading `#` lines, read first (for a YAML file too, as locally);
  - a YAML file (`.yaml`, `.yml`) whose `yaml-language-server` modeline names a local schema;
  - a JSON file whose `$schema` names a local schema (not a URI, not a bare fragment).
  Only the anchor at element pointer `''` (the whole file) counts.
- **FR-003** The schema path in the declaration MUST be resolved **relative to the destination file**,
  in the same repository and the same ref, and fetched with the **same fetcher and the same token** as
  the link (`GITHUB_TOKEN` for GitHub, `FORGEJO_TOKEN` for a declared Forgejo, never the other). A pinned
  copy of the published types that the schema `$ref`s by a relative path is fetched the same way,
  relative to the schema.
- **FR-004** Each schema URL MUST be fetched at most once per run (per token), whatever the number of
  links and destinations that name it.
- **FR-005** The local size limit applies: a destination or a schema larger than `DATA_MAX_BYTES` is not
  parsed as data, as locally.
- **FR-006** When the destination names a schema and no whole-file anchor was found because that schema
  could not be fetched (any status other than 200), does not parse as a JSON object, declares no
  darnlink type, or is named by a path that is absolute or leaves the repository, the link MUST be
  reported **`web_unverifiable`**, plain or anchored. It MUST NOT be `web_mismatch` and MUST NOT be
  anchored.
- **FR-007** A `#---` block anchor still counts when the YAML file's schema cannot be read (FR-002: the
  block is read first), exactly as locally.
- **FR-008** A non-`.md` destination where `anchors_of_text` finds no anchor and no schema problem MUST
  be read from its frontmatter as before. A folder link (whose fetch returned the folder's `README.md`)
  is read this way, so it is unchanged.
- **FR-009** A destination that declares two different whole-file anchors (a typed field and a `#---`
  block) matches a link anchored to either one; a plain link is anchored to the first one found.
- **FR-010** Local `check`, `repair` and `yaml-refs` MUST behave as before. The refactor moves the
  decision out of `_one_file` into `anchors_of_text` and nothing else.

## The status chosen for a schema that cannot be read (FR-006)

`_classify` turns an anchored link with no destination uuid into `web_mismatch`, and a plain one into
`web_unverifiable` ("destination has no uuid to anchor to"). Neither is right when the uuid is
**unknown** rather than **absent**: a mismatch in a blocking gate would be a false break, the failure
013 and 016 were written to avoid. So the destination reading returns a dedicated `dest_fm_status`,
`schema-unreadable`, and `_classify` reports it as `web_unverifiable` on the 200 branch, after the
diagram and exempt cases, before the plain/anchored split.

This is decided on a 200, so 021's FR-006 holds: `--own-verifiable` does not turn it into
`web_own_unverifiable`. An owned destination whose schema is missing is a defect of that repository's
files, not of the run's provisioning, and the message names it.

An untyped schema is treated as unreadable for the same reason, although locally such a file simply
declares no anchor: on the web a link was anchored to a uuid by someone, and darnlink cannot tell
whether the schema changed or the anchor is stale.

## Edge cases

- **Absolute or escaping schema path** (`/abs/x.json`, `../../x.json` from the repository root): there is
  no remote file for it; FR-006.
- **The destination itself fails to load** (YAML that does not parse, after a typed schema): no whole-file
  anchor from the schema, the `#---` block still counts; without one the link is `web_mismatch` when
  anchored, as for a destination without a uuid. A file that makes the shared function raise is reported
  as FR-006.
- **A `$schema` that is a URI** (`https://…`): not local, so not a typed anchor, exactly as locally; the
  frontmatter fallback (FR-008) applies.
- **Modeline beyond the first 64 KiB of leading comments**: both sides read the modeline from the file's
  leading `HEAD_BYTES`, the same bound the `#---` block already had locally.
- **Several readings of one destination**: Forgejo's longer-ref and folder fallbacks (018) decide the
  destination's text; the schema is then resolved against the URL as written, because the fetcher returns
  the text and not which reading answered. Known limits, accepted:
  - *ref with a slash* (`…/branch/reports/data/x.yaml`, branch `reports/data`): the URL parses as ref
    `reports`, path `data/x.yaml`, so the schema is asked at `reports:data/schema.json`. That 404s and the
    same fetcher lengthens the ref (`reports/data:schema.json`), which is the right file. A wrong schema
    is read only if a branch `reports` also exists and holds a `data/schema.json` that types an anchor.
  - *folder link* answered by its `README.md`: the file name used is the folder's. The README text goes
    through the YAML or JSON reading only for a folder named `*.yaml` or `*.json`. There it finds no
    modeline or does not parse, so no anchor comes from it and the frontmatter is read (FR-008), as before.
  Returning the effective reading from the fetcher would remove both, at the cost of changing the
  injected `Fetcher` contract; it is left for a later feature.
- **A schema read that fails transiently** (5xx, timeout after the fetcher's retries) is cached for the
  run: every destination naming that schema is `web_unverifiable` in that run, never `web_mismatch`.

## Out of scope

- **Element anchors** deeper in a document (`#/hosts/0`): a web link carries no JSON Pointer fragment
  today, so only the whole file is matched.
- **Reporting the schema's own problems** (the `findings` of the local scan) in `web-check`: they belong
  to the destination repository's own `check`.
- **Schemas named by URI** and fetching anything outside the destination's repository and ref.

## Success criteria

- A remote typed YAML, typed JSON and `#---`-block file are `web_ok` when anchored with their uuid.
- A missing or untyped schema never yields `web_mismatch`.
- For the same text, the shared function returns the same whole-file anchor on both sides (a test runs
  the local scan and the web reading on identical files).
- The existing local and web suites pass unchanged.

## Tests

`tests/test_web_typed_anchors.py`, with the fetch layer injected (hosts are github.com, never
contacted, or under `example.test`).
