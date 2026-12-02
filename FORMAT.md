---
uuid: 9052d864-2a45-4ed4-8725-d8a394e7a7ef
---

# The darnlink robust-link format

A tiny, plain-text convention for **self-healing Markdown links**. It is independent of the
`darnlink` tool: any program (or a human) can read and write it. This document IS the spec.

## 1. The robust link

A robust link is an ordinary Markdown link immediately followed by a UUID HTML comment:

```markdown
[link text](relative/path.md) <!-- uuid: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx -->
```

- The `[text](path)` part is a normal, clickable Markdown link. It renders and works everywhere.
- The `<!-- uuid: … -->` is an HTML comment: **invisible** in rendered output, but machine-readable.
- The UUID is the **stable identity** of the target, independent of its path.

## 2. The anchor (target frontmatter)

The target file declares the same UUID in its YAML frontmatter:

```markdown
---
uuid: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
---
# Target document
```

A UUID identifies exactly one file. (Duplicates are an error; tools must report, not guess.)

## 3. Grammar

```
robust-link := "[" text "](" path ")" ws* "<!--" ws* "uuid:" ws* UUID ws* "-->"
UUID        := 36 chars matching [0-9a-fA-F-] (canonically 8-4-4-4-12 lowercase hex)
```

- **Detection is tolerant**: any whitespace (including a newline) is allowed between `)` and the
  comment.
- **…but only whitespace.** One token of anything else in between and the comment anchors nothing —
  the link is still plain. The trap is inline markup, because the result *looks* anchored:
  `**text [B](B.md)** <!-- uuid: … -->` is **not** a robust link (the `**` closes before the
  comment), whereas `**text** [B](B.md) <!-- uuid: … -->` and `**text [B](B.md) <!-- uuid: … -->**`
  both are. The rule is not arbitrary: a table row or a sentence may hold several links, and only
  adjacency says which one a comment belongs to.
- **Emission is canonical**: a single space — `[text](path) <!-- uuid: <uuid> -->`.
- `path` may include a `#fragment`; it is preserved across rewrites.

## 4. Semantics & operations

- **Resolve**: the link's target is the file whose frontmatter `uuid` equals the link's UUID
  (exact match — no fuzzy/heuristic resolution).
- **Repair**: if the written `path` does not resolve to that file (the file moved), rewrite `path`
  to the correct location **relative to the file containing the link**. Text, fragment and UUID are
  preserved.
- **Robustify**: a plain link `[text](path.md)` is upgraded by ensuring the target has a `uuid`
  (creating one only because a link now references it) and appending the comment.

Scope: relative links to local `.md` files, to **local directories** (§4.1) and to the **typed anchors**
of other local files (§4.2). A link to another repository is anchored by a different marker (§4.3). Any
other URL, any other target and bare `#anchors` are ignored. Links inside **code** — fenced blocks (```` ``` ````/`~~~`)
or inline code (`` ` ``) — are also ignored: they are examples, not navigational links, and rewriting
them would corrupt the docs.

### 4.1 Directory links

A robust link may point at a **directory** instead of a `.md` file. A directory has no frontmatter of
its own, so its identity is the `uuid` of its **`README.md`**:

```markdown
See the [deployment guide](ops/deploy/) <!-- uuid: 7f3a1e2c-… -->
```

where `ops/deploy/README.md` declares `uuid: 7f3a1e2c-…`.

- **Disambiguation is by the path alone**: a path ending in `.md` is a *file* link (points at that
  file); any other path is a *directory* link (points at the directory whose `README.md` holds the
  uuid). No disk access is needed to classify a link. A trailing slash is optional on input; repair
  emits one.
- **Resolve**: find the `README.md` whose `uuid` matches, then the link's target is its **containing
  directory**.
- **Repair**: when the directory moves, rewrite the path to the directory's new location (found via
  the README's uuid), keeping it a directory path.
- **Robustify**: a plain link to a directory that has a `README.md` is anchored to that README's
  `uuid` (created only with `--create-frontmatter`, in the existing `README.md`). A directory without
  a `README.md` is not anchorable and is left plain — unless the tool is explicitly asked to create
  one (darnlink's opt-in `--create-readme`, spec 012), which writes a normal `README.md` with a uuid;
  the format itself is unchanged (a created README is just an ordinary anchor file).

A directory link and a file link to the same `README.md` share its uuid; the path's shape (`…/` vs
`…/README.md`) is what keeps them pointing where their author intended.

### 4.2 Typed anchors outside Markdown

