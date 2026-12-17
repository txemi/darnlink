"""Robustify: upgrade a plain relative link to a robust one.

For each plain link that resolves to a local `.md` file — or to a *directory* (feature 011), which is
anchored to its `README.md` — ensure that target has a `uuid` in its frontmatter (reuse it, or create
one because a link now references it), then append the `<!-- uuid: … -->` annotation to the link. A
UUID is created only where a link needs it. A directory with no `README.md` is not anchorable and its
link is left plain (darnlink never creates a README).

Targets without any frontmatter are skipped unless `create_frontmatter=True` (Constitution II:
creating frontmatter is opt-in).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import AbstractSet, Dict, List, Optional, Set, Tuple

from .frontmatter_edit import (
    add_uuid_to_content,
    new_uuid,
    read_text_keep_newlines,
    write_text_keep_newlines,
)
from .frontmatter_index import DEFAULT_EXCLUDES, dir_excluded, iter_markdown_files, read_frontmatter_uuid
from .links import (DetachedAnchor, PlainLink, code_spans, emit_robust_link, file_ignores_links,
                    file_is_ignored, find_detached_anchors, find_plain_links, ignored_spans,
                    line_bounds, pandoc_attrs_at)
from .paths import (DIR_ANCHOR, destination_path, inode_key, is_absolute_local_path, is_local_relative,
                    names_md, resolve_href, resolved, split_fragment)
from .report import Finding, Kind
from .scope import in_scope

# FR-041: shown instead of a uuid this run only MINTED (never written unless --write follows), so a
# reader of the dry-run report never mistakes a draft for a stable value worth copying by hand.
_DRAFT_UUID_PLACEHOLDER = "<will be generated on write>"


@dataclass
class RobustifyResult:
    findings: List[Finding] = field(default_factory=list)
    new_content: Dict[Path, str] = field(default_factory=dict)
    ignored: List[Path] = field(default_factory=list)  # files skipped via the ignore-file marker
    link_ignored: List[Path] = field(default_factory=list)  # sources via the ignore-links marker (006)
    invalid: List[Path] = field(default_factory=list)  # files with non-YAML frontmatter (reported)
    out_of_root: List[Path] = field(default_factory=list)  # symlinks skipped: their target is outside the scanned root
    suppressed: int = 0  # anchorable links in files outside the write scope (010): counted, never hidden


def _anchor_target(href: str, linking_file: Path, extra_targets: AbstractSet[Path] = frozenset()) -> Path | None:
    """The `.md` file whose `uuid` anchors this link, or None.

    - A link to a `.md` file anchors to that file (the original behavior).
    - A link to a *directory* anchors to that directory's `README.md` (feature 011): a folder's
      identity is its README's uuid. A directory with no README is not anchorable — it returns None,
      exactly like any other non-`.md` target, so the link is left plain.

    `extra_targets` (feature 012) are resolved README paths that this run is about to CREATE
    (`--create-readme`); they are treated as if already present so their directory links can be
    anchored in the same pass.
    """
    if not is_local_relative(href):
        return None
    t = resolve_href(href, linking_file)
    if names_md(href):
        # is_file() (not exists()): a *directory* named `foo.md` exists with a `.md` suffix but is
        # not an anchor — treating it as one would fail the later frontmatter read/write.
        return t if (t.is_file() and t.suffix.lower() == ".md") else None
    if t.is_dir():
        readme = t / DIR_ANCHOR
        if readme.is_file() or resolved(readme) in extra_targets:  # a dir named `README.md` is not an anchor
            return readme
    return None


def _dangling_target(href: str, linking_file: Path) -> Path | None:
    """The resolved path of a local link that points at **nothing**, or None (feature 015).

    `_anchor_target` returns None for two situations its caller cannot tell apart: the target is
    merely *not anchorable* (a `.png`, a README-less directory) or it is *not there*. Only the
    second is a dead link, and only it is reported (FR-041/FR-044).

    The target's extension is irrelevant — existence is the whole question (FR-043). darnlink still
    never opens, indexes or writes the target; it only asks the filesystem a yes/no question about a
    path a Markdown link already names.
    """
    if not is_local_relative(href):
        return None                       # FR-046: scheme, protocol-relative, absolute, bare #frag
    # FR-047: a destination is percent-encoded (`my%20file.md`) or backslash-escaped (`A \(Z\)`)
    # far more often than a file is literally named that way. `resolve_href` reads it decoded and
    # falls back to the literal spelling, so a link is dead only when neither exists.
    path_part, _ = split_fragment(href)
    decoded = destination_path(path_part)
    encoded = decoded != path_part
    # Decoding can change *what kind of thing* the href is, not just how it is spelled:
    # `%2Fetc%2Fpasswd` becomes an absolute path and `http%3A//x` regains its scheme. Judging only the
    # raw form would let the encoding walk around FR-046 — suppressing a finding because `/etc/passwd`
    # happens to exist, or inventing one for a URL. `is_local_relative` (checked above) judges the
    # decoded spelling too, for this function and for every other caller (`_anchor_target`,
    # `_dir_link_missing_readme`), so such an href never reaches the resolution below.
    t = resolve_href(href, linking_file)  # drops the fragment; decoded, or literal if only that exists
    if t.exists():
        return None
    literal = resolved(linking_file.parent / path_part) if encoded else t
    if _sparse_absent(literal):
        return None
    if "\0" in decoded:
        # `%00` decodes to a NUL, which no file name can hold. `resolve()` raises on it on Linux (a crash
        # here) and takes it on Windows with 3.13, so the answer would depend on the system. No path with a
        # NUL exists anywhere: the link is dead, and it is reported with the spelling it has on disk.
        return literal
    if encoded and _sparse_absent(t):
        return None
    # Report the DECODED path when there is one: it is the one the link denotes, and the one to look
    # for on disk (`resolve_href` returns it when neither spelling exists).
    return t


def _sparse_absent(t: Path) -> bool:
    """True when `t` is in the repository but a sparse checkout left it out of this worktree.

    A sparse checkout keeps a path in the index (flagged skip-worktree) and never writes it to disk.
    The link still points at something the repository holds: every full clone, and CI, has the file.
    Reporting it as dangling would turn "this worktree is light" into "this tree has broken links",
    and the only ways out would be to drop the sparse checkout or to switch the axis off.

    Only skip-worktree entries are forgiven. A path that is absent AND untracked is still dangling,
    and so is a tracked file deleted from a full checkout. On any doubt (no git, not a repository,
    git fails) the answer is False, so this can only remove a finding a full checkout would not raise.
    """
    root = _git_root(t)
    if root is None:
        return False
    return resolved(t) in _skip_worktree_paths(root)


def _git_root(t: Path) -> Optional[Path]:
    """The worktree root above `t`, asked from the nearest ancestor that exists on disk."""
    p = t
    while not p.exists():
        if p.parent == p:
            return None
        p = p.parent
    if p.is_file():
        p = p.parent
    out = _git(p, "rev-parse", "--show-toplevel")
    return Path(out.strip()) if out else None


_SKIP_CACHE: Dict[Path, frozenset] = {}


def _skip_worktree_paths(root: Path) -> frozenset:
    """Every skip-worktree file under `root`, plus each of its parent directories, resolved.

    Directories are included because a link may name a folder whose contents were all left out.
    Read once per root: `git ls-files -t` lists the whole index, and a tree with many candidates
    would otherwise pay for it once per link.
    """
    key = resolved(root)
    if key in _SKIP_CACHE:
        return _SKIP_CACHE[key]
    paths: Set[Path] = set()
    # Cheap gate first: without a sparse checkout there is nothing to find, and most trees are full.
    if (_git(root, "config", "--bool", "core.sparseCheckout") or "").strip() == "true":
        for entry in (_git(root, "ls-files", "-t", "-z") or "").split("\0"):
            if not entry.startswith("S "):
                continue
            p = resolved(key / entry[2:])
            paths.add(p)
            for parent in p.parents:
                if parent == key:
                    break
                paths.add(parent)
    _SKIP_CACHE[key] = frozenset(paths)
    return _SKIP_CACHE[key]


def _git(cwd: Path, *args: str) -> Optional[str]:
    """Run git in `cwd`; None on any failure, which every caller reads as "not sparse-absent"."""
    import os
    import subprocess
    # A git hook exports GIT_DIR/GIT_INDEX_FILE. Inherited, they would aim this call at the
    # repository running the hook instead of the one that holds `cwd`.
    env = {k: v for k, v in os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
    try:
        # surrogateescape: git prints names as raw bytes, and an archive can hold one that is not
        # UTF-8 (a Latin-1 e-acute). Strict decoding raised UnicodeDecodeError, which is not a
        # SubprocessError, and took the whole scan down. The escaped str maps back to the same
        # bytes on disk, so the path still resolves.
        r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                           encoding="utf-8", errors="surrogateescape", timeout=30, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _absolute_local_target(href: str) -> str | None:
    """The decoded path an href names, when it is an absolute local filesystem path — or None.

    Feature 017: `is_local_relative` excludes this shape (it starts with `/`), so it never reaches
    `_anchor_target` or `_dangling_target` — an absolute path receives no check of any kind today,
    silently, even though it can only ever resolve on the one machine that wrote it. Mirrors
    `_dangling_target`'s FR-047 handling: an encoded href can decode into an absolute path
    (`%2Fetc%2Fpasswd`) that reads as local-relative while encoded, so both spellings are judged.
    """
    path_part, _ = split_fragment(href)
    if not path_part:
        return None
    decoded = destination_path(path_part)
    if is_absolute_local_path(path_part) or is_absolute_local_path(decoded):
        return decoded
    return None


def _dir_link_missing_readme(href: str, linking_file: Path) -> Path | None:
    """The existing *directory* a link points at that has **no** `README.md`, or None.

    Feature 012: these are the directory links `--create-readme` can make anchorable by creating a
    `README.md`. Only a real, existing directory qualifies — darnlink never invents the directory
    itself, only a README inside one that is already there.
    """
    if not is_local_relative(href) or names_md(href):
        return None
    t = resolve_href(href, linking_file)
    # `exists()` (not `is_file()`): if a `README.md` is *already there* in any form — including the
    # pathological case of a directory named `README.md` — the folder is not "missing" one, and we must
    # not schedule a write to that path (creating over a directory would raise at apply time).
    if t.is_dir() and not (t / DIR_ANCHOR).exists():
        return t
    return None


def _basename_denied(target: Path, no_create_globs: Tuple[str, ...]) -> bool:
    """True if the target's basename matches any deny-list glob (FR-029/FR-032)."""
    return any(fnmatch(target.name, g) for g in no_create_globs)


