"""Typed anchors outside Markdown, as link targets (feature 020, step 2).

A file that is not Markdown is a link target only where its schema, or a fixed block of the file, says it carries
an anchor. A value that merely looks like a uuid is not one: most uuids in data are foreign keys, not identities.
Three kinds of file qualify:

- a YAML file whose modeline names a local JSON Schema: every `DarnlinkAnchor` position (`yaml_refs.file_anchors`);
- a JSON file whose `$schema` key names a local JSON Schema: the same positions; or whose root key `x-darnlink`
  holds `{"uuid": …}`: the anchor of the whole file (feature 023: a generated `*.schema.json` cannot name a schema);
- any other file whose leading `#` comment lines hold a block between two `#---` lines: the `uuid` key of that block
  is the anchor of the whole file (Python, shell, YAML, TOML, Ruby; other comment syntaxes are a later feature).

The untyped top-level `uuid` of a YAML file is NOT collected here. `yaml-refs` keeps it as a target for references
from YAML (step 1), but Markdown links resolve only against typed anchors: in a real tree a YAML file often repeats
the `uuid` of the README beside it (both describe the same entity), and counting it would turn every Markdown link
to that README into `ambiguous`. Measured on 2026-10-29 in a fleet repository: 137 such pairs.

The scan follows the Markdown rules: excluded directory names are skipped, each file is visited once under its
canonical path, a symlink out of the root is not a target (`TypedAnchors.out_of_root` lists it), and a file carrying the
`<!-- darnlink-ignore-file -->` marker is not a target (for a code file, in its leading comment lines).

What one file declares is decided by `anchors_of_text`, from its name and text alone; `web-check` calls the same
function on a fetched destination (feature 022), so a file is a target on the web exactly when it is one here.
"""
from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Hashable, Iterator, List, Optional, Tuple

from .frontmatter_index import DEFAULT_EXCLUDES, FrontmatterIndex, dir_excluded
from .links import _IGNORE_FILE_RE
from .paths import inode_key
from .yaml_refs import (CANONICAL_UUID, INVALID_ANCHOR, NO_SCHEMA, UNREADABLE, UNREADABLE_DOC, YAML_SUFFIXES,
                        RefFinding, TypeRecognizer, file_anchors, modeline_schema_text)

#: The line that opens and closes the anchor block of a code file, among its leading comment lines.
CODE_FENCE = "#---"
#: How much of a file is read to find its leading comment lines. A block further down is not an anchor.
HEAD_BYTES = 64 * 1024
#: A larger JSON, YAML or schema file is not read: data that size is not a document anyone links to by hand.
DATA_MAX_BYTES = 8 * 1024 * 1024
KINDS = ("yaml", "json", "code")
_LINE_END = re.compile(r"\r\n|\r|\n")
#: A block line that tries to declare the anchor: only then is a block that is not YAML reported.
_UUID_LINE = re.compile(r"^\s*['\"]?uuid['\"]?\s*:", re.MULTILINE)
#: A URI scheme (`file:`, `urn:`): two letters at least, so a Windows drive (`C:`) is still a path.
_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]+:")
#: The reserved root key of a JSON file that declares the anchor of the whole file (feature 023).
JSON_ANCHOR_KEY = "x-darnlink"


@dataclass
class TypedAnchors:
    """What `collect` found. `anchors` maps a file to its good anchors as (element pointer, uuid); '' is the whole
    file. `findings` are the anchors that are not targets, and why (`yaml-refs` reports them). `code` holds the
    (file, uuid) of each self-declared whole-file anchor (`#---` block or `x-darnlink` key): a file declares it
    without adopting a schema, so it gives way to a Markdown frontmatter with the same uuid instead of making the
    links to that Markdown file ambiguous."""
    anchors: Dict[Path, List[Tuple[str, str]]] = field(default_factory=dict)
    findings: List[RefFinding] = field(default_factory=list)
    out_of_root: List[Path] = field(default_factory=list)
    code: set = field(default_factory=set)
    #: Files whose leading lines name a local schema that is not readable ("unreadable") or declares no darnlink
    #: type ("untyped"). The local scan reports the first as a finding where it always did; `web-check` reads this
    #: to tell "the anchor could not be read" from "there is no anchor" (feature 022).
    schema_problems: Dict[Hashable, str] = field(default_factory=dict)

    @property
    def count(self) -> int:
        return sum(len(items) for items in self.anchors.values())


