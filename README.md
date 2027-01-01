<p align="center">
  <img src="https://raw.githubusercontent.com/txemi/darnlink/main/assets/logo.png" alt="darnlink" width="120" height="120">
</p>

# darnlink

> **Never break a Markdown link again.**
> Deterministic, automatic, self-healing links.

[![PyPI](https://img.shields.io/pypi/v/darnlink.svg)](https://pypi.org/project/darnlink/)
[![CI](https://github.com/txemi/darnlink/actions/workflows/ci.yml/badge.svg)](https://github.com/txemi/darnlink/actions/workflows/ci.yml)
[![License: GPL v3](https://img.shields.io/badge/license-GPLv3-blue.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)

Markdown is excellent for documentation: it gives you fine-grained version history of how a
document evolves, and it is easy for both humans and language models to read and process. It has
one flaw — **links break the moment you refactor.** Move a folder, rename a file, and every link
pointing into it dies.

`darnlink` fixes that flaw **deterministically and automatically**. Run it after (or before) any
reorganisation and it heals the links. It is built for trees of **many nested Markdown files**
that get relocated and refactored over time.

The links live in Markdown, but what they point at need not be Markdown: a link can target a `.md`
file, a **folder** (through its `README.md`), a **YAML or JSON file** whose local schema marks a
`DarnlinkAnchor`, a **JSON file** carrying a root `"x-darnlink": {"uuid": …}` key, a **script or config file** carrying a `#---` uuid block in its leading comments,
or a file in **another repository** (`<!-- web-uuid: … -->`, checked by the opt-in `web-check`).
[FORMAT.md](FORMAT.md) <!-- uuid: 9052d864-2a45-4ed4-8725-d8a394e7a7ef --> is the spec for every form.

> ### 🌐 Cross-repo web links (experimental, opt-in)
>
> Beyond local links, darnlink can also anchor and verify **cross-repo web links** — a Markdown link
> to a `https://github.com/owner/repo/blob/…` file in *another* repository, anchored to that file's
> `uuid` (read with the same rules as a local target: frontmatter, `#---` block, `x-darnlink` key, or a typed YAML/JSON
> whose schema is fetched from the same repository and ref). The opt-in **`web-check --online`**
> command (off by default; **give it a `GITHUB_TOKEN` even for public destinations** — not for permission but for quota: anonymous API calls are 60/h
> per public IP) anchors a plain link and verifies an anchored one, failing on drift. It's
> **experimental**, and the core stays fully offline unless you invoke it. A **self-hosted
> Forgejo** is supported too, once you declare it: `--forgejo https://forge.example.test` (or the
> `forgejo_web` key of the gate recipe) makes its `/<owner>/<repo>/src/branch/<ref>/<path>` links
> verified the same way, with their own `FORGEJO_TOKEN`. See
> [Elevating your link gate §8](docs/elevating-your-link-gate.md) <!-- uuid: e95eaed1-9866-4c48-a0d7-99a6382f5bf9 -->.

## See it heal a link

![darnlink repairs a link whose target was moved — same uuid, new path](demo/demo.gif)

A robust link carries its target's uuid inline and stays a normal, clickable Markdown link. Move the
target and the path goes stale; `darnlink . --write` finds it by uuid and rewrites **only** the path:

```diff
-See the [design doc](docs/design.md) <!-- uuid: 7f3a1e2c -->
+See the [design doc](architecture/design.md) <!-- uuid: 7f3a1e2c -->
```

That's the whole idea: the link survived the move on its own.

## Use it in one line — no install, no clone

darnlink is on [PyPI](https://pypi.org/project/darnlink/), so [`uv`](https://docs.astral.sh/uv/)
fetches and runs it for you — nothing to install:

```bash
# dry-run: show what it would do (writes nothing)
uvx darnlink <folder>

# apply
uvx darnlink <folder> --write
```

Prefer a permanent install? `pipx install darnlink` (or `uv tool install darnlink`), then just
`darnlink <folder>`.

**Straight from the repo** — when you need a ref PyPI can't give you: an *immutable commit* for a
reproducible CI gate (a tag can be force-moved; a SHA can't), or unreleased `main`:

```bash
uvx --from git+https://github.com/txemi/darnlink@v0.30.0 darnlink <folder>   # a tag
uvx --from git+https://github.com/txemi/darnlink@<sha>  darnlink <folder>   # an immutable commit
uvx --from git+https://github.com/txemi/darnlink        darnlink <folder>   # latest main
```

**Safe by default:** without `--write`, darnlink only *reports* what it would change — it never
modifies a file.

Upgrade plain links so they self-heal in the future (and create a UUID where the target lacks one):

```bash
uvx darnlink <folder> --robustify --create-frontmatter --write
```

## How it works (it's simple)

Point it at a documentation folder; it scans the links and does two things:

- **Correct links → protected for the future.** It writes a `uuid` into the **target's**
  frontmatter, and adds an **invisible HTML comment** carrying that same uuid next to the link at
  the **source**. The link is now anchored to the file's *identity*, not to its path.
- **Already-protected links that broke** (the target was moved or renamed) → **repaired**: darnlink
  finds the target by its uuid and rewrites the path.

Every pass protects the correct links and repairs the broken-but-protected ones. It is
**deterministic** (exact UUID match — no heuristics, no network), **idempotent**, and needs **no
database and no index file**: a repo that uses darnlink links still works with darnlink uninstalled.

A robust link stays a normal, clickable Markdown link:

```markdown
See [the design doc](docs/design.md) <!-- uuid: 7f3a1e2c-... -->
```

Links to **directories** work too: a link to `docs/guide/` is anchored to the uuid of that folder's
`README.md`, so it heals when the folder moves — same guarantee, for the hubs you link to by folder.
If a linked folder has no `README.md`, `--create-readme` makes one (with a uuid) so the link can be
anchored; it is opt-in and only ever creates a README inside a directory that already exists.

Format spec: [FORMAT.md](FORMAT.md) <!-- uuid: 9052d864-2a45-4ed4-8725-d8a394e7a7ef -->.

## Excluding parts of the tree

darnlink walks the **whole** folder by default. Skip the parts that must not be touched — vendored
or submodule content, mirrors, generated output:

```bash
darnlink <folder> --exclude vendor --exclude mirror --ignore-block autogrid
```

`--exclude` and `--ignore-block` are repeatable. `--exclude` is a glob — **keep patterns tight**: a
wide one like `*` silently drops directories from the scan (their links stop being checked). Prefer
word-boundary patterns (`old`, `old_*`, `*_old`) over a greedy `*old*`. For a whole file rather than a
directory or a region, a file can opt itself out from the inside — see [FORMAT.md §5](FORMAT.md#5-opting-a-file-out) <!-- uuid: 9052d864-2a45-4ed4-8725-d8a394e7a7ef -->.
The full flag list is under [All options](#all-options) below.

## All options

The sections above introduce these in context; this is the full list (same as `darnlink --help`).

| Option | What it does |
|---|---|
| `path` *(positional)* | Root directory to scan. Default: `.` — darnlink takes a **directory**, not a file list. (To write to specific files while still scanning the whole tree, use `--only`, below.) |
| `--write` | Apply the changes. Without it darnlink only **reports** — it never modifies a file. |
| `--robustify` | Upgrade plain links to robust. Without it the operation is *repair* (fix robust links whose target moved). |
| `--create-frontmatter` | *(robustify)* Allow creating frontmatter on a target that has none, so it can take a `uuid`. Opt-in on purpose. |
| `--create-readme` | *(robustify)* For a link to a folder that has no `README.md`, create one (with a `uuid`) so the link can be anchored. Implies `--create-frontmatter`. darnlink never creates the folder itself. |
| `--no-create-frontmatter-for GLOB` | *(robustify)* Basename glob whose targets **never** get a `uuid` — no block created, no line inserted — regardless of `--create-frontmatter`. Reusing a `uuid` the target already has is unaffected. Repeatable. |
| `--only FILE` | Restrict **writes** to these `.md` files. The tree is still scanned and indexed in full — so a link's target can live anywhere — but only these files are modified. Repeatable. See [Scoping writes to specific files](#scoping-writes-to-specific-files---only). |
| `--only-from FILE` | Read `--only` paths from `FILE`, one per line (`-` = stdin). Combines with `--only`. Lets you pipe a generated list (e.g. staged files) without darnlink knowing about git. |
| `--no-target-writes` | *(with `--only`)* Never write a `uuid` into a target **outside** the write scope: such links are left plain and reported. Guarantees **no** file outside `--only` is touched. |
| `--exclude PATTERN` | Skip any directory whose name matches `PATTERN` (glob / `fnmatch`, case-sensitive; a plain name matches exactly). Repeatable — e.g. `--exclude old --exclude 'old_*' --exclude '*_old'` skips the whole `old` family. |
| `--ignore-block NAME` | Leave links inside `<!-- NAME-start --> … <!-- NAME-end -->` blocks alone. Repeatable. |
| `--json` | Machine-readable output (see below). |

Subcommands, each with its own `--help`:

| Subcommand | What it does |
|---|---|
| `darnlink check [path]` | The gate: both axes in one report-only run. Exit `0` clean, `2` integrity (a broken robust link or invalid YAML frontmatter), `3` strict (a plain link that could be anchored and is not). Takes `--exclude`, `--ignore-block`, `--only`, `--only-from`, `--json`. |
| `darnlink yaml-refs [root]` | *(experimental)* Checks typed `{uuid, link}` references in YAML data; `--write` fills a missing `uuid` from the target. See below. |
| `darnlink web-check [path]` | *(experimental, opt-in)* Lists the links to other repositories; `--online` verifies and anchors them over the network (`--write`; `--forgejo URL` for a self-hosted Forgejo; `--default-branch`; `--pending-branch NAME`, repeatable, for a branch besides the default one where a 404 to a file tracked here is pending, not broken). `--own OWNER` / `--own-from-origin` make "my own destination has no `uuid`" a failure (exit `4`, budget `--own-max N`), and `--own-verifiable` also "my own destination could not be read"; `--include-mermaid` also reads a diagram's `click` destinations. `--forgejo` destinations are read `--jobs N` at a time (default 4); `--cache DIR` keeps the git objects of their `branch` links between runs and still asks for each ref's current commit. `--links-to OWNER/REPO` lists, offline and as JSON, the links to one repository on the `--forgejo` servers (see below). |
| `darnlink self-links [path]` | Rewrites absolute web links that point at **this** repository (`https://<forge>/owner/repo/src/branch/<b>/<path>`, the `self_web_link` axis of `check`) into relative links. Dry-run by default; `--write` applies it. See below. |
| `darnlink gate-config [path]` | Checks a `darnlink-gate.json` against its published schema and warns about each problem; never writes. Exit `0` even with problems, unless `--strict`. |

Files can also opt themselves out from the inside, with no CLI flag: see
[FORMAT.md §5](FORMAT.md#5-opting-a-file-out) <!-- uuid: 9052d864-2a45-4ed4-8725-d8a394e7a7ef --> for `<!-- darnlink-ignore-links -->` (leave *my* links
alone, but keep anchoring to me) and `<!-- darnlink-ignore-file -->` (drop me from the graph).

### Rewrite links to your own repository (`darnlink self-links`)

`darnlink check --forgejo https://forge.example --own-repo owner/repo` reports web links that name a file of the
repository you are scanning. `self-links` rewrites them:

```bash
darnlink self-links --forgejo https://forge.example --own-repo owner/repo          # dry-run: lists them
darnlink self-links --forgejo https://forge.example --own-repo owner/repo --write  # applies
```

Only links to the checked-out branch (or to `--branch NAME`, repeatable) whose target exists are rewritten; links
to another branch (`other-branch`), to a missing file (`target-missing`), `raw/` links (`raw-url`: they serve
the file as itself, e.g. an HTML page) and links with a query string (`query-string`) are listed as skipped.
`--include-raw` rewrites `raw/` links too, for a repository that wants every internal link relative (the reader
then opens the source view, or the forge is set up to render it); a `raw/` link with a `#fragment` is still
skipped (`raw-fragment`), because an iframe-rendered page does not get the fragment. A
`<!-- web-uuid: X -->` comment right after a rewritten link becomes `<!-- uuid: X -->`. `--json` prints the list.
It never touches the network.

### List the links to one repository (`darnlink web-check --links-to`)

Before a repository is moved, renamed or archived, you want to know which links in your tree point at it.
`--links-to` lists them, with the same link reading, excludes and `--ignore-block` regions as `web-check`
(plus Markdown reference definitions, `[id]: url`, wherever a line starts with one), on the servers you declare
with `--forgejo`:

```bash
darnlink web-check . --links-to owner/repo --forgejo https://forge.example.org
```

`OWNER/REPO` is the repository's path on the server: letters, digits, `.`, `_` and `-`, with a trailing `.git` or
`/` dropped (all of them: `repo.git.git/`). A URL, an scp-like `user@host:owner/repo` or an owner that is the host
of a declared server (`host/owner`) is a usage error, not a run that finds nothing: the host goes in `--forgejo`.
A dotted owner is otherwise accepted, since Forgejo user and organisation names may contain dots. `file` paths in the output are relative to the scanned root, also when it is given as a
relative path such as `.`.

It prints one JSON object and exits `0`, even when the list is empty (`1` on a usage error):

```json
{
  "repo": "owner/repo",
  "hosts": ["https://forge.example.org"],
  "links": [
    {"file": "docs/a.md", "line": 3, "kind": "file", "ref": "main", "path": "docs/b.md",
     "url": "https://forge.example.org/owner/repo/src/branch/main/docs/b.md",
     "had_userinfo": false, "had_query": false, "had_fragment": true},
    {"file": "docs/a.md", "line": 7, "kind": "pull", "url": "https://forge.example.org/owner/repo/pulls/12",
     "had_userinfo": false, "had_query": false, "had_fragment": false}
  ],
  "out_of_root_links": [],
  "unreadable_files": [{"file": "notes/old.md", "reason": "not UTF-8 (byte 12)"}],
  "unparsed_mentions": [{"file": "README.md", "line": 9, "column": 8, "kind": "other",
                         "url": "https://forge.example.org/owner/repo",
                         "had_userinfo": false, "had_query": false, "had_fragment": false}]
}
```

**Read the last two keys before trusting the list. A consumer must treat a non-empty `unparsed_mentions` or
`unreadable_files` as "not fully measured"**; the exit code stays `0`, because the list itself was made.

- **`unparsed_mentions`** comes from a second search, as text, of **every** file the walk sees (not only `.md`),
  line by line, both raw and in a decoded copy (backslash escapes removed, HTML entities and percent-encoding
  decoded), keeping one mention per place in the line. It finds
  every `host[:port][/prefix]/owner/repo[.git]` and scp-like `host:owner/repo` on a declared host,
  case-insensitively, followed by a boundary, **whatever precedes the host**: a scheme, `//`, any userinfo and `@`
  (with spaces, quotes, `${{ … }}`, `$(…)`, of any length), or nothing at all, so a bare `host/owner/repo` counts.
  `owner/repo-old` and `owner/repox` are not `owner/repo`, nor is `myhost` or `x.host` the host; `_`, `*` and `~`
  are read as emphasis around the URL. The scheme in `url` is the one written before the host (or before its
  userinfo), `ssh` for the scp-like form, `https` otherwise. A mention is accounted for only when a listed link on the same line has the
  same URL (host, owner, repo and the rest of the path, ignoring scheme, port, userinfo, `.git`, query and
  fragment), occurrence for occurrence; a link whose text shows its own destination (`[URL](URL)`) accounts for
  both. Anything else is listed, with its line, column and the same fields as a link: an
  autolink, a bare URL, HTML, a link the Markdown scanner misreads, a URL in code or in the text of a link to
  something else, and every mention in a file that is not Markdown.
- **`unreadable_files`** names, with the reason, a file that could not be opened, anything that is not a regular
  file (a FIFO, a socket, a device: `not a regular file`, never opened), a directory the walk could not
  list (`unreadable directory`), and a file that is not UTF-8 (or is over 64 MiB) when its raw bytes carry a
  declared host (ASCII or UTF-16). A non-UTF-8 file without one is skipped silently, so binaries do not flood it.
- **The output never contains raw input text.** `url` is rebuilt from the parsed parts as
  `scheme://host[:port][/prefix]/owner/repo[/rest]` (scp and `ssh://` forms as `ssh://`; no scheme, or an
  unknown one, as `https://`), never with userinfo, query or fragment; `had_userinfo`, `had_query` and `had_fragment` say one was
  there, so nothing is hidden silently. A segment of `ref`, `path`, `url` or a file name that looks like a
  credential (`token=`, `password=`, `secret=`, `api_key=` and similar keys, anything with `@`, and `ghp_`,
  `github_pat_`, `glpat-`-style prefixes), judged after full percent-decoding, is printed as `***`.
- **Out of scope, and nothing else:** directories named by the default excludes (`.git`, `node_modules`, `.venv`,
  `__pycache__`, `_build`, `.tox`, `dist`, `build`); directories matching `--exclude`; `--ignore-block` regions;
  symlinks, to a file or to a directory, whose target is outside the scanned root (named in `out_of_root_links`)
  and broken symlinks; non-UTF-8
  files whose bytes carry no declared host. Not handled either: a declared host given as an IPv6 literal (`[::1]`), and a URL whose
  host is split across lines by a line continuation (a trailing `\`).

- **`kind`**: `file` (`src/`, `raw/`, `media/`, `blob/` or `tree/` at a ref), `pull`, `commit`, `issue`, or `other`
  (the bare repository or its clone URL, `compare`, `wiki`, `releases`, a list such as `pulls`). `file` carries
  `ref` and, unless it is the repository root, `path` (percent-decoded); `commit` carries its id as `ref`. A ref is
  the one URL segment it occupies: a branch whose name holds `/` reads the rest of its name as part of the path.
- **Matching**: owner and repo are compared case-insensitively (ASCII only), under every declared name of each
  server, `match-only:` names included; scheme and port are part of a name, as everywhere in `web-check`. A link to
  the same `owner/repo` on github.com or on an undeclared host is not listed. Recognition is lenient, since a missed
  link is the costly mistake: a raw non-ASCII path, a `<…>` destination with a space, userinfo
  (`https://git@forge.example.org/owner/repo.git`) and `.git` on the repository segment, with or without a path
  after it. Links in files that carry
  `<!-- darnlink-ignore-links -->` are listed: the file still carries them. `--include-mermaid` adds a diagram's
  `click` destinations.
- **Offline**: it never touches the network, so it refuses `--online`, and every flag that only means something
  online (`--write`, `--own…`, `--default-branch`), with exit `1`.
- `links` comes from `.md` files and is sorted by file, then line (the line of the URL); `file` is relative to
  the scanned root.

### Experimental: references in YAML files (`darnlink yaml-refs`)

`darnlink yaml-refs [path] [--exclude NAME]... [--write] [--json] [--online [--forgejo URL]...]` does the same for structured data:
a `{uuid, link}` mapping in a YAML file, at a position its JSON Schema (named by the
`# yaml-language-server: $schema=…` modeline) declares as a `$ref` to `DarnlinkRef` or to a
`ref.schema.json`. Only those positions are checked; a mapping that merely looks like a reference is
never touched. Exit code 0 when every reference is correct, 2 when one is broken or a file cannot be
read. The module docstring of `darnlink.yaml_refs` lists its known limits.

**A reference whose `link` is a web URL is never `ok` unseen.** Offline it is `unverified-remote`: listed and
counted apart, and not a failure. With `--online` (the only option that uses the network; `$GITHUB_TOKEN`,
and `--forgejo` plus `$FORGEJO_TOKEN` for a self-hosted server, exactly as in `web-check`) the target is fetched and
the reference becomes `ok`, `remote-mismatch` (the target does not carry the uuid or is gone: exit 2) or
`remote-unreachable` (could not be read: reported, exit code unchanged). Only whole-file anchors are verified
remotely; a link with a `#/pointer` fragment stays `unverified-remote`.

**Typed anchors outside Markdown are link targets too** (feature 020): a `DarnlinkAnchor` position in a
YAML file (modeline) or a JSON file (`$schema` key) with a local schema, and the `uuid` of a block
between two `#---` lines among the leading `#` comments of any other file (a script, a TOML file):

```sh
#!/bin/sh
#---
# uuid: 6798c9d3-e47e-4050-9643-54bea6dc02e7
#---
```

A robust Markdown link (`[deploy](tools/deploy.sh) <!-- uuid: … -->`) and a `DarnlinkRef` both resolve
to them, and are repaired when the file moves. An anchor that identifies one element of its file is
linked with the element's JSON Pointer as fragment (`hosts.yaml#/hosts/3`), repaired too when the
element moves. The plain top-level `uuid` of a YAML file without a typed schema is a target for
`yaml-refs` only, never for Markdown links: such a file often repeats the uuid of the README beside it.
A JSON file that cannot name such a schema (a generated `*.schema.json`, whose `$schema` is the
metaschema) anchors itself with a root key, `"x-darnlink": {"uuid": "…"}`, read like a `#---` block
(feature 023). For the same reason a `#---` block or `x-darnlink` key whose uuid is also a Markdown file's
gives way to that file.
The problems of the anchors themselves (an invalid value, an unreadable schema) are reported by
`yaml-refs`; `check` only counts them (`typed_anchors` in its JSON).

**A reference with a `link` and no `uuid` is filled from its target** (feature 020, step 3). When the
link names a file with exactly one candidate anchor (the element its `#/pointer` fragment names or,
without one, the file's own anchor), `yaml-refs` reports it `fillable` and `--write` inserts the
`uuid:` line under the `link:` line, keeping every other byte. With several candidates it is
`ambiguous`, with none it stays `malformed`, and a web link is never filled: darnlink copies the uuid
the target already declares, it never mints one.

### `--json` output

Stable shape, meant for gates and scripts:

```json
{
  "wrote": 0,
  "applied": false,
  "write_scope": null,
  "suppressed_outside_write_scope": 0,
  "ignored_files": ["path/to/opted-out.md"],
  "link_ignored_files": ["path/to/generated/INDEX.md"],
  "invalid_frontmatter_files": [],
  "findings": [{ "kind": "robustify", "file": "docs/a.md", "detail": "b.md +uuid <uuid>" }]
}
```

`kind` is one of: `repair`, `conflict`, `robustify`, `unresolvable`, `ambiguous`, `no_frontmatter`,
`create_readme`, `out_of_scope`, `dangling`, `absolute_local_path`, `self_web_link`, `deny_listed`, `ignored_links`,
`invalid_frontmatter`, `target_uuid_write`, `target_write_refused`. `dangling` is a plain relative link
whose target does not exist at all; it is report-only, and the gate recipes decide what to do with it
(`dangling`: `off`, `warn`, `added-lines` or `repo`). A gate that wants "is anything left to do?" should count the kinds it cares
about (e.g. `robustify`) rather than the length of `findings` — the non-actionable kinds are
reported precisely so nothing is skipped silently.

`write_scope` is `null` unless `--only` is in effect, when it lists the files that may be written;
`suppressed_outside_write_scope` counts actionable findings in files outside that scope — not shown,
but surfaced so a narrowed run never reads as a clean tree.

`out_of_scope` is worth calling out: it means a plain link's target **exists but was never scanned**
(it lives outside `path`, or an `--exclude` skipped it), so its `uuid` is unknown and the link is
left plain. That is a different fact from `no_frontmatter` (target scanned, but it has none) — the
two used to collapse into one, which reported a scope miss as if the target were malformed.

### Scoping writes to specific files (`--only`)

By default darnlink writes to every file it scans. `--only` narrows the **write** scope to named
files while still building the target graph from the whole tree — the two are separate axes:

```bash
# Scan the whole repo (so targets resolve wherever they live), but only rewrite ONE file:
darnlink . --robustify --write --only tasks/56/README.md
```

Why the split matters: the link you want to anchor lives in your file, but its **target** usually
lives elsewhere in the repo. Scanning only your subtree (`darnlink tasks/56`) can't see the target,
so it reports `out_of_scope` and anchors nothing; scanning the whole repo without `--only` would
rewrite every robustifiable link in the tree, including other people's work in flight. `--only` is
"read everything, write here".

- The **one** write that may land outside `--only` is adding a `uuid` to a *target* so the link can
  be anchored at all — it is reported (kind `target_uuid_write`) before it happens. Pass
  `--no-target-writes` to refuse even that: the link stays plain, and **nothing** outside `--only`
  is touched.
- A **repair** run under `--only` only ever inspects the links *inside* the scoped files. A moved
  target's *inbound* links live in files you didn't name — a clean scoped result is **not** proof the
  tree is clean. Keep a full-tree run in CI for that.
- darnlink never touches git. To scope to your staged files, pipe them in — this is the whole
  `--only-from -` use case:

```bash
git diff --cached --diff-filter=ACMR --name-only -- '*.md' \
  | darnlink . --robustify --write --only-from -
```

  (darnlink edits the files but does **not** re-stage them; your hook re-runs `git add` if it wants
  the fixes in the same commit.)

## For language models / agents

If you are managing a repo of nested Markdown docs and you move folders around, the links break.
Before or after a refactor, run the one-liner above on the affected folder — **dry-run first**, then
`--write` to apply. You do **not** need to clone darnlink or read its code; the command fetches and
runs it for you.

## Never break a link again — add it to your quality gate

darnlink **exits non-zero** when a robust link is broken, so any gate that runs it will block the
breakage before it lands. Pick the one that fits your workflow — near copy-paste:

> **Want a ready-made wrapper instead of wiring it yourself?** [`recipes/darnlink-gate`](recipes/README.md) <!-- uuid: b4e6058b-4af0-4d23-a826-975a8fc78e6f -->
> does all of the below (both checks, staged-in-pre-commit vs whole-repo-in-CI, pinned ref, fail-open)
> from a tiny `darnlink-gate.json`. It's a reference recipe, fetchable in CI without a token — with
> complete copy-paste hook & CI files in [`recipes/examples/`](recipes/examples/) <!-- uuid: f8da8344-8293-4c05-b154-8bdb088adddf -->.

**1. pre-commit** (recommended — darnlink ships a hook):

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/txemi/darnlink
    rev: v0.30.0
    hooks:
      - id: darnlink            # fail the commit if any robust link is broken
      # - id: darnlink-repair   # …or auto-repair in place instead of failing
```

**2. GitHub Actions** (gate every push & PR) — darnlink ships a reusable action, so it's one line:

```yaml
# .github/workflows/darnlink.yml
name: darnlink
on: [push, pull_request]
jobs:
  links:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: txemi/darnlink@v1
        with:
          path: docs          # optional (default: .)
          # args: --robustify  # optional: fail-closed strict mode
          # version: 0.18.0    # optional: pin darnlink for reproducible CI
```

<details><summary>Prefer no third-party action? Run the CLI directly:</summary>

```yaml
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uvx darnlink .
```
</details>

**3. Plain git hook** (no framework):

```bash
# .git/hooks/pre-commit  (chmod +x)
#!/usr/bin/env bash
uvx darnlink . || {
  echo "darnlink: broken robust links — re-run with --write to repair"; exit 1
}
```

> The three run the same check (`darnlink <folder>`, dry-run): they **report** breakage and fail.
> To have the gate **fix** links instead of just failing, use `--write` (Actions/hook) or the
> `darnlink-repair` hook id (pre-commit).

### Stricter: require every link to be *robust* (fail-closed)

The gate above keeps the robust links you already have from breaking. It says nothing about **plain**
relative links that were never anchored — so a fresh, un-anchored link sails through, and the next
refactor silently breaks it. To close that gap, run the **robustify check** (dry-run — it reports,
it does **not** write):

```bash
darnlink . --robustify        # exits non-zero if any plain link to an anchorable target is un-anchored
```

> **One command for both axes — `darnlink check`.** `--robustify` and plain `darnlink .` catch
> *disjoint* failures (an un-anchored plain link vs. a broken robust link) — a gate that runs only one
> is blind to the other. `darnlink check` runs **both** in one report-only invocation and exits with a
> distinguishable code — `0` clean · `2` integrity (broken/invalid) · `3` strict (un-anchored) — so CI
> can't forget a half and can tell *which* axis failed. darnlink checks; your CI/hook decides to block.

This is **fail-closed**: it fails until every link that *can* be robust *is* robust. A target is
*anchorable* when it's a local Markdown file with frontmatter (darnlink reuses its `uuid`, or adds
one). Links whose target **can't** take a `uuid` are left alone — external/non-local targets,
deny-listed targets, and targets **without frontmatter** (unless you opt in with
`--create-frontmatter`). So it only demands robustness where robustness is possible. Wire it as a
pre-commit hook with the `darnlink-strict` id:

```yaml
# .pre-commit-config.yaml
repos:
  - repo: https://github.com/txemi/darnlink
    rev: v0.30.0   # darnlink-strict ships since v0.2.0
    hooks:
      - id: darnlink            # links that *are* robust must not break
      - id: darnlink-strict     # …and every anchorable link *must* be robust (fail-closed)
```

To adopt it on an existing repo: anchor what's already anchorable once with
`darnlink . --robustify --write` (review the diff, commit), then the gate stays green.

> **📘 Going all the way — elevate a whole repo to fail-closed.** The strictest setting
> (`--robustify --create-frontmatter`: *every link's target must carry a `uuid`*) is reachable even
> on a large repo with a big generated mirror. The end-to-end playbook — the two-bucket strategy,
> how generators cooperate (stable `uuid` + the `darnlink-ignore-links` marker), bulk-adopting a mirror from
> its stored raw, the traps, and the pre-commit/pre-push/CI wall architecture — is in
> **[docs/elevating-your-link-gate.md](docs/elevating-your-link-gate.md) <!-- uuid: e95eaed1-9866-4c48-a0d7-99a6382f5bf9 -->**.

> **Scope note for repos with many contributors.** All the hooks run over the **whole tree**
> (`pass_filenames: false` — darnlink takes a directory, not a file list), and the strict check is
> *fail-closed*. So a plain, un-anchored link that **someone else** left in a file you never touched
> will block **your** commit. That is fine for a small repo, but with several people (or parallel
> agents) committing at once it means one un-anchored link blocks everyone. A practical split: run
> `darnlink-strict` in **CI** (the real wall — nothing un-anchored lands on the main branch), and the
> plain `darnlink` hook **locally** (fast, and it only fails on links that actually broke), so a
> teammate's in-flight plain link doesn't stop your commit.

**Generated files** with plain links you don't want to anchor: have the generator emit
`<!-- darnlink-ignore-links -->` (just below the frontmatter). darnlink then leaves the links inside
them alone — no churn when the generator re-runs — while they stay linkable targets, which matters
because a generated `INDEX.md` is usually what everything else links *to*. Use
`<!-- darnlink-ignore-file -->` only for a file that should leave the graph entirely (it also stops
resolving inbound links), or `--exclude <dir>` for a whole tree. See
[FORMAT.md §5](FORMAT.md#5-opting-a-file-out) <!-- uuid: 9052d864-2a45-4ed4-8725-d8a394e7a7ef -->
for the two markers side by side. darnlink itself is gated this way (see `tools/check.sh` / CI).

## Used by

- [immich-autotag](https://github.com/txemi/immich-autotag) — a rule engine for organizing Immich photo libraries — runs darnlink as a **read-only docs-link quality gate** in pre-commit, Jenkins, and GitHub Actions, so its Markdown docs links don't break when files move.

## Prior art & how darnlink differs

The idea of surviving refactors by anchoring to an identity isn't new, but the specific combination is a gap:

- **emacs `org-id`** — the closest relative: `[[id:UUID]]` links survive moving files. But it's **org, not Markdown**, the link is *only* the id, and resolution needs a **central database** (`~/.org-id-locations`) tied to emacs.
- **Obsidian / VS Code / Front Matter CMS** — update links on rename, but **path-based** and only *inside the app*: a `git mv` or any external script breaks them. They depend on the editor.
- **markdown-link-check / dead-link-checker** — only **detect** broken links; they neither repair nor use a uuid.
- **Docusaurus / MkDocs / 11ty** — map ids→urls at *site build* time; not a repo-maintenance tool.

**darnlink's niche:** Markdown-native, **no database**, **editor-agnostic**. The link carries the human path **and** the uuid inline — `[text](path) <!-- uuid -->` — so it stays clickable and readable even when "broken", and is self-describing (uuid by the link and in the target's frontmatter). And it both **repairs** moved paths *and* **upgrades** plain links to robust ones. *"What `org-id` does for emacs, but for plain Markdown and with no database."*

## Status

Early (v0.30.0). Built spec-first with [GitHub Spec Kit](https://github.com/github/spec-kit) — see
`.specify/` and `specs/`.

## License

darnlink is free software, licensed under the **GNU General Public License v3.0 or later**
(GPL-3.0-or-later) — see [LICENSE](LICENSE). A copyleft license: derivative versions you distribute
must also be open source. (Invoking darnlink as a command on your repo does **not** affect your
repo's or your project's license — only modified versions of darnlink itself.)

Copyright (C) 2026 txemi.