def _hspace_start(content: str, pos: int) -> int:
    """`pos` walked back over spaces/tabs, never past the start of its line.

    Removing a stray anchor should take the blank that separated it with it, so moving one does not
    leave a dangling space behind; stopping at the line start keeps the newline (and any indent that
    is really the line's own) intact.
    """
    lo = content.rfind("\n", 0, pos) + 1
    while pos > lo and content[pos - 1] in " \t":
        pos -= 1
    return pos


def _within_excluded(directory: Path, root: Path, excludes) -> bool:
    """True if `directory` lies inside a subtree whose directory name is excluded from the scan.

    Feature 012: `--create-readme` must never write a README into a subtree darnlink was told to skip
    (a `mirror/`, a vendored `clones/`). `--exclude` prunes those dirs from the scan, but a link from
    an *included* file can still point at a directory *inside* an excluded one — this closes that path.
    """
    try:
        rel = resolved(directory).relative_to(root)
    except ValueError:
        return False  # outside root is handled by the caller's own root check
    return any(dir_excluded(part, excludes) for part in rel.parts)


def _holds_downloaded_content(directory: Path) -> bool:
    """True if `directory` directly contains a `.md` carrying `<!-- darnlink-ignore-file -->`.

    Feature 014: that marker flags a **downloaded / external** file (a mirror capture — a transcript,
    an extract), so the folder is external, not ours. `--create-readme` must not create a README there:
    a folder is authored-by-us only if we put content in it, and a folder holding a downloaded file is
    the mirror's, not ours. It is a *positive* signal — a folder with no such marker (an empty hub, or
    one holding only authored `.md`) is unaffected and still gets its README.
    """
    try:
        entries = list(directory.iterdir())
    except OSError:
        return False
    for p in entries:
        if p.is_file() and p.suffix.lower() == ".md":
            try:
                if file_is_ignored(read_text_keep_newlines(p)):
                    return True
            except Exception:
                # An unreadable/undecodable `.md` here is itself a reason NOT to create a README: we
                # can't confirm it isn't a downloaded/external file, and the whole point is to never
                # write into the mirror. Treat the failure as a positive signal (skip), never a crash.
                return True
    return False


