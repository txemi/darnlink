"""Repair: rewrite a robust link's path to wherever its UUID now lives.

A robust link is *broken* when its written path does not resolve to the target whose frontmatter
`uuid` matches the link's uuid. We then rewrite the path (relative to the linking file),
preserving the link text, any `#fragment`, and the uuid comment. Exact-uuid match only; no guessing.

The target is usually a `.md` file. A link whose path names a *directory* (feature 011) is anchored
to that directory's `README.md`: its uuid resolves to the README, and repair rewrites the path to the
README's parent directory (kept a directory path, with a trailing slash).

Defensive rule: we only auto-repair when the written path is *stale* — i.e. it does not resolve to an
existing target (no file, for a file link; nothing at all — neither file nor directory — for a
directory link). If the path STILL resolves to a real target while the uuid lives elsewhere, the two
halves of the link disagree (typically a mis-pasted uuid). That is a CONFLICT, not a move: we leave it
untouched and report it for a human to resolve, rather than silently following the uuid and hijacking
a link whose path was the real intent.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import unquote

from .frontmatter_index import DEFAULT_EXCLUDES, FrontmatterIndex, iter_markdown_files
from .links import (code_spans, destination_token, emit_robust_link, file_ignores_links, file_is_ignored,
                    find_robust_links, ignored_spans, paren_title_as_path, spell_destination,
                    splice_destination)
from .paths import (DIR_ANCHOR, destination_path, is_web_href, names_md, pointer_fragment, relative_link,
                    resolve_href, resolved, same_file, split_fragment)
from .frontmatter_edit import read_text_keep_newlines, write_text_keep_newlines
from .report import Finding, Kind
from .scope import in_scope


@dataclass
class RepairResult:
    findings: List[Finding] = field(default_factory=list)
    new_content: Dict[Path, str] = field(default_factory=dict)  # files that would change
    ignored: List[Path] = field(default_factory=list)  # files skipped via the ignore-file marker
    link_ignored: List[Path] = field(default_factory=list)  # sources via the ignore-links marker (006)
    suppressed: int = 0  # findings in files outside the write scope (feature 010): counted, never hidden


def plan_repairs(
    root: Path,
    index: FrontmatterIndex,
    excludes: set = DEFAULT_EXCLUDES,
    block_markers: tuple = (),
    only: Optional[Set[Path]] = None,
    prescanned: Optional[Tuple[List[Path], Dict[Path, str]]] = None,
) -> RepairResult:
    """Compute repairs for every robust link under `root` (no writes).

    `only` (feature 010) narrows the **write** scope: files outside it are still scanned and still
    resolve as targets — the index is built from the whole tree — but their own links are neither
    rewritten nor reported as actionable; they are counted in `suppressed`. A narrowed run therefore
    sees only **outbound** links of the scoped files: a moved target's *inbound* links live in files
    the caller did not name, and still need a full-tree run.

    `prescanned` (#87): `(files, contents)` from a `scan_tree` the CALLER already ran — `check`
    builds `index` from one and passes it here too, so this function's own walk-and-read of the
    same tree is skipped. Every other caller leaves it `None` and gets the exact behaviour this
    function always had: its own scan, from `iter_markdown_files` + `read_text_keep_newlines`.
    """
    result = RepairResult()
    if prescanned is not None:
        files, contents = prescanned
        file_iter: Iterable[Path] = files
    else:
        contents = None
        file_iter = iter_markdown_files(root, excludes)
    for f in file_iter:
        try:
            content = contents[f] if contents is not None else read_text_keep_newlines(f)
        except Exception:
            continue
        if file_is_ignored(content):
            result.ignored.append(f)
            continue
        # Feature 006: its links are never rewritten — not even to fix a stale path. The generator
        # re-emits the correct path on its next run; darnlink must not fight it. Unlike ignore-file
        # this does NOT touch the target axis: the index still resolves this file's uuid (FR-034).
        scoped = in_scope(f, only)  # feature 010: may this file be written / reported on?
        if file_ignores_links(content):
            result.link_ignored.append(f)
            if scoped:
                result.findings.append(Finding(
                    Kind.IGNORED_LINKS, f,
                    "file carries darnlink-ignore-links; its links are left as-is (still a target)"))
            continue
        ignore = ignored_spans(content, block_markers) + code_spans(content)
        links = find_robust_links(content, ignore)
        if not links:
            continue
        # rebuild content applying edits left-to-right; collect findings
        local: List[Finding] = []  # this file's findings; kept only if it is in the write scope
        pieces: List[str] = []
        cursor = 0
        changed = False
        for link in links:
            # Feature 013: a robust link whose href is a web URL is a CROSS-REPO link; its uuid may
            # live in another repository the core never scans. The core stays local (P-III/P-IV) and
            # leaves it alone — `darnlink web-check` handles it. Without this guard the core wrongly
            # reports it `unresolvable`, which would fail an existing gate the moment a web link appears.
            if is_web_href(link.href):
                continue
            if index.is_ambiguous(link.uuid):
                local.append(
                    Finding(Kind.AMBIGUOUS, f, f"uuid {link.uuid} in multiple files; left untouched")
                )
                continue
            target = index.get(link.uuid)
            if target is None:
                local.append(
                    Finding(Kind.UNRESOLVABLE, f, f"uuid {link.uuid} not found; left untouched")
                )
                continue
            current = resolve_href(link.href, f)
            path_part, frag = split_fragment(link.href)
            # Feature 020: a uuid that lives outside Markdown is a typed anchor (a YAML or JSON element, a
            # code `#---` block). Its link names that file, never a directory, and when the anchor
            # identifies one element of the file, the fragment is that element's JSON Pointer and is
            # repaired like the path. A Markdown target leaves the fragment alone (a heading, say).
            typed = target.suffix.lower() != ".md"
            element = index.element(link.uuid)
            # Feature 011: a link whose path does not name a `.md` file is a *directory* link — the
            # uuid identifies the directory via its README.md, and the link points at the directory
            # (the README's parent), not at the README file itself.
            dir_link = not typed and not names_md(link.href)
            if dir_link and target.name.lower() != DIR_ANCHOR.lower():
                # The path names a directory but the uuid lives in a non-README file: the two halves
                # disagree. Don't guess — flag like any other path/uuid conflict.
                local.append(
                    Finding(
                        Kind.CONFLICT,
                        f,
                        f"{link.href} is a directory link, but uuid {link.uuid} lives in {target} "
                        f"(not a {DIR_ANCHOR}) — path and uuid disagree; left untouched",
                    )
                )
                continue
            intended = target.parent if dir_link else target
            # `[x](Foo (Bar)) <!-- uuid -->` reads, as CommonMark says, `Foo` with the title `Bar`. When
            # the author meant the folder `Foo (Bar)`, rewrite the destination AND the false title,
            # never `[x](<Foo (Bar)/> (Bar))`. All three conditions are required, so a real title is
            # never turned into a path:
            # * the CommonMark reading names nothing on disk. A live `Foo` that does not hold the uuid
            #   is a path/uuid CONFLICT, never reinterpreted (the CONFLICT check below runs whatever
            #   happens here, so this is also enforced there);
            # * the longer reading (destination + title, as scanner rung 2 reads it) holds no `#`.
            #   The title can only be part of a PATH when nothing before it, or in it, starts a
            #   fragment: in `../guide.md#intro (Intro)` the extra text would land in the fragment,
            #   the path stays `../guide.md`, and the title is a title;
            # * the longer reading names the target: it resolves to it, or -- the folder moved -- its
            #   last component is the target's name.
            # `[x](../sub/guide.md (Guide))` keeps its title: `guide.md (Guide)` is not `guide.md`.
            # And when the longer reading names something ELSE that exists (a folder `A (B)` holding
            # another uuid, a plain file `Foo (Bar)`), the author's text points at a live target the
            # uuid does not name: a CONFLICT, exactly as for the CommonMark reading below.
            dest_end = link.dest_end
            if current != resolved(intended) and not current.exists():
                wider = paren_title_as_path(content, link)
                long_path = content[link.dest_start:wider] if wider is not None else ""
                if long_path and "#" not in long_path:
                    long_target = resolve_href(long_path, f)
                    long_name = PurePosixPath(destination_path(long_path)).name
                    is_intended = same_file(long_target, resolved(intended))
                    if is_intended or long_name == intended.name:
                        if long_target.exists() and not is_intended:
                            kind_word = "file" if long_target.is_file() else "directory"
                            local.append(
                                Finding(
                                    Kind.CONFLICT,
                                    f,
                                    f"{long_path} resolves to an existing {kind_word}, but uuid {link.uuid} "
                                    f"lives in {target} — path and uuid disagree; left untouched",
                                )
                            )
                            continue
                        dest_end = wider
            if same_file(current, resolved(intended)):
                if not element or frag == element or unquote(frag) == element:  # `%20` in a link is a space
                    continue  # already correct (cosmetic ./ or trailing-slash differences are fine)
                # The path is kept exactly as spelled (`<…>`, `\(`, `%28`); only the fragment changes.
                new_href = destination_token(f"{path_part}#{pointer_fragment(element)}", link.angle)
                local.append(Finding(Kind.REPAIR, f, f"{link.href} -> {new_href} (the element moved)"))
                pieces.append(content[cursor:link.start])
                pieces.append(emit_robust_link(link.text, splice_destination(content, link, new_href),
                                               link.uuid, link.attrs))
                cursor = link.end
                changed = True
                continue
            # Defensive: the written path still resolves to a real target while the uuid lives
            # elsewhere — the two halves disagree (typically a mis-pasted uuid). It is NOT a move, so
            # flag, don't hijack. A file link keys on a real *file* (its existing behavior); a
            # directory link keys on the path resolving to *anything* — a real directory, or a file
            # that shadows the folder path — so a non-`.md` link whose path is still a live file is a
            # conflict, not a rewrite.
            if current.exists() if dir_link else current.is_file():
                kind_word = "file" if current.is_file() else "directory"
                local.append(
                    Finding(
                        Kind.CONFLICT,
                        f,
                        f"{link.href} resolves to an existing {kind_word}, but uuid {link.uuid} lives "
                        f"in {target} — path and uuid disagree; left untouched",
                    )
                )
                continue
            base = relative_link(intended, f)  # path only; fragment re-appended below
            if dir_link and not base.endswith("/"):
                base += "/"  # keep directory links visibly directories (and re-recognisable as such)
            want = pointer_fragment(element) if element else frag
            # #74: the new path is written the way the author wrote the old one (`<…>` stays `<…>`,
            # `%XX` stays percent-encoded, `\(` stays escaped, a raw space stays raw); a title and
            # the spacing inside the parentheses are kept. See `spell_destination` for the one case
            # where the form has to change.
            new_href = spell_destination(base, want, link.href, link.angle)
            local.append(Finding(Kind.REPAIR, f, f"{content[link.dest_start:dest_end]} -> {new_href}"))
            # splice the rewritten robust link in place of the old span
            pieces.append(content[cursor:link.start])
            pieces.append(emit_robust_link(link.text, splice_destination(content, link, new_href, dest_end),
                                           link.uuid, link.attrs))
            cursor = link.end
            changed = True
        if not scoped:
            # Outside the write scope: nothing is written and nothing is reported as actionable —
            # but the count is surfaced, so a narrowed run never reads as "the tree is clean".
            result.suppressed += len(local)
            continue
        result.findings.extend(local)
        if changed:
            pieces.append(content[cursor:])
            result.new_content[f] = "".join(pieces)
    return result


def apply_repairs(result: RepairResult) -> List[Path]:
    """Write the planned changes to disk. Returns the files written."""
    written: List[Path] = []
    for path, content in result.new_content.items():
        write_text_keep_newlines(path, content)
        written.append(path)
    return written
