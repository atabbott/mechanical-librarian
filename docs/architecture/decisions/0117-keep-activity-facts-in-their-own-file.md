# ADR-0117: Keep Activity facts in their own file

- Status: accepted (2026-12-24, the owner's own answer)
- Date: 2026-12-24
- Owners: project maintainers
- Issues: #2108
- Amends: ADR-0082 (the in-memory store, its 64 MiB bound, the full witness
  in one read for each new borrower, and the rejection of a persistent
  projection)
- Supersedes: none
- Superseded by: none
- Amended by: [the sweep runs between requests](#amendment-the-sweep-runs-between-requests-3069)
  (accepted 2026-12-31, the owner's own answer)

## Context

Activity search is fast only while ADR-0082's in-memory fact store fits its
64 MiB content bound. A grown history outgrows it: the store is built at each
start, then dropped until the next restart, and every search after that
renders every event again.

Measured on 24 Dec 2026 on a synthetic library built through the real
application (1,500 works, 21,287 Activity events, 71,056 witnessed source
rows; the issue's profile library has 1,542 works and 23,087 events):

| | Today | Facts in a file (prototype) |
|---|---|---|
| Search | 6.8-14.2 s once the store is dropped | 9-28 ms |
| Page | 0.39-0.69 s once the store is dropped | 5-6 ms |
| Work at each start | 42 s, then dropped; 98 s to build the whole store with no bound | 2.9-3.8 s check of every source row, 5.5 s from a cold disk |
| Longest read of the application database for it | 13.3 s (the first full witness) | 0.14-0.39 s |
| Memory | 142 MiB kept after the store is dropped; 206 MiB held by a whole store, which counts 80 MiB against its bound | 7.7 MiB at most, while the check runs |
| Disk | none | 155 MiB, unoptimised |

The prototype's totals, pages and event bytes equalled the in-memory store's
for all 16 queries tried: pages, filters, an out-of-range page, and searches
of one, two and many characters. On the owner's library the dropped store left
searches at 31-38 s (#2108).

The bound also counts the wrong thing. It counted 80 MiB of content while
Python held 206 MiB for it, so a store that fits still costs two to three times
its bound. And the first full witness is one read transaction longer than the
writer's 5 s busy timeout, so after admission it can still make preparation's
recovery stop on a busy error (#2122).

## Decision

1. **A separate file.** Activity's facts live in
   `/data/private/activity-facts.sqlite`, a SQLite file of its own beside
   the private stores. It holds, for every Activity event, the rendered event
   and its SHA-256, the search text and the ordering key; for every witnessed
   source row, its key and the SHA-256 of its witness; the dependency edges
   and candidate bindings that witness carries; each append-only table's mark;
   and the candidates still pending. The sweep's position is kept in memory
   and restarts with each reader generation, which checks every row anyway.
   A header names the file's format, the build that wrote it and the ledger
   state of the application database it was made from: its ledger format,
   derived epoch and version, and schema digest.
2. **Never authority.** A fact is served only while every witness it was
   rendered from matches the application database read in the reader's own
   snapshot, under ADR-0082's rules, which are unchanged: marks for the
   append-only tables, a change number on the tables that change in place,
   so a commit re-reads only the rows it changed, the rolling sweep, at most
   512 candidates projected per read, pending facts never served, and the
   background projector. What changes is where that state lives. The
   file feeds no write path and grants nothing.
3. **Checked when used.** Each rendered event is checked against its digest
   when it is read. The rolling sweep also renders a bounded slice of stored
   events again and compares them, so an event changed in the file outside
   the product is found within one lap, as an out-of-band change to the
   application database is today.
4. **Start-up.** A new reader generation checks every stored witness against
   its source row before the file serves, in read transactions of at most
   2,048 rows each, and renders again only the events whose witnesses
   differ. This replaces ADR-0082's full witness in one read for each new
   borrower. At each changed revision only the rows stamped since the last
   read are read again.
5. **Discarded, never repaired.** A file that is missing, damaged, of
   another format or schema, written by another build, or made from a
   database whose ledger state differs is deleted and rebuilt in the
   background from the application database. A file from another database
   with the same ledger state is kept, and the start-up check replaces every
   row that differs before it serves. A rebuild uses the same bounded reads and needs no library
   re-read and no AI request. Until the file serves, Activity answers from
   the canonical query path, exactly as today.
6. **Failure.** A full disk, a failed write or any SQLite error on the file
   leaves Activity on the canonical path and stops neither startup,
   preparation nor an owner's write. The file has its own connection and
   lock, so its writes never take the application database's write lock.
7. **No memory bound.** The in-memory snapshot and its 64 MiB bound are
   removed, not kept as a second path. A step holds only what it reads or
   writes.
8. **Search unchanged.** Matching stays an exact, case-insensitive substring
   over the same search text, now in SQL over a narrow table. No full-text
   index: a prototype trigram index brought typical words under 1 ms but
   still needed the scan for searches under three characters, for 22 MiB more
   disk (#2108).
9. **Privacy.** The file holds what Activity shows: titles, values and
   descriptions from the owner's library, all already in the application
   database. It is created owner-only (`0600`) in the private directory,
   read by no report, diagnostic or support bundle, and needs no backup: a
   restored copy is checked like any other, or discarded.
   It is not one of the files a clean rebuild may carry.
10. **Upgrades.** The application database's ledger format does not change,
    so this needs no clean rebuild and fits a patch under ADR-0116. The change
    number (decision 2) is derived state: its one `DERIVED_VERSION` step is a
    derived regeneration, which the container's start runs on its own.
    Today's store is only in memory, so there is nothing to carry over: the
    first start of the new build finds no file and writes one in the
    background while Activity answers as it does today. Every later upgrade
    works the same way: a build whose header does not match, including one
    that changes how Activity words an event or the file's own tables,
    discards the file and writes a new one. No upgrade of this file ever
    needs a clean rebuild, a migration or the owner.

## Consequences

### Positive

- Search, counts and pages stay fast at every library size; no size switches
  fast search off.
- A restart with a current file renders no unchanged event again.
- No read of the application database for Activity facts outlasts the
  writer's busy timeout, which removes the remaining overlap with
  preparation's start-up recovery (#2122).
- About 140-200 MiB less resident memory on a grown history.

### Negative

- Disk: about 155 MiB on the synthetic library before the build's
  optimisation, roughly the size of the history it renders.
- A second copy of the owner's library text at rest, in the private
  directory.
- Each start still reads every witnessed source row once, 3-6 s on the
  synthetic library, though in short reads and in the background.
- The first start after an upgrade, or after the file is lost, builds the
  file in the background, which costs what building today's store costs. A
  cold disk makes a page or search 0.2-0.6 s until the file is cached.
- A change made outside the product to a table that changes in place is
  found by the rolling sweep within one lap, not at the next commit.

### Neutral or deferred

- The witness rules of ADR-0082 and its amendments stand. Its statements that
  the store is in memory, bounded at 64 MiB, and witnessed in full in one read
  by each new borrower, that a changed revision re-witnesses the mutable
  tables whole, and that there is no persistent projection, are replaced by
  this record.
- #2249's guard on the canonical path stays as the fallback.

## Alternatives considered

### A derived table in the application database

Each change to how Activity words an event would need a `DERIVED_VERSION`
step, so a regeneration and a full re-read, and its writes would compete with
preparation for the one write lock.

### Fitting the store inside its bound, or declining it early

Either would keep search at 31-38 s on a library that outgrows the bound.

### A trigram full-text index

Faster for words of three or more characters, but the scan is still needed
for shorter searches, and it costs more disk and upkeep for no change in the
worst case.

## Validation

- The Activity equivalence, witness, catch-up, reprojection and background
  projection tests run against the file: totals, filters, counts, order and
  pages equal the canonical projection after each kind of source change
  ADR-0082 covers.
- Marker reads give the same witnesses, facts, marks and pages as whole
  reads after each kind of change, and each untrusted stamp falls back to a
  whole read.
- New tests for a missing, truncated, tampered, older-format and foreign
  file, a full disk, a failed write, and a crash between an application
  commit and the file's update: none changes a result or stops startup.
- On the synthetic history above, through the API: an Activity page and a
  search each answer within 250 ms at the 90th percentile once the file is
  current; a restart renders no unchanged event; memory, start-up work and
  re-read time against the predecessor, in the pull request.

## Amendment: the sweep runs between requests (#3069)

While the background projector runs, a read of an unchanged revision does not
advance ADR-0082's rolling sweep. It records that it owes one slice, 256 source
rows and 16 events, and answers. The projector takes owed slices once the facts
are current and no request holds the reader. Each step renders events for about
0.1 seconds, at least one, in its own read transaction. When no projector runs,
a read takes its own slice.

The bound still counts reads, but a slice is taken after its read, so a fact
changed outside the product can be shown until the projector has caught up. A
read still serves a fact only while revision, file identity and version match,
and still checks its digest.