def plan_robustify(
    root: Path,
    create_frontmatter: bool = False,
    excludes: set = DEFAULT_EXCLUDES,
    block_markers: tuple = (),
    no_create_globs: Tuple[str, ...] = (),
    only: Optional[Set[Path]] = None,
    allow_target_writes: bool = True,
    create_readme: bool = False,
    prescanned: Optional[Tuple[List[Path], Dict[Path, str], List[Path]]] = None,
) -> RobustifyResult:
    """Plan the robustify pass over `root` (no writes).

    `only` (feature 010) narrows the **write** scope, never the scan: the whole tree is still read,
    because a link's target — whose `uuid` this pass needs — usually lives outside the caller's own
    subtree. Only links inside the named files are annotated; anchorable links elsewhere are counted
    in `suppressed`.

    `allow_target_writes=False` refuses the one write that legitimately lands outside `only`: adding
    a `uuid` to a *target* so the link can be anchored at all (FR-006). Such links stay plain and are
    reported.

    `prescanned` (#87): `(files, contents, out_of_root)` from a `scan_tree` the CALLER already ran —
    `check` builds its integrity-axis `index` from one and passes it here too, so this function's own
    walk-and-read of the same tree is skipped. Every other caller leaves it `None` and gets the exact
    behaviour this function always had: its own scan.

    ⚠️ `contents` is COPIED, never mutated in place: `--create-readme` (below) adds planned READMEs
    to its own local dict, and the caller's dict — potentially shared with `plan_repairs` in the same
    `check` invocation — must not see writes that never happened on ITS run.
    """
    # Feature 012: --create-readme implies --create-frontmatter, and the implication lives HERE (not
    # only in the CLI) so it holds for every caller — a run willing to create a whole README is willing
    # to add a uuid to an existing one it links to.
    if create_readme:
        create_frontmatter = True

    result = RobustifyResult()
    link_ignored: Set[Path] = set()   # feature 006: sources that opt their own links out
    contents: Dict[Path, str] = {}
    spans: Dict[Path, list] = {}
    files: List[Path] = []
    if prescanned is not None:
        pre_files, pre_contents, pre_out_of_root = prescanned
        result.out_of_root.extend(pre_out_of_root)
        file_source: List[Path] = pre_files
        content_lookup: Optional[Dict[Path, str]] = pre_contents
    else:
        file_source = list(iter_markdown_files(root, excludes, out_of_root=result.out_of_root))
        content_lookup = None
    for f in file_source:
        try:
            c = content_lookup[f] if content_lookup is not None else read_text_keep_newlines(f)
        except Exception:
            continue
        if file_is_ignored(c):
            result.ignored.append(f)  # not a source and (being absent from contents) not a target
            continue
        # Feature 006: source-only opt-out. It stays in `files`/`contents` on purpose — it must still
        # be able to RECEIVE its own uuid as a target (FR-035), and that write lives in the Phase B
        # loop. Only the link-rewriting halves (Phase A's decide, Phase B's annotate) skip it.
        files.append(f)
        contents[f] = c  # this run's OWN copy — see the docstring note on --create-readme below
        if file_ignores_links(c):
            link_ignored.add(resolved(f))
            continue  # no spans: nothing reads them for this file, and computing them re-parses it
        spans[f] = ignored_spans(c, block_markers) + code_spans(c)

    ignored_targets = {resolved(p) for p in result.ignored}  # opted-out files: never become targets
    inode_to_file: Optional[Dict[Tuple[int, int], Path]] = None
    alias_cache: Dict[Path, Path] = {}

    def _canonical_target(target: Path) -> Path:
        """Map a resolved target path to its scanned path, collapsing hardlink aliases."""
        nonlocal inode_to_file
        tr = resolved(target)
        if tr in contents or tr in ignored_targets:
            return tr
        cached = alias_cache.get(tr)
        if cached is not None:
            return cached
        # Built lazily only when a link names an existing file absent from `contents` (such as a
        # hardlink alias skipped by `iter_markdown_files`, or an out-of-scope file).
        try:
            key = inode_key(tr.stat())
        except (OSError, ValueError):
            alias_cache[tr] = tr
            return tr
        if key is None:
            alias_cache[tr] = tr
            return tr
        if inode_to_file is None:
            inode_to_file = {}
            for scanned in (*files, *result.ignored):
                try:
                    k = inode_key(scanned.stat())
                except OSError:
                    continue
                if k is not None:
                    inode_to_file.setdefault(k, resolved(scanned))
        hit = inode_to_file.get(key, tr)
        alias_cache[tr] = hit
        return hit

    # --- Phase A: decide the uuid for every target of a plain link ---
    target_uuid: Dict[Path, str] = {}   # target -> uuid to annotate with
    needs_uuid_write: Set[Path] = set() # targets we will add a uuid to
    skip_no_fm: Set[Path] = set()       # targets with no frontmatter and create disabled
    skip_denied: Set[Path] = set()      # targets matched by --no-create-frontmatter-for (never a uuid)
    invalid_fm: Set[Path] = set()       # targets whose frontmatter is not valid YAML (reported)
    skip_out_of_scope: Set[Path] = set()   # targets that exist but were never scanned (FR-009)
    skip_target_write: Set[Path] = set()   # targets needing a uuid, refused by --no-target-writes (FR-006)

    # --- Feature 012: plan a README.md for directory links whose folder has none (--create-readme) ---
    # Done before Phase A so the created READMEs act as ordinary targets for the rest of the pass: they
    # go into `contents` and `target_uuid`, and `_anchor_target` is told to treat them as present via
    # `planned_readmes`. The file itself is written from `created_readmes` after Phase B.
    planned_readmes: Set[Path] = set()      # resolved README paths this run will create
    created_readmes: Dict[Path, str] = {}   # README path -> full content to write
    if create_readme:
        root_resolved = resolved(root)
        for f in files:
            if resolved(f) in link_ignored or not in_scope(f, only):
                continue  # same guards as Phase A: these links never drive writes
            for link in find_plain_links(contents.get(f, ""), spans.get(f, [])):
                d = _dir_link_missing_readme(link.href, f)
                if d is None:
                    continue
                readme = resolved(d / DIR_ANCHOR)
                if readme in planned_readmes:
                    continue  # one README per directory, however many links point at it
                if not readme.is_relative_to(root_resolved):
                    continue  # a `../`-escaping link must never make us write outside the scanned root
                if _within_excluded(d, root_resolved, excludes):
                    continue  # never create inside an --exclude'd subtree (a mirror, a vendored clone)
                if _holds_downloaded_content(d):
                    continue  # a folder holding a darnlink-ignore-file'd file is external/downloaded
                if not in_scope(readme, only):
                    continue  # respect --only: never create outside the write scope
                if _basename_denied(readme, no_create_globs):
                    continue  # README.md deny-listed (--no-create-frontmatter-for): never created
                u = new_uuid()
                planned_readmes.add(readme)
                created_readmes[readme] = f"---\nuuid: {u}\n---\n\n# {d.name}\n"
                contents[readme] = created_readmes[readme]  # act as a scanned target hereafter
                target_uuid[readme] = u

    def decide(target: Path) -> None:
        target = _canonical_target(target)
        if (target in target_uuid or target in skip_no_fm or target in skip_denied
                or target in invalid_fm or target in skip_out_of_scope or target in skip_target_write):
            return
        c = contents.get(target)
        if c is None:
            # FR-009: the target exists on disk but is outside the scanned root (or excluded), so its
            # frontmatter was never read. Reporting this as "no frontmatter" states as fact something
            # this run never checked — it is a *scope* result, and gets its own kind.
            skip_out_of_scope.add(target)
            return
        status, existing = read_frontmatter_uuid(c)  # canonical YAML reader (FR-023)
        if status == "invalid":
            invalid_fm.add(target)  # not valid YAML: never read, never written (FR-024)
            return
        if existing:
            target_uuid[target] = existing  # reuse is not creation: never gated by the deny-list
            return
        if _basename_denied(target, no_create_globs):
            # regenerated companion (a pipeline rewrites it): never give it a uuid — neither create
            # a block nor insert into an existing one (FR-029/FR-030). Tracked separately from
            # skip_no_fm so the report is accurate (it is not a "needs --create-frontmatter" case).
            skip_denied.add(target)
            return
        if not in_scope(target, only) and not allow_target_writes:
            # FR-006: anchoring this link would write a uuid into a file the caller did not name.
            # The caller asked for the hard guarantee, so the link stays plain and is reported.
            skip_target_write.add(target)
            return
        u = new_uuid()
        if add_uuid_to_content(c, u, create_frontmatter) is None:
            skip_no_fm.add(target)  # no frontmatter, creation not allowed
            return
        target_uuid[target] = u
        needs_uuid_write.add(target)

    for f in files:
        if resolved(f) in link_ignored:
            continue  # FR-033: its links are never rewritten -> they must not drive uuid creation
        if not in_scope(f, only):
            continue  # 010: its links are never rewritten either -> they must not create uuids
        for link in find_plain_links(contents.get(f, ""), spans.get(f, [])):
            t = _anchor_target(link.href, f, planned_readmes)
            # Skip self-links (a file linking to itself, e.g. autogrid `path` rows): robustifying
            # them is meaningless and would touch machine-generated blocks.
            if t is not None and _canonical_target(t) != resolved(f):
                decide(t)

    # --- Phase A′ (only when narrowed): count what a full run would have anchored elsewhere ---
    # Constitution II — no silent caps: a narrowed run must not read like a clean tree. Only links
    # whose target ALREADY has a uuid are counted; deciding the rest would mean minting uuids for
    # files this run has no mandate to touch.
    if only is not None:
        has_uuid: Dict[Path, bool] = {}  # target -> already has a uuid; parse each target once (Copilot)

        def _target_has_uuid(tr: Path) -> bool:
            cached = has_uuid.get(tr)
            if cached is None:
                c = contents.get(tr)
                status, existing = read_frontmatter_uuid(c) if c is not None else ("none", None)
                cached = status == "valid" and bool(existing)
                has_uuid[tr] = cached
            return cached

        for f in files:
            if in_scope(f, only) or resolved(f) in link_ignored:
                continue
            for link in find_plain_links(contents.get(f, ""), spans.get(f, [])):
                t = _anchor_target(link.href, f, planned_readmes)
                if t is None:
                    continue
                tr = _canonical_target(t)
                if tr == resolved(f) or tr in ignored_targets or tr not in contents:
                    continue
                if _target_has_uuid(tr):
                    result.suppressed += 1

    # --- Phase B: per file, annotate plain links, then add its own uuid if it is a target ---
    for f in files:
        original = contents.get(f, "")
        pieces: List[str] = []
        cursor = 0
        changed = False
        scoped = in_scope(f, only)  # 010: may this file's own links be rewritten?
        if resolved(f) in link_ignored:
            # FR-033: leave every link in it alone. We still fall through to the uuid write below,
            # because opting out as a SOURCE says nothing about being a target (FR-034/FR-035).
            result.link_ignored.append(f)
            if scoped:
                result.findings.append(Finding(
                    Kind.IGNORED_LINKS, f,
                    "file carries darnlink-ignore-links; its links are left as-is (still a target)"))
        # Out of the write scope: its links are left alone here too, but it may still RECEIVE its own
        # uuid below — being a target is not a write the caller has to name (FR-006).
        links = () if (resolved(f) in link_ignored or not scoped) else find_plain_links(original, spans.get(f, []))
        anchorable: List[Tuple[PlainLink, str]] = []  # (plain link, the uuid that will anchor it)
        for link in links:
            t = _anchor_target(link.href, f, planned_readmes)
            tr = _canonical_target(t) if t is not None else None
            if tr is None or tr == resolved(f):
                # 015: this `None` used to be the end of the road for a link to a path that is
                # simply not there — no category, not even a tolerated one. Name it before dropping
                # it. A self-link (t is not None) is not a candidate.
                dead = _dangling_target(link.href, f) if t is None else None
                if dead is not None:
                    # The line is carried BOTH ways on purpose: in `detail` for a human reading the
                    # report, and in `Finding.line` for a machine. The gate recipe's added-lines
                    # ratchet has to intersect findings with the lines a commit adds, and scraping a
                    # number out of prose would couple it to wording.
                    lineno = original.count("\n", 0, link.start) + 1
                    result.findings.append(Finding(
                        Kind.DANGLING, f,
                        f"line {lineno}: {link.href}: target does not exist (resolves to {dead})",
                        line=lineno))
                elif t is None:
                    # 017: the other `None` a `.md`/directory link this pass could never name —
                    # `_dangling_target` shares the same `is_local_relative` exclusion, so this href
                    # is not "not there", it is not a path relative to anything. Distinct from
                    # OUT_OF_SCOPE (that one names a real root-relative location the scan didn't
                    # read; this one names none).
                    abs_path = _absolute_local_target(link.href)
                    if abs_path is not None:
                        lineno = original.count("\n", 0, link.start) + 1
                        result.findings.append(Finding(
                            Kind.ABSOLUTE_LOCAL_PATH, f,
                            f"line {lineno}: {link.href}: absolute local path ({abs_path}) — "
                            "resolves only on the machine that wrote it; never checked or anchorable",
                            line=lineno))
                continue  # skip non-md/external and self-links
            if tr in ignored_targets or tr in invalid_fm:
                continue  # opted-out or invalid-YAML target: leave the link plain (invalid reported below)
            if tr in skip_denied:
                result.findings.append(
                    Finding(Kind.DENY_LISTED, f, f"{link.href}: target deny-listed (--no-create-frontmatter-for); link left plain")
                )
                continue
            if tr in skip_out_of_scope:
                result.findings.append(
                    Finding(Kind.OUT_OF_SCOPE, f,
                            f"{link.href}: target is outside the scanned root (or skipped by "
                            f"--exclude); its uuid was never read — scan the target (widen PATH "
                            f"or drop the --exclude that hides it) to anchor this link")
                )
                continue
            if tr in skip_target_write:
                result.findings.append(
                    Finding(Kind.TARGET_WRITE_REFUSED, f,
                            f"{link.href}: target needs a uuid but is outside --only and "
                            f"--no-target-writes is set; link left plain")
                )
                continue
            if tr in skip_no_fm:
                result.findings.append(
                    Finding(Kind.NO_FRONTMATTER, f, f"{link.href}: target has no frontmatter; skipped")
                )
                continue
            u = target_uuid.get(tr)
            if u is None:
                continue
            anchorable.append((link, u))

        # A `<!-- uuid: … -->` sitting on this link's line but attached to nothing is, in practice,
        # this link's own anchor pushed out of the grammar by a token of inline markup (a closing
        # `**` is the usual culprit). Appending a second one would leave the same uuid in the line
        # twice, one copy anchoring nothing — and since the link is robust afterwards, every later
        # run reports the tree clean and the litter never surfaces again. So move it instead.
        #
        # Only when the file leaves no room for doubt: exactly ONE such stray TRAILING the link on
        # that line, and exactly one link that could claim it. The counting is over TRAILING strays,
        # not over every uuid comment on the line: one sitting before the link was never a candidate
        # (see below), so it neither blocks the move nor is touched by it — it stays put and is
        # reported. Anything past that would be a guess, and guessing is not what this tool does
        # (Constitution IV).
        strays = find_detached_anchors(original, spans.get(f, [])) if anchorable else []
        absorb: Dict[int, DetachedAnchor] = {}
        leftover: Dict[int, Tuple[int, str]] = {}  # link index -> (how many strays stayed, why)
        for i, (link, u) in enumerate(anchorable):
            lo, hi = line_bounds(original, link.start)
            here = [d for d in strays if d.uuid == u and lo <= d.start < hi]
            if not here:
                continue
            # Only a stray that TRAILS the link can be that link's own anchor: the mechanism is a
            # comment that sat right after the `)` and fell out of the grammar when a closing token
            # slipped in between. One placed BEFORE the link never got there that way — somebody put
            # it there on purpose, and relocating it would be exactly the guess we refuse to make.
            trailing = [d for d in here if d.start >= link.end]
            claimants = sum(1 for l2, u2 in anchorable if u2 == u and lo <= l2.start < hi)
            if len(trailing) == 1 and claimants == 1:
                absorb[i] = trailing[0]
            remaining = len(here) - (1 if i in absorb else 0)
            if remaining:
                # Name the reason that actually applies. A vague "it was ambiguous" would be the very
                # thing this change exists to stop: a message that sends the reader to the wrong place.
                why: List[str] = []
                if claimants > 1:
                    why.append("more than one link on this line could own it")
                if len(trailing) > 1:
                    why.append("more than one such anchor trails the link")
                if len(here) > len(trailing):
                    why.append("it sits before the link, where the grammar could never have put it")
                leftover[i] = (remaining, " / ".join(why))

        # FR-041: a uuid this run MINTS (target had no frontmatter uuid yet) is a draft -- new_uuid()
        # is called again on the next run and gives a DIFFERENT value, discarded unless --write also
        # runs. Printing it looked identical to printing a REUSED existing uuid (stable across runs),
        # and the shape `+uuid <value>` reads as an instruction to copy. A hand-copied draft becomes
        # an orphan anchor: a link claiming a uuid no file declares, which does not self-heal (the
        # whole point of a robust link) and does not get flagged either, because the gate cannot
        # tell a good anchor from this one at a glance. Reused uuids are unaffected: `target_uuid[t]`
        # for a target NOT in `needs_uuid_write` is the value read from that file's OWN frontmatter,
        # true on every run and safe to show and copy.
        #
        # `planned_readmes` (feature 012, --create-readme) is a SECOND source of freshly-minted
        # uuids, minted above at the "plan a README.md" step and never added to `needs_uuid_write`
        # (that set is populated only inside `decide()`, which a not-yet-created README never goes
        # through). Without it here, a link anchored to a README this same run is about to create
        # would print that draft uuid as if final -- the exact #41 bug, just reached by a second
        # path instead of `decide()`.
        created_uuids = {target_uuid[t] for t in needs_uuid_write} | {target_uuid[t] for t in planned_readmes}

        edits: List[Tuple[int, int, str]] = []  # (start, end, replacement), disjoint by construction
        for i, (link, u) in enumerate(anchorable):
            # FR-065: a pandoc attribute block immediately after `)` must stay immediately after
            # `)` -- pandoc detaches it from the link otherwise, silently. The edit's span is
            # widened to swallow that block so it isn't left behind duplicated, and emit_robust_link
            # puts it back before the anchor comment rather than after.
            attrs = pandoc_attrs_at(original, link.end)
            # The destination is written back exactly as the author wrote it (`<…>`, `\(`, `%28`, a
            # title, the spacing): robustify adds an anchor and changes nothing else (#74).
            inner = original[link.inner_start:link.inner_end]
            edits.append((link.start, link.end + len(attrs), emit_robust_link(link.text, inner, u, attrs)))
            shown_uuid = _DRAFT_UUID_PLACEHOLDER if u in created_uuids else u
            detail = f"{link.href} +uuid {shown_uuid}"
            stray = absorb.get(i)
            if stray is not None:
                edits.append((_hspace_start(original, stray.start), stray.end, ""))
                detail += " (moved a detached anchor that was already on this line)"
            stayed = leftover.get(i)
            if stayed is not None:
                n, why = stayed
                detail += (f" (WARNING: {n} detached anchor(s) with this uuid remain on this line "
                           f"because {why}; they are left exactly as they are, so the uuid will "
                           "appear more than once until you remove them by hand)")
            result.findings.append(Finding(Kind.ROBUSTIFY, f, detail))

        if edits:
            for start, end, replacement in sorted(edits):
                pieces.append(original[cursor:start])
                pieces.append(replacement)
                cursor = end
            changed = True
        content = ("".join(pieces) + original[cursor:]) if changed else original

        if resolved(f) in needs_uuid_write:
            added = add_uuid_to_content(content, target_uuid[resolved(f)], create_frontmatter)
            if added is not None:
                content = added

        if content != original:
            result.new_content[f] = content

    # Feature 012: schedule the created READMEs and name each one (in the dry-run report too, so the
    # caller sees the file that will be born before --write does it).
    #
    # FR-041: every entry here is, by construction, a uuid `new_uuid()` just minted above (a README
    # this run is *proposing* to create has no prior frontmatter to reuse a uuid from) -- so it is
    # exactly the same kind of draft the ROBUSTIFY placeholder above exists to protect: unwritten
    # until --write runs, and a different value on the next dry-run pass. No `created_uuids`
    # membership check is needed here (unlike the ROBUSTIFY finding, which mixes reused and
    # freshly-minted targets): everything in `created_readmes` is freshly minted, always.
    for readme in sorted(created_readmes):
        result.new_content[readme] = created_readmes[readme]
        result.findings.append(Finding(
            Kind.CREATE_README, readme,
            f"will create {DIR_ANCHOR} with uuid {_DRAFT_UUID_PLACEHOLDER} to anchor a directory link"))

    # FR-006: name every uuid write that lands OUTSIDE the write scope — in the dry-run report too,
    # so the caller sees it before it happens and can refuse it with --no-target-writes.
    if only is not None:
        for t in sorted(needs_uuid_write):
            if not in_scope(t, only):
                result.findings.append(Finding(
                    Kind.TARGET_UUID_WRITE, t,
                    "uuid added to this target (outside --only) so an inbound link could be anchored"))

    # report invalid-frontmatter targets once each (never read, never written) — FR-024/FR-026
    for p in sorted(invalid_fm):
        result.invalid.append(p)
        result.findings.append(Finding(Kind.INVALID_FRONTMATTER, p, "frontmatter is not valid YAML; left untouched"))
    return result


def apply_robustify(result: RobustifyResult) -> List[Path]:
    written: List[Path] = []
    for path, content in result.new_content.items():
        write_text_keep_newlines(path, content)
        written.append(path)
    return written