def iter_data_files(root: Path, excludes: set = DEFAULT_EXCLUDES,
                    out_of_root: Optional[List[Path]] = None) -> Iterator[Path]:
    """Every file under `root` that is not Markdown, once, under its canonical path (`iter_markdown_files` rules)."""
    root = root.resolve()
    inside = str(root).rstrip(os.sep) + os.sep   # a string test: `Path.is_relative_to` cost seconds on a big tree
    seen: set = set()
    seen_inodes: set[Tuple[int, int]] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not dir_excluded(d, excludes))
        for fn in sorted(filenames):
            if fn.lower().endswith(".md"):
                continue
            path = Path(dirpath) / fn
            try:
                real = path.resolve(strict=True)
            except OSError:
                continue
            if real in seen:
                continue
            try:
                st = real.stat()
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if not str(real).startswith(inside):
                if out_of_root is not None:
                    out_of_root.append(path)
                continue
            inode = inode_key(st)
            if inode is not None and inode in seen_inodes:
                continue
            seen.add(real)
            if inode is not None:
                seen_inodes.add(inode)
            yield real


def leading_comments(text: str) -> List[str]:
    """The leading lines of `text` that start with `#` (a shebang is one), without their line ends."""
    out: List[str] = []
    # Only \n, \r\n and \r end a line: `str.splitlines` also splits on U+2028, U+0085 and form feed, which would cut
    # a comment line in two and lose the block without a word.
    for line in _LINE_END.split(text):
        if not line.startswith("#"):
            break
        out.append(line)
    return out


def code_block(text: str) -> Optional[str]:
    """The YAML text of the block between the first two `#---` lines among the leading comments, or None.
    Each line loses its `#` and one space after it, if any."""
    lines = leading_comments(text)
    fences = [n for n, line in enumerate(lines) if line.rstrip() == CODE_FENCE]
    if len(fences) < 2:
        return None
    body = [line[1:] for line in lines[fences[0] + 1:fences[1]]]
    return "\n".join(b[1:] if b.startswith(" ") else b for b in body)


def _code_anchor(path: Path, head: str, rel: str, found: TypedAnchors) -> None:
    block = code_block(head)
    if block is None or _IGNORE_FILE_RE.search("\n".join(leading_comments(head))):
        return
    import yaml
    try:
        data = yaml.safe_load(block)
    except Exception:
        if _UUID_LINE.search(block):   # a decorative banner between two fences declares nothing: not a finding
            found.findings.append(RefFinding(UNREADABLE, rel, "/", "", "", f"the {CODE_FENCE} block is not YAML"))
        return
    value = data.get("uuid") if isinstance(data, dict) else None
    if value is None:
        return   # a block without a `uuid` (other metadata) declares no anchor
    if isinstance(value, str) and CANONICAL_UUID.fullmatch(value):
        _add(found, path, [("", value)])
        found.code.add((path, value))
    else:
        found.findings.append(RefFinding(INVALID_ANCHOR, rel, f"{CODE_FENCE}/uuid", "", str(value),
                                         f"the uuid of the {CODE_FENCE} block must be a lowercase canonical uuid: "
                                         "not a link target"))


def _read_schema_file(path: Path) -> object:
    """A local schema file, parsed, or None."""
    try:   # a regular file of a sane size only: `$schema` may name `/dev/zero` or a fifo
        return json.loads(path.read_text(encoding="utf-8-sig")) \
            if path.is_file() and path.stat().st_size <= DATA_MAX_BYTES else None
    except (OSError, ValueError):
        return None


