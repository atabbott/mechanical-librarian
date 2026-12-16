# SQLite topology

Mechanical Librarian keeps its state in seven SQLite databases under the
`/data` volume. Each database has one owner, its own connections and its own
exact schema. The application database holds all review state; the other six
hold state that must not queue behind it or that can be rebuilt.

| Database | Path | Holds | If it is lost |
| --- | --- | --- | --- |
| Application | `/data/application.sqlite3` | Reports, proposals, review cases, decisions, policy, cover and description work, guarded field effects, preparation work, controls, reviewer access and (in store mode) owner settings and their secrets | Restore a verified database and artifact-store pair, or start clean and regenerate reports |
| Session | `/data/private/review-sessions.sqlite` | Owner session token digests and the failed-login throttle | The owner signs in again |
| Provider recovery | `/data/private/provider-recovery.sqlite` | Provider retry health, recovery jobs and their append-only events | A fresh empty store is created on start; pending recovery jobs, retry backoff and recovery history are lost |
| Provider responses | `/data/private/provider-responses.sqlite` | Provider answers kept for reuse | A fresh empty store is created on start; providers are asked again |
| Reviewer answers | `/data/private/reviewer-answers.sqlite` | Reviewer answers kept for reuse | A fresh empty store is created on start; the reviewer is asked again |
| Cover downloads | `/data/private/cover-downloads.sqlite` | Cover images sources offered, kept for reuse | A fresh empty store is created on start; covers are downloaded again |
| Catalogue | `/data/catalogue.sqlite3` | The current bounded Audiobookshelf catalogue generation | A refresh rebuilds it |

Cover originals and previews live in the artifact store at `/data/artifacts`,
not in SQLite. The application database names them by digest, so the two are
backed up and restored as a pair; see
[Backups and recovery](../operations/backups-and-recovery.md).

The executable schema is
[`schema.py`](../../src/mechanical_librarian/adapters/persistence/schema.py)
for the application database and the opening module of each other store. This
page maps responsibilities; it does not restate column definitions. Why the
tables stay separate is recorded in
[ADR-0057](decisions/0057-sustain-explicit-sqlite-aggregate-topology.md).

## Rules every database follows

