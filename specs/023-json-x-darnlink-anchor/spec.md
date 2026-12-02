# Feature Specification: the `x-darnlink` root key anchors a whole JSON file

**Feature Branch**: `023-json-x-darnlink-anchor`

**Created**: 2026-12-02

**Status**: Implemented

**Input**: feature 020 made a JSON file a link target only when its `$schema` key names a local JSON
Schema that types a field as `DarnlinkAnchor`. A JSON Schema generated from LinkML (`*.schema.json`)
cannot do that: its `$schema` key is taken by the JSON Schema metaschema URI, and JSON has no comments
for a `#---` block. So a generated schema, the file other documents most want to link to, could not be
anchored, and a link to it broke silently on every move. This feature adds a reserved root key that
declares the uuid of the whole file, as a `#---` block does for a code file:

```json
{"$schema": "https://json-schema.org/draft/2020-12/schema", "x-darnlink": {"uuid": "<uuid>"}, …}
```

The `x-` prefix is the JSON Schema convention for an extension keyword: validators ignore it.

---

## User story

As the maintainer of a repository whose schemas are generated as JSON, I want to give each generated
file a uuid in one reserved key, so that a robust Markdown link (or a `web-uuid` link from another
repository) to it is resolved and repaired like a link to any other anchored file.

### Acceptance scenarios

1. A JSON file whose root object holds `"x-darnlink": {"uuid": U}`, with `U` a lowercase canonical uuid,
   is a target whose whole-file anchor (element pointer `""`) is `U`.
2. A Markdown link `[s](schemas/x.schema.json) <!-- uuid: U -->` to it passes `check`; after the file
   moves, `check` reports it and `--write` rewrites the path.
3. An `x-darnlink` that is not an object, has no `uuid`, or whose `uuid` is not a lowercase canonical
   uuid string is reported `invalid-anchor` and declares no anchor.
4. An `x-darnlink` key that is not at the root (inside `properties`, inside an array, or in a file whose
   root is not an object) declares nothing and is not reported.
5. A file whose `x-darnlink` uuid is also a Markdown file's frontmatter uuid gives way to that Markdown
   file: links to it stay unambiguous.
6. A file with both a local typed `$schema` and an `x-darnlink` key declares both sets of anchors.
7. `web-check --online` matches an anchored web link to a remote JSON file with that key (`web_ok`).

## Functional requirements

- **FR-001** In `typed_anchors.anchors_of_text`, a `.json` file is read when `"json"` is in the kinds asked
  for, its head contains `"$schema"` or `"x-darnlink"` (a cheap pre-check, as before), and its size is at
  most `DATA_MAX_BYTES`. The text is parsed once for both.
- **FR-002** Only a key `x-darnlink` of the root object counts. Its value MUST be an object whose `uuid` is a
  string matching `CANONICAL_UUID`; that uuid is the anchor of the whole file.
- **FR-003** Any other value is an `invalid-anchor` finding, at pointer `/x-darnlink` when the value is not
  an object and at `/x-darnlink/uuid` otherwise, ending "not a link target". A reserved key declared wrong
  can only be a mistake, so it is reported, unlike a value that merely looks like a uuid.
- **FR-004** Like a `#---` block, the anchor is self-declared (`TypedAnchors.code`): it gives way to a
  Markdown frontmatter with the same uuid in `with_typed_anchors`. A typed `$schema` field with the same
  uuid adopts it, as for a YAML file with a block, and the file is counted once.
- **FR-005** `<!-- darnlink-ignore-file -->` anywhere in the text keeps the file out. A file that is not
  valid JSON declares nothing and is not reported (JSON syntax is another gate's job).
- **FR-006** The behaviour of a JSON file without the key is unchanged byte for byte.
- **FR-007** `web-check` reads it with no change of its own: it calls the same `anchors_of_text`.

## Edge cases

- **The key beyond the first 64 KiB** (`HEAD_BYTES`): the pre-check reads only the head, as for
  `$schema`. A generator that appends the key at the end of a large schema must put it first instead.
- **The same uuid in the key and in a typed field**: one anchor (FR-004).

## Out of scope

- **YAML**: it has comments, so its modeline and `#---` block already cover it.
- **Nested `x-darnlink` keys** and element anchors through the key: only the whole file.
- **Writing the key**: neither `--write` nor `--robustify` adds or mints it; the file's author (or its
  generator) declares it.

## Tests

`tests/test_typed_anchor_targets.py` (local scan, links, repair, findings) and
`tests/test_web_typed_anchors.py` (the web destination).
