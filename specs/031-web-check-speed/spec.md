# Feature Specification: a faster `web-check --online` (one read per destination, in parallel, reused between runs)

**Feature Branch**: `031-web-check-speed`

**Status**: Draft

**Input**: `web-check --online` reads every destination one at a time, over a new connection each. Measured in a
consumer repository (darnlink v0.47.0, 31-Dec-2026): 1848 verified links, about 0.9 s each, 27 minutes of a CI build
whose hard limit is 90. Measured against that forge from another host: a file read through the raw-file endpoint
takes 0.18 s, and an `If-None-Match` revalidation that answers 304 takes just as long (the server does the expensive
work before it compares), while reading the same bytes as a git blob takes 0.03 s. Eight concurrent raw reads are
served about six times faster than one at a time.

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - The gate stops being the slow stage (Priority: P1)

The maintainer runs the same command as before and gets the same findings, in the same order, much sooner.

**Independent Test**: with a fake fetcher, a tree whose links repeat a destination (also with different fragments)
causes one call per distinct destination that answers, whatever `--jobs` is (one that does not answer 200 when
read ahead is asked again), and the findings with `--jobs 8` equal those with
`--jobs 1`.

### User Story 2 - A later run does not download what has not changed (Priority: P1)

CI keeps a directory between builds and passes it as `--cache`. The next run asks the forge only for what moved.

**Independent Test**: two runs against the same repository state with one cache directory: the second one asks for each ref's
tag name, branch head and root listing, and for no subtree and no blob (plus, with `--jobs` above 1, one raw read
per server declared under several names). After a commit that changes one linked
file, the third run asks additionally for the changed directories and that one blob, and reports the new content.

## Requirements *(mandatory)*

- **FR-001** `--jobs N` (default: `DARNLINK_WEB_JOBS`, else 4; `N >= 1`) reads distinct declared-Forgejo
  destinations ahead, concurrently. GitHub destinations stay one at a time: concurrency invites its secondary rate
  limit, whose 403 reads as "cannot look" and does not fail. Classification stays serial and in tree order.
- **FR-001a** Concurrency cannot change a verdict. Only a 200 read ahead is kept; anything else is asked again by
  the serial pass. A server name that does not answer a concurrent read is not marked unreachable for the run.
  After ten reads with no answer (or 5xx), or at the first 429, the rest are left to the serial pass. A name that
  stayed silent while another name answered (whatever it answered) is skipped by the later concurrent reads. A server that limits how
  many requests it accepts is the exception to this requirement: `--jobs` and `--cache` send it more of them.
  The cache stops using a name after three unanswered or rate-limited requests.
- **FR-002** A destination is read once per run, keyed on what is fetched (owner, repo, ref, path, forge, token),
  not on the link text. One that
  did not answer 200 when read ahead is read a second time, by the serial pass (FR-001a).
- **FR-003** `--cache DIR` (default: `DARNLINK_WEB_CACHE`, else off) keeps git objects between runs, for `branch`
  links to declared Forgejo servers, in `DIR/darnlink-web-objects/`. A branch that has a tag of the same name is
  left to the fetcher.
- **FR-004** Nothing is ever reused on age or on the URL alone. Every run asks the forge, with the token, for the
  ref's current commit and root listing. Below that, an object is reused only by its id: its bytes are hashed as
  git hashes them and must match, on the way in and on the way out. A damaged or forged entry is a miss.
- **FR-005** The cache only ever answers "this destination exists and this is its content". Everything else (a path
  that is not there, a symlink, a submodule, a ref the API does not resolve, an error, a token without access) goes
  to the same fetcher as without a cache, so no verdict about a broken or unreadable link changes. A name that
  stops answering the cache's requests is dropped by the cache only, never for the fetcher.
- **FR-006** A link to a folder is answered with its `README.md`, as the fetcher does (feature 011).
- **FR-007** The cache is private to its owner (directory 0700, files 0600), written atomically so concurrent runs
  may share it, and objects not used for 30 days are removed. Nothing else in the directory is touched.
- **FR-008** An unusable cache directory never fails the run: it reads from the forge and says so on stderr.

## Out of scope

GitHub destinations get FR-002 only. `--links-to` and `self-links` make no requests.

Unchanged and worth knowing: when a forge name stops answering a raw-file request of the serial pass after every
retry, the fetcher skips it for the rest of the run; with a single name, later links are then `web_unverifiable`,
which does not fail. FR-001a keeps concurrency out of it.
