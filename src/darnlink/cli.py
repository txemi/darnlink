"""darnlink CLI. Default is a read-only report; `--write` applies.

    darnlink [PATH]                              # dry-run: what repair would do
    darnlink [PATH] --write                      # apply path repairs
    darnlink [PATH] --robustify [--write] [--create-frontmatter]
    darnlink [PATH] --robustify --create-frontmatter --no-create-frontmatter-for content.md
    darnlink [PATH] --exclude external_repos --json
    darnlink [PATH] --robustify --write --only sub/dir/A.md   # scan PATH, write only A.md
    git diff --cached --name-only -- '*.md' | darnlink . --robustify --write --only-from -
    darnlink check [PATH]                        # report-only gate: BOTH checks, exit 0/2/3 (1 on usage)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from .frontmatter_index import DEFAULT_EXCLUDES, build_index, index_from_contents, scan_tree
from .typed_anchors import collect as collect_typed_anchors, with_typed_anchors
from .paths import resolve_cache, resolved
from .repair import apply_repairs, plan_repairs
from .report import Finding, Kind
from .robustify import apply_robustify, plan_robustify
from .scope import ScopeError, read_paths_from, resolve_write_scope


def _scope_note(suppressed: int) -> str:
    return (f"  NOTE: {suppressed} finding(s) in files outside --only were neither written nor "
            f"listed (drop --only to see them).")


def _findings_json(
    findings: List[Finding],
    wrote: int,
    write: bool,
    ignored: Optional[List[Path]] = None,
    invalid: Optional[List[Path]] = None,
    link_ignored: Optional[List[Path]] = None,
    suppressed: int = 0,
    only: Optional[set] = None,
    out_of_root: Optional[List[Path]] = None,
) -> str:
    return json.dumps(
        {
            "wrote": wrote,
            "applied": write,
            "write_scope": sorted(str(p) for p in only) if only is not None else None,
            "suppressed_outside_write_scope": suppressed,
            "ignored_files": [str(p) for p in (ignored or [])],
            # feature 006: opted out as a SOURCE only — still indexed as a target
            "link_ignored_files": [str(p) for p in (link_ignored or [])],
            "invalid_frontmatter_files": [str(p) for p in (invalid or [])],
            # Not decoration: a gate consumes the JSON, not the human text. Omitting it here
            # would fix the report only where nobody automated is looking.
            "out_of_root_links": [str(p) for p in (out_of_root or [])],
            "findings": [{"kind": f.kind.value, "file": str(f.file), "detail": f.detail} for f in findings],
        },
        indent=2,
    )


def _run_repair(root: Path, write: bool, excludes: set, as_json: bool, block_markers: tuple,
                only: Optional[set] = None) -> int:
    index = with_typed_anchors(build_index(root, excludes), collect_typed_anchors(root, excludes))
    result = plan_repairs(root, index, excludes, block_markers, only=only)
    repairs = [f for f in result.findings if f.kind is Kind.REPAIR]
    conflicts = [f for f in result.findings if f.kind is Kind.CONFLICT]
    unresolved = [f for f in result.findings if f.kind in (Kind.UNRESOLVABLE, Kind.AMBIGUOUS)]
    wrote = len(apply_repairs(result)) if write else 0

    if as_json:
        print(_findings_json(result.findings, wrote, write, result.ignored, index.invalid,
                             result.link_ignored, result.suppressed, only, index.out_of_root))
    else:
        print(f"darnlink repair — root: {root}")
        if only is not None:
            print(f"  write scope: {len(only)} file(s) (--only)")
        print(f"  indexed uuids: {len(index.by_uuid)} | duplicate uuids: {len(index.duplicates)} | "
              f"typed anchors outside Markdown: {index.typed_anchors}")
        print(f"  links to repair: {len(repairs)} | conflicts: {len(conflicts)} | unresolved: {len(unresolved)} | ignored files: {len(result.ignored)} | link-ignored: {len(result.link_ignored)} | invalid frontmatter: {len(index.invalid)}")
        for f in repairs:
            print(f"  [repair] {f.file}: {f.detail}")
        for f in conflicts:
            print(f"  [conflict] {f.file}: {f.detail}")
        for f in unresolved:
            print(f"  [{f.kind.value}] {f.file}: {f.detail}")
        for f in [x for x in result.findings if x.kind is Kind.IGNORED_LINKS]:
            print(f"  [link-ignored] {f.file}: {f.detail}")
        for p in index.invalid:
            print(f"  [invalid-frontmatter] {p}: not valid YAML; not indexed (fix the file)")
        for p in index.out_of_root:
            # Never silent: this file USED to be indexed (reading a symlink follows it), so its uuid
            # resolved. Skipping it without a word would turn a working robust link into
            # `unresolvable` with nothing to point at as the cause.
            print(f"  [out-of-root-link] {p}: symlink whose target lives outside the scanned root; "
                  f"not indexed — its uuid will NOT resolve (widen the root, or replace the link with a copy)")
        if only is not None:
            # FR-008: a narrowed run only ever sees the links written INSIDE the scoped files. A moved
            # target's inbound links live in files the caller did not name — a clean result here is
            # not evidence of a clean tree, and must not read like one.
            print("  NOTE: --only checks outbound links of the scoped files; a moved target's "
                  "inbound links still need a full-tree run.")
            if result.suppressed:
                print(_scope_note(result.suppressed))
        if write:
            print(f"  WROTE {wrote} file(s).")
        elif repairs:
            print("  (dry-run — nothing written. Re-run with --write to apply.)")

    return 1 if conflicts or unresolved or index.invalid or (repairs and not write) else 0


def _run_robustify(root: Path, write: bool, create_frontmatter: bool, excludes: set, as_json: bool, block_markers: tuple, no_create_globs: tuple, only: Optional[set] = None, allow_target_writes: bool = True, create_readme: bool = False) -> int:
    result = plan_robustify(root, create_frontmatter=create_frontmatter, excludes=excludes, block_markers=block_markers, no_create_globs=no_create_globs, only=only, allow_target_writes=allow_target_writes, create_readme=create_readme)
    upgrades = [f for f in result.findings if f.kind is Kind.ROBUSTIFY]
    created_readmes = [f for f in result.findings if f.kind is Kind.CREATE_README]
    skipped = [f for f in result.findings if f.kind is Kind.NO_FRONTMATTER]
    denied = [f for f in result.findings if f.kind is Kind.DENY_LISTED]
    out_of_scope = [f for f in result.findings if f.kind is Kind.OUT_OF_SCOPE]
    target_writes = [f for f in result.findings if f.kind is Kind.TARGET_UUID_WRITE]
    refused = [f for f in result.findings if f.kind is Kind.TARGET_WRITE_REFUSED]
    wrote = len(apply_robustify(result)) if write else 0

    if as_json:
        print(_findings_json(result.findings, wrote, write, result.ignored, result.invalid,
                             result.link_ignored, result.suppressed, only, result.out_of_root))
    else:
        print(f"darnlink robustify — root: {root}")
        if only is not None:
            print(f"  write scope: {len(only)} file(s) (--only)")
        print(f"  plain links to robustify: {len(upgrades)} | skipped (no frontmatter): {len(skipped)} | out of scanned root: {len(out_of_scope)} | deny-listed: {len(denied)} | ignored files: {len(result.ignored)} | link-ignored: {len(result.link_ignored)} | invalid frontmatter: {len(result.invalid)}")
        for f in upgrades:
            print(f"  [robustify] {f.file}: {f.detail}")
        for f in created_readmes:
            print(f"  [create-readme] {f.file}: {f.detail}")
        for f in skipped:
            print(f"  [no-frontmatter] {f.file}: {f.detail} (use --create-frontmatter to allow)")
        for p_ in result.out_of_root:
            print(f"  [out-of-root-link] {p_}: symlink whose target lives outside the scanned root; "
                  f"not indexed — its uuid will NOT resolve (widen the root, or replace the link with a copy)")
        for f in out_of_scope:
            print(f"  [out-of-scope] {f.file}: {f.detail}")
        for f in target_writes:
            print(f"  [target-uuid-write] {f.file}: {f.detail}")
        for f in refused:
            print(f"  [target-write-refused] {f.file}: {f.detail}")
        for f in denied:
            print(f"  [deny-listed] {f.file}: {f.detail}")
        for f in [x for x in result.findings if x.kind is Kind.IGNORED_LINKS]:
            print(f"  [link-ignored] {f.file}: {f.detail}")
        for p in result.invalid:
            print(f"  [invalid-frontmatter] {p}: not valid YAML; left untouched (fix the file)")
        if only is not None and result.suppressed:
            print(_scope_note(result.suppressed))
        if write:
            print(f"  WROTE {wrote} file(s).")
        elif result.new_content:
            print("  (dry-run — nothing written. Re-run with --write to apply.)")

    # Any planned write (a robustified link, a created README, a target uuid) is a pending change: the
    # dry-run gate must exit non-zero for all of them, not just ROBUSTIFY — otherwise a --create-readme
    # run with no plain-link upgrades would report 0 despite files waiting to be written.
    return 1 if result.invalid or (result.new_content and not write) else 0


def _self_web_identities(root: Path, forgejo: Sequence, own_repo: Optional[str]):
    """Feature 024: how THIS repo is named on each declared server, where its tree starts, and
    which branch names it knows.

    Returns `(identities, repo_root, branches)`. `identities` is a frozenset of `(server key,
    "owner/repo" lowercased)`: the `--own-repo` slug on EVERY declared server, plus every git remote
    (any name, not only `origin`) whose host is one of a declared server's names. The slug exists
    because in real clones the remote is often a bare IP or an ssh alias that matches no declared
    web name, which would leave the axis inert. `branches` holds the local and remote-tracking
    branch names (remote prefix dropped): a URL cannot tell `branch/feat/x/docs/a.md` (branch
    `feat/x`) from branch `feat` and path `x/docs/a.md`, and these names settle it. Only local git
    calls: never touches the network."""
    from .robustify import _git, _git_root
    from .weblinks import forgejo_identity_of_remote
    ids: set = set()
    if own_repo:
        # ASCII `.lower()`, not `.casefold()`: same hardening as `_pendiente_en_la_rama_por_defecto`.
        ids.update((srv.key, own_repo.lower()) for srv in forgejo)
    top = _git_root(root)
    cwd = top if top is not None else root
    for line in (_git(cwd, "config", "--get-regexp", r"^remote\..*\.url$") or "").splitlines():
        _name, _, remote_url = line.partition(" ")
        ident = forgejo_identity_of_remote(remote_url, forgejo)
        if ident:
            ids.add(ident)
    remotes = set((_git(cwd, "remote") or "").split())
    branches: set = set()
    for ref in (_git(cwd, "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes")
                or "").splitlines():
        if ref.startswith("refs/heads/"):
            branches.add(ref[len("refs/heads/"):])
        elif ref.startswith("refs/remotes/"):
            rest = ref[len("refs/remotes/"):]
            remote, _, name = rest.partition("/")
            if remote in remotes and name and name != "HEAD":
                branches.add(name)
    return frozenset(ids), (top if top is not None else root), frozenset(branches)


def _run_check(root: Path, excludes: set, as_json: bool, block_markers: tuple,
               only: Optional[set] = None, report: Optional[Path] = None,
               forgejo: Sequence = (), own_repo: Optional[str] = None,
               self_links_branches: Sequence[str] = (), self_links_include_raw: bool = False) -> int:
    """Feature 007: report-only gate. Run BOTH checks (integrity + strict) in one invocation and
    return a distinguishable exit code. Never writes. `--robustify` alone does not catch a broken
    robust link, and plain `darnlink .` does not catch an un-anchored plain link — a gate that runs
    only one is blind to the other; `check` runs both so a consumer cannot forget a half.

    Exit: 0 clean · 2 integrity failure (broken/unresolvable robust links or invalid frontmatter) ·
    3 strict-only failure (anchorable plain links un-anchored). Integrity takes precedence over
    strict when both fail (a broken link is more urgent than an un-anchored one).
    """
    # #87: ONE walk of the tree feeds both axes below, instead of each doing its own (measured on
    # a large repo in the fleet: ~25-30s per pass, so `check` used to pay for two full tree reads
    # back to back).
    files, contents, out_of_root = scan_tree(root, excludes)
    prescanned = (files, contents, out_of_root)

    # Integrity axis (repair, dry-run): robust links whose path is stale/unresolvable, plus invalid YAML.
    # FR-010: `--only` restricts FINDINGS to links whose source file is in the set (check writes
    # nothing, so there is no write scope — just a report filter). The index is still whole.
    # Feature 020: robust links also resolve to typed anchors outside Markdown (YAML and JSON elements,
    # code `#---` blocks). Their own problems are `yaml-refs`'s to report; they never move this exit code.
    index = with_typed_anchors(index_from_contents(files, contents, out_of_root),
                               collect_typed_anchors(root, excludes))
    rep = plan_repairs(root, index, excludes, block_markers, only=only, prescanned=(files, contents))
    repairs = [f for f in rep.findings if f.kind is Kind.REPAIR]
    conflicts = [f for f in rep.findings if f.kind is Kind.CONFLICT]
    unresolved = [f for f in rep.findings if f.kind in (Kind.UNRESOLVABLE, Kind.AMBIGUOUS)]
    # Invalid frontmatter is a file-level integrity fault; when scoped, only the caller's own files
    # count — a gate must not fail my commit over someone else's un-staged invalid YAML.
    invalid = [p for p in index.invalid if only is None or resolved(p) in only]
    integrity_fail = bool(repairs or conflicts or unresolved or invalid)

    # Strict axis (robustify, dry-run): plain links to an anchorable target left un-anchored.
    rob = plan_robustify(root, create_frontmatter=False, excludes=excludes, block_markers=block_markers, only=only, prescanned=prescanned)
    upgrades = [f for f in rob.findings if f.kind is Kind.ROBUSTIFY]
    rob_invalid = [p for p in rob.invalid if only is None or resolved(p) in only]
    strict_fail = bool(upgrades or rob_invalid)

    # Dangling axis (015): plain links pointing at nothing. Reported on its own axis and DELIBERATELY
    # absent from `code` (FR-049) — turning it into an exit code here would flip every consumer's
    # gate red on the first upgrade, whose only escape would be lowering their mode. Which findings
    # gate is the caller's policy; the core just names what it sees.
    dangling = [f for f in rob.findings if f.kind is Kind.DANGLING]

    # Absolute-local-path axis (017): plain links written as an absolute filesystem path. Same
    # treatment as dangling and for the same reason (FR-049) — reported, never folded into `code`,
    # so no consumer's gate goes red on the day it upgrades. Whether to gate on it is the recipe's
    # ratchet, once it grows one for this axis; the core just names what it sees.
    abs_local = [f for f in rob.findings if f.kind is Kind.ABSOLUTE_LOCAL_PATH]

    # Self-web-link axis (024): an absolute URL on a declared Forgejo that names a file of THIS repo.
    # Informational, same FR-049 reasoning as `dangling`: never in `code`. Off without --forgejo (the
    # payload key stays, count 0, so its shape is stable).
    self_web: list = []
    self_web_skip: list = []
    if forgejo:
        from .weblinks import find_self_web_links
        identities, repo_top, branches = _self_web_identities(root, forgejo, own_repo)
        if not identities:
            print("  note: the self-web-link axis is INERT — this repo has no identity on the declared "
                  "Forgejo server(s): no git remote points at one of their names and --own-repo "
                  "OWNER/REPO was not given. Links to this repo will not be recognised.",
                  file=sys.stderr)
        else:
            self_web = find_self_web_links(root, forgejo, identities, repo_root=repo_top, branches=branches,
                                           block_markers=block_markers, excludes=excludes, only=only)
            # 029: what `self-links` would do with each finding, with the same branches and --include-raw,
            # so a gate can count only what can be made relative (`self_links_scope: rewritable`).
            from .self_links_fix import _decide, local_branches
            _local, _detached = local_branches(repo_top, self_links_branches)
            self_web_skip = [_decide(f, _local, _detached, include_raw=self_links_include_raw) for f in self_web]

    code = 2 if integrity_fail else (3 if strict_fail else 0)

    payload = {
        "check": True,
        "exit_code": code,
        "typed_anchors": index.typed_anchors,
        "write_scope": sorted(str(p) for p in only) if only is not None else None,
        "integrity": {
            "failed": integrity_fail,
            "repairs": len(repairs), "conflicts": len(conflicts),
            "unresolved": len(unresolved), "invalid_frontmatter": len(invalid),
            "invalid_frontmatter_files": [str(p) for p in invalid],
            "findings": [{"kind": f.kind.value, "file": str(f.file), "detail": f.detail}
                         for f in (repairs + conflicts + unresolved)]
            + [{"kind": Kind.INVALID_FRONTMATTER.value, "file": str(p),
                "detail": "frontmatter present but not valid YAML; not indexed"}
               for p in invalid],
        },
        "strict": {
            "failed": strict_fail,
            "robustify": len(upgrades), "invalid_frontmatter": len(rob_invalid),
            "invalid_frontmatter_files": [str(p) for p in rob_invalid],
            "findings": [{"kind": f.kind.value, "file": str(f.file), "detail": f.detail}
                         for f in upgrades]
            + [{"kind": Kind.INVALID_FRONTMATTER.value, "file": str(p),
                "detail": "frontmatter present but not valid YAML; left untouched (fix the file)"}
               for p in rob_invalid],
        },
        # Informational, like `dangling`: it does NOT move `exit_code`, and that is deliberate.
        # The CONSEQUENCE already fails the gate on its own — a robust link to a uuid that
        # stopped resolving is reported `unresolvable` and exits 2 (measured). What was
        # missing was the CAUSE: "uuid not found" with no hint that a symlink points out of
        # the root. A skipped link with no inbound references harms nothing, so failing on it
        # would break trees that are fine.
        "out_of_root_links": [str(p) for p in index.out_of_root],
        # Its own axis, never folded into `exit_code` (FR-049): a consumer opts in from its gate.
        "dangling": {
            "count": len(dangling),
            # `line` is data, not decoration: a gate's added-lines ratchet intersects these with
            # the lines a commit adds. It is the only axis that carries one today.
            "findings": [{"kind": f.kind.value, "file": str(f.file), "detail": f.detail,
                          "line": f.line}
                         for f in dangling],
        },
        # 017: same shape and same non-gating treatment as `dangling`, above.
        "absolute_local_path": {
            "count": len(abs_local),
            "findings": [{"kind": f.kind.value, "file": str(f.file), "detail": f.detail,
                          "line": f.line}
                         for f in abs_local],
        },
        # 024: same non-gating treatment as `dangling`. `relative` is the link it should have been.
        "self_web_link": {
            "count": len(self_web),
            "findings": [{"kind": f.kind, "file": str(f.file), "detail": f.detail, "line": f.line,
                          "href": f.href, "branch": f.branch, "path": f.path,
                          "relative": f.relative, "skip": skip}
                         for f, skip in zip(self_web, self_web_skip)],
        },
    }
    # `--report FILE`: the same document `--json` prints, written to a file while the text report
    # still goes to stdout. A CI job wants both: the log a human reads and a file a fleet report can
    # collect from the build, without paying for a second walk of the tree. A file that cannot be
    # written is said on stderr and does NOT move the exit code: the code is the verdict on the
    # links, and a full disk is not a broken link.
    if report is not None:
        try:
            report.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"darnlink check: could not write --report {report}: {exc}", file=sys.stderr)
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        outcome = {0: "clean", 2: "integrity failure", 3: "strict failure"}[code]
        print(f"darnlink check — root: {root}")
        if only is not None:
            print(f"  scope: {len(only)} file(s) (--only) — findings limited to their own links")
        print(f"  [integrity] repair: {len(repairs)} | conflicts: {len(conflicts)} | "
              f"unresolved: {len(unresolved)} | invalid frontmatter: {len(invalid)} "
              f"-> {'FAIL' if integrity_fail else 'ok'}")
        print(f"  [strict]    to robustify: {len(upgrades)} | invalid frontmatter: {len(rob_invalid)} "
              f"-> {'FAIL' if strict_fail else 'ok'}")
        if index.typed_anchors:
            print(f"  [targets]   typed anchors outside Markdown: {index.typed_anchors} "
                  f"(their own problems: `darnlink yaml-refs`)")
        for p_ in index.out_of_root:
            print(f"  [out-of-root-link] {p_}: symlink whose target lives outside the scanned root; "
                  f"not indexed — a robust link to its uuid will fail as `unresolvable` "
                  f"(widen the root, or replace the link with a copy)")
        if dangling:
            print(f"  [dangling]  targets that do not exist: {len(dangling)} "
                  f"-> informational (does not affect the exit code)")
        if abs_local:
            print(f"  [absolute-local-path] links written as an absolute filesystem path: "
                  f"{len(abs_local)} -> informational (does not affect the exit code)")
        for f in self_web:
            print(f"  [self-web-link] {f.file}:{f.line}: {f.detail} "
                  f"-> informational (does not affect the exit code)")
        for f in repairs + conflicts + unresolved:
            print(f"  [integrity/{f.kind.value}] {f.file}: {f.detail}")
        for p in invalid:
            print(f"  [integrity/invalid-frontmatter] {p}: not valid YAML; not indexed (fix the file)")
        for f in upgrades:
            print(f"  [strict/robustify] {f.file}: {f.detail}")
        for p in rob_invalid:
            print(f"  [strict/invalid-frontmatter] {p}: not valid YAML; left untouched (fix the file)")
        # Deliberately NOT enumerated here — only counted above. This axis lands on trees that have
        # carried dead links for years (thousands, in the repos it was measured on), and printing one
        # line each would bury the findings that actually gate the build under a wall of text nobody
        # asked for. The count keeps it honest (Constitution II: no silent caps); `--json` carries
        # every finding for a consumer that wants them, and the gate recipe prints them when its
        # dangling axis is switched on.
        print(f"  -> exit {code} ({outcome})")
    return code


class _CheckArgParser(argparse.ArgumentParser):
    # Exit 1 (usage) on a bad flag/arg, not argparse's default 2 — 2 means "integrity failure" here.
    def error(self, message: str):  # noqa: D401
        self.print_usage(sys.stderr)
        self.exit(1, f"{self.prog}: error: {message}\n")


def parse_own_repo(value: Optional[str], forgejo: Sequence):
    """Validate `--own-repo`, shared by `check` and `self-links`. Returns `(slug or None, error or None)`."""
    if value is None:
        return None, None
    import re as _re
    own_repo = value.strip()
    if not _re.fullmatch(r"[^/\s]+/[^/\s]+", own_repo) or not own_repo.isascii():
        return None, "--own-repo must be ASCII OWNER/REPO"
    if not forgejo:
        return None, "--own-repo needs --forgejo (it names this repo on those servers)"
    return own_repo, None


def _run_check_cli(argv: List[str]) -> int:
    """Parse `darnlink check [PATH] [--exclude … --ignore-block … --json]` (report-only: no --write)."""
    parser = _CheckArgParser(
        prog="darnlink check",
        description="report-only gate: run BOTH the repair (integrity) and robustify (strict) checks "
        "over PATH and exit 0 (clean) / 2 (integrity) / 3 (strict). Never writes.",
    )
    parser.add_argument("path", nargs="?", default=".", help="root directory to scan (default: .)")
    parser.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help="directory-name glob to skip (fnmatch, case-sensitive; a plain name matches exactly) (repeatable)")
    parser.add_argument("--ignore-block", action="append", default=[], metavar="NAME",
                        help="ignore links inside <!-- NAME-start --> … <!-- NAME-end --> blocks (repeatable)")
    parser.add_argument("--only", action="append", default=[], metavar="FILE",
                        help="(feature 010) limit findings to links whose SOURCE file is one of these .md "
                        "files (repeatable). The tree is still scanned in full; this is a report filter. "
                        "What a pre-commit gate needs: 'is what I am committing clean?'")
    parser.add_argument("--only-from", metavar="FILE",
                        help="read --only paths from FILE, one per line ('-' = stdin). Combines with --only.")
    parser.add_argument("--forgejo", action="append", default=[], metavar="URL[,URL...]",
                        help="(feature 024) a self-hosted Forgejo instance, same syntax as web-check "
                             "(repeatable; match-only: names allowed). On `check` it never touches the "
                             "network: it only lets the self_web_link axis RECOGNISE absolute links to a "
                             "file of this repo that should have been relative")
    parser.add_argument("--own-repo", default=None, metavar="OWNER/REPO",
                        help="(feature 024) how this repo is named on every --forgejo server, for when "
                             "the git remote is a bare IP or an ssh alias that matches none of the "
                             "declared names. Compared case-insensitively")
    parser.add_argument("--self-links-branch", action="append", default=[], metavar="NAME",
                        help="(feature 029) a branch whose self links `self-links` may rewrite (repeatable); "
                             "only sets the `skip` field of each self_web_link finding. Default: the "
                             "checked-out branch")
    parser.add_argument("--self-links-include-raw", action="store_true",
                        help="(feature 029) judge `raw/` self links as `self-links --include-raw` would, for "
                             "the `skip` field")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--report", metavar="FILE", type=Path,
                        help="also write the --json document to FILE; stdout keeps the text report "
                        "(or the json, with --json). For CI: a log to read and a file to collect")
    args = parser.parse_args(argv)
    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1
    only_paths = list(args.only)
    if args.only_from:
        try:
            only_paths += read_paths_from(args.only_from)
        except ScopeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    try:
        only = resolve_write_scope(only_paths, root)
    except ScopeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    excludes = set(DEFAULT_EXCLUDES) | set(args.exclude)
    from .weblinks import parse_forgejo_servers
    try:
        forgejo = parse_forgejo_servers(args.forgejo)
    except ValueError as e:
        print(f"error: --forgejo: {e}", file=sys.stderr)
        return 1
    own_repo, bad = parse_own_repo(args.own_repo, forgejo)
    if bad:
        print(f"error: {bad}", file=sys.stderr)
        return 1
    return _run_check(root, excludes, args.json, tuple(args.ignore_block), only=only, report=args.report,
                      forgejo=forgejo, own_repo=own_repo, self_links_branches=args.self_links_branch,
                      self_links_include_raw=args.self_links_include_raw)


#: How many `web_unverifiable` findings the text report lists individually. They are informational
#: (they never fail the exit), so on a repo with thousands of non-GitHub URLs the full list buries the
#: actionable findings and can overwhelm whatever is reading the output. The total always stays in the
#: summary line (Constitution II — never silent) and `--json` still carries every finding.
UNVERIFIABLE_PREVIEW = 20


def _run_web_check_cli(argv: List[str], fetcher=None) -> int:
    """Feature 013 (EXPERIMENTAL spike): `darnlink web-check PATH --online [--write] [--json]`.

    Cross-repo web links (GitHub URLs anchored to the destination file's frontmatter `uuid`). OFF by
    default: without `--online` this makes NO network call and only lists the web links it sees (the
    core already ignores them — see paths.is_web_href). With `--online` it fetches each destination URL
    once (GitHub Contents API, stdlib urllib), reads its uuid, and:
      * plain web link + destination has a uuid  -> ANCHOR it (`--write` applies; dry-run reports)
      * anchored web link                         -> VERIFY the uuid matches (mismatch/404 => error)
    It never searches where a moved file went (no web index; that is the LLM layer's job).
    `--online` knowingly trades P-IV (network) and is why it is opt-in. Auth: sends $GITHUB_TOKEN when
    set (private repos); a private repo with no token is reported `web_unverifiable`, never a crash.

    `--links-to OWNER/REPO` is a separate, offline mode: it lists the web links to that repository on
    the `--forgejo` servers, classified, as JSON (`_run_links_to`), and is refused with `--online`.

    Exit: 0 clean/applied · 4 integrity (web_mismatch or web_not_found) · 3 anchors pending in dry-run ·
    1 usage. `web_unverifiable` is reported (never silent — Constitution II) but does not fail the exit,
    except that `--own-verifiable` (feature 021) makes an OWNED destination that could not be read a
    `web_own_unverifiable`, exit 4.
    """
    import os
    from .weblinks import check_web_links_online, default_fetcher

    parser = _CheckArgParser(
        prog="darnlink web-check",
        description="EXPERIMENTAL: anchor/verify cross-repo web links (GitHub URLs anchored to a uuid). "
        "OFF by default; --online fetches the destination URL. Writes only with --write.",
    )
    parser.add_argument("path", nargs="?", default=".", help="root directory to scan (default: .)")
    parser.add_argument("--online", action="store_true",
                        help="opt in to network: fetch each destination URL to read its uuid (trades P-IV)")
    parser.add_argument("--write", action="store_true", help="apply anchors to plain web links (needs --online)")
    parser.add_argument("--ignore-block", action="append", default=[], metavar="NAME",
                        help="ignore links inside <!-- NAME-start --> … <!-- NAME-end --> blocks (repeatable)")
    parser.add_argument("--exclude", action="append", default=[], metavar="PATTERN",
                        help="directory-name glob to skip (fnmatch, case-sensitive; a plain name matches "
                             "exactly) (repeatable). Exclude vendored clones of foreign repos so their "
                             "internal web links aren't fetched/anchored.")
    parser.add_argument("--own", action="append", default=[], metavar="OWNER",
                        help="feature 016: a GitHub owner you control (repeatable). A destination "
                             "owned by one of these whose .md has no uuid becomes a FAILURE — it is "
                             "not an external limitation, it is a missing edit in a repo you control.")
    parser.add_argument("--default-branch", metavar="NAME", default=None,
                        help="the repo's default branch, for telling a link that is PENDING on it "
                             "from one that is broken. Normally derived from `origin`; pass it when "
                             "the checkout cannot answer (CI fetches only the PR ref, so there is "
                             "no origin/HEAD, and a credential-less `ls-remote` cannot ask either)")
    parser.add_argument("--pending-branch", action="append", default=[], metavar="NAME",
                        help="a branch BESIDES the default one whose links to this repo are judged "
                             "the same way: a 404 to a file tracked here is PENDING, not broken "
                             "(repeatable). For an integration branch the docs link to while the "
                             "default branch is another one. Never a tag or a commit")
    parser.add_argument("--own-from-origin", action="store_true",
                        help="also treat the owner of this repo's `origin` remote as yours. A separate "
                             "flag rather than a magic --own value, so an owner literally called "
                             "'auto' stays expressible.")
    parser.add_argument("--include-mermaid", action="store_true",
                        help="(feature 017) also see web links carried by a mermaid diagram's `click` "
                             "directives, which are otherwise invisible because they sit inside a "
                             "fenced block. OFF BY DEFAULT: a fleet of fail-closed gates must opt in "
                             "one repository at a time. These links are report-only — they are never "
                             "anchored, because a diagram would render the anchor comment as a node")
    parser.add_argument("--forgejo", action="append", default=[], metavar="URL[,URL...]",
                        help="(feature 018) a self-hosted Forgejo instance whose file links "
                             "(/<owner>/<repo>/src/branch/<ref>/<path>) are verified like GitHub's "
                             "(repeatable: one flag per instance). Give each name the instance "
                             "answers to, comma-separated, with scheme and port, e.g. "
                             "https://forge.example.test,http://forge.lan.example.test:3000 — links "
                             "are recognised under any of them and fetched through the first one "
                             "that is reachable. A name prefixed with match-only: is recognised but never "
                             "fetched, and the token never goes to it (list it last). "
                             "Token: $FORGEJO_TOKEN (never $GITHUB_TOKEN)")
    parser.add_argument("--own-max", type=int, default=None, metavar="N",
                        help="budget: while there are N or fewer owned-without-uuid findings they are "
                             "reported but do not fail the exit. Lets the axis be adopted before a "
                             "repo reaches zero.")
    parser.add_argument("--own-verifiable", action="store_true",
                        help="(feature 021) a destination you own (--own / --own-from-origin) that "
                             "could not be READ — no token, a rejected token, a repository the token "
                             "cannot see, a network failure — FAILS (exit 4) instead of being "
                             "reported unverifiable: for your own repository that is provisioning, "
                             "not an external limit. Off by default; needs an owner set")
    parser.add_argument("--links-to", metavar="OWNER/REPO", default=None,
                        help="list every web link in the .md files of the tree to OWNER/REPO on a "
                             "--forgejo server (owner and repo compared case-insensitively), as JSON "
                             "on stdout (OWNER and REPO are letters, digits, '.', '_' or '-'; a "
                             "trailing .git or / is dropped; a URL, user@host:path or an owner "
                             "that is a declared host is a usage error, because the host goes in "
                             "--forgejo): {repo, hosts, links: [{file, line, kind, ref?, path?, url, "
                             "had_userinfo, had_query, had_fragment}], out_of_root_links, "
                             "unreadable_files: [{file, reason}], unparsed_mentions: [the same "
                             "fields plus column]}, sorted by file then line "
                             "(the line of the URL). kind is file, pull, commit, issue or other; ref "
                             "and path are given when the URL states them. Every file of the tree, "
                             "not only .md, is also searched as normalised text for the repository on "
                             "a declared host: host[:port]/owner/repo or host:owner/repo, whatever "
                             "precedes the host (a scheme, any userinfo, nothing); a mention "
                             "not matched by a listed link with the same URL on the same line goes "
                             "to unparsed_mentions, and a file or directory that could not be read, "
                             "or a non-regular file such as a FIFO, to "
                             "unreadable_files. A consumer must treat a non-empty unparsed_mentions or "
                             "unreadable_files as NOT FULLY MEASURED. The output never contains raw "
                             "input text: url is rebuilt as scheme://host[:port]/owner/repo[/rest], "
                             "without userinfo, query or fragment (the had_* flags say one was "
                             "there), and a credential-looking segment of ref, path, url or a file "
                             "name is printed as ***. Out of scope, and only this: "
                             "directories named .git, node_modules, .venv, __pycache__, _build, .tox, "
                             "dist or build; directories matching --exclude; --ignore-block regions; "
                             "file or directory symlinks out of the root (listed in out_of_root_links) "
                             "and broken ones; "
                             "non-UTF-8 files whose bytes carry no declared host; a declared host "
                             "given as an IPv6 literal; a URL whose host is split across lines by a "
                             "line continuation. Never touches the "
                             "network: needs at least one --forgejo and cannot be combined with "
                             "--online. Exit 0 when the list was made, even if empty; 1 on a usage "
                             "error")
    parser.add_argument("--jobs", type=int, default=None, metavar="N",
                        help="(feature 031) read up to N --forgejo destinations at a time (default: $DARNLINK_WEB_JOBS, "
                             "else 4); GitHub is read one at a time. Only successful reads are taken ahead: everything else is "
                             "judged by the serial pass")
    parser.add_argument("--cache", metavar="DIR", default=None,
                        help="(feature 031) keep the git objects of --forgejo destinations in DIR between runs "
                             "(default: $DARNLINK_WEB_CACHE, else off). Every run still asks for each ref's "
                             "current commit; only objects with the same id are reused. Only branch links use it")
    parser.add_argument("--urls-from", metavar="FILE", default=None,
                        help="(feature 030) verify the web links listed in FILE instead of walking the tree's "
                             ".md files: a JSON object {\"urls\": [{\"url\", \"file\", \"field\"}]} "
                             "(schema: schemas/v1/urls_from.schema.json), written by a tool that knows where "
                             "URLs live outside Markdown. Each entry is checked like a Markdown web link and "
                             "reported against its file; it is never anchored. Needs --online; PATH is still "
                             "the repository root (own repo, pending branches). An invalid list exits 1 "
                             "before any network call")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 1
    if args.links_to is not None:
        return _run_links_to(root, args)
    listed = None
    if args.urls_from is not None:
        if not args.online:
            print("error: --urls-from requires --online (verifying a listed URL means fetching it)",
                  file=sys.stderr)
            return 1
        if args.own_max is not None:
            print("error: --own-max cannot be combined with --urls-from: a listed URL is report-only, so it is "
                  "never web_own_no_uuid and the budget would always read as unused", file=sys.stderr)
            return 1
        walk_only = [flag for flag, on in (("--exclude", bool(args.exclude)),
                                           ("--ignore-block", bool(args.ignore_block)),
                                           ("--include-mermaid", args.include_mermaid)) if on]
        if walk_only:
            print(f"error: {', '.join(walk_only)} cannot be combined with --urls-from: they choose what the tree "
                  "walk reads, and a list run walks nothing", file=sys.stderr)
            return 1
        from .urls_from import load_urls_from
        listed, problems = load_urls_from(Path(args.urls_from))
        if problems:
            for problem in problems:
                print(f"error: --urls-from {args.urls_from}: {problem}", file=sys.stderr)
            return 1
    if args.write and not args.online:
        print("error: --write requires --online (there is nothing to anchor without fetching)", file=sys.stderr)
        return 1
    # FR-017: the offline branch ignores these entirely, so accepting them silently would report a
    # green run that never applied the rule it was asked for. Same argument as --write, above.
    if (args.own or args.own_from_origin or args.own_max is not None
            or args.own_verifiable) and not args.online:
        print("error: --own/--own-from-origin/--own-max/--own-verifiable require --online (ownership "
              "is decided on a fetched destination)", file=sys.stderr)
        return 1
    if args.forgejo and not args.online:
        print("error: --forgejo requires --online or --links-to (otherwise it changes nothing offline)",
              file=sys.stderr)
        return 1
    from .weblinks import parse_forgejo_servers
    try:
        forgejo = parse_forgejo_servers(args.forgejo)
    except ValueError as e:
        print(f"error: --forgejo: {e}", file=sys.stderr)
        return 1
    if args.own_max is not None and args.own_max < 0:
        print("error: --own-max must be >= 0; a negative budget cannot be met and its messages would "
              "arithmetically lie", file=sys.stderr)
        return 1
    # Stripped BEFORE folding, not merely tested: `--own " owned "` used to pass the emptiness check
    # and then match nothing, so the run went green AND said the budget was stale — the false green
    # this feature exists to remove, produced by a stray space.
    owners = frozenset(s for s in (o.strip().casefold() for o in args.own) if s)
    if args.own and not owners:
        print("error: --own needs a non-empty owner name; an empty one owns nothing and would satisfy "
              "the --own-max guard without switching any rule on", file=sys.stderr)
        return 1
    if args.own_from_origin:
        # FR-002/FR-003. Through `git config`, not a hand parse of .git/config: in a worktree `.git`
        # is a FILE, so a naive parse fails in this project's own development environment.
        origin_owner = _github_owner_from_origin(root)
        if origin_owner is None:
            print("error: --own-from-origin could not resolve an owner (no repository, no 'origin', a "
                  "non-GitHub remote, git not on PATH, or git refusing the repo as dubiously owned). "
                  "It is a request, not a fallback: answering a narrower question than the one asked "
                  "would be the false pass this flag exists to prevent.", file=sys.stderr)
            return 1
        owners = owners | {origin_owner.casefold()}
    if args.own_max is not None and not owners:
        print("error: --own-max needs an owner set (--own / --own-from-origin); budgeting a rule that "
              "is not switched on is a no-op that reads like protection", file=sys.stderr)
        return 1
    if args.own_verifiable and not owners:
        # Feature 021: same argument as --own-max. Without owners nothing is owned, the flag would
        # turn nothing into a failure, and the green run would read as "every owned link verified".
        print("error: --own-verifiable needs an owner set (--own / --own-from-origin); requiring "
              "your own destinations to be verifiable when none are named is a no-op that reads like "
              "protection", file=sys.stderr)
        return 1

    block_markers = tuple(args.ignore_block)
    excludes = set(DEFAULT_EXCLUDES) | set(args.exclude)

    if not args.online:
        # Off-by-default: no network, no new behaviour. Just surface which web links exist so the user
        # knows --online is available. The core already treats these as inert (not broken).
        from .weblinks import find_web_links
        from .links import ignored_spans, code_spans
        from .frontmatter_index import iter_markdown_files
        from .frontmatter_edit import read_text_keep_newlines
        seen = 0
        listing = []
        out_of_root: List[Path] = []
        for f in iter_markdown_files(root, excludes, out_of_root=out_of_root):
            try:
                content = read_text_keep_newlines(f)
            except Exception:
                continue
            blocks = ignored_spans(content, block_markers)
            ignore = blocks + code_spans(content)
            for link in find_web_links(content, ignore, include_mermaid=args.include_mermaid,
                                       block_spans=blocks):
                seen += 1
                listing.append((f, link.href, link.uuid is not None, link.report_only))
        if args.json:
            print(json.dumps({"web_check": True, "online": False, "exit_code": 0,
                              "web_links_seen": seen,
                              "out_of_root_links": [str(p_) for p_ in out_of_root],
                              "links": [{"file": str(f), "href": h, "anchored": a,
                                         "report_only": r}
                                        for f, h, a, r in listing]}, indent=2))
        else:
            print(f"darnlink web-check (EXPERIMENTAL, offline) — root: {root}")
            print(f"  web links seen: {seen} (core ignores them; run with --online to fetch & verify/anchor)")
            for f, h, a, r in listing:
                kind = "in-diagram" if r else ("anchored" if a else "plain")
                print(f"  [{kind}] {f}: {h}")
            for p_ in out_of_root:
                print(f"  [out-of-root-link] {p_}: symlink whose target lives outside the scanned "
                      f"root; not indexed -> informational (does not affect the exit code)")
        return 0

    token = os.environ.get("GITHUB_TOKEN") or None
    forgejo_token = (os.environ.get("FORGEJO_TOKEN") or None) if forgejo else None
    web_out_of_root: List[Path] = []
    # This is what lets us tell "pending on the default branch" from "broken" WITHOUT opening the
    # door to downgrading someone else's real break: only the repo we are actually in can have its
    # own working tree consulted about where a `blob/<default-branch>/...` URL points after a merge.
    own = _own_repo(root, getattr(args, "default_branch", None), forgejo,
                    pending_branches=getattr(args, "pending_branch", None) or ())
    # ⚠️ A RUNG THAT DISABLES ITSELF IN SILENCE IS INDISTINGUISHABLE FROM ONE THAT WORKS, and it
    # took THREE red builds to find that out: the rung was inert in CI and all anyone could see was
    # the same `not-found` as always -- exactly what you would see if it had never been written.
    # Each attempted fix looked like it had never arrived, when it had arrived and was switching
    # itself off. Saying so costs one line on stderr and turns a mystery into a datum.
    if own is None or not (own.default_ref or own.extra_refs):
        motivo = ("could not identify this repo from `origin`" if own is None
                  else "could not determine the default branch (no origin/HEAD, and `ls-remote` "
                       "could not be asked — pass --default-branch)")
        print(f"  note: the pending-on-default-branch rung is INERT — {motivo}. A 404 to a file that "
              "exists here will be reported as broken.", file=sys.stderr)
    elif not own.default_ref:
        # Declared integration branches alone keep the rung alive for THOSE refs only; links on
        # the default branch stay inert, and saying so keeps that half from failing in silence.
        print("  note: the default branch is unknown (no origin/HEAD, and `ls-remote` could not be "
              "asked — pass --default-branch): only links on the declared integration branch(es) "
              f"{', '.join(sorted(own.extra_refs))} are judged against this tree; a 404 on the default "
              "branch to a file that exists here will be reported as broken.", file=sys.stderr)
    for rama in sorted(own.extra_refs) if own is not None else ():
        if "/" in rama:
            # The URL parser reads a ref as one path segment, so `release/2.0` can never match.
            print(f"  note: integration branch `{rama}` contains `/`: web links read the ref as a "
                  "single path segment, so it never matches and its links are judged as broken.",
                  file=sys.stderr)
    jobs = args.jobs
    if jobs is None:
        try:
            jobs = int(os.environ.get("DARNLINK_WEB_JOBS") or 4)
        except ValueError:
            print("darnlink web-check: DARNLINK_WEB_JOBS is not a number", file=sys.stderr)
            return 1
    if jobs < 1:
        print("darnlink web-check: --jobs must be 1 or more", file=sys.stderr)
        return 1
    fetcher = fetcher or default_fetcher
    store = None
    cache_dir = args.cache or os.environ.get("DARNLINK_WEB_CACHE")
    if cache_dir and args.online:
        from .forgejo_objects import ForgejoObjects, ObjectStore
        try:
            store = ObjectStore(Path(cache_dir).expanduser())
        except (OSError, RuntimeError) as e:   # RuntimeError: an unknown `~user`
            print(f"  note: cache `{cache_dir}` cannot be used ({e}): every destination is read from the "
                  "forge", file=sys.stderr)
        else:
            objects, plain = ForgejoObjects(store), fetcher
            fetcher = lambda gu, tok: objects.read(gu, tok) or plain(gu, tok)
            fetcher.plain = plain   # reading ahead probes a server with several names through this
    if listed is not None:
        # Feature 030: the listed URLs replace the walk; report-only, so `edits` stays empty.
        from .weblinks import check_listed_urls_online
        findings = check_listed_urls_online(root, listed, token, fetcher, owners, own=own,
                                            forgejo=forgejo, forgejo_token=forgejo_token,
                                            own_verifiable=args.own_verifiable, jobs=jobs)
        edits = {}
    else:
        findings, edits = check_web_links_online(root, token, fetcher, block_markers,
                                                 excludes, owners, out_of_root=web_out_of_root,
                                                 include_mermaid=args.include_mermaid, own=own,
                                                 forgejo=forgejo, forgejo_token=forgejo_token,
                                                 own_verifiable=args.own_verifiable, jobs=jobs)
    if store is not None:
        try:
            store.prune()
        except OSError:
            pass
    ok = [x for x in findings if x.kind == "web_ok"]
    anchors = [x for x in findings if x.kind == "web_anchor"]
    mismatch = [x for x in findings if x.kind == "web_mismatch"]
    notfound = [x for x in findings if x.kind == "web_not_found"]
    unverifiable = [x for x in findings if x.kind == "web_unverifiable"]
    own_no_uuid = [x for x in findings if x.kind == "web_own_no_uuid"]
    own_exempt = [x for x in findings if x.kind == "web_own_exempt"]
    own_unverifiable = [x for x in findings if x.kind == "web_own_unverifiable"]

    wrote = 0
    if args.write and edits:
        from .frontmatter_edit import write_text_keep_newlines
        for path, content in edits.items():
            write_text_keep_newlines(path, content)
            wrote += 1

    # FR-012: the budget silences the VERDICT, never the finding. Other exit-4 causes are untouched,
    # so one budgeted finding plus one real web_not_found still exits 4.
    budgeted = args.own_max is not None and len(own_no_uuid) <= args.own_max
    # Feature 021: `web_own_unverifiable` is never budgeted — `--own-max` counts per-destination
    # edits, and this is one provisioning fix (a token, a route) that clears every finding at once.
    integrity_fail = (bool(mismatch or notfound or own_unverifiable)
                      or (bool(own_no_uuid) and not budgeted))
    anchors_pending = bool(anchors) and not args.write
    code = 4 if integrity_fail else (3 if anchors_pending else 0)

    if args.json:
        print(json.dumps({
            "web_check": True, "online": True, "exit_code": code, "wrote": wrote, "applied": args.write,
            "web_ok": len(ok), "web_anchor": len(anchors), "web_mismatch": len(mismatch),
            "web_not_found": len(notfound), "web_unverifiable": len(unverifiable),
            "web_own_no_uuid": len(own_no_uuid), "web_own_exempt": len(own_exempt),
            "web_own_unverifiable": len(own_unverifiable), "own_verifiable": args.own_verifiable,
            # FR-012 makes omitting the flag observably different from `--own-max 0`; without this key
            # the two payloads were byte-identical, so the machine surface could not tell them apart.
            "own_max": args.own_max,
            "out_of_root_links": [str(p_) for p_ in web_out_of_root],
            # Feature 030 (FR-005): which list replaced the walk, and how long it was.
            **({"urls_from": args.urls_from, "listed": len(listed)} if listed is not None else {}),
            "findings": [{"kind": x.kind, "file": str(x.file), "href": x.href,
                          "detail": x.detail, "anchored_uuid": x.anchored_uuid} for x in findings],
        }, indent=2))
    else:
        print(f"darnlink web-check (EXPERIMENTAL, online) — root: {root}")
        for p_ in web_out_of_root:
            print(f"  [out-of-root-link] {p_}: symlink whose target lives outside the scanned "
                  f"root; not indexed -> informational (does not affect the exit code)")
        # FR-016: both new kinds are counted and listed in the TEXT report too. Printed only when
        # non-zero, so a run without an owner set keeps today's line byte-for-byte (FR-001).
        extra = (f" | own-no-uuid {len(own_no_uuid)} | own-exempt {len(own_exempt)}"
                 if (own_no_uuid or own_exempt) else "")
        # Feature 021, same rule: printed only when non-zero, so a run without the flag is unchanged.
        if own_unverifiable:
            extra += f" | own-unverifiable {len(own_unverifiable)}"
        print(f"  ok {len(ok)} | anchor {len(anchors)} | mismatch {len(mismatch)} | "
              f"not-found {len(notfound)} | unverifiable {len(unverifiable)}{extra}")
        for x in own_no_uuid:
            print(f"  [web_own_no_uuid] {x.file}: {x.detail} ({x.href})")
        for x in own_exempt:
            print(f"  [web_own_exempt] {x.file}: {x.detail} ({x.href})")
        for x in own_unverifiable:
            print(f"  [web_own_unverifiable] {x.file}: {x.detail} ({x.href})")
        for x in mismatch:
            print(f"  [web_mismatch] {x.file}: {x.detail} ({x.href})")
        for x in notfound:
            print(f"  [web_not_found] {x.file}: {x.detail} ({x.href})")
        for x in anchors:
            print(f"  [web_anchor] {x.file}: {x.detail}")
        for x in unverifiable[:UNVERIFIABLE_PREVIEW]:
            print(f"  [web_unverifiable] {x.file}: {x.detail} ({x.href})")
        if len(unverifiable) > UNVERIFIABLE_PREVIEW:
            print(f"  ... and {len(unverifiable) - UNVERIFIABLE_PREVIEW} more web_unverifiable "
                  f"(informational; re-run with --json for the full list)")
        if args.write:
            print(f"  WROTE {wrote} file(s).")
        elif anchors_pending:
            print("  (dry-run — nothing written. Re-run with --write to anchor.)")
        # "clean" must not be printed over a pass that could not LOOK. An unverifiable destination is
        # not a verified one: with the anonymous 60/h-per-IP quota exhausted, every cross-repo link
        # comes back unverifiable and this line used to summarise it as `clean` — which is how the
        # axis went unnoticed for months. And it is not merely a missing measurement: an un-anchored
        # web link is only discoverable if the destination can be READ, so the same tree can exit 0
        # without a token and 3 with one. Say what was not looked at, right where the verdict is read.
        at_ceiling = budgeted and args.own_max is not None and len(own_no_uuid) == args.own_max
        outcome = {0: "clean", 3: "anchors pending", 4: "integrity failure"}[code]
        if code == 0 and own_no_uuid:
            # FR-013. Two qualifiers can be true of the same exit 0 — findings held under budget, and
            # links that could not be read at all — and they are about different things. Composing
            # them is deliberate: keeping only one would silently revert the other's fix, and both
            # exist for the same reason, that "clean" must never be printed over something unexamined.
            where = "at the budget" if at_ceiling else "under budget"
            outcome = f"{len(own_no_uuid)} owned finding(s), {where}"
        if code == 0 and unverifiable:
            # Only offer the token when the token would actually change something. `web_unverifiable`
            # has seven causes and credentials fix two; suggesting it over a non-GitHub URL or a
            # destination with no uuid is advice that cannot be taken, and advice that cannot be taken
            # is how this line becomes the next thing everyone scrolls past.
            fixable: Dict[str, int] = {}
            for x in unverifiable:
                if x.token_would_help:
                    fixable[x.token_var] = fixable.get(x.token_var, 0) + 1
            read_note = f"clean of what could be READ — {len(unverifiable)} unverifiable, NOT verified"
            outcome = f"{outcome}; {read_note}" if own_no_uuid else read_note
            # One clause per variable, GitHub's first: a run with no Forgejo declared prints exactly
            # what it printed before this feature.
            for var in sorted(fixable, key=lambda v: (v != "GITHUB_TOKEN", v)):
                outcome += f"; {fixable[var]} of them would resolve with {var} — export it"
        print(f"  -> exit {code} ({outcome})")
        if args.own_max is not None:
            # Four branches (FR-013). An earlier version had two; the third it then grew told you to
            # lower the budget to the number it already was; and the fourth exists because a budget
            # that goes silent exactly when it is exceeded is the one moment its number is worth
            # reading. The nudges carry no exit-code condition — FR-013 attaches one only to the
            # outcome word — because the runs most likely to be read are the failing ones.
            n = len(own_no_uuid)
            if not own_no_uuid:
                tail = "so the rule is a rule again" if args.own_max else "it is doing nothing"
                print(f"  no owned findings left — drop --own-max (still {args.own_max}), {tail}.")
            elif n > args.own_max:
                # No causal claim here: with a web_not_found alongside, "that is why this run fails"
                # would name a cause that is not sufficient, and fixing the count would not go green.
                print(f"  {n} owned finding(s), OVER the budget of {args.own_max} — "
                      f"{n - args.own_max} more than allowed.")
            elif at_ceiling:
                print(f"  {n} owned finding(s) — exactly at the budget (--own-max {args.own_max}). "
                      f"Fix one and lower it to {n - 1}.")
            else:
                print(f"  {n} owned finding(s), under the budget of {args.own_max} — "
                      f"lower --own-max to {n} to keep the ratchet.")


    return code


def _run_links_to(root: Path, args) -> int:
    """`web-check --links-to OWNER/REPO`: the web links in the tree to one repository, as JSON.

    Offline by construction: it never builds a fetcher, so a run with `--online` is refused rather
    than half-honoured, and so is every flag that only means something online. Exit 0 when the list
    was made (an empty one included), 1 on a usage error."""
    import re as _re
    from .weblinks import find_links_to_repo, parse_forgejo_servers

    online_only = [flag for flag, on in (("--online", args.online), ("--write", args.write),
                                         ("--own", bool(args.own)),
                                         ("--own-from-origin", args.own_from_origin),
                                         ("--own-max", args.own_max is not None),
                                         ("--own-verifiable", args.own_verifiable),
                                         ("--default-branch", args.default_branch is not None),
                                         ("--pending-branch", bool(args.pending_branch)),
                                         ("--urls-from", args.urls_from is not None)) if on]
    if online_only:
        print(f"error: --links-to never touches the network and cannot be combined with "
              f"{', '.join(online_only)}", file=sys.stderr)
        return 1
    # Normalised, then held to a strict shape: a malformed value must be a usage error, never a run
    # that silently finds nothing. A trailing `/` and `.git` are dropped (a clone path names the same
    # repository); a URL, an scp-like `user@host:owner/repo` or anything else is refused, because
    # the host belongs in --forgejo.
    repo = args.links_to.strip()
    while True:  # every trailing `/` and `.git`, in any order (`o/r.git.git/`)
        before = repo
        repo = repo.rstrip("/")
        if repo.lower().endswith(".git"):
            repo = repo[:-4]
        if repo == before:
            break
    segments = repo.split("/")
    if (not _re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo)
            or any(seg in (".", "..") for seg in segments)):
        print("error: --links-to must be OWNER/REPO, each made of letters, digits, '.', '_' or '-' "
              "(a trailing .git or / is dropped); not a URL or user@host:path, since the host goes "
              "in --forgejo", file=sys.stderr)
        return 1
    if not args.forgejo:
        print("error: --links-to needs --forgejo (the servers OWNER/REPO lives on)", file=sys.stderr)
        return 1
    try:
        forgejo = parse_forgejo_servers(args.forgejo)
    except ValueError as e:
        print(f"error: --forgejo: {e}", file=sys.stderr)
        return 1
    # `host/owner` passes the shape check but names the server, not a repository: it would match
    # nothing. Only a DECLARED host is refused; a dotted owner is otherwise valid (Forgejo user and
    # organisation names may hold dots). A port cannot reach here: `:` fails the shape check.
    hosts = {h.lower() for server in forgejo for h in server.hostnames() if h}
    if segments[0].lower() in hosts:
        print("error: --links-to must be OWNER/REPO, but its owner is the host of a --forgejo "
              "server; the host goes in --forgejo", file=sys.stderr)
        return 1
    excludes = set(DEFAULT_EXCLUDES) | set(args.exclude)
    out_of_root: List[Path] = []
    scan = find_links_to_repo(root, forgejo, repo, tuple(args.ignore_block), excludes,
                              include_mermaid=args.include_mermaid, out_of_root=out_of_root)

    from .weblinks import mask_path

    # Nothing below echoes raw input text: items are rebuilt from parsed parts, and every path
    # (a file name is input too) has its credential-looking segments masked.
    def rel(p: Path) -> str:
        try:
            return mask_path(p.relative_to(root).as_posix())
        except ValueError:
            return mask_path(str(p))

    def item(r, with_column: bool) -> dict:
        row = {"file": rel(r.file), "line": r.line}
        if with_column:
            row["column"] = r.column
        row["kind"] = r.kind
        if r.ref is not None:
            row["ref"] = r.ref
        if r.path is not None:
            row["path"] = r.path
        row.update({"url": r.url, "had_userinfo": r.had_userinfo, "had_query": r.had_query,
                    "had_fragment": r.had_fragment})
        return row

    print(json.dumps({
        "repo": repo,
        "hosts": [name for server in forgejo for name in server.all_names],
        "links": [item(r, False) for r in scan.links],
        # Never silent (Constitution II): a symlink out of the root was not read, so its links are
        # not in the list.
        "out_of_root_links": [mask_path(str(p_)) for p_ in out_of_root],
        # These two say the list may be incomplete: a consumer must read either one, non-empty, as
        # "not fully measured". The run still exits 0, because the list itself was made.
        "unreadable_files": [{"file": rel(f), "reason": why} for f, why in scan.unreadable_files],
        "unparsed_mentions": [item(r, True) for r in scan.unparsed_mentions],
    }, indent=2))
    return 0


def _github_owner_from_origin(root: Path) -> Optional[str]:
    """FR-002. The owner of `origin`, via `git config` — the only reading that survives a worktree,
    where `.git` is a file rather than a directory. Returns None for every failure mode, which FR-003
    turns into a usage error rather than a silent narrowing of the question."""
    import os as _os
    import re as _re
    import subprocess
    # `git` hooks export GIT_DIR / GIT_WORK_TREE / GIT_INDEX_FILE, and the gate runs darnlink FROM a
    # hook. Inherited, they override `-C` and answer about the hook's repository instead of the
    # scanned one — silently, and with a plausible owner.
    env = {k: v for k, v in _os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
    try:
        out = subprocess.run(["git", "-C", str(root), "config", "--get", "remote.origin.url"],
                             capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    # `_re.ASCII` matters: without it IGNORECASE folds U+0131 to `i`, so `gıthub.com/evil` resolved
    # to owner `evil`. `ssh.github.com` and an explicit port are GitHub's own documented forms for
    # networks that block 22; rejecting them printed "a non-GitHub remote", which was false.
    m = _re.match(r"(?:(?:https?|ssh)://(?:[^/@]*@)?(?:www\.|ssh\.)?github\.com(?::\d+)?/"
                  r"|(?:[^/@]*@)?github\.com:)(?P<owner>[^/]+)/",
                  out.stdout.strip(), _re.IGNORECASE | _re.ASCII)
    return m["owner"] if m else None


def _own_repo(root: Path, default_branch: Optional[str] = None,
              forgejo: Sequence = (), pending_branches: Sequence[str] = ()) -> Optional["OwnRepo"]:
    """The repo we are running in: `owner/repo`, its REAL ROOT and its default branch. Or None.

    All three from the same reading of git, deliberately. Measured in adversarial review: the gate
    supports scanning a SUBDIRECTORY (a fleet gate takes it as an argument), and there `root` stops
    being the repo root while `<path>` stays relative to it — so a broken link was compared against
    the wrong tree and came out green. Hence the root comes from `rev-parse --show-toplevel` and not
    from the scanned directory.

    Same hardening as `_github_owner_from_origin`: scrubbed git environment (a hook exports GIT_DIR
    and would answer about ANOTHER repository, silently and with a plausible answer) and an
    ASCII-anchored regex (without `re.ASCII`, IGNORECASE folds U+0131 so a lookalike host resolves
    as GitHub). Any failure returns None and the rung is INERT, which is the safe side.

    With declared Forgejo servers (feature 018), EVERY remote is read, not only `origin`: a repo
    migrating between forges typically keeps `origin` on one and adds the other under a new name,
    and its links to the new forge are exactly the ones that are pending until merge. A remote
    counts only if its host is one of a declared server's names. `origin` may then be a Forgejo
    remote, in which case `slug` is empty and only `forgejo_slugs` identifies the repo.

    `pending_branches` (`--pending-branch`) become `OwnRepo.extra_refs`: stripped, empty names
    dropped. They are taken as given and never derived from git.
    """
    import os as _os
    import re as _re
    import subprocess
    from darnlink.weblinks import OwnRepo, forgejo_identity_of_remote
    env = {k: v for k, v in _os.environ.items()
           if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")}
    # ⚠️ `ls-remote` below must never ASK for credentials. Measured on the Windows CI agent: over an
    # https origin the run hung at this call until Jenkins aborted it at 90 minutes, so `timeout=10`
    # did not save it (most likely the killed git leaves its credential helper holding the output
    # pipes; that part is inferred, not measured). Stored credentials still work; only the prompts
    # are switched off (git's own, and Git Credential Manager's), and stdin is closed so nothing can
    # wait for an answer on it. Not covered: an askpass program the caller sets, or an ssh origin
    # whose host key is unknown.
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")

    def _git(*args: str) -> Optional[str]:
        try:
            out = subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL,
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="surrogateescape", timeout=10, env=env)
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout.strip() if out.returncode == 0 else None

    url = _git("config", "--get", "remote.origin.url")
    if not url:
        return None
    m = _re.match(r"(?:(?:https?|ssh)://(?:[^/@]*@)?(?:www\.|ssh\.)?github\.com(?::\d+)?/"
                  r"|(?:[^/@]*@)?github\.com:)(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$",
                  url, _re.IGNORECASE | _re.ASCII)
    forgejo_slugs: set = set()
    if forgejo:
        for line in (_git("config", "--get-regexp", r"^remote\..*\.url$") or "").splitlines():
            _name, _, remote_url = line.partition(" ")
            ident = forgejo_identity_of_remote(remote_url, forgejo)
            if ident:
                forgejo_slugs.add(ident)
    if not m and not forgejo_slugs:
        return None
    top = _git("rev-parse", "--show-toplevel")
    if not top:
        return None
    # `origin`'s default branch, and it takes TWO tries for a reason that cost a red build.
    #
    # ⚠️ `origin/HEAD` IS A LOCAL SYMREF, AND CI DOES NOT CREATE IT. Measured on the very build this
    # rung exists for: a Jenkins multibranch PR job fetches ONLY the pull ref
    #     +refs/pull/<n>/head:refs/remotes/origin/PR-<n>
    # so there is no `refs/remotes/origin/master` and no `origin/HEAD` -- `symbolic-ref` fails and
    # the rung went INERT in exactly the environment it was written for. It worked perfectly in
    # every local clone, which is why it looked correct: the local clone has the symref, CI does not.
    #
    # So the local read stays first (free, no network) and the REMOTE is asked only when it fails.
    # `ls-remote --symref` is authoritative and works with no local refs at all. It costs one round
    # trip, which is why it is not the first choice -- but this only ever runs on the `--online` web
    # axis, which is already making one request per link, so one more is not what makes it slow.
    #
    # Guessing "main" would be worse than not knowing: it would forgive links in every repo whose
    # default is something else. Unknown still means inert.
    # An explicit value wins over both automatic sources: it is the only one that cannot fail, and
    # in CI it is often the only one that CAN answer -- the checkout has no origin/HEAD and the
    # credentials for `ls-remote` are usually scoped to the checkout step, not to what it spawns.
    default_ref = (default_branch or "").strip()
    if not default_ref:
        head = _git("symbolic-ref", "--short", "refs/remotes/origin/HEAD") or ""
        default_ref = head.split("/", 1)[1] if "/" in head else ""
    if not default_ref:
        # `ref: refs/heads/master\tHEAD` on the first line, or nothing at all.
        salida = _git("ls-remote", "--symref", "origin", "HEAD") or ""
        for linea in salida.splitlines():
            if linea.startswith("ref:") and "refs/heads/" in linea:
                default_ref = linea.split("refs/heads/", 1)[1].split()[0]
                break
    return OwnRepo(slug=f"{m['owner']}/{m['repo']}" if m else "", root=Path(top),
                   default_ref=default_ref, forgejo_slugs=frozenset(forgejo_slugs),
                   extra_refs=frozenset(n.strip() for n in pending_branches if n and n.strip()))


def _make_stdio_encoding_safe() -> None:
    """A quality gate must never fail with UnicodeEncodeError just because the console cannot encode a
    character we print. A Windows cp1252 code page (the Spanish-Windows default) can't encode chars
    outside its set, so `print()` would raise and the gate would exit non-zero on *encoding*, not on
    links — a false red. Degrade unencodable output (backslash-escape) instead of crashing. Keeps the
    console's own encoding, so normal ASCII output is unaffected. No-op where reconfigure() is absent."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError, OSError):
            pass


def main(argv: Optional[List[str]] = None) -> int:
    # `main()` IS the run: it opens the one resolution-cache scope, and leaving it drops every
    # entry. Anything that reaches the public plan_*/apply_* functions without coming through here
    # simply does not memoise -- slower, never stale. `tests/test_paths.py` pins both halves.
    with resolve_cache():
        return _main(argv)


def _main(argv: Optional[List[str]] = None) -> int:
    _make_stdio_encoding_safe()
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] == "check":  # feature 007: report-only gate subcommand
        return _run_check_cli(raw[1:])
    if raw and raw[0] == "web-check":  # feature 013 (EXPERIMENTAL): cross-repo web-link resolver
        return _run_web_check_cli(raw[1:])
    if raw and raw[0] == "yaml-refs":  # EXPERIMENTAL: typed {uuid, link} references in YAML data files
        from .yaml_refs import run_cli as _run_yaml_refs_cli
        return _run_yaml_refs_cli(raw[1:])
    if raw and raw[0] == "self-links":  # feature 026: rewrite self web links to relative
        from .self_links_fix import run_cli as _run_self_links_cli
        return _run_self_links_cli(raw[1:])
    if raw and raw[0] == "gate-config":  # warn about what the darnlink-gate.json schema rejects
        from .gate_config import run_cli as _run_gate_config_cli
        return _run_gate_config_cli(raw[1:])

    parser = argparse.ArgumentParser(
        prog="darnlink",
        description="auto-healing Markdown links: repair links whose target moved, "
        "or robustify plain links (anchored by UUID).",
    )
    parser.add_argument("path", nargs="?", default=".", help="root directory to scan (default: .)")
    parser.add_argument("--write", action="store_true", help="apply changes (default: dry-run report)")
    parser.add_argument("--robustify", action="store_true", help="upgrade plain links to robust (default op: repair)")
    parser.add_argument("--create-frontmatter", action="store_true", help="(robustify) allow creating frontmatter where missing")
    parser.add_argument("--create-readme", action="store_true", help="(robustify, feature 012) for a link to a directory that has no README.md, create one (with a uuid) so the link can be anchored. Implies --create-frontmatter. darnlink never creates the directory, only a README inside an existing one.")
    parser.add_argument(
        "--no-create-frontmatter-for",
        action="append",
        default=[],
        metavar="GLOB",
        help="(robustify) basename glob whose targets are never given a uuid — no frontmatter block "
        "created and no uuid line inserted into existing frontmatter — regardless of "
        "--create-frontmatter (repeatable; e.g. --no-create-frontmatter-for content.md). For files a "
        "pipeline regenerates. Reusing a uuid the target already has is unaffected.",
    )
    parser.add_argument("--exclude", action="append", default=[], metavar="PATTERN", help="directory-name glob to skip (fnmatch, case-sensitive; a plain name matches exactly) (repeatable)")
    parser.add_argument(
        "--ignore-block",
        action="append",
        default=[],
        metavar="NAME",
        help="ignore links inside generated blocks <!-- NAME-start --> ... <!-- NAME-end --> "
        "(repeatable; e.g. --ignore-block autogrid)",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="FILE",
        help="(feature 010) restrict WRITES to these .md files — the tree is still scanned and indexed "
        "in full, only these are modified (repeatable). A target outside the set may still receive a "
        "uuid so a link can be anchored (see --no-target-writes).",
    )
    parser.add_argument(
        "--only-from",
        metavar="FILE",
        help="read --only paths from FILE, one per line ('-' = stdin). Combines with --only. Lets a "
        "caller pipe a generated list (e.g. `git diff --cached --name-only`) without darnlink knowing "
        "about git.",
    )
    parser.add_argument(
        "--no-target-writes",
        action="store_true",
        help="(with --only) never write a uuid into a target outside the write scope: such links are "
        "left plain and reported, guaranteeing NO file outside --only is modified.",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    root = Path(args.path).resolve()
    if not root.is_dir():
        print(f"error: not a directory: {root}", file=sys.stderr)
        return 2

    only_paths = list(args.only)
    if args.only_from:
        try:
            only_paths += read_paths_from(args.only_from)
        except ScopeError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
    if args.no_target_writes and not only_paths:
        print("error: --no-target-writes has no effect without --only/--only-from", file=sys.stderr)
        return 1
    try:
        only = resolve_write_scope(only_paths, root)
    except ScopeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    excludes = set(DEFAULT_EXCLUDES) | set(args.exclude)
    block_markers = tuple(args.ignore_block)
    if args.robustify:
        return _run_robustify(
            root, args.write, args.create_frontmatter,  # --create-readme implies it inside plan_robustify
            excludes, args.json, block_markers,
            tuple(args.no_create_frontmatter_for), only=only,
            allow_target_writes=not args.no_target_writes,
            create_readme=args.create_readme,
        )
    return _run_repair(root, args.write, excludes, args.json, block_markers, only=only)


if __name__ == "__main__":
    sys.exit(main())