- **Absent or exact.** A store accepts only a missing file, which it creates
  with the exact schema, or its exact current schema. An earlier schema, an
  extra object, altered SQL or a failed integrity check refuses before any
  mutation; the provider-response store checks each row's integrity when it
  reads it instead. Nothing is migrated, imported or repaired
  ([ADR-0013](decisions/0013-pre-release-clean-schema.md)), apart from the
  application database's ledger migrations. What open-time admission checks
  is stated once in [Schema admission](security.md#schema-admission).
  The container entry point runs `regenerate-derived` before the server
  opens the application database: it updates plain indexes on derived
  tables in place, regenerates derived state from another build, and
  migrates an earlier ledger format. When it cannot, the server shows the
  waiting page and leaves the database as it was, though an index update
  may already have replaced the restore point; each reason says how to
  recover, as [Upgrades](../operations/upgrades.md#the-waiting-page) lists.
  A database with no ledger record, or a ledger format this build cannot
  convert, instead exits with status 1 and needs a
  [clean rebuild](../operations/upgrades.md#clean-rebuild). The entry point
  also moves a catalogue, recovery or session database of another schema to
  `/data/set-aside/`.
- **Owner-only files.** The application, session, provider-response and
  catalogue databases are created `0600` and must be owned by the runtime
  user. The application and catalogue databases refuse a parent directory
  other users can access. The session, provider-recovery and provider-response
  databases live in `/data/private`, which must be a private directory.
- **Serialised writes.** Every connection has its own serialisation lock, and
  every write starts with `BEGIN IMMEDIATE`, so a writer takes SQLite's write
  lock up front instead of failing part-way through. The application database
  has one root connection plus dependent connections that share its binding
  (see [Opening and file binding](#opening-and-file-binding)); each other
  store has a single connection.
- **No external I/O inside a write.** Network, device and filesystem work
  happens before or after a transaction, never inside one. A slow provider or
  Audiobookshelf call never holds a write lock.
- **Never edit rows.** There is no repair, purge, selective restore or
  pruning command. Editing rows, pointers or schema by hand is refused at the
  next open or produces state the runtime will not trust. Only the
  provider-response store removes rows itself: the oldest answers past its
  ceiling, a row that fails its check, and an answer a re-search replaces.

## Application database

### Connection settings

The root connection and its dependent writers run with:

- `foreign_keys=ON`
- `journal_mode=DELETE` (a rollback journal; WAL is not used)
- `synchronous=FULL`
- `busy_timeout=5000` (milliseconds)

The connection that serves owner requests also holds a 64 MiB page cache
(`cache_size`), so a browse read can reuse the application database's pages
that an earlier read left in it. A page the cache has evicted is read from the
filesystem again, and the catalogue, attached for one read and then detached,
keeps nothing between reads. SQLite discards a connection's cache when
another connection commits, so the cache helps between writes, not during
preparation. SQLite sizes a sort's memory from the same setting, so a sort on
this connection may hold as much again before it spills to `/tmp`. Each
generation has its own such connection: after a Settings change an older
generation keeps its cache until its requests drain and it closes. Every
other connection keeps SQLite's 2 MiB default.

The Activity reader and the shadow preview use their own settings, described
below.

Three Python SQL functions are registered on every connection: `ml_casefold`,
which folds text for search and browse keys,
`ml_cover_consideration_current`, which decides cover currentness inside SQL,
and `ml_value_flags`, which applies the Looks wrong rules to one report. The
report browse-fact trigger calls `ml_casefold` and `ml_value_flags`, so a
connection that has not registered them cannot insert a report.

### Opening and file binding

On Linux the root opener binds the database to one inode before SQLite sees
it:

1. It opens the file with `O_NOFOLLOW`, checks the header records
   rollback-journal mode, and walks the parent chain without following links.
2. It takes an exclusive, non-blocking `flock` on the parent directory, so a
   second root over the same directory refuses.
3. It opens SQLite through a private hard-link alias,
   `.metadata-report-binding-<32 hex>.sqlite`, so renaming or replacing the
   configured path cannot redirect the connection.
4. It refuses a `-journal`, `-wal` or `-shm` sidecar, except during
   [crash recovery](#crash-recovery).
5. It validates the full schema read-only, then marks the binding admitted.

Before each use the binding rechecks that the configured name still resolves
to the same inode and that the parent is still owner-only. Dependent
connections (Activity readers, preparation workers, shadow owners) borrow the
root's binding and its schema admission instead of repeating the database-wide
check. Off Linux there is no alias or parent lock; the root records the inode
it admitted, and dependents check against that.

Shadow-decision preview opens the database read-only and immutable, with
`query_only=ON`, and refuses if the file's identity changes during the read.

### What it holds

Tables fall into six kinds. The kind decides the table's write rule.

| Kind | Write rule | Tables |
| --- | --- | --- |
| Canonical immutable documents | Insert only; triggers refuse `UPDATE` and `DELETE` | `metadata_reports`, `metadata_report_cover_references`, `proposal_sets`, `level_proposal_sets`, `review_cases`, `review_case_level_offers`, `metadata_policy_drafts`, `description_advice_candidates` |
| Append-only audit and decisions | Insert only; triggers refuse `UPDATE` and `DELETE` | `review_case_transitions`, `human_decisions`, `human_decision_events`, `automatic_decisions`, `shadow_decision_outcomes`, `level_decision_notes`, `cover_considerations`, `cover_consideration_events`, `owner_cover_selections`, `automatic_cover_selections`, `owner_authored_descriptions`, `owner_authored_description_questions`, `automatic_description_decisions`, `field_effect_events`, `field_effect_no_changes`, `owner_field_events` |
| Current pointers | Updated in the transaction that publishes or admits their target | `current_metadata_reports`, `current_metadata_report_lineages`, `current_review_case_lineages`, `current_review_packages`, `current_cover_considerations`, `owner_cover_pointers`, `automatic_cover_pointers`, `current_description_advice`, `current_description_decisions`, `review_case_episodes`, `review_case_level_reconciliation` |
| Derived facts | Written only by triggers, in the same statement or transaction as their source | `review_case_field_facts`, `shadow_outcome_field_facts`, `metadata_report_browse_facts`, `metadata_report_browse_authors`, `metadata_report_value_flags`, `proposal_set_browse_facts`, `review_attention_facts` |
| Operational and recovery state | Mutable state machines with their own restart rules | `review_preparation_scans`, `review_preparation_work`, `review_preparation_absences`, `review_preparation_connection_conditions`, `review_preparation_presentation`, `description_preparation_pending`, `description_advice_attempts`, `provider_recovery_outbox`, `metadata_policy_transitions`, `metadata_policy_transition_items`, `metadata_policy_resolutions`, `field_effects`, `field_effect_actions`, `field_effect_cleanups`, `review_preparation_control` |
| Controls, settings and credentials | Singletons or scoped rows changed only by their own command | `metadata_policy_state`, `review_preparation_owner_control`, `automatic_safety_state`, `field_effect_control`, `field_effect_suspensions`, `field_effect_hold_steps`, `field_effect_authorities`, `field_effect_consents`, `owner_field_answers`, `owner_answer_ordinal`, `browse_fact_identity`, `library_visit`, `owner_settings`, `owner_setting_secrets`, `reviewer_access`, `reviewer_access_secrets` |

There is also one view, `review_attention_refresh`, used only to drive
attention-fact maintenance (see [Derived facts](#derived-facts)).

What the main aggregates mean, where the table names alone do not say:

- **Reports and pointers.** A `metadata_reports` row is the evidence authority
  for one observation of one item. `current_metadata_reports` includes the
  file identity, so it detects replacement of the same item's file;
  `current_metadata_report_lineages` omits it and gives one current report per
  target. `metadata_report_cover_references` binds each report's cover sources
  to artifact digests.
- **Proposals, cases and lineage.** A `proposal_sets` row is the evaluated
  consequence of one report under one policy; a `review_cases` row is the
  owner-actionable packet. `current_review_case_lineages` names the live case
  and its latest transition and guards optimistic currentness checks.
  `current_review_packages` is the owner-visible projection for Library and
  Attention, including report-only outcomes that have no case. A case admitted
  again after its work left it gets a `review_case_episodes` row: the owner
  decisions recorded and the writes that landed before it are history to that
  case.
- **Book matching levels.** At a wider level than `identifier`, a
  `level_proposal_sets` row is the level set derived beside its live
  `proposal_sets` row, and `level_decision_notes` holds the would-admit notes
  its decision set leaves for live manual decisions. A
  `review_case_level_offers` row names the manual fields of one case the level
  substitutes, and `review_case_level_reconciliation` the level the case was
  last reconciled at; no row reads as `identifier`. All four are written with
  the case and read by no automatic decision, consent, planning or executor
  path ([metadata report](../operations/metadata-report.md#book-matching-levels-for-other-fields)).
- **Decisions.** `human_decisions` holds owner decisions (accept, keep
  current, reject, an owner-entered value, or withdrawal) with their
  idempotency key and target fingerprint. `automatic_decisions` holds one
  policy decision per case, destination and policy generation; only the
  active generation's decides. `shadow_decision_outcomes` is reviewer
  evidence, never authority.
- **Covers and descriptions.** Each has candidate packets, events or attempts,
  an owner decision and `current_*` pointers per live case. A current cover
  selection pointer is checked by trigger against the authority row it names.
- **Policy.** `metadata_policy_state` selects the active policy and
  generation. `metadata_policy_resolutions` binds a resolved policy to a
  library for one generation; `metadata_policy_transitions` and their items
  run one generation cutover and its per-item settlement.
- **Preparation.** `review_preparation_work` holds a restartable row per item.
  `review_preparation_absences` stages missing items; only a scan without
  discovery failure or stale work tombstones lineages.
  `review_preparation_connection_conditions` pauses only the work of a failed
  connection.
- **Guarded field effects.** `field_effects` holds each write plan and its
  retry state; `field_effect_actions` is its restartable action queue and
  `field_effect_cleanups` its cleanup boundary. `field_effect_no_changes`
  records, as a terminal fact, an automatic candidate equal to the current
  value or an owner's accept of the value the case's latest write holds, so
  it is never re-planned. Authorities, consents, suspensions, the record of
  the owner's answers and the pause control each gate claims independently;
  the record is kept per work. See
  [Backups and recovery](../operations/backups-and-recovery.md#guarded-field-effect-recovery)
  for what restart does with in-flight effects.
- **Provider recovery hand-off.** `provider_recovery_outbox` makes each
  package cutover durable before it is handed to the provider-recovery
  database; it keeps replay and acknowledgement state.
- **The Library visit.** `library_visit` is a singleton of listing positions,
  the last `rowid` of `current_review_packages`, `review_preparation_work` and
  `metadata_reports`, written only by the visit command. A work is new while
  its row lies past them, so those rows keep their place. A package's
  `package_position` is never given out twice
  ([ADR-0103](decisions/0103-keep-the-library-visit-on-the-server.md)).
- **Settings and credentials.** `owner_settings` is a revisioned singleton
  that also holds incomplete first-run setup state.
  `owner_setting_secrets` and `reviewer_access_secrets` hold credentials;
  reads report only whether a value is set. In store mode this makes the
  application database, and every backup of it, secret-bearing.

Foreign keys tie every pointer, fact, event and work row to the canonical rows
it names. `PRAGMA foreign_key_list(<table>)` on a fresh database shows the
exact edges.

### Immutability

Triggers refuse `UPDATE` and `DELETE` on every insert-only table listed
above. Supersession never deletes: a newer report, case or consideration is a
new row, and the pointer moves. No product code writes with `REPLACE`, which
would bypass delete triggers.

### Derived facts

Derived fact tables let Library, Attention and search filter in SQL without
parsing a JSON document per candidate. They are a relational projection of
canonical documents, not a cache and not an alternate authority.

- `review_cases_project_field_facts` and `shadow_outcomes_project_field_facts`
  project per-destination case and outcome facts after insert.
- `metadata_reports_project_browse_facts` projects one browse-fact row per
  report (folded title, format, provider-limited flag and provider match
  state), one row per distinct folded author, and one
  `metadata_report_value_flags` row per Looks wrong finding (destination and
  rule) on the report's title, authors or narrators.
- `proposal_sets_project_browse_facts` records each proposal's resolved
  policy id.
- `review_attention_facts` holds one row per current package, report and field
  whose stored inputs ask for the owner. An after-write trigger on each input
  table inserts into the `review_attention_refresh` view, whose
  `INSTEAD OF INSERT` trigger re-derives exactly the affected rows in the
  writer's statement. A cover row keeps what each read needs to make the live
  currentness check
  ([ADR-0084](decisions/0084-persisted-attention-facts.md)).

`browse_fact_identity` records the Unicode version the facts were folded
under and the Looks wrong rule list the flags were derived by. Its one row is
derived: open refuses any other version of either as another build's derived
partition and names `regenerate-derived`, whether a Python upgrade changed
Unicode data or a build changed the rule list.

Open compares every derived relation with its canonical documents. A partial
write, manual edit or interrupted projection refuses the database rather than
showing stale owner-visible state.

### Compact cover considerations

A stored consideration does not repeat its report. It carries
`report_document_digest`, bound to the immutable report named by `report_id`.
Reads join that report in the same statement and rebuild the byte-identical
document that selection, replay and effect hashes bind. A missing or
mismatched report fails closed.

A report document is at most 2 MiB and an expanded consideration at most
12 MiB. `currentness_document` (at most 4 KiB) is validated at publication
and at open, so currentness checks do not parse the whole packet.
`cover_considerations_currentness` holds it beside the consideration id, so
Attention's live cover check reads the index and never the packet's row.

### Indexes

Primary and unique keys provide most indexes, and open validates those
automatic indexes too. Every named index serves a current query: cover-artifact
lookups, preparation claims and the progress view, case navigation, decision
and policy lookups, the live field-effect queues, and a case's cover
comparisons, their selections and events, and its description candidates, so
opening a work reads only that work's rows.
`review_cases_listing` and `cover_considerations_currentness` cover the narrow
columns Library, Attention, their counts and progress join on, so those reads
never load a wide case or comparison row. The SQLite the image ships keeps the
primary-key index for those joins unless told otherwise, so the joins name
these two with `INDEXED BY`; open refuses a schema that lacks them, so such a
statement never meets a database without its index. The join from a current
package to its case is a `CROSS JOIN`, so a case is always searched from its
package and the append-only case history is never walked.
`field_effects_companion_decision` is a partial expression index using
`json_extract`, so a `field_effects` document that is not well-formed JSON is
refused at write time.

## Transactions

All application persistence goes through one re-entrant transaction scope
([`transactions.py`](../../src/mechanical_librarian/adapters/persistence/transactions.py)):

- An outermost write scope issues `BEGIN IMMEDIATE`. A scope entered inside an
  open transaction uses a `SAVEPOINT`, so a nested call that fails undoes only
  its own work.
- A consistent read uses a deferred `BEGIN`, so one response reads one
  snapshot. Library, Attention, Activity, policy preview and shadow preview
  read this way.
- If rollback or release cannot be proven, the scope revokes the connection
  before releasing its lock, and keeps the lock if revocation also cannot be
  proven. A full disk or an I/O fault makes SQLite end the whole transaction
  itself; a query-only connection held no writes to lose, so it stays open for
  the next read.

These units are atomic:

- **Report publication.** The report, its cover references, both current
  pointers, its browse facts and any package update commit together, after
  rechecking target and media currentness inside the transaction.
- **Admission.** Proposal and case creation recheck the report and pointers
  inside SQLite. The case, its transition, lineage pointer, package and derived
  facts commit together.
- **Package cutover.** Lineage, package and `provider_recovery_outbox` enqueue
  commit together; the outbox is drained after commit.
- **Decisions.** A human decision and its event commit together under one
  idempotency key. Each automatic decision, cover step, description step and
  field-effect state change is its own command transaction.
- **Policy activation.** Draft, state, resolutions, transition and items
  commit together; item settlement is restartable.
- **Attention facts.** Recomputed inside the statement that changed their
  inputs.

## Concurrency

### Admission

One local-operation admission coordinator serves each application-database
root ([ADR-0077](decisions/0077-owned-responsive-review-reads.md)). Every
application connection except the Activity reader acquires admission before
its connection lock. Foreground requests run in finite cohorts; a cohort yields
to the oldest background waiter before the next starts. Worker startup,
recovery and scheduling are classified as background. Classification itself
holds no permit, so it can span external work; no network or device operation
holds admission.

Generation shutdown refuses new reads, waits for accepted and queued reads,
then closes the generation's own connections before the root. Only final root
shutdown closes the shared coordinator. A drain timeout keeps the reader and
its dependencies open for a later stop rather than closing them under a read.

### Shared connections

A connection shared across threads runs every statement under that
connection's serialization lock. This is required, not defensive: CPython
holds SQLite's connection mutex while it retakes the GIL to call a registered
SQL function, while binding a parameter takes that mutex with the GIL held.
Two threads using one connection at once can therefore deadlock the process.
Any statement run on a shared connection without its lock reintroduces that
hang. After changing how a shared connection is used, run:

```text
.venv/bin/python -m pytest tests/integration/test_shared_connection_serialization.py
```

### Activity reads

Activity uses its own query-only connection (`query_only=ON` is verified),
with a 150 ms busy timeout and its own admission coordinator, so a Library
operation cannot queue an Activity read behind itself. Once a regeneration
removes the derived rows a ledger row was made against, Activity reads that
row through its display copies
([ADR-0108](decisions/0108-ledger-and-derived-state.md)).

Activity reads a root-owned serialized fact store of at most 64 MiB
([ADR-0082](decisions/0082-runtime-activity-facts.md)). It never grants
authority and never feeds a write path. Its rules:

- A new reader generation witnesses every source row once. After that, the
  store is reused only while the database revision, file identity and store
  version are unchanged; a change refreshes only the affected candidates, as
  follows.
- Mutable source tables are re-witnessed in full. Insert-only tables (those
  whose triggers refuse update and delete) record `max(rowid)` and `count(*)`;
  a refresh streams only rows above that mark. A lower mark, a reused key or an
  unexplained count re-witnesses the whole table.
- Every refresh, and every Activity read whose revision is unchanged,
  re-verifies the next 256 insert-only rows in a rolling sweep, so an in-place
  edit that keeps mark and count is still found.
- One refresh projects at most 512 affected candidates. A snapshot with
  pending candidates is never served. A read that leaves candidates pending
  ends its read transaction, projects them in further bounded read
  transactions, and retries; the third attempt serves the canonical query
  instead. A waiting writer can commit between steps.
- A background projector runs the same bounded steps between requests. Each
  step is one read transaction under the reader's own admission, never the
  root's, and runs only when no request holds the reader. It waits for
  nothing, so a request, a stop or a writer waits at most for the step in
  progress. It takes no step until its generation is admitted, after Book
  matching alignment commits, because its first step's full witness is not
  bounded and could otherwise hold the database past alignment's busy
  timeout (#2122).
- Overflow or schema drift falls back to the canonical query path. It ranks,
  counts and orders short keys only, then reads full rows for one page, or for
  64 keys at a time in a search, so no sort of the whole history carries its
  documents into the container's 64 MiB of temporary space.

The trigger classification it relies on is read from the live schema with
`pragma_table_list`, which needs SQLite 3.37 or later.

Activity also keeps its last prepared counts and the permission check's plan
examples (a read of at most 100 rows) on that connection and serves them only
while the revision and file identity are unchanged. A refusal is never kept;
it is read again every time.

The write plan file has a third query-only reader of its own, beside the
history and permission readers, so a download never waits for, or holds up,
either of them. The store keeps a rollback journal, so an open read
transaction refuses every other connection's commit; a download can last
minutes and its browser can stall. The export reader therefore reads in
bounded deferred transactions and holds none while bytes are sent. One short
transaction reads the total and the ordered list of changes, at most 20,000.
Each chunk of rows is then read in a transaction of its own, of at most 100
rows and about a quarter of a second of work, which checks that each listed
change is still prepared and ends before the chunk is sent. A commit waits at most
for the read in progress, the list or one chunk. A busy begin is retried for up to 30 seconds, far
longer than a request's read, and holds no lock meanwhile, so a writer that
keeps committing delays the next chunk and does not fail the file. The file is therefore not one snapshot: a change that stopped being
prepared after the list was read is left out and counted, and one prepared
later is absent. A fault, a browser that goes away or a closing application
ends the file at the next chunk. A download nobody is reading is stopped
after a minute, and the page then says the file was not downloaded; a second
download waits for the first to end. Besides the process's shared document
store, keyed by exact text (#1231, #2115), parsed documents are reused only
inside one such transaction, in bounded caches cleared when it ends (#1336).

### Library and Attention

Library and Attention read membership, counts and row facts in one short
deferred transaction, so a page's rows and totals come from one filtered
relation. Visible rows are projected after that transaction ends, still
inside admission.

Library progress, the counts behind Activity's Library progress card, reads
two grouped statements in one such transaction: works per library over the
Library page's own candidate relation, and fields needing the owner per
library over Attention's own count. Nothing it answers is stored.

Browse documents and cover currentness are reused only for the exact bytes
they were validated from; the limits are in
[Read caches](security.md#read-caches).

### Other stores

The session, provider-recovery, provider-response and catalogue databases each
have their own connection and lock and never wait on the application database. Their
admission is independent; a recovery call that enters the application
repository uses the application coordinator.

## Durability and recovery

### Journal and sync

Application, session and provider-response databases use a rollback journal
(`DELETE` mode) with `synchronous=FULL`. A committed transaction is on disk before commit returns.
The catalogue uses WAL. No other store uses WAL, and the application opener
refuses `-wal` and `-shm` files.

### Crash recovery

A crash mid-write leaves a rollback journal beside the private alias. The
container's root open runs explicit crash recovery under the exclusive parent
lock:

1. It inventories the directory. Any unrecognised alias, more than one
   journal, a journal whose alias is missing, or a file that is not a `0600`
   regular file owned by the runtime refuses.
2. It validates the journal's segment geometry and checksums without letting
   SQLite touch the source. It admits the states a write killed before its
   journal sync leaves: an empty journal, an unsynced (zeroed) header, and one
   record torn at a write boundary at the end of an unsynced segment
   ([ADR-0078 Amendment 1](decisions/0078-preparation-claim-and-crash-recovery.md#amendment-1-admit-what-a-killed-write-leaves-before-its-journal-sync-2026-11-26)).
3. It copies the database and journal into an owner-only scratch directory,
   verifies the copies by digest, lets SQLite roll the copy back, and runs full
   read-only schema validation on the result.
4. Only then does it let SQLite roll back the real file through the retained
   alias, and removes the scratch directory and stale aliases. An empty
   journal, or one whose first header was never synced, is one SQLite neither
   replays nor removes; recovery removes it once its bytes are confirmed
   unchanged.

Under `regenerate-derived` and a start's upgrade, step 3 validates the ledger
alone, so a killed server's journal is rolled back even when the derived state
is another build's: SQLite's own rollback, leaving the last committed database
if the start then waits. Recovery ignores `regeneration-backup`.

Scratch copies left by an interrupted recovery are cleaned up first.
Anything unknown or malformed refuses with
"database recovery state is unsupported"; it is never repaired.

The session database admits its own rollback journal on open, so an
interrupted sign-in rolls back on the next start.

### Restart

Restart reopens each store under the same exact-schema rules. Preparation
claims are requeued, with a third crashed attempt becoming a bounded failure
([ADR-0078](decisions/0078-preparation-claim-and-crash-recovery.md)). Field
effects stranded before a request was sent return to `retryable`. Undelivered
outbox rows are drained again. Policy transition items resume settlement.

### Backups

Back up the application database and the artifact store together while the
container is stopped; see
[Backups and recovery](../operations/backups-and-recovery.md).

## Session database

`/data/private/review-sessions.sqlite` holds two tables
([ADR-0060](decisions/0060-dedicated-review-session-database.md)):

- `review_sessions`: session and CSRF token digests, expiry and revocation.
  No password or token is stored.
- `review_login_failures`: failed-login timestamps keyed only by a
  verifier-bound HMAC of the client, never an address.

Every session operation touches both tables, so they form one aggregate in
one database. It is separate from the application database so owner sign-in
never waits behind a scan's write transaction. Settings are `DELETE` journal,
`synchronous=FULL` and a 5,000 ms busy timeout. A corrupt or foreign file
stops startup without being changed; removing it signs every browser out and
forgets at most five minutes of throttle history (see
[Backups and recovery](../operations/backups-and-recovery.md)).

## Provider-recovery database

`/data/private/provider-recovery.sqlite` holds four `STRICT` tables:

- `provider_recovery_members`: each connection, adapter and scope that can be
  recovered.
- `provider_recovery_health`: per-scope retry state (`waiting`, `dormant`,
  `checking`, `fanout`, `recovered`, `exhausted`), attempt count and claim.
- `provider_recovery_jobs`: per-item recovery jobs with dispatch rank and
  lease.
- `provider_recovery_events`: append-only history; triggers refuse update and
  delete.

Foreign keys are on and writes use `BEGIN IMMEDIATE` under the store's lock. A
claim's rollback snapshot is kept only in process; durable history is the
source of truth after restart. Maintainer commands that only read it open it
read-only. The throttling read behind the masthead walks each waiting scope's
current episode of events, for its reason and for when its wait began, so it
grows with how long a source has been waiting and with how many reports met a
daily quota during the wait. How recovery runs is in
[Provider recovery](../operations/provider-recovery.md).

## Provider-response database

`/data/private/provider-responses.sqlite` holds one `STRICT`, `WITHOUT ROWID`
table, `provider_responses`, keyed by adapter kind and the SHA-256 of a
request's method, URL, sorted query, body and adapter revision
([ADR-0101](decisions/0101-reuse-stored-provider-answers.md)). Each row is one
success body a clean observation accepted, compressed, with its SHA-256,
length and the time of that observation's first request in microseconds; no
request text, header or credential.

- Open checks the file, header and exact schema but runs no integrity check,
  which would read every payload. A read measures the stored value before
  fetching it, inflates it within the row's stated length and compares
  its digest; a row that fails any of these is deleted and is a miss.
- A clean observation's answers are written in one `BEGIN IMMEDIATE`
  transaction that replaces the answer held for the same request unless that
  one was fetched later, then removes the answers fetched longest ago until
  the stored bytes are under 2 GiB. A
  covering index on fetch time and size serves that without reading payloads.
  A hit that is read writes nothing; one the decoder or adapter refuses is
  removed.
- The busy timeout is 1,000 ms. A store that cannot be opened or used leaves
  every request live, with one value-free event; it never stops startup or a
  preparation. A refused file is not changed.

Several processes may share it. Two Settings generations, or the server and
a recovery command, can hold it at once.

## Reviewer-answer database

`/data/private/reviewer-answers.sqlite` holds one `STRICT`, `WITHOUT ROWID`
table, `reviewer_answers`, keyed by the reviewer task (`description_rewrite`,
`cover_observation` or `cover_taste_judge`) and the SHA-256 of that task's
question, engine, model and reviewer profile
([ADR-0112](decisions/0112-keep-the-reviewers-answers.md)). Each row is one
answer that passed admission, compressed, with its SHA-256, length and the
time it was kept in microseconds; no request text, header or credential.

- It opens like the provider-response database: exact schema, no integrity
  check, delete journal and full synchronous writes. A read measures the
  stored value, inflates it within its stated length and compares its digest;
  a row that fails is deleted and is a miss. A kept answer is then admitted
  exactly as a live reply, and one that fails is deleted and asked again.
- An answer is at most 64 KiB. Each is written in one `BEGIN IMMEDIATE`
  transaction that never replaces a later one, then removes the answers kept
  longest ago until the stored bytes are under 512 MiB, through a covering
  index on time and size. A hit writes nothing.
- The busy timeout is 1,000 ms. A store that cannot be opened or used leaves
  every request sent, with one value-free event; it never stops startup or a
  preparation. A refused file is not changed.

## Cover-download database

`/data/private/cover-downloads.sqlite` holds two `STRICT` tables
([ADR-0113](decisions/0113-keep-downloaded-covers.md)): `cover_downloads`,
keyed by the SHA-256 of a cover's address as requested and its redirect route,
with the media type, Open Library's final host family, fetch time and content
digest; and `cover_download_contents`, each picture's bytes once by SHA-256.

- It opens like the other two. A read refuses a value over 8 MiB unread and
  checks length, digest, media type and host; a row that fails is deleted. A
  hit writes nothing.
- Past 8 GiB, the downloads fetched longest ago are removed through an age
  index, then pictures no address names; a covering index serves the size
  sum. The file never shrinks.

## Catalogue database

`/data/catalogue.sqlite3` holds the catalogue schema
([current versions](../reference/compatibility.md#current-versions)): a schema
marker, numbered generations with at most one current, and up to 10,000
entries per generation. Opening the catalogue and reading it wait up to 5
seconds for another connection's lock. A refresh takes the write lock with a
zero busy timeout, so a second concurrent refresh returns busy instead of
waiting. A new generation is published in one transaction, and the previous
one stays readable until then.

The first time preparation opens a catalogue file in a process, and again
after the file changes, it validates the file in full: a read-only pass with
CHECK constraints, then the integrity and foreign-key checks. Later opens of
the unchanged file compare only the exact schema and its version. A file
counts as changed when its device, inode or change time differs, or when its
write-ahead log holds frames whose device, inode, size or times differ, since
a commit reaches the log before it is checkpointed into the file. The
catalogue is regenerable and need not be backed up.
See [Current book catalogue](../operations/catalogue.md).

## Changing the topology

Every apparent duplication in the application database has a current consumer
and a distinct authority, key, lifecycle or restart rule
([ADR-0057](decisions/0057-sustain-explicit-sqlite-aggregate-topology.md)). A
proposal to merge or remove tables must name the tables removed, the single
transaction that keeps results equal, and how rollback, restart, stale
currentness, idempotency, audit retention and exact-schema rejection still
hold. A schema change to derived state only is a derived regeneration; a
ledger change is a ledger migration, or a clean rebuild when it cannot keep
its meaning ([ADR-0108](decisions/0108-ledger-and-derived-state.md)).

To see which tables a bounded set of public tests writes, run:

```text
.venv/bin/python scripts/audit_sqlite_row_deltas.py
```

It reports committed row-count deltas per table against a fresh schema. It
cannot see update-only changes or rolled-back work.

### Ledger and derived state

[ADR-0108](decisions/0108-ledger-and-derived-state.md) records this split.

- The application database keeps one file in two partitions. The **ledger**
  holds owner authority and its audit, safety budgets and paid artefacts
  that cannot be rebuilt: settings and secrets, policy, controls, consents,
  suspensions, owner decisions, owner cover and description choices, write
  plans and their events, taste profiles, retained originals and owner links.
  Everything else is **derived** and rebuilt by preparation. `LEDGER_TABLES`
  in `schema.py` lists the ledger, and a test pins every other table as
  derived.
- No ledger row references a derived row by foreign key; it keeps derived ids
  as plain provenance and copies the values its readers need, keyed by
  connection, library and item. Open checks ledger rows from ledger tables
  alone, and the copies [Schema admission](security.md#schema-admission) lists
  against their derived rows while those exist; a live write plan still needs
  its own. A test deletes every derived row and reopens.
- One ledger row per field records the owner's latest answer
  (`owner_field_answers`, ordered by `owner_answer_ordinal`, with the
  append-only `owner_field_events` for Resume). It decides every automatic
  path and Resume, and open recomputes it from the owner's decisions and
  refuses a store whose record differs. `carry_outcomes` keeps one row per
  answer, case and episode for the question check, which carries the answer
  to a later case asking the same question or leaves the field to be asked
  again; since ledger format 4 a cover's row too, checked when its first
  comparison after a regeneration is recorded.
- `ledger_meta` records the ledger format version (`LEDGER_FORMAT_VERSION`),
  the derived version (`DERIVED_VERSION`) and schema digest, and the derived
  epoch, which proposal identity binds so no case id recurs across a
  regeneration. `derived_regenerations` is the append-only audit of each run,
  `regeneration_set_aside` (ledger format 5) lists by key what each run set
  aside, and `regeneration_notice_dismissals` records one dismissal of each
  run's notice.
- The server's open reads `ledger_meta` first. Derived state from another
  build refuses and names the offline `regenerate-derived` command, and an
  earlier ledger format this build's migrations reach also names it, and so
  does a database whose only difference is its plain indexes on derived
  tables; a later ledger format refuses and says a newer build upgraded the
  database; a missing record or any other ledger format refuses as needing a
  clean rebuild; any other extra or altered object refuses as before. The
  server's open never drops, creates, regenerates or migrates; the container
  entry point runs `regenerate-derived --retire-pending` before it.
- `regenerate-derived` opens the file through the server's binding, so it
  refuses while a server holds it, and validates the ledger alone. It keeps a
  verified copy in `regeneration-backup/`, deleted after 30 days, then in one
  `BEGIN EXCLUSIVE`
  transaction drops every object outside the ledger, revokes every current
  authority, advances the epoch, recreates the
  derived objects and their seed rows, appends its audit row and runs the
  open's full validation over the result. For an earlier ledger, admission
  checks it at its own format and proves the migrated ledger on its scratch
  copy, and the transaction runs each exact-predecessor step in
  `ledger_migrations.py` straight after the drop. A step that changes an owner
  decision, its order, the record or its events, or makes authority current,
  stops the run and leaves the file as it was. The owner's steps are in
  [Upgrades](../operations/upgrades.md#upgrading).
- When only plain indexes on derived tables differ, `regenerate-derived`,
  or the container entry point when it starts, keeps the same verified copy, then in one `BEGIN EXCLUSIVE` transaction,
  sorting in temporary files, drops the stored plain indexes of each affected
  table, creates the build's in creation order and runs the open's full
  validation. It writes no ledger row, keeps the epoch and every table row,
  and appends no audit row. A copy of an earlier epoch is kept until the
  update or the regeneration commits. A full volume or temporary area rolls it back and
  the run goes on as a regeneration, on start too
  ([ADR-0108](decisions/0108-ledger-and-derived-state.md#amendment-plain-indexes-updated-in-place-2149)).