class _Schemas:
    """JSON Schemas read once each, with their type recognisers. A schema is named by a location: a local `Path`
    by default; `web-check` passes its own `read` and `recognizer` to name a remote file (feature 022). A location
    of None names no schema at all, which reads as an unreadable one."""

    def __init__(self, read: Callable[[Hashable], object] = _read_schema_file,
                 recognizer: Callable[[Hashable], TypeRecognizer] = TypeRecognizer) -> None:
        self._read = read
        self._make = recognizer
        self._loaded: Dict[Hashable, Optional[dict]] = {}
        self._recognizers: Dict[Hashable, TypeRecognizer] = {}
        self._typed: Dict[Hashable, bool] = {}

    def get(self, location: Hashable) -> Tuple[Optional[dict], Optional[TypeRecognizer]]:
        """(schema, recognizer) for a schema that declares an anchor or reference type; (None, None) for one that
        declares neither; ({}, None) for one that cannot be read."""
        if location not in self._loaded:
            loaded = self._read(location) if location is not None else None
            self._loaded[location] = loaded if isinstance(loaded, dict) else None
        schema = self._loaded[location]
        if schema is None:
            return {}, None
        if location not in self._recognizers:
            self._recognizers[location] = self._make(location)
        recognizer = self._recognizers[location]
        if location not in self._typed:
            self._typed[location] = recognizer.mentions(schema)
        return (schema, recognizer) if self._typed[location] else (None, None)


#: Given the path part of a schema declaration, as written in the file, the schema it names (`_Schemas.get`).
SchemaLookup = Callable[[str], Tuple[Optional[dict], Optional[TypeRecognizer]]]


def _typed_schema(key: Hashable, decl: str, rel: str, schema_for: SchemaLookup, found: TypedAnchors,
                  report: bool = True) -> Tuple[Optional[dict], Optional[TypeRecognizer]]:
    """The schema a file names, if it declares a type; asked BEFORE the file is parsed, so the many data files whose
    schema declares no anchor are never loaded (measured on a fleet repository: 1,556 YAML files, 8 s).
    An unreadable schema is a finding only with `report`: a YAML modeline names a schema for darnlink's kind of tools,
    while the `$schema` of any JSON configuration may name a file that is simply not there."""
    base = decl.split("#", 1)[0]
    if "\0" in base:   # no system names a file with a NUL; resolving one raises on Linux but not on Windows with 3.13,
        raise ValueError("the schema path has a NUL character")   # so it is said here, the same everywhere
    schema, recognizer = schema_for(base)
    if schema == {}:
        found.schema_problems[key] = "unreadable"
        if report:
            found.findings.append(RefFinding(NO_SCHEMA, rel, "/", "", "", f"the file names the schema {decl}, which "
                                                                             "is not a readable JSON object"))
        return None, None
    if schema is None:
        found.schema_problems[key] = "untyped"
    return schema, recognizer


def _schema_anchors(doc: object, schema: dict, recognizer: TypeRecognizer, path: Path, rel: str,
                    found: TypedAnchors) -> None:
    if doc is UNREADABLE_DOC:
        found.findings.append(RefFinding(UNREADABLE, rel, "/", "", "", "the file names a schema but does not load"))
        return
    good, bad, _ = file_anchors(doc, schema, recognizer, rel)
    found.findings += bad
    _add(found, path, good)
    for _, u in good:   # the block repeats a typed anchor: the schema adopted it, so it no longer gives way
        found.code.discard((path, u))


def _add(found: TypedAnchors, path: Path, items: List[Tuple[str, str]]) -> None:
    """Add anchors to a file, once each: a YAML file may declare the same uuid in a typed field and in its block."""
    have = found.anchors.setdefault(path, [])
    have += [item for item in items if item not in have]
    if not have:
        del found.anchors[path]


def _is_local(decl: object) -> bool:
    """A `$schema` that names a local file: not a URI (`https:`, `file:`, `urn:`), not only a fragment."""
    return isinstance(decl, str) and bool(decl.split("#", 1)[0].strip()) and not _URI_SCHEME.match(decl)