A file that is not Markdown is a link target only where its schema, or a fixed block of the file, says
it carries an anchor. A value that merely looks like a uuid is not one: most uuids in data are foreign
keys, not identities.

- **YAML** whose modeline names a **local** JSON Schema (`# yaml-language-server: $schema=<path>`), and
  **JSON** whose top-level `"$schema"` key names one: every position whose schema node is a `$ref` to
  the `DarnlinkAnchor` type, at any depth. The type is recognised only by its identity: its published
  `$id` (`https://github.com/txemi/darnlink/schemas/v1/darnlink_types#/$defs/DarnlinkAnchor`), a local
  copy whose own `$id` is that one, or `#/$defs/DarnlinkAnchor` in the same document. A schema named by
  a URL, a `file:` or a `urn:` is not local.
- **JSON** whose root object holds the reserved key `x-darnlink` with an object `{"uuid": …}`: that uuid
  anchors the whole file. It is for a JSON file that cannot name a local schema, such as a generated
  JSON Schema whose `$schema` is the metaschema; a key below the root means nothing:

  ```json
  {"$schema": "https://json-schema.org/draft/2020-12/schema", "x-darnlink": {"uuid": "xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx"}}
  ```
- **Any other file** (Python, shell, YAML, TOML, Ruby: `#` comments only) whose leading comment lines
  hold a block between two `#---` lines; the `uuid` key of that block anchors the whole file:

  ```sh
  #!/bin/sh
  #---
  # uuid: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx
  #---
  ```

```
yaml-anchor  := position P of a schema-typed YAML/JSON file whose schema node is $ref DarnlinkAnchor
code-anchor  := leading "#" comment lines: "#---" NL  "#" ws* "uuid:" ws* UUID NL  "#---"
json-anchor  := root object member  "x-darnlink": {"uuid": UUID}
link-to-elem := "[" text "](" path "#" json-pointer ")" ws* "<!--" ws* "uuid:" ws* UUID ws* "-->"
```

- An anchor that identifies **one element** of its file (`/hosts/3/uuid` identifies `/hosts/3`) is
  linked with that element's JSON Pointer as the fragment (`hosts.yaml#/hosts/3`); the fragment is
  repaired like the path when the element moves. An anchor of the whole file takes no fragment.
- An anchor value must be a canonical lowercase UUID; any other value is reported, not used.
- The plain top-level `uuid` of a YAML file **without** a typed schema is not a target for Markdown
  links (such a file often repeats the uuid of the README beside it). A `#---` block or an `x-darnlink`
  key whose uuid is also a Markdown file's gives way to that file.
- `<!-- darnlink-ignore-file -->` in a code file's leading comment lines takes it out of the graph, as
  in Markdown (§5).

### 4.3 Links to another repository (`web-uuid`)

A link to a file in **another** repository is anchored to that file's frontmatter `uuid` with its own
marker, so the intra-repo repair and robustify (which key on `uuid:`) never mistake it for a local link:

```markdown
[their spec](https://github.com/owner/repo/blob/main/docs/spec.md) <!-- web-uuid: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx -->
```

```
web-link := "[" text "](" url ")" ws* "<!--" ws* "web-uuid:" ws* UUID ws* "-->"
```

- The destination repository is not recorded in the marker: the URL already names it.
- The destination's uuid is its whole-file anchor, read with the rules of a local target (§4.2, and
  frontmatter for a `.md`): for any other file a `#---` block, an `x-darnlink` key, or a typed whole-file field of a
  YAML/JSON file whose schema path is resolved relative to that file, in the same repository and ref.
  A schema that cannot be read leaves the link unverifiable, not stale.
