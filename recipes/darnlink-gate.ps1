# darnlink-gate.ps1 — Windows sibling of scripts/darnlink-gate (same generic darnlink quality-gate).
#
# See the bash version for the full rationale. THE BASH RECIPE IS THE REFERENCE: same keys, same
# closed lists, same case-sensitive comparisons, same axes, same exit codes. Same contract:
# read-only; config in darnlink-gate.json (every key of src/darnlink/gate_config.py KEYS but
# recipe_sha256, which is the BASH file's digest; this file's is recipe_ps1_sha256) with env overrides
# (DARNLINK_REF, DARNLINK_GATE_MODE, DARNLINK_GATE_SCOPE, ...). When recipe_ps1_sha256 (or
# $env:DARNLINK_GATE_PS1_SHA256) is set and this copy's digest differs, it hands off to the pinned .ps1:
# fetched from DARNLINK_GATE_RECIPE_BASE (10 s connect / 60 s total, no retry), verified here, cached
# by digest in DARNLINK_GATE_CACHE, else a writable /var/cache/darnlink-gate, else ~/.cache, never a
# temp directory. Same order and same exit codes as the bash hand-off; see its header.
# MODE picks which axes gate — a one-way ratchet (repair ⊂ check ⊂ max):
#   mode=repair → integrity only (a strict-only failure, 3, is treated as clean);
#   mode=check  → integrity + strict, via `darnlink check` (stable 0/2/3 contract);
#   mode=max    → integrity + strict + create-frontmatter (fail-closed links). Runs BOTH `check` AND
#                 `darnlink . --robustify --create-frontmatter` (dry-run) — check has no create-fm axis
#                 and the bare pass has no integrity axis, so max unions them. WHOLE-REPO only; the
#                 staged pre-commit stays at strict by design (see the bash version §7 note).
# `mode` and `scope` are compared CASE-SENSITIVELY, as in bash: "MAX" is not max (it runs check) and
# "Staged" is not staged (it judges the whole repo). PowerShell's -eq ignores case, which is how the
# two recipes used to run different gates from the same file.
# scope=staged filters `darnlink check --json` by `git diff --cached` (Option B — darnlink stays
# git-agnostic); refuses --write.
#
# FAIL-OPEN by default (an offline commit must not be bricked) — set DARNLINK_GATE_FAIL_CLOSED=1 (or
# "fail_closed": true in the json) in CI, where the gate IS the wall and failing open would mean a
# GREEN build with zero files validated. Exit: 0 clean · 2 integrity · 3 strict · 1 usage / max or
# create-readme or dangling findings / a config that does not parse / a flag that is not a boolean ·
# 4 could-not-gate (fail-closed only).
$ErrorActionPreference = "Stop"

# Its own $ErrorActionPreference: under "Stop", PowerShell 5.1 turns the redirected "not a git
# repository" line into a terminating error, and the gate died with rc 1 instead of falling back to
# the current folder as bash does.
$root = & { $ErrorActionPreference = 'Continue'; git rev-parse --show-toplevel 2>$null }
if (-not $root) { $root = (Get-Location).Path }
$root = $root.Trim()
# DARNLINK_GATE_ROOT=<dir> (absolute, or relative to the git top level): gate THAT folder as if it were
# the repository root, as the bash recipe does. `git diff --cached` then runs with `--relative`. Unset,
# nothing changes.
$script:stagedRelative = ''
if ($env:DARNLINK_GATE_ROOT) {
  $gateRoot = $env:DARNLINK_GATE_ROOT
  if (-not [IO.Path]::IsPathRooted($gateRoot)) { $gateRoot = Join-Path $root $gateRoot }
  if (-not (Test-Path -LiteralPath $gateRoot -PathType Container)) {
    [Console]::Error.WriteLine("darnlink-gate: DARNLINK_GATE_ROOT=$($env:DARNLINK_GATE_ROOT) is not a directory")
    exit 1
  }
  $root = (Resolve-Path -LiteralPath $gateRoot).Path
  $script:stagedRelative = ' --relative'
  # Always said out loud: a variable inherited from the environment would otherwise narrow the gate unseen.
  [Console]::Error.WriteLine("darnlink-gate: gating only $root (DARNLINK_GATE_ROOT); nothing outside it is judged.")
}
Set-Location -LiteralPath $root
# Set-Location does not move the PROCESS cwd, and [IO.Path]::GetFullPath resolves against that one:
# without this, a relative finding path from a run started in a subfolder would miss the staged set.
[Environment]::CurrentDirectory = $root

# --- config (JSON, all optional); env wins over file ---
# A config that EXISTS but does not parse is a hard error, in both fail modes — same as bash. This
# used to be `catch { $cfg = @{} }`: every key reverted to its default (an old pinned ref, mode=check,
# no excludes) and the gate reported a verdict about a policy written in no file. Green, and about
# nothing. It is not Invoke-Bail: CI would read the same broken file, so skipping is never right.
# Read as the bash recipe reads it: UTF-8, strictly, with an optional BOM. A UTF-16 file (what
# PowerShell 5.1 writes by default) is rejected there, so it is rejected here. And parsed strictly
# where the runtime can (System.Text.Json, PowerShell 7): ConvertFrom-Json alone accepts a trailing
# comma or a comment, which Python's json — the bash recipe's parser — refuses.
$cfgPath = Join-Path $root "darnlink-gate.json"
$cfg = $null
if (Test-Path -LiteralPath $cfgPath -PathType Leaf) {
  try {
    $bytes = [System.IO.File]::ReadAllBytes($cfgPath)
    $skip = if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) { 3 } else { 0 }
    $text = (New-Object System.Text.UTF8Encoding($false, $true)).GetString($bytes, $skip, $bytes.Length - $skip)
    if ([string]::IsNullOrWhiteSpace($text)) { throw "the file is empty" }
    $strictJson = 'System.Text.Json.JsonDocument' -as [type]
    if (-not $strictJson) {
      try { Add-Type -AssemblyName System.Text.Json -ErrorAction Stop } catch { }
      $strictJson = 'System.Text.Json.JsonDocument' -as [type]
    }
    if ($strictJson) {
      $strictJson::Parse($text, (New-Object System.Text.Json.JsonDocumentOptions)).Dispose()
    } elseif ([regex]::Replace($text, '"(?:[^"\\]|\\.)*"', '""') -match ',\s*[}\]]') {
      # Windows PowerShell 5.1 has no System.Text.Json, and its ConvertFrom-Json may let a trailing
      # comma through. Strings blanked first, so a comma inside a value is not mistaken for one.
      throw "a trailing comma before a closing bracket"
    }
    $cfg = $text | ConvertFrom-Json
  } catch {
    [Console]::Error.WriteLine("darnlink-gate: $cfgPath exists but is not valid JSON -> FAILING.")
    [Console]::Error.WriteLine("  Nothing was validated. Every key would have silently reverted to its default,")
    [Console]::Error.WriteLine("  including the pinned version, mode and excludes. Parse error:")
    [Console]::Error.WriteLine("    $($_.Exception.Message)")
    exit 1
  }
  # Valid JSON whose top level is not an OBJECT (`[1]`, `"x"`, `3`, `null`): no key can be read from
  # it, so every key took its default, in silence -- as in bash, the same failure as a file that does
  # not parse. Judged by the first character of the text rather than by what ConvertFrom-Json returns:
  # PowerShell 7 unrolls an array, so `[]` would come back as $null, which reads as no file at all.
  $first = $text.TrimStart([char[]]@(' ', "`t", "`r", "`n")).Substring(0, 1)
  $rootKind = if ($first -ceq '{') { $null }
              elseif ($first -ceq '[') { 'an array' }
              elseif ($first -ceq '"') { 'a string' }
              elseif ($first -cin @('t', 'f')) { 'a boolean' }
              elseif ($first -ceq 'n') { 'null' }
              else { 'a number' }
  if ($rootKind) {
    [Console]::Error.WriteLine("darnlink-gate: $cfgPath exists but is not a JSON object -> FAILING.")
    [Console]::Error.WriteLine("  Nothing was validated. Every key would have silently reverted to its default,")
    [Console]::Error.WriteLine("  including the pinned version, mode and excludes. Its top level is $rootKind.")
    exit 1
  }
}

# Is `key` in the file, spelled exactly so? Case-SENSITIVE, like the bash recipe's `d.get(key)`:
# PowerShell's own `$cfg.$key` ignores case, so `"MODE": "max"` used to be read here and not there.
function CfgHas([string]$key) {
  return ($null -ne $cfg) -and (@($cfg.PSObject.Properties.Name) -ccontains $key)
}

# A parsed JSON value rendered as the bash recipe's read_cfg renders it (Python's str()), so both
# recipes judge the SAME string: a JSON true is "True", 0.0 is "0.0" (PowerShell would say "0"), a
# list is its items joined by newlines, and a list with a non-string item is unreadable there (the
# join raises), so it is $null here and takes the default.
function ConvertTo-CfgString($v) {
  if ($v -is [System.Collections.IList]) {
    $items = @($v)
    foreach ($i in $items) { if ($i -isnot [string]) { return $null } }
    return ($items -join "`n")
  }
  if ($null -eq $v) { return $null }
  if ($v -is [bool]) { if ($v) { return 'True' } else { return 'False' } }
  if ($v -is [string]) { return $v }
  $inv = [System.Globalization.CultureInfo]::InvariantCulture
  if ($v -is [double] -or $v -is [single] -or $v -is [decimal]) {
    $s = ([double]$v).ToString('R', $inv)
    if ($s -cnotmatch '[.Ee]') { $s += '.0' }
    return $s
  }
  if ($v -is [System.ValueType]) { return [string]::Format($inv, '{0}', $v) }
  return '<object>'   # a JSON object: Python prints its repr, which is no flag, count or name either
}