def collect(root: Path, excludes: set = DEFAULT_EXCLUDES, kinds: Tuple[str, ...] = KINDS) -> TypedAnchors:
    """The typed anchors under `root`, of the kinds asked for: "yaml", "json", "code"."""
    root = root.resolve()
    found = TypedAnchors()
    schemas = _Schemas()
    for path in iter_data_files(root, excludes, found.out_of_root):
        rel = path.relative_to(root).as_posix()
        try:
            _one_file(path, rel, kinds, schemas, found)
        except OSError:
            continue   # a file that cannot be opened (mode 000, gone meanwhile) declares nothing anyone can see
        except Exception as e:   # one hostile file (a NUL in `$schema`, JSON nested past the recursion limit) never
            found.findings.append(RefFinding(UNREADABLE, rel, "/", "", "",   # aborts check, repair or yaml-refs
                                             f"could not be read for anchors: {type(e).__name__}"))
    return found


def _one_file(path: Path, rel: str, kinds: Tuple[str, ...], schemas: _Schemas, found: TypedAnchors) -> None:
    """Read just enough of one local file for `anchors_of_text`, which decides."""
    name = path.name.lower()
    with path.open("rb") as fh:
        if not name.endswith(".json"):
            first = fh.read(4)   # one look at the start skips binaries and most code without reading 64 KiB of each
            if first.startswith(b"\xef\xbb\xbf"):
                first = first[3:]
            if not first.startswith(b"#") and not (name.endswith(YAML_SUFFIXES) and first.startswith(b"-")):
                return   # no leading comment: neither a modeline nor a code block
            fh.seek(0)
        raw = fh.read(HEAD_BYTES)   # for JSON, `$schema` is looked for in the head first: most JSON files name none
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:]
    anchors_of_text(path, name, raw.decode("utf-8", errors="replace"),
                    size=lambda: path.stat().st_size,
                    read_all=lambda: path.read_text(encoding="utf-8-sig", errors="replace"),
                    schema_for=lambda base: schemas.get((path.parent / base).resolve()),
                    rel=rel, found=found, kinds=kinds)


def anchors_of_text(key: Hashable, name: str, head: str, size: Callable[[], int], read_all: Callable[[], str],
                    schema_for: SchemaLookup, rel: str, found: TypedAnchors, kinds: Tuple[str, ...] = KINDS) -> None:
    """THE rule for what one non-Markdown file declares as anchors, used by the local scan and by `web-check`
    (feature 022), so that a file is a target on the web exactly when it is one locally.

    `key` names the file in `found` (a `Path` locally); `name` is its file name, whose suffix decides the kind;
    `head` is its leading text (at most `HEAD_BYTES`, or all of it); `size` and `read_all` give its size in bytes and
    its whole text, asked only when needed; `schema_for` loads the schema named by a declaration's path, relative to
    the file. The anchors go to `found.anchors[key]`, the reasons a declared anchor is not one to `found.findings`."""
    if head.startswith("\ufeff"):
        head = head[1:]
    if name.endswith(".json"):
        if "json" in kinds and ('"$schema"' in head or f'"{JSON_ANCHOR_KEY}"' in head) \
                and size() <= DATA_MAX_BYTES:
            _json_text(key, read_all(), rel, schema_for, found)
        return
    if not head.startswith("#") and not (name.endswith(YAML_SUFFIXES) and head.startswith("---")):
        return
    if "code" in kinds:   # first: a YAML file that does not load must not hide the anchor of its block
        _code_anchor(key, head, rel, found)
    if name.endswith(YAML_SUFFIXES) and "yaml" in kinds and size() <= DATA_MAX_BYTES:
        _yaml_text(key, head, read_all, rel, schema_for, found)