- Only an explicit, networked check verifies it (darnlink's opt-in `web-check --online`): GitHub
  `blob`/`raw` URLs, and a self-hosted Forgejo's `src/branch/…` URLs once that host is declared. The
  core never goes to the network and leaves `web-uuid` links alone.

### 4.4 References from YAML data (`DarnlinkRef`)

Structured data links to a document with the same two halves as a robust link, as a mapping:

```yaml
# yaml-language-server: $schema=schemas/inventory.schema.json
owner_doc:
  link: ../docs/owner.md        # the path a reader follows, relative to this YAML file
  uuid: xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx   # the target's identity
```

- Only positions whose schema node is a `$ref` to the `DarnlinkRef` type are references: a local
  definition called `DarnlinkRef` (`#/$defs/DarnlinkRef`, as LinkML generates when a schema imports the
  type), the published `$id`, or a path or URL ending in `ref.schema.json`. A mapping that only looks
  like one is never touched.
- `link` may carry a JSON-Pointer fragment to reach one element's anchor (§4.2).
- `link` is a plain path, read literally (no Markdown escapes, no `%XX`: `a%20b.md` is not `a b.md`).
  A `#` always starts the fragment, so a `#` in a file or folder name is written `%23` (and a `%` in
  such a path `%25`): when the literal path names nothing, `%23` and `%25` are read as `#` and `%`.
  No other escape is decoded. A repair writes it that way.
- It resolves and repairs like a robust Markdown link (darnlink: `yaml-refs`, `--write`). A reference
  with a `link` and no `uuid` may be **filled** from its target when exactly one anchor fits; a uuid is
  copied from the target, never minted. A `link` that is a web URL is not checked here.

## 5. Opting a file out

Everything darnlink reads lives **in the file** — no database, no config (Principle III). Beyond the
link anchor (§1) and frontmatter `uuid` (§2), a file has three ways to tell darnlink to leave some or
all of its links alone:

| In the file | Means |
|---|---|
| `<!-- NAME-start --> … <!-- NAME-end -->` | Leave the links in this **region** alone (opt-in via `--ignore-block NAME`). |
| `<!-- darnlink-ignore-links -->` | Leave **my** links alone — but keep anchoring to me. |
| `<!-- darnlink-ignore-file -->` | Pretend I don't exist (neither source nor target). |

The two `ignore-*` markers are the two independent axes darnlink cares about — *do you rewrite my
links?* and *may others anchor to me?*:

| Marker | Its own links rewritten? | Still a target (its `uuid` resolves)? |
|---|---|---|
| *(none — default)* | yes | yes |
| `<!-- darnlink-ignore-links -->` | **no** | **yes** |
| `<!-- darnlink-ignore-file -->` | **no** | **no** |

All three are invisible when rendered, and (per §4) an occurrence inside a code block is treated as
an example, not as an opt-out.

### Generated regions — `<!-- NAME-start --> … <!-- NAME-end -->`

Links inside such a region are left untouched, exactly as if they were code. Unlike the two markers
below, the region is **opt-in from the command line**: darnlink only honours the names it is told
about (`--ignore-block NAME`, repeatable), because `NAME` is yours to choose:

```markdown
<!-- autogrid-start -->
| Doc | Path |
| A   | [a.md](docs/a.md) |
<!-- autogrid-end -->
```

Use it when a generator owns **part** of a file a human owns the rest of. If the generator owns the
**whole** file, `<!-- darnlink-ignore-links -->` says so with no CLI flag at all.

### `<!-- darnlink-ignore-links -->` — leave my links alone

```markdown
<!-- darnlink-ignore-links -->
```

darnlink never rewrites the links **inside** this file: they are not robustified, and not repaired
even when their target moves. The file stays a first-class **target**, so other documents can anchor
to it and their links keep healing when it moves.

This is what a **generated** file wants. Its generator rewrites it wholesale on every run, so any
anchoring darnlink does there is churn — but a generated index (`INDEX.md`, `PRIORITIES.md`) is
usually the file everything else links *to*, so it cannot afford to stop being a target. Stale links
inside it are not darnlink's problem to fix: the generator re-emits the correct paths on its next run.

> **Placement matters.** Put the marker **after** the frontmatter block, never before it. Frontmatter
> is only recognised at the very top of the file (§2), so a marker on line 1 pushes `---` down and
> hides the file's own `uuid` — silently costing it the target axis, which is the whole point of this
> marker. Detection itself is position-free; this ordering comes from the frontmatter format.

### `<!-- darnlink-ignore-file -->` — pretend I don't exist

```markdown
<!-- darnlink-ignore-file -->
```

A file carrying this marker (anywhere, outside a code span) is **never** scanned as a source (its
links are left untouched) and **never** indexed as a target (its `uuid` does not resolve links). Use
it for a file that should leave the graph completely — not merely for a generated one, which almost
always still wants inbound links (use `ignore-links` for that).

If a file carries both markers, `ignore-file` wins: the stronger claim takes precedence.

## 6. Properties

- **No database, no index file, no app lock-in.** Everything needed is in the files themselves.
- **Degrades gracefully**: even a "broken" robust link is still a valid, clickable Markdown link.
- **Deterministic & idempotent**: same tree → same result; running twice changes nothing.

## 7. Relationship to prior art

This is, in spirit, "what emacs `org-id` does for org-mode, but for plain Markdown and without a
central location database": the identity travels *inside* the link and the target, so any tool can
reconcile them, in any editor, with no shared state.