# The string value of `key`, or $default when absent or null — bash's `$(read_cfg key default)`,
# trailing newlines stripped as `$(...)` strips them.
function CfgStr([string]$key, $default) {
  if (-not (CfgHas $key)) { return $default }
  $s = ConvertTo-CfgString ($cfg.PSObject.Properties[$key].Value)
  if ($null -eq $s) { return $default }
  return $s.TrimEnd("`n")
}

# A LIST key as bash's `mapfile -t X < <(read_cfg key "")` sees it. Assign it, never wrap it in @():
# the leading comma keeps an empty or one-element list from being unrolled on the way out.
function CfgList([string]$key) {
  $s = CfgStr $key ''
  if ($s -ceq '') { return ,@() }
  return ,@($s -split "`n")
}

# A BOOLEAN key takes one of a CLOSED list of spellings, compared after lower-casing: true, 1, yes,
# on / false, 0, no, off (and empty, which is absent). Same lists as the bash recipe's `case`s and as
# FLAG_ON / FLAG_OFF in src/darnlink/gate_config.py. Anything else is a config error and stops the
# gate, in both fail modes. It used to be "anything not on the off-list is ON", so
# `"fail_closed": "disabled"` armed the flag and nothing said a word. No Trim either: bash does not
# trim, so ' on' is not a boolean in either recipe.
function Read-Flag([string]$key, [string]$envName) {
  $fromEnv = [Environment]::GetEnvironmentVariable($envName)
  if ($fromEnv) { $v = $fromEnv; $src = "environment variable $envName" }
  else          { $v = CfgStr $key ''; $src = $cfgPath }
  $low = $v.ToLowerInvariant()
  if ($low -cin @('', '0', 'false', 'no', 'off')) { return $false }
  if ($low -cin @('1', 'true', 'yes', 'on'))      { return $true }
  [Console]::Error.WriteLine("darnlink-gate: $key='$v' (from $src) is not a boolean -> FAILING.")
  [Console]::Error.WriteLine("  Write true or false. Accepted, in any case: true, 1, yes, on / false, 0, no, off.")
  [Console]::Error.WriteLine("  Nothing was validated: an unknown value is not read as on, and not as off either.")
  exit 1
}

$ref   = if ($env:DARNLINK_REF)        { $env:DARNLINK_REF }        else { CfgStr 'ref' 'git+https://github.com/txemi/darnlink@v0.7.0' }
$mode  = if ($env:DARNLINK_GATE_MODE)  { $env:DARNLINK_GATE_MODE }  else { CfgStr 'mode' 'check' }
$scope = if ($env:DARNLINK_GATE_SCOPE) { $env:DARNLINK_GATE_SCOPE } else { CfgStr 'scope' 'repo' }
# FAIL-CLOSED (parity with the bash recipe). Fails OPEN by default — right for pre-commit, DANGEROUS
# in CI, where a transient network/PyPI hiccup would give a GREEN build with zero files validated.
$failClosed = Read-Flag 'fail_closed' 'DARNLINK_GATE_FAIL_CLOSED'

# ONE place decides what to do when the gate could NOT run: skip (default) or abort red (CI).
# Never "green without validating", which is the expensive silent failure.
function Invoke-Bail([string]$reason) {
  if ($failClosed) {
    # NOT Write-Error: with $ErrorActionPreference = "Stop" it raises a terminating error and the
    # script would die with exit 1 — never reaching the `exit 4` that tells CI "could not gate".
    [Console]::Error.WriteLine("darnlink-gate: $reason -> FAILING (fail-closed is on: nothing was validated).")
    exit 4
  }
  Write-Warning "darnlink-gate: $reason -> SKIP; CI covers the wall."
  exit 0
}
$excludes     = CfgList 'excludes'
$ignoreBlocks = CfgList 'ignore_blocks'
# WEB (opt-in, mode=max): add a `web-check --online` pass — cross-repo links to OTHER GitHub repos must
# resolve to the destination's uuid (read online). ⚠️ PUBLIC destinations need a token TOO — not for
# permission but for QUOTA: anonymous API calls are 60/h per public IP. Without one the pass reports
# web_unverifiable (a warning), which reads like "nothing to check" and can be a FALSE GREEN: an
# un-anchored web link is only discoverable if the destination can be READ. Fail-closed on a broken
# public web link.
$web = Read-Flag 'web' 'DARNLINK_GATE_WEB'
# OWN_WEB (opt-in, needs `web`): the owners you control. A destination owned by one of them whose .md
# has no uuid stops being "someone else's problem" and becomes a gate failure - feature 016. A LIST of
# names, never a sentinel: `own_web_from_origin` is its own key precisely so an owner literally called
# `origin` stays expressible, the same reason the CLI has a flag instead of `--own auto`.
# Read by PRESENCE and RAW, not through CfgList: the empty-entry warnings below need the entries the
# config actually lists, `[""]` included, which a flattened value cannot tell from an absent key.
$ownWeb = @(if (CfgHas 'own_web') { $cfg.own_web | Where-Object { $null -ne $_ } } else { @() })
# FORGEJO_WEB (opt-in, needs `web`): declared self-hosted Forgejo instances, one entry each, names
# comma-separated inside the entry - see the bash recipe. Read by presence, like own_web.
$forgejoWeb = @(if (CfgHas 'forgejo_web') { $cfg.forgejo_web | Where-Object { $null -ne $_ } } else { @() })
$ownWebFromOrigin = Read-Flag 'own_web_from_origin' 'DARNLINK_GATE_OWN_WEB_FROM_ORIGIN'
# Feature 021 (opt-in, needs `web` and an owner key): an owned destination that could not be READ (no
# token, a rejected token, a repository the token cannot see, a network failure) fails the gate.
$ownWebVerifiable = Read-Flag 'own_web_verifiable' 'DARNLINK_GATE_OWN_WEB_VERIFIABLE'