def _yaml_text(key: Hashable, head: str, read_all: Callable[[], str], rel: str, schema_for: SchemaLookup,
               found: TypedAnchors) -> None:
    decl = modeline_schema_text(head)
    if not _is_local(decl):
        return
    schema, recognizer = _typed_schema(key, decl, rel, schema_for, found)
    if schema is None:
        return
    text = read_all()
    if _IGNORE_FILE_RE.search(text):
        return
    import yaml
    loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
    try:
        doc = yaml.load(text, Loader=loader)
    except Exception:
        doc = UNREADABLE_DOC
    _schema_anchors(doc, schema, recognizer, key, rel, found)


def _json_text(key: Hashable, text: str, rel: str, schema_for: SchemaLookup, found: TypedAnchors) -> None:
    if ('"$schema"' not in text and f'"{JSON_ANCHOR_KEY}"' not in text) or _IGNORE_FILE_RE.search(text):
        return
    try:
        doc = json.loads(text)
    except ValueError:
        return   # an unparsed file declares nothing; JSON syntax is another gate's job
    if not isinstance(doc, dict):
        return
    if JSON_ANCHOR_KEY in doc:
        _json_key_anchor(key, doc[JSON_ANCHOR_KEY], rel, found)
    decl = doc.get("$schema")
    if _is_local(decl):
        schema, recognizer = _typed_schema(key, decl, rel, schema_for, found, report=False)
        if schema is not None:
            _schema_anchors(doc, schema, recognizer, key, rel, found)


def _json_key_anchor(key: Hashable, value: object, rel: str, found: TypedAnchors) -> None:
    """The root `x-darnlink` key (feature 023): `{"uuid": <lowercase canonical uuid>}` anchors the whole file, as a
    `#---` block does. A reserved key declared wrong is reported: it can only be a mistake."""
    if not isinstance(value, dict):
        found.findings.append(RefFinding(INVALID_ANCHOR, rel, f"/{JSON_ANCHOR_KEY}", "", str(value),
                                         f"the {JSON_ANCHOR_KEY} key must be an object with a uuid: "
                                         "not a link target"))
        return
    uuid = value.get("uuid")
    if isinstance(uuid, str) and CANONICAL_UUID.fullmatch(uuid):
        _add(found, key, [("", uuid)])
        found.code.add((key, uuid))
    else:
        found.findings.append(RefFinding(INVALID_ANCHOR, rel, f"/{JSON_ANCHOR_KEY}/uuid", "", str(uuid),
                                         f"the uuid of the {JSON_ANCHOR_KEY} key must be a lowercase canonical "
                                         "uuid: not a link target"))


def with_typed_anchors(index: FrontmatterIndex, found: TypedAnchors) -> FrontmatterIndex:
    """A copy of a Markdown index with the typed anchors added as targets. A uuid declared twice, by any two files
    or two elements, is ambiguous, as between two Markdown files; except that a self-declared whole-file anchor
    (`#---` block or `x-darnlink` key) gives way to a Markdown frontmatter with its uuid (a script and its README, a
    generated schema and its README, a copied file): it is skipped, so a tree that was green before typed anchors
    existed stays green."""
    anchors = {p: [(e, u) for e, u in items
                   if (p, u) not in found.code or (u not in index.by_uuid and u not in index.duplicates)]
               for p, items in found.anchors.items()}
    merged = FrontmatterIndex(by_uuid=dict(index.by_uuid),
                              duplicates={u: list(ps) for u, ps in index.duplicates.items()},
                              invalid=list(index.invalid), out_of_root=list(index.out_of_root),
                              pointers=dict(index.pointers))
    for path, items in anchors.items():
        for element, u in items:
            if merged.by_uuid.get(u) == path and merged.pointers.get(u, "") == element:
                continue   # the same anchor declared twice by one file (a typed field and its block): one target
            merged.typed_anchors += 1
            if u in merged.duplicates:
                merged.duplicates[u].append(path)
            elif u in merged.by_uuid:
                merged.duplicates[u] = [merged.by_uuid.pop(u), path]
                merged.pointers.pop(u, None)
            else:
                merged.by_uuid[u] = path
                if element:
                    merged.pointers[u] = element
    return merged