# The repo's DEFAULT BRANCH, for telling a link that is PENDING on it from one that is broken. A
# STRING, not a flag (a branch may be called `off`), so it is not Read-Flag. What cannot be a branch
# is a JSON boolean, rendered "True"/"False": refused, as in bash, and every real name kept.
$defaultBranch = if ($env:DARNLINK_GATE_DEFAULT_BRANCH) { $env:DARNLINK_GATE_DEFAULT_BRANCH } else { CfgStr 'default_branch' '' }
if ($defaultBranch -cin @('True', 'False')) {
  Write-Warning "darnlink-gate: default_branch=$defaultBranch looks like a JSON boolean, not a branch name -- ignoring it."
  Write-Warning "  Quote it (`"main`") if you meant a branch; remove the key to derive it from origin."
  $defaultBranch = ''
}
# INTEGRATION_BRANCHES: branches besides the default one whose links are judged the same way (a 404 to
# a tracked file is PENDING) - see the bash recipe. Same reading and entry rules as self_links_branches;
# each valid entry becomes one --pending-branch.
$pendingArgs = @()
if (CfgHas 'integration_branches') {
  $ibRaw = $cfg.PSObject.Properties['integration_branches'].Value
  if ($null -eq $ibRaw) {
    # null reads as absent, as read_cfg does for every key
  } elseif ($ibRaw -isnot [System.Collections.IList] -or @(@($ibRaw) | Where-Object { $_ -isnot [string] }).Count -gt 0) {
    Write-Warning "darnlink-gate: integration_branches is not a list of strings - ignoring it."
  } else {
    foreach ($b in @($ibRaw)) {
      if ($b -cne '' -and -not $b.StartsWith('-') -and $b -cnotmatch '\s') { $pendingArgs += @('--pending-branch', $b) }
      else { Write-Warning "darnlink-gate: integration_branches entry '$b' is not a branch name - ignoring it." }
    }
  }
}

# Feature 017 (opt-in, needs `web`): also watch the destinations a mermaid diagram carries in its
# `click` directives. ABSENT MEANS OFF, per repository. Report-only: never anchored.
$includeMermaid = Read-Flag 'include_mermaid' 'DARNLINK_GATE_INCLUDE_MERMAID'
# A budget, so the rung is adoptable before a repo reaches zero. Non-numeric counts as ABSENT, never as
# infinite: silently WIDENING an allowance is the one direction a config typo must not be able to go.
# Through CfgStr, which reads by PRESENCE (a JSON `0` is the one value whose distinction from absent
# is the entire point of the budget) and renders 5.0 as "5.0", as bash does, so it is refused in both.
$rawOWM = if ($env:DARNLINK_GATE_OWN_WEB_MAX) { $env:DARNLINK_GATE_OWN_WEB_MAX } else { CfgStr 'own_web_max' '' }
$ownWebMax = ''
if ($rawOWM -cne '') {
  # `[0-9]`, `\z` and no Trim, to match the bash recipe character for character: `\d` in .NET also
  # matches Unicode digits, `$` also matches before a trailing newline, and trimming here would accept
  # ' 3 ' where bash rejects it.
  if ($rawOWM -cmatch '^[0-9]+\z') { $ownWebMax = $rawOWM }
  else { Write-Warning "darnlink-gate: own_web_max='$rawOWM' is not a non-negative integer - ignoring it." }
}
# CREATE_README (opt-in, ANY mode): also run --create-readme — a directory link whose target folder
# has no README (no uuid) FAILS the gate (dry-run detects it; fix with --create-readme --write).
$createReadme = Read-Flag 'create_readme' 'DARNLINK_GATE_CREATE_README'
# DANGLING (opt-in, default off): links whose target does not exist (feature 015), a SEPARATE axis,
# never folded into MODE. off | warn | added-lines | repo, with the bash recipe's synonyms; an unknown
# value is treated as off, with a warning — narrowing, never widening. See the bash recipe.
$danglingRaw = if ($env:DARNLINK_GATE_DANGLING) { $env:DARNLINK_GATE_DANGLING } else { CfgStr 'dangling' 'off' }
$dl = $danglingRaw.ToLowerInvariant()
$dangling = if     ($dl -cin @('off', '', '0', 'false', 'no'))           { 'off' }
            elseif ($dl -ceq 'warn')                                     { 'warn' }
            elseif ($dl -cin @('added-lines', 'added_lines'))            { 'added-lines' }
            elseif ($dl -cin @('repo', 'all', 'on', '1', 'true', 'yes')) { 'repo' }
            else {
              Write-Warning "darnlink-gate: unknown dangling=$danglingRaw (use off|warn|added-lines|repo) - treating as off."
              'off'
            }
# `dangling_max` turns `repo` into a BUDGET. A non-numeric value is 0 (strictest) on purpose.
$danglingMax = if ($env:DARNLINK_GATE_DANGLING_MAX) { $env:DARNLINK_GATE_DANGLING_MAX } else { CfgStr 'dangling_max' '0' }
if ($danglingMax -cnotmatch '^[0-9]+\z') {
  Write-Warning "darnlink-gate: dangling_max='$danglingMax' is not a non-negative integer - using 0."
  $danglingMax = '0'
}
$danglingMaxN = [double]$danglingMax
# SELF_LINKS (opt-in, default off): absolute web links to a file of THIS repository, which should be
# relative (feature 024 axis, feature 025 gate knob). off | warn | added-lines | repo, with the bash
# recipe's synonyms; an unknown value is off, with a warning. It needs `forgejo_web` and, unless a git
# remote already names this repo, `own_repo` (OWNER/REPO); both go to `check` only when the axis is on.
$selfLinksRaw = if ($env:DARNLINK_GATE_SELF_LINKS) { $env:DARNLINK_GATE_SELF_LINKS } else { CfgStr 'self_links' 'off' }
$sl = $selfLinksRaw.ToLowerInvariant()
$selfLinks = if     ($sl -cin @('off', '', '0', 'false', 'no'))           { 'off' }
             elseif ($sl -ceq 'warn')                                     { 'warn' }
             elseif ($sl -cin @('added-lines', 'added_lines'))            { 'added-lines' }
             elseif ($sl -cin @('repo', 'all', 'on', '1', 'true', 'yes')) { 'repo' }
             else {
               Write-Warning "darnlink-gate: unknown self_links=$selfLinksRaw (use off|warn|added-lines|repo) - treating as off."
               'off'
             }
$slArgs = @()
if ($selfLinks -cne 'off') {
  foreach ($fj in $forgejoWeb) { if ($fj) { $slArgs += @('--forgejo', [string]$fj) } }
  if ($slArgs.Count -eq 0) {
    Write-Warning "darnlink-gate: self_links needs forgejo_web (the server names the axis recognises) - treating self_links as off."
    $selfLinks = 'off'
  } else {
    $ownRepo = CfgStr 'own_repo' ''
    if ($ownRepo -cne '') {
      if ($ownRepo -cmatch '^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\z') { $slArgs += @('--own-repo', $ownRepo) }
      else { Write-Warning "darnlink-gate: own_repo='$ownRepo' is not OWNER/REPO - ignoring it." }
    }
  }
}
# SELF_LINKS_SCOPE (feature 029): `rewritable` counts only what `self-links` would rewrite; the rest is
# listed as kept. The two knobs it judges with travel to `check` as --self-links-branch/-include-raw.
$selfLinksScopeRaw = if ($env:DARNLINK_GATE_SELF_LINKS_SCOPE) { $env:DARNLINK_GATE_SELF_LINKS_SCOPE } else { CfgStr 'self_links_scope' 'all' }
$selfLinksScope = switch -regex ($selfLinksScopeRaw.ToLowerInvariant()) {
  '^(all)?$'        { 'all'; break }
  '^rewritable$'    { 'rewritable'; break }
  default           { Write-Warning "darnlink-gate: unknown self_links_scope=$selfLinksScopeRaw (use all|rewritable) - treating as all."; 'all' }
}
if ($selfLinks -cne 'off') {
  if (CfgHas 'self_links_branches') {
    $slbRaw = $cfg.PSObject.Properties['self_links_branches'].Value
    if ($null -eq $slbRaw) {
      # null reads as absent, as read_cfg does for every key
    } elseif ($slbRaw -isnot [System.Collections.IList] -or @(@($slbRaw) | Where-Object { $_ -isnot [string] }).Count -gt 0) {
      Write-Warning "darnlink-gate: self_links_branches is not a list of strings - ignoring it."
    } else {
      foreach ($b in @($slbRaw)) {
        if ($b -cne '' -and -not $b.StartsWith('-') -and $b -cnotmatch '\s') { $slArgs += @('--self-links-branch', $b) }
        else { Write-Warning "darnlink-gate: self_links_branches entry '$b' is not a branch name - ignoring it." }
      }
    }
  }
  if (Read-Flag 'self_links_include_raw' 'DARNLINK_GATE_SELF_LINKS_INCLUDE_RAW') { $slArgs += @('--self-links-include-raw') }
  # Without declared branches `check` judges against the checked-out one: none on a detached CI checkout,
  # so every finding would be kept (no-local-branch) and the ratchet would never bite. Say so.
  if ($selfLinksScope -ceq 'rewritable' -and -not ($slArgs -ccontains '--self-links-branch')) {
    [Console]::Error.WriteLine("darnlink-gate: self_links_scope=rewritable without self_links_branches judges against the checked-out branch; on a detached checkout (CI) nothing is rewritable - declare self_links_branches.")
  }
}
# feature 029: with self_links_scope=rewritable, a finding `self-links` would not rewrite is shown, never counted.
# Get-SelfKept: the findings that are only shown; the caller prints them and drops them from the count.
function Get-SelfKept($findings) {
  if ($selfLinksScope -cne 'rewritable') { return ,@() }
  return ,@($findings | Where-Object { $_.skip })
}

# realpath, as the bash recipe's `os.path.realpath`: darnlink reports RESOLVED absolute paths, so a
# path that goes through a symlink or a junction has to be resolved here too, or the finding never
# matches the staged set and the gate passes in silence. [IO.Path]::GetFullPath only normalises the
# text. So each path is resolved folder by folder (Resolve-RealPathCore, below): when a component is a
# link, its target takes its place and is resolved in turn. `.Target` is the raw link text on both
# runtimes (a string on PowerShell 7, possibly a one-element string[] on 5.1, so `@(...)[0]` takes
# either), relative to the link's folder when it is not rooted. A component that does not exist is kept
# as written, as realpath leaves a missing tail; a loop (more than 40 links) stops resolving, as
# realpath does without strict.
# Path keys compare as the file system does: case-insensitively on Windows, exactly elsewhere. Not a
# PowerShell hashtable, which ignores case everywhere.
$script:pathComparer = if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
  [StringComparer]::OrdinalIgnoreCase } else { [StringComparer]::Ordinal }
$script:realPathCache = New-Object 'System.Collections.Generic.Dictionary[string,string]' $script:pathComparer
# The separators of THIS platform, not a fixed `[\\/]`: on Linux a backslash is a file-name character.
$script:pathSeps = [char[]]@([IO.Path]::DirectorySeparatorChar, [IO.Path]::AltDirectorySeparatorChar)
# Any exception on the way (a path the provider rejects, an unreadable link) returns the old answer,
# GetFullPath of the path: never worse than before the resolution existed. If GetFullPath itself
# throws, the path as given.
function Resolve-RealPath([string]$path) {
  $script:realPathHops = 0
  $script:realPathCut = $false
  try { return (Resolve-RealPathCore $path) } catch {
    try { return [System.IO.Path]::GetFullPath($path) } catch { return $path }
  }
}
function Resolve-RealPathCore([string]$path) {
  # Folder by folder, from the leaf up, and every answer cached: a folder shared by many findings is
  # resolved once, so each new path costs one Get-Item (its leaf) instead of one per component. Same
  # answer as walking each component from the root, for any path with up to 40 links. A link restarts
  # the resolution on its target, which counts one hop against the 40 of the outermost call. Once a
  # link is left unresolved for lack of hops (a loop, or a chain of more than 40), nothing more is
  # cached in that call: a cut-short answer would be served to a later call that has its own 40 hops.
  $full = [IO.Path]::GetFullPath($path)
  $root = [IO.Path]::GetPathRoot($full)
  if ($full.Length -gt $root.Length) { $full = $full.TrimEnd($script:pathSeps) }
  if ($full.Length -lt $root.Length) { $full = $root }
  if ($script:realPathCache.ContainsKey($full)) { return $script:realPathCache[$full] }
  $parent = [IO.Path]::GetDirectoryName($full)
  if ([string]::IsNullOrEmpty($parent) -or $full.Length -le $root.Length) { return $root }
  $next = [IO.Path]::Combine((Resolve-RealPathCore $parent), [IO.Path]::GetFileName($full))
  $item = Get-Item -LiteralPath $next -Force -ErrorAction SilentlyContinue
  $result = $next
  if ($null -ne $item) {
    $target = if ($item.LinkType -cin @('SymbolicLink', 'Junction')) { @($item.Target)[0] } else { $null }
    if ($target -and $script:realPathHops -ge 40) { $script:realPathCut = $true }
    elseif ($target) {
      $script:realPathHops++
      # Combine returns a rooted target unchanged, and joins a relative one to the link's folder.
      $result = Resolve-RealPathCore ([IO.Path]::GetFullPath([IO.Path]::Combine([IO.Path]::GetDirectoryName($next), $target)))
    }
  }
  if (-not $script:realPathCut) { $script:realPathCache[$full] = $result }
  return $result
}

# SELF_LINKS_EXCLUDES (feature 027): repo-relative path prefixes whose files are exempt from the self_links
# axis ONLY. Plain POSIX paths, no globs, matched on whole path components. Same rules as the bash recipe:
#   - the key must be a list of strings; anything else (a lone string, a number, a list with a non-string
#     item) is warned about and ignored as a whole -- a lone "docs" is NOT read as ["docs"];
#   - each entry is normalised by dropping empty and `.` components (`./a/b`, `a/./b`, `a//b` and `a/b/`
#     all mean `a/b`);
#   - an entry that is absolute (leading `/`), has a backslash, a `..` component, a glob character
#     (`*`, `?`, `[`) or a line break, or that is empty once normalised, is warned about -- as written,
#     not normalised -- and ignored.
$selfLinksExcludes = @()
if ($selfLinks -cne 'off' -and (CfgHas 'self_links_excludes')) {
  $sleRaw = $cfg.PSObject.Properties['self_links_excludes'].Value
  if ($null -eq $sleRaw) {
    # null reads as absent, as read_cfg does for every key
  } elseif ($sleRaw -isnot [System.Collections.IList] -or @(@($sleRaw) | Where-Object { $_ -isnot [string] }).Count -gt 0) {
    Write-Warning "darnlink-gate: self_links_excludes is not a list of strings - ignoring it."
  } else {
    foreach ($raw in @($sleRaw)) {
      $parts = @($raw.Split('/') | Where-Object { $_ -cne '' -and $_ -cne '.' })
      $e = $parts -join '/'
      if ($e -ceq '' -or $raw.StartsWith('/') -or $raw.Contains('\') -or ($parts -ccontains '..') -or
          $raw -cmatch '[*?\[]' -or $raw -cmatch "[`r`n`0]") {
        Write-Warning "darnlink-gate: self_links_excludes entry '$raw' is not a repo-relative path without '..' or globs - ignoring it."
      } else { $selfLinksExcludes += $e }
    }
  }
}
# The finding's file and the repo root go through the SAME resolver (Resolve-RealPath, the bash recipe's
# os.path.realpath), so a root reached through a symlink or a junction still contains its findings, which
# darnlink reports resolved. Limitation: 8.3 short names (C:\PROGRA~1) are not expanded; git rev-parse
# gives the long form, so this only bites a DARNLINK_GATE_ROOT written with a short name.
$script:selfBase = $null
function Test-SelfExempt($f) {
  if ($selfLinksExcludes.Count -eq 0) { return $false }
  $cmp = if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) { [StringComparison]::OrdinalIgnoreCase } else { [StringComparison]::Ordinal }
  $sep = [string][IO.Path]::DirectorySeparatorChar
  if ($null -eq $script:selfBase) { $script:selfBase = (Resolve-RealPath $root).Replace($sep, '/').TrimEnd('/') + '/' }
  # `check --json` reports absolute paths; Join-Path would glue them onto $root (C:\r\C:\r\x.md).
  $file = [string]$f.file
  if (-not [IO.Path]::IsPathRooted($file)) { $file = Join-Path $root $file }
  $full = (Resolve-RealPath $file).Replace($sep, '/')
  if (-not $full.StartsWith($script:selfBase, $cmp)) { return $false }
  $rel = $full.Substring($script:selfBase.Length)
  foreach ($p in $selfLinksExcludes) {
    if ($rel.Equals($p, $cmp) -or $rel.StartsWith($p + '/', $cmp)) { return $true }
  }
  return $false
}
# CREATE_README_EXCLUDES: extra directory globs that apply ONLY to the create-readme pass, on top of
# `excludes` — so a `mirrors/` tree gets no invented README yet keeps its inbound links validated.
$createReadmeExcludes = CfgList 'create_readme_excludes'
$crExcludes = @($createReadmeExcludes | Where-Object { $_ })

# F4: `own_web` rides on `web` and on mode=max. Configured where the pass never runs it is a silent
# no-op that READS like protection - exactly what the CLI refuses to do with `--own-max` and no owners.
if (($ownWeb.Count -gt 0 -or $ownWebFromOrigin -or $ownWebVerifiable -or
     -not [string]::IsNullOrEmpty($ownWebMax)) -and
    ((-not $web) -or $mode -cne 'max')) {
  $webShown = if ($web) { '1' } else { 'off' }
  Write-Warning "darnlink-gate: own_web* is configured but the web pass does not run here (web=$webShown,"
  Write-Warning "  mode=$mode - it needs web on AND mode=max). The 016 rule is NOT being applied."
}
# Feature 021: the rung only acts on OWNED destinations. Without an owner key it is a no-op that reads
# like protection; web-check refuses it (exit 1), and saying why here saves reading that exit backwards.
if ($ownWebVerifiable -and $ownWeb.Count -eq 0 -and -not $ownWebFromOrigin) {
  Write-Warning "darnlink-gate: own_web_verifiable is set but no owner is (own_web / own_web_from_origin) -"
  Write-Warning "  there is nothing it could require to be verifiable."
}

# --- guard: read-only. Never pass --write through. ---
# Command-line arguments are NOT forwarded to darnlink, as in bash: the gate is configured by
# darnlink-gate.json and the environment only. This recipe used to splice `@args` into its whole-repo
# passes (bash forwards nothing), so the same invocation ran a different gate on Windows -- and an
# argument such as `--exclude` could quietly narrow it. The --write refusal stays: it names the
# mistake instead of ignoring it.
if ($args -contains '--write') {
  Write-Error "darnlink-gate: refusing --write (read-only gate; robustify by hand: uvx --from $ref darnlink . --robustify --write)."
  exit 1
}
# Any other argument is IGNORED, not an error, as in bash: a consumer's own pre-commit hook with the
# default `pass_filenames: true` hands this script every staged file name, and exiting 1 on those would
# break every commit of a setup that works. It is said once, with the same text as bash: the gate is
# configured by darnlink-gate.json and the environment only. [Console]::Error, not Write-Warning (which
# adds a prefix) and not Write-Error (which is terminating under $ErrorActionPreference = "Stop").
if ($args.Count -gt 0) {
  [Console]::Error.WriteLine("darnlink-gate: ignoring $($args.Count) command-line argument(s) (first: $($args[0])); the gate is configured by darnlink-gate.json and the environment only.")
}

# --- hand off to the recipe this repo PINS (`recipe_ps1_sha256`) -----------------------------------
# The bash recipe's hand-off (read its comment for the WHY), with ONE difference that is a contract,
# not an omission: the digest compared here is `recipe_ps1_sha256` (or $env:DARNLINK_GATE_PS1_SHA256),
# never `recipe_sha256`. That key is the digest of recipes/darnlink-gate, a different file; this copy
# can never hash to it, so honouring it would make every Windows run fetch, fail the comparison and
# stop with "checksum mismatch" -- a false alarm about tampering, on every repo that sealed the bash
# recipe. So the .ps1 hands off only when ITS digest is declared, and says so in one line when only
# the bash one is: silence there would read as "this is the pinned recipe".
# Everything else is the bash behaviour: equal digest -> run; different -> fetch
# recipes/darnlink-gate.ps1 at the `ref` version into the cache (named <digest>.ps1: -File insists
# on the extension), verify it HERE, then run it with the same arguments and exit with its code.
# DARNLINK_GATE_HANDOFF_DONE stops the loop. A fetch that fails is Invoke-Bail (skip / 4); a digest
# that does not match is exit 1, on every surface.
$ps1Sha = if ($env:DARNLINK_GATE_PS1_SHA256) { $env:DARNLINK_GATE_PS1_SHA256 } else { CfgStr 'recipe_ps1_sha256' '' }
if (-not $ps1Sha -and -not $env:DARNLINK_GATE_HANDOFF_DONE -and (CfgStr 'recipe_sha256' '')) {
  [Console]::Error.WriteLine("darnlink-gate: recipe_sha256 pins the BASH recipe; this .ps1 has its own key, recipe_ps1_sha256, and none is set -- running it as installed.")
}
if ($ps1Sha -and -not $env:DARNLINK_GATE_HANDOFF_DONE) {
  # Fold A-F only, as bash's `tr 'A-F' 'a-f'`: Get-FileHash prints uppercase, and that is a real digest.
  $want = [regex]::Replace($ps1Sha, '[A-F]', { param($m) $m.Value.ToLowerInvariant() })
  if ($want -cnotmatch '^[0-9a-f]{64}\z') {
    $src = if ($env:DARNLINK_GATE_PS1_SHA256) { 'environment variable DARNLINK_GATE_PS1_SHA256' } else { $cfgPath }
    [Console]::Error.WriteLine("darnlink-gate: recipe_ps1_sha256='$want' (from $src) is not a sha256 digest -> FAILING.")
    [Console]::Error.WriteLine("  Write the 64 hex characters of recipes/darnlink-gate.ps1 at the ref you pin (recipes/README.md,")
    [Console]::Error.WriteLine("  `"Verify what you download`"); if it is the README's placeholder, that is what it is.")
    [Console]::Error.WriteLine("  Nothing was validated: a value that can match no recipe is not read as absent either.")
    exit 1
  }
  $have = $null
  try {
    if ($PSCommandPath) { $have = (Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256).Hash.ToLowerInvariant() }
  } catch { $have = $null }
  if (-not $have) {
    [Console]::Error.WriteLine("darnlink-gate: cannot hash this recipe, so it cannot tell whether it is the one $cfgPath pins -- running it as installed.")
  } elseif ($have -cne $want) {
    # `ref` is `git+<url>@<tag or sha>`, and the version is a URL path segment: [A-Za-z0-9._+-]+, not
    # `.` or `..`, as in bash. No `@`, a last `@` that is the host's user, or anything else is a config
    # error (exit 1), not a can't-gate: CI would read the same file.
    $at = $ref.LastIndexOf('@')
    $ver = if ($at -ge 0) { $ref.Substring($at + 1) } else { $ref }
    if ($at -lt 0 -or $ver -cnotmatch '^[A-Za-z0-9._+-]+\z' -or $ver -ceq '.' -or $ver -ceq '..') {
      [Console]::Error.WriteLine("darnlink-gate: ref='$ref' (with recipe_ps1_sha256 set) does not end in '@<tag or sha>' spelled with A-Z a-z 0-9 . _ + - -> FAILING.")
      [Console]::Error.WriteLine("  The version after the last '@' names the recipe to fetch; '$ver' cannot. Nothing was validated.")
      exit 1
    }
    $base = if ($env:DARNLINK_GATE_RECIPE_BASE) { $env:DARNLINK_GATE_RECIPE_BASE } else { 'https://raw.githubusercontent.com/txemi/darnlink' }
    $url = "$base/$ver/recipes/darnlink-gate.ps1"
    # WHERE: the bash order, and NEVER a temp directory by default (on an agent /tmp is often RAM, and
    # a full one has killed an agent): $env:DARNLINK_GATE_CACHE as given; else the agent-wide
    # directory (/var/cache/darnlink-gate, or DARNLINK_GATE_SYSTEM_CACHE) if it exists and is
    # writable; else XDG_CACHE_HOME or ~/.cache, refused under /tmp or the system temp path; else bail.
    $cacheDir = $null
    if ($env:DARNLINK_GATE_CACHE) {
      $cacheDir = $env:DARNLINK_GATE_CACHE
    } else {
      $sysCache = if ($env:DARNLINK_GATE_SYSTEM_CACHE) { $env:DARNLINK_GATE_SYSTEM_CACHE } else { '/var/cache/darnlink-gate' }
      $sysOk = $false
      if (Test-Path -LiteralPath $sysCache -PathType Container) {
        # Writable is measured by writing: .NET has no portable "may I write here" short of trying.
        $probe = Join-Path $sysCache ('.probe.' + [IO.Path]::GetRandomFileName())
        try { [IO.File]::WriteAllText($probe, ''); [IO.File]::Delete($probe); $sysOk = $true } catch { $sysOk = $false }
      }
      if ($sysOk) {
        $cacheDir = $sysCache
      } elseif ($env:XDG_CACHE_HOME -or $HOME) {
        $cacheDir = if ($env:XDG_CACHE_HOME) { Join-Path $env:XDG_CACHE_HOME 'darnlink-gate' } else { Join-Path (Join-Path $HOME '.cache') 'darnlink-gate' }
        $full = [IO.Path]::GetFullPath($cacheDir)
        $sep = [IO.Path]::DirectorySeparatorChar
        $sysTmp = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd($sep, '/')
        $underTmp = $false
        foreach ($t in @('/tmp', $sysTmp)) {
          if ($t -and ($full -eq $t -or $full.StartsWith($t + $sep) -or $full.StartsWith($t + '/'))) { $underTmp = $true }
        }
        if ($underTmp) {
          Invoke-Bail "cannot fetch the recipe this repo pins ($ver): its cache would be $cacheDir, under a temp directory, and this gate never caches there (set DARNLINK_GATE_CACHE, or create $sysCache)"
        }
      } else {
        Invoke-Bail "cannot fetch the recipe this repo pins ($ver): no cache directory (DARNLINK_GATE_CACHE unset, no writable $sysCache, no HOME or XDG_CACHE_HOME)"
      }
    }
    # WHO can write there -- the bash reasoning: the file is hashed and then read again to run it, so
    # whoever can write the directory or the file can swap it in between. The check keeps OTHER users
    # out of that window, and claims nothing about this account, which can change the installed recipe
    # itself anyway.
    # On Windows only the reparse-point check is made (a symlink or junction is refused). Ownership and
    # "writable by others" are ACLs there -- inherited entries, groups, deny rules, SIDs -- and a check
    # that read them partially would look like protection without being one; the profile directory
    # (~\.cache) is private by default, and a shared DARNLINK_GATE_CACHE is the agent's IaC's to lock.
    # Elsewhere (pwsh on Linux or macOS) the same owner/mode test as bash, with the same `find`.
    $onWindows = ($env:OS -eq 'Windows_NT')
    $uid = if ($onWindows) { '' } else { (& id -u | Out-String).Trim() }
    function Test-OwnedAndPrivate([string]$path, [string]$type) {
      $item = Get-Item -LiteralPath $path -Force -ErrorAction SilentlyContinue
      if (-not $item) { return $false }
      if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { return $false }
      if ($onWindows) { return ($type -ceq 'd') -eq [bool]$item.PSIsContainer }
      $found = (& find $path -maxdepth 0 -type $type -user $uid '!' -perm -020 '!' -perm -002 -print 2>$null | Out-String).Trim()
      return [bool]$found
    }
    if (-not (Test-Path -LiteralPath $cacheDir)) {
      try {
        if ($onWindows) { New-Item -ItemType Directory -Force -Path $cacheDir | Out-Null }
        else { & mkdir -p -m 700 $cacheDir; if ($LASTEXITCODE -ne 0) { throw "mkdir failed" } }
      } catch { Invoke-Bail "cannot fetch the recipe this repo pins ($ver): cannot create $cacheDir" }
    }
    if (-not (Test-OwnedAndPrivate $cacheDir 'd')) {
      $who = if ($onWindows) { 'a directory, not a symlink or junction' } else { "a directory (not a symlink) owned by uid $uid and not group- or other-writable" }
      Invoke-Bail "the recipe cache $cacheDir is not safe to run from: it must be $who"
    }
    $pinned = Join-Path $cacheDir "$want.ps1"
    if (Test-Path -LiteralPath $pinned) {
      if (-not (Test-OwnedAndPrivate $pinned 'f')) {
        $who = if ($onWindows) { 'a regular file, not a symlink' } else { "a regular file (not a symlink) owned by uid $uid and not group- or other-writable" }
        Invoke-Bail "the cached recipe $pinned is not safe to run: it must be $who"
      }
    }
    $hit = $false
    if (Test-Path -LiteralPath $pinned -PathType Leaf) {
      try { $hit = ((Get-FileHash -LiteralPath $pinned -Algorithm SHA256).Hash.ToLowerInvariant() -ceq $want) } catch { $hit = $false }
    }
    if (-not $hit) {
      # A temp file in the SAME directory, then a rename: a torn download never sits under the digest.
      $tmp = Join-Path $cacheDir (".$want." + [IO.Path]::GetRandomFileName())
      # The curl APPLICATION, never the name `curl`: in Windows PowerShell 5.1 that is an alias of
      # Invoke-WebRequest, whose arguments differ. Invoke-WebRequest is the fallback for a host without
      # curl.exe (Windows 10 1803+ ships it); it does not read file:// under PowerShell 7.
      $curlExe = Get-Command -CommandType Application -Name 'curl.exe', 'curl' -ErrorAction SilentlyContinue | Select-Object -First 1
      $fetched = & {
        $ErrorActionPreference = 'Continue'
        if ($curlExe) {
          # FAIL FAST, as in bash: bounded connect and transfer, no --retry.
          & $curlExe.Source -fsSL --connect-timeout 10 --max-time 60 $url -o $tmp
          return ($LASTEXITCODE -eq 0)
        }
        try { Invoke-WebRequest -Uri $url -OutFile $tmp -UseBasicParsing -TimeoutSec 60 -ErrorAction Stop; return $true }
        catch { [Console]::Error.WriteLine("  $($_.Exception.Message)"); return $false }
      }
      if (-not $fetched) {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        Invoke-Bail "cannot fetch the recipe this repo pins ($ver) from $url"
      }
      # Owner-only before it is hashed, as bash's umask 077: curl wrote it with the caller's umask.
      if (-not $onWindows) { & chmod 600 $tmp }
      $got = $null
      try { $got = (Get-FileHash -LiteralPath $tmp -Algorithm SHA256).Hash.ToLowerInvariant() } catch { $got = $null }
      if ($got -cne $want) {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue   # never leave an unverified script on disk
        $gotShown = if ($got) { $got } else { '<could not hash the download>' }
        [Console]::Error.WriteLine("darnlink-gate: recipe checksum mismatch for $ver -- most likely someone bumped 'ref' without re-sealing 'recipe_ps1_sha256' next to it; otherwise the tag moved, or the download was tampered with -> FAILING.")
        [Console]::Error.WriteLine("  expected $want")
        [Console]::Error.WriteLine("  got      $gotShown")
        [Console]::Error.WriteLine("  re-seal: (Get-FileHash -Algorithm SHA256 <the .ps1 downloaded from $url>).Hash.ToLower()")
        exit 1
      }
      try { Move-Item -LiteralPath $tmp -Destination $pinned -Force }
      catch {
        Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        Invoke-Bail "cannot fetch the recipe this repo pins ($ver): cannot write $pinned"
      }
    }
    [Console]::Error.WriteLine("darnlink-gate: handing off: installed recipe $have -> the one $cfgPath pins ($ver, $want).")
    $env:DARNLINK_GATE_HANDOFF_DONE = '1'
    # The same host that runs this copy (powershell.exe or pwsh), so the pinned one runs under the same
    # PowerShell. -ExecutionPolicy only on Windows, as the parity test invokes it: elsewhere it is moot.
    $hostExe = (Get-Process -Id $PID).Path
    $hostArgs = @('-NoProfile', '-NonInteractive')
    if ($env:OS -eq 'Windows_NT') { $hostArgs += @('-ExecutionPolicy', 'Bypass') }
    & $hostExe @hostArgs -File $pinned @args
    exit $LASTEXITCODE
  }
}

# --- ensure uvx (installer leaves it in ~\.local\bin); fail OPEN if absent ---
# $HOME, not $env:USERPROFILE: the same directory on Windows, and defined under pwsh elsewhere too.
if (-not (Get-Command uvx -ErrorAction SilentlyContinue)) {
  $uvBin = Join-Path $HOME ".local\bin"
  if (Test-Path (Join-Path $uvBin "uvx.exe")) { $env:Path = "$uvBin;$env:Path" }
  else { Invoke-Bail "uvx not found" }
}

$dlArgs = @()
foreach ($e in $excludes)     { if ($e) { $dlArgs += @('--exclude', $e) } }
foreach ($b in $ignoreBlocks) { if ($b) { $dlArgs += @('--ignore-block', $b) } }
# DARNLINK_GATE_REPORT=<file>: the scope=repo `check` also writes its --json document there (same as
# the bash recipe); needs darnlink 0.32.0 or later at the pinned ref.
$reportArgs = @()
if ($env:DARNLINK_GATE_REPORT) { $reportArgs = @('--report', $env:DARNLINK_GATE_REPORT) }

# Pre-flight: can uvx BUILD+RUN darnlink at this ref? darnlink's exit codes (0/1/2/3) overlap a uvx
# fetch failure, so confirm reachability first; if not -> fail OPEN (don't brick a commit; CI covers it).
& uvx --from $ref darnlink --help *> $null
if ($LASTEXITCODE -ne 0) { Invoke-Bail "can't run darnlink at $ref (bad ref / no network)" }

# The config against its published schema (`darnlink gate-config`, 0.31+), as the bash recipe does:
# warnings on stderr, never a change of verdict. A ref older than the command would read `gate-config`
# as a PATH, so it is asked first, and only the subcommand's own usage line counts. Its own
# $ErrorActionPreference, as Get-CreateReadmeOffenders below: the probe redirects stderr. The probe
# runs without colour, as in bash: argparse paints `--help` under FORCE_COLOR (Python 3.14).
function Invoke-GateConfig {
  $ErrorActionPreference = 'Continue'
  if (-not (Test-Path -LiteralPath $cfgPath -PathType Leaf)) { return }
  $saved = @($env:NO_COLOR, $env:PYTHON_COLORS)
  $env:NO_COLOR = '1'; $env:PYTHON_COLORS = '0'
  try { $usage = (& uvx --from $ref darnlink gate-config --help 2>$null | Out-String) }
  finally { $env:NO_COLOR = $saved[0]; $env:PYTHON_COLORS = $saved[1] }
  if (([string]$usage).StartsWith('usage: darnlink gate-config')) {
    & uvx --from $ref darnlink gate-config darnlink-gate.json
  } else {
    [Console]::Error.WriteLine("darnlink-gate: $ref has no 'darnlink gate-config' (0.31+): $cfgPath is not checked against its schema.")
  }
}
Invoke-GateConfig

# The create-readme axis as its OWN dry-run pass, keeping only the `create_readme` findings, with
# create_readme_excludes layered on top of the global excludes. Returns the offender count, or 'ERR'
# if it could not be evaluated. Offenders go to stderr. Same pass, same argv as the bash recipe's
# create_readme_offenders. Its own $ErrorActionPreference: under "Stop", PowerShell 5.1 turns a native
# command's redirected stderr line into a terminating error.
function Get-CreateReadmeOffenders {
  $ErrorActionPreference = 'Continue'
  $crArgs = @($dlArgs)
  foreach ($e in $crExcludes) { $crArgs += @('--exclude', $e) }
  $json = (& uvx --from $ref darnlink . --robustify --create-frontmatter --create-readme @crArgs --json 2>$null | Out-String)
  $jrc = $LASTEXITCODE
  if ($jrc -gt 3 -or -not ([string]$json).Trim()) { return 'ERR' }
  try { $d = $json | ConvertFrom-Json } catch { return 'ERR' }
  $off = @($d.findings | Where-Object { $null -ne $_ -and $_.kind -ceq 'create_readme' })
  foreach ($f in $off) { [Console]::Error.WriteLine("  [create-readme] $($f.file): $($f.detail)") }
  return $off.Count
}

# One axis of `check --json`, whole-repo: fills $script:axisFindings and returns $true, or $false if it
# could not be evaluated. Dangling (015) and self_web_link (024) share it; extra arguments go to `check`.
function Get-AxisFindings([string]$axis, [string[]]$extra = @()) {
  $ErrorActionPreference = 'Continue'
  $json = (& uvx --from $ref darnlink check . --json @dlArgs @extra 2>$null | Out-String)
  $jrc = $LASTEXITCODE
  if ($jrc -gt 3 -or -not ([string]$json).Trim()) { return $false }
  try { $d = $json | ConvertFrom-Json } catch { return $false }
  $script:axisFindings = @($d.$axis.findings | Where-Object { $null -ne $_ })
  return $true
}

if ($scope -cne 'staged') {
  # ---- whole-repo (the wall): darnlink's own exit code is the gate ----
  $rc = 0
  $rcIsFinal = $false   # the web verdict is fail-closed by contract: not re-read as "unreachable"
  $foldedCR = $false    # create_readme already covered by the max robustify pass
  if ($mode -ceq 'max') {
    # LEVEL 3 = check (integrity + strict) UNION create-frontmatter. `check` has no create-frontmatter
    # axis; the bare `--robustify --create-frontmatter` DROPS integrity (never runs plan_repairs — a
    # broken robust link would sail through). So run BOTH dry-run passes and fail if either does — a
    # true superset of check. Both read-only.
    $maxArgs = @('--robustify','--create-frontmatter')
    # create_readme FOLDS into this pass only with no create_readme_excludes (the legacy shape); with
    # them it moves to its own pass below, so those excludes never leak into robustify.
    if ($createReadme -and $crExcludes.Count -eq 0) { $maxArgs += '--create-readme'; $foldedCR = $true }
    & uvx --from $ref darnlink check . @dlArgs @reportArgs
    $rc = $LASTEXITCODE
    if ($rc -eq 0) {
      & uvx --from $ref darnlink . @maxArgs @dlArgs
      $rc = $LASTEXITCODE
    }
    # WEB pass (opt-in, max only): EVERY web-check non-zero is fail-closed (0 = clean incl web_unverifiable/
    # offline; 3 = a plain web link not yet anchored — dry-run, could be robustified; 4 = broken public web
    # link) — none is the core's rc>3 "unreachable", so it is marked final and bypasses the bail below.
    # web-check takes the SAME --exclude + --ignore-block as the core (since 0.12.0) -> pass both so it
    # skips vendored clones / mirrors instead of fetching+anchoring web links inside them.
    if ($rc -eq 0 -and $web) {
      # web-check needs $GITHUB_TOKEN for BOTH kinds of destination: private ones for permission,
      # PUBLIC ones for quota (anonymous API = 60/h per public IP, shared by every machine behind the
      # same NAT). If not already set, read it from a read-only PAT file (default
      # ~/.config/github_token_ro; override DARNLINK_GATE_TOKEN_FILE).
      if ([string]::IsNullOrWhiteSpace($env:GITHUB_TOKEN)) {
        $tf = if ($env:DARNLINK_GATE_TOKEN_FILE) { $env:DARNLINK_GATE_TOKEN_FILE } else { Join-Path $HOME ".config/github_token_ro" }
        # PathType Leaf = a file, not a dir. try/catch so a read error can't terminate the gate under
        # $ErrorActionPreference='Stop' (missing token just leaves private destinations web_unverifiable).
        if (Test-Path $tf -PathType Leaf) {
          try { $env:GITHUB_TOKEN = (Get-Content $tf -Raw -ErrorAction Stop).Trim() } catch { }
        }
      }
      # SAY IT when the axis cannot actually verify — same wording as the bash recipe on purpose, so
      # the two surfaces cannot drift into telling the operator different stories.
      if ([string]::IsNullOrWhiteSpace($env:GITHUB_TOKEN)) {
        Write-Warning "darnlink-gate: web axis running WITHOUT a token -> anonymous 60/h-per-IP quota."
        Write-Warning "  An 'ok 0 | unverifiable N' from web-check in this run means COULD NOT LOOK,"
        Write-Warning "  not 'nothing to verify' - and it is indistinguishable from a repo with no"
        Write-Warning "  cross-repo links at all."
        Write-Warning "  THIS CAN BE A FALSE GREEN: an un-anchored web link is only discoverable if"
        Write-Warning "  the destination can be READ. Measured: without token rc=0, with token rc=3."
        Write-Warning "  Export GITHUB_TOKEN, and quote the token condition next to any web figure -"
        Write-Warning "  without it the number is not comparable between two runs, let alone two repos."
      }
      # Same argument ORDER as the bash recipe, so the two build the same command line.
      $webArgs = @()
      $forgejoPassed = $false
      foreach ($fj in $forgejoWeb) { if ($fj) { $webArgs += @('--forgejo', $fj); $forgejoPassed = $true } }
      # Same file convention as GITHUB_TOKEN, under its OWN variable: one forge's credential is never
      # handed to the other.
      if ($forgejoPassed -and [string]::IsNullOrWhiteSpace($env:FORGEJO_TOKEN)) {
        $ftf = if ($env:DARNLINK_GATE_FORGEJO_TOKEN_FILE) { $env:DARNLINK_GATE_FORGEJO_TOKEN_FILE } else { Join-Path $HOME ".config/forgejo_token_ro" }
        if (Test-Path $ftf -PathType Leaf) {
          try { $env:FORGEJO_TOKEN = (Get-Content $ftf -Raw -ErrorAction Stop).Trim() } catch { }
        }
      }
      if ($forgejoPassed -and [string]::IsNullOrWhiteSpace($env:FORGEJO_TOKEN)) {
        Write-Warning "darnlink-gate: forgejo_web is declared but there is no FORGEJO_TOKEN - links to a"
        Write-Warning "  private Forgejo repo will come back web_unverifiable (COULD NOT LOOK), not verified."
      }
      foreach ($e in $excludes)     { if ($e) { $webArgs += @('--exclude', $e) } }
      foreach ($b in $ignoreBlocks) { if ($b) { $webArgs += @('--ignore-block', $b) } }
      $ownPassed = $false
      $ownWebUsed = 0
      foreach ($o in $ownWeb) { if ($o) { $webArgs += @('--own', $o); $ownPassed = $true; $ownWebUsed++ } }
      if ($includeMermaid)                 { $webArgs += '--include-mermaid' }
      if ($ownWebFromOrigin)               { $webArgs += '--own-from-origin'; $ownPassed = $true }
      if (-not [string]::IsNullOrEmpty($ownWebMax)) { $webArgs += @('--own-max', $ownWebMax); $ownPassed = $true }
      if ($ownWebVerifiable)               { $webArgs += '--own-verifiable'; $ownPassed = $true }
      # Same two warnings as the bash recipe, same wording: an owner entry that is present but empty
      # is a typo that makes the axis enforce less than the config claims, and it would go green.
      if ($ownWeb.Count -gt 0 -and $ownWebUsed -eq 0) {
        Write-Warning "darnlink-gate: own_web is set but every entry is empty - no ownership was applied."
      } elseif ($ownWebUsed -lt $ownWeb.Count) {
        Write-Warning "darnlink-gate: own_web has $($ownWeb.Count - $ownWebUsed) empty entry/entries out of"
        Write-Warning "  $($ownWeb.Count) - they were ignored, so fewer owners are enforced than the config lists."
      }
      # Only added when declared: an empty `--default-branch ""` would look like an answer.
      if ($defaultBranch) { $webArgs += @('--default-branch', $defaultBranch) }
      $webArgs += $pendingArgs
      & uvx --from $ref darnlink web-check . --online @webArgs
      $rc = $LASTEXITCODE
      # EXIT 1 IS A USAGE ERROR, NOT A VERDICT ABOUT THE REPO, and feature 016 makes it reachable from
      # CONFIGURATION: own_web_max (or own_web_verifiable, 021) without own_web, an empty owner
      # name, or own_web_from_origin in a tree with no GitHub `origin`. Reporting it as a red gate would send someone hunting for broken
      # links that do not exist. Say what is wrong and drop the axis for this run.
      # Only when THIS RUN passed an own_* flag: uvx exits 1 on its own failures and an uncaught
      # Python exception exits 1 too, so an unconditional swallow would turn those green for a repo
      # that never adopted 016 — a worse guarantee than before this key existed. And it respects
      # fail_closed: in CI an axis that could not run is not a pass.
      if ($rc -eq 1 -and ($ownPassed -or $forgejoPassed)) {
        Write-Warning "darnlink-gate: web-check rejected its own arguments (exit 1) - most likely a CONFIG"
        Write-Warning "  error rather than a finding about this repository. Check own_web /"
        Write-Warning "  own_web_from_origin / own_web_max / own_web_verifiable / forgejo_web in"
        Write-Warning "  darnlink-gate.json. The web axis did NOT run."
        if ($failClosed) {
          Write-Warning "  fail_closed is on: an axis that could not run is not a pass. -> 4"
          $rc = 4
        } else { $rc = 0 }
      }
      # NOT `exit` here — that was this recipe's copy of a bug the bash recipe fixed: it left before
      # the create-readme and dangling axes below, so with `web` on they never ran and the gate went
      # green on a config that said they were on. Remember the verdict and fall through; the exit
      # happens once, at the end, with the worst verdict.
      $rcIsFinal = $true
    }
  } else {
    & uvx --from $ref darnlink check . @dlArgs @reportArgs   # `darnlink check` → 0/2/3 (mode=check|repair)
    $rc = $LASTEXITCODE
  }
  # rc>3 (e.g. network) -> fail open. A final verdict (the web pass) is immune up to 4, its contract;
  # above that the tool could not run, whatever the pass.
  if ($rc -gt 4 -or (-not $rcIsFinal -and $rc -gt 3)) { Invoke-Bail "darnlink unreachable (rc=$rc)" }
  # mode=repair gates on integrity only: a strict-only failure (3) is clean. (Set, not exit, so the
  # independent axes below still run.)
  if ($mode -ceq 'repair' -and $rc -eq 3) { $rc = 0 }
  # create-readme axis: any mode (and mode=max WITH create_readme_excludes); skipped when folded above.
  if ($createReadme -and -not $foldedCR) {
    $cr = Get-CreateReadmeOffenders
    if ('ERR' -ceq $cr) {
      # Never turn an ALREADY-red gate green: keep a failing core verdict.
      if ($rc -ne 0) {
        [Console]::Error.WriteLine("darnlink-gate: create-readme axis could not run, but the core gate is already failing (rc=$rc) - keeping it.")
        exit $rc
      }
      Invoke-Bail "create-readme pass could not run (darnlink unreachable)"
    }
    if ([int]$cr -gt 0) {
      [Console]::Error.WriteLine("darnlink-gate: $cr directory link(s) point at a folder with no README (create-readme axis; fix: 'uvx --from $ref darnlink . --create-readme --write').")
      if ($rc -eq 0) { $rc = 1 }
    }
  }
  # Dangling axis, whole-repo. `added-lines` has no meaning without a staged diff, so here it reads
  # as `warn`, as in bash.
  if ($dangling -cne 'off') {
    if (-not (Get-AxisFindings 'dangling')) {
      if ($rc -ne 0) {
        [Console]::Error.WriteLine("darnlink-gate: dangling axis could not run, but the core gate is already failing (rc=$rc) - keeping it.")
        exit $rc
      }
      Invoke-Bail "dangling pass could not run (darnlink unreachable)"
    }
    $dlN = $script:axisFindings.Count
    foreach ($f in $script:axisFindings) { [Console]::Error.WriteLine("  [dangling] $($f.file): $($f.detail)") }
    # The budget verdict runs even at dlN=0: a ratchet whose reminder disappears on success is not one.
    if ($dlN -gt 0 -or ($dangling -ceq 'repo' -and $danglingMaxN -gt 0)) {
      if ($dangling -ceq 'repo') {
        if ($dlN -gt $danglingMaxN) {
          if ($danglingMaxN -gt 0) {
            [Console]::Error.WriteLine("darnlink-gate: $dlN link(s) point at a path that does not exist - over the budget of $danglingMax (dangling axis).")
          } else {
            [Console]::Error.WriteLine("darnlink-gate: $dlN link(s) point at a path that does not exist (dangling axis).")
          }
          if ($rc -eq 0) { $rc = 1 }
        } elseif ($dlN -lt $danglingMaxN) {
          if ($dlN -eq 0) {
            [Console]::Error.WriteLine("darnlink-gate: no dangling links left - drop dangling_max (still $danglingMax) so the wall is a wall again.")
          } else {
            [Console]::Error.WriteLine("darnlink-gate: $dlN dangling link(s), under the budget of $danglingMax - lower dangling_max to $dlN to keep the ratchet.")
          }
        } else {
          [Console]::Error.WriteLine("darnlink-gate: $dlN dangling link(s) - exactly at the budget (dangling_max=$danglingMax).")
        }
      } else {
        [Console]::Error.WriteLine("darnlink-gate: $dlN dangling link(s) - informational (dangling=$dangling; does not fail the gate).")
      }
    }
  }
  # Self-links axis, whole-repo: `added-lines` reads as `warn` here, as for dangling; only `repo` fails.
  if ($selfLinks -cne 'off') {
    if (-not (Get-AxisFindings 'self_web_link' $slArgs)) {
      if ($rc -ne 0) {
        [Console]::Error.WriteLine("darnlink-gate: self_links axis could not run, but the core gate is already failing (rc=$rc) - keeping it.")
        exit $rc
      }
      Invoke-Bail "self_links pass could not run (darnlink unreachable)"
    }
    $slAll = $script:axisFindings.Count
    $script:axisFindings = @($script:axisFindings | Where-Object { -not (Test-SelfExempt $_) })
    if ($slAll -gt $script:axisFindings.Count) {
      [Console]::Error.WriteLine("darnlink-gate: $($slAll - $script:axisFindings.Count) self web link(s) exempted by self_links_excludes.")
    }
    $slKept = Get-SelfKept $script:axisFindings
    if ($slKept.Count -gt 0) {
      foreach ($f in $slKept) { [Console]::Error.WriteLine("  [self-link, kept: $($f.skip)] $($f.file):$($f.line): $($f.href)") }
      $script:axisFindings = @($script:axisFindings | Where-Object { -not $_.skip })
      [Console]::Error.WriteLine("darnlink-gate: $($slKept.Count) self web link(s) kept: ``self-links`` cannot make them relative (self_links_scope=rewritable; they do not fail the gate).")
    }
    $slN = $script:axisFindings.Count
    if ($slN -gt 0) {
      foreach ($f in $script:axisFindings) {
        $where = if ($f.relative) { "use $($f.relative)" } else { "that file is not in this tree" }
        [Console]::Error.WriteLine("  [self-link] $($f.file):$($f.line): $($f.href) -> $where")
      }
      if ($selfLinks -ceq 'repo') {
        [Console]::Error.WriteLine("darnlink-gate: $slN absolute web link(s) point at a file of this repository - use the relative link (self_links axis).")
        if ($rc -eq 0) { $rc = 1 }
      } else {
        [Console]::Error.WriteLine("darnlink-gate: $slN self web link(s) - informational (self_links=$selfLinks; does not fail the gate).")
      }
    }
  }
  exit $rc
}

# ---- staged scope (Option B): darnlink judges the whole tree; WE filter findings to staged files ----
# NOTE mode=max here behaves as strict (level 2), by design: the create-frontmatter axis needs
# whole-tree reasoning, and per the wall architecture the staged pre-commit stays fast — max is
# enforced at the whole-repo wall (pre-push / CI). See docs/elevating-your-link-gate.md §7.
# `-z`, as in bash: NUL-separated and VERBATIM. Without it git quotes any name with a byte outside
# ASCII (`docs/canción.md` comes out as `"docs/canci\303\263n.md"`), so the file matched no finding and
# the gate passed it in silence. Read through System.Diagnostics.Process, not `& git`: PowerShell
# decodes a native command's output with [Console]::OutputEncoding (an OEM code page on Windows
# PowerShell 5.1, and setting it throws without a console) and splits it at line breaks. Here the
# stream is decoded as UTF-8, which is what git writes, and split only at NUL. A git that fails or
# cannot be started is "could not look", not "nothing staged": it sets $script:stagedListFailure and
# the caller goes through Invoke-Bail, as the bash recipe does (exit 4 under fail_closed, else a skip).
$script:stagedListFailure = $null
# Runs `git <arguments>` in $root and returns @{ Out = <stdout as UTF-8 text>; Failure = <null, or why> }.
# $label names the command in the failure text. The arguments are ONE string, not ArgumentList (which
# Windows PowerShell 5.1's .NET does not have), so a file name goes through Quote-NativeArg. No shell
# runs it, so a quoted pathspec reaches git as written, unexpanded.
function Invoke-GitText([string]$arguments, [string]$label) {
  try {
    $gitCmd = Get-Command git -CommandType Application -ErrorAction Stop | Select-Object -First 1
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $gitCmd.Source
    $psi.Arguments = $arguments
    $psi.WorkingDirectory = $root
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $proc = [System.Diagnostics.Process]::Start($psi)
    $stderrTask = $proc.StandardError.ReadToEndAsync()   # drained alongside: a full pipe would block git
    $out = $proc.StandardOutput.ReadToEnd()
    $proc.WaitForExit()
    [void]$stderrTask.Result
    if ($proc.ExitCode -eq 0) { return @{ Out = [string]$out; Failure = $null } }
    return @{ Out = ''; Failure = "$label failed, rc=$($proc.ExitCode)" }
  } catch { return @{ Out = ''; Failure = 'git could not be run' } }
}
# One command-line argument for ProcessStartInfo.Arguments, quoted by the rules both .NET runtimes
# parse with: a quote is escaped, and the backslashes before it (or at the end) are doubled.
function Quote-NativeArg([string]$text) {
  $t = $text -replace '(\\*)"', '$1$1\"'
  $t = $t -replace '(\\+)$', '$1$1'
  return '"' + $t + '"'
}
function Get-StagedMarkdown {
  $r = Invoke-GitText ('diff --cached -z --name-only' + $script:stagedRelative + ' --diff-filter=ACMR -- "*.md"') 'git diff --cached'
  if ($r.Failure) { $script:stagedListFailure = $r.Failure }
  return @($r.Out.Split([char]0) | Where-Object { $_ })
}
$staged = @(Get-StagedMarkdown)
if ($script:stagedListFailure) { Invoke-Bail "(staged) cannot list the staged files ($script:stagedListFailure)" }
if (-not $staged) { Write-Output "darnlink-gate (staged): no staged .md - nothing to judge."; exit 0 }

$json = (& uvx --from $ref darnlink check . --json @dlArgs @slArgs 2>$null | Out-String)
$rc = $LASTEXITCODE
if ($rc -gt 3 -or -not ([string]$json).Trim()) { Invoke-Bail "(staged) darnlink unreachable (rc=$rc)" }

$data = $json | ConvertFrom-Json
$stagedSet = New-Object 'System.Collections.Generic.HashSet[string]' $script:pathComparer
foreach ($p in $staged) { [void]$stagedSet.Add((Resolve-RealPath (Join-Path $root $p))) }
function Hits($axis) { @($data.$axis.findings | Where-Object { $null -ne $_ -and $stagedSet.Contains((Resolve-RealPath $_.file)) }) }

# The lines THIS COMMIT ADDS, per staged file (full path -> set of line numbers), from
# `git diff --cached -U0`: every `+` line in a hunk header's range is new. `+N` with no count is one
# line; `+N,0` is a pure deletion. Same parse as the bash recipe's sed.
$script:addedLinesFailure = $null
function Get-AddedLines($paths) {
  $added = @{}
  foreach ($p in $paths) {
    if (-not $p) { continue }
    $key = Resolve-RealPath (Join-Path $root $p)
    # Through the same helper as the staged list: output decoded as UTF-8 and split only at LF (as
    # bash; a lone CR inside a line is not a line break), and a git that fails is "could not look" --
    # an empty set would let every added dangling link through. `--literal-pathspecs`: the name is a
    # file, not a glob (`a*.md` would also pull the hunks of `ab.md`).
    $r = Invoke-GitText ('--literal-pathspecs diff --cached -U0 -- ' + (Quote-NativeArg $p)) 'git diff --cached -U0'
    if ($r.Failure) { $script:addedLinesFailure = "cannot read the added lines of $p ($($r.Failure))"; return $added }
    foreach ($ln in $r.Out.Split([char]10)) {
      if ($ln -cmatch '^@@ -\S* \+([0-9]+)(,([0-9]+))? @@') {
        $start = [int]$Matches[1]
        $count = if ($Matches.ContainsKey(3)) { [int]$Matches[3] } else { 1 }
        if (-not $added.ContainsKey($key)) { $added[$key] = [System.Collections.Generic.HashSet[int]]::new() }
        for ($i = $start; $i -lt $start + $count; $i++) { [void]$added[$key].Add($i) }
      }
    }
  }
  return $added
}

$integ  = @(Hits 'integrity')
# @( ) around the whole `if`: its output is unrolled, and a lone PSCustomObject has no .Count in 5.1.
$strict = @(if ($mode -ceq 'repair') { } else { Hits 'strict' })   # mode=repair gates on integrity only
# --- the axes judged by scope: dangling (015) and self_web_link (024). `added-lines` judges only
# the lines the commit ADDS. ---
$script:addedMap = $null
function Get-AxisInScope([string]$axis, [string]$axisMode) {
  if ($axisMode -ceq 'off') { return @() }
  $found = @(Hits $axis)
  if ($axisMode -cne 'added-lines') { return $found }
  if ($null -eq $script:addedMap) {
    $script:addedMap = Get-AddedLines $staged
    if ($script:addedLinesFailure) { Invoke-Bail "(staged) $script:addedLinesFailure" }
  }
  return @($found | Where-Object {
    $k = Resolve-RealPath $_.file
    $null -ne $_.line -and $script:addedMap.ContainsKey($k) -and $script:addedMap[$k].Contains([int]$_.line)
  })
}
$dang = @(Get-AxisInScope 'dangling' $dangling)
$selfF = @(Get-AxisInScope 'self_web_link' $selfLinks)
if ($selfLinksExcludes.Count -gt 0) {
  $selfAll = $selfF.Count
  $selfF = @($selfF | Where-Object { -not (Test-SelfExempt $_) })
  if ($selfAll -gt $selfF.Count) { Write-Output "darnlink-gate (staged): $($selfAll - $selfF.Count) self web link(s) exempted by self_links_excludes." }
}
$selfKept = Get-SelfKept $selfF
if ($selfKept.Count -gt 0) {
  foreach ($f in $selfKept) { Write-Output "  [self-link, kept: $($f.skip)] $($f.file):$($f.line): $($f.href)" }
  Write-Output "darnlink-gate (staged): $($selfKept.Count) self web link(s) kept: ``self-links`` cannot make them relative (self_links_scope=rewritable; they do not fail the gate)."
  $selfF = @($selfF | Where-Object { -not $_.skip })
}
foreach ($f in $integ)  { Write-Output "  [integrity/$($f.kind)] $($f.file): $($f.detail)" }
foreach ($f in $strict) { Write-Output "  [strict/$($f.kind)] $($f.file): $($f.detail)" }
foreach ($f in $dang)   { Write-Output "  [dangling] $($f.file): $($f.detail)" }
foreach ($f in $selfF)  {
  $where = if ($f.relative) { "use $($f.relative)" } else { "that file is not in this tree" }
  Write-Output "  [self-link] $($f.file):$($f.line): $($f.href) -> $where"
}
if ($integ.Count -gt 0)  { Write-Output "darnlink-gate (staged): integrity failure in a file you're committing."; exit 2 }
if ($strict.Count -gt 0) {
  # The suggestion the bash recipe prints, word for word: it writes only the staged files (and the
  # uuid of their targets) and carries this gate's --exclude/--ignore-block. A bare
  # `darnlink . --robustify --write` rewrites the whole repo under a different policy. The arguments
  # are quoted for PowerShell, where the line is pasted.
  $dlArgsStr = ''
  foreach ($a in $dlArgs) { $dlArgsStr += " '" + ($a -replace "'", "''") + "'" }
  Write-Output "darnlink-gate (staged): un-anchored plain link in a file you're committing."
  Write-Output "  Anchor the files you are committing (and give their targets a uuid):"
  Write-Output "    git -c core.quotePath=false diff --cached --name-only -- '*.md' |"
  Write-Output "      uvx --from $ref darnlink .$dlArgsStr --robustify --create-frontmatter --write --only-from -"
  Write-Output "  It writes the staged files AND creates the missing ``uuid`` in the files they link to --"
  Write-Output "  an anchor needs a uuid at BOTH ends. Nothing else in the repo is touched."
  Write-Output "  (Do NOT run a bare ``darnlink . --robustify --write``: it rewrites the whole repo and"
  Write-Output "   drops this gate's --exclude/--ignore-block, applying a different policy.)"
  exit 3
}
$failStaged = $false
if ($dang.Count -gt 0 -and $dangling -cne 'warn') {
  Write-Output "darnlink-gate (staged): $($dang.Count) link(s) you are adding point at a path that does not exist. Fix the path, or drop the link if the target is gone."
  $failStaged = $true
} elseif ($dang.Count -gt 0) { Write-Output "darnlink-gate (staged): $($dang.Count) dangling link(s) - informational (dangling=warn)." }
if ($selfF.Count -gt 0 -and $selfLinks -cne 'warn') {
  Write-Output "darnlink-gate (staged): $($selfF.Count) link(s) you are adding use an absolute web URL for a file of this repository. Use the relative link shown above."
  $failStaged = $true
} elseif ($selfF.Count -gt 0) { Write-Output "darnlink-gate (staged): $($selfF.Count) self web link(s) - informational (self_links=warn)." }
if ($failStaged) { exit 1 }
Write-Output "darnlink-gate (staged): clean."; exit 0
