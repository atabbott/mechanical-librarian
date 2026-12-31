# SQLite topology

Mechanical Librarian keeps its state in nine SQLite databases under the
`/data` volume. Each database has one owner, its own connections and its own
exact schema. The application database holds all review state; the other eight
hold state that must not queue behind it or that can be rebuilt.

| Database | Path | Holds | If it is lost |
| --- | --- | --- | --- |
| Application | `/data/application.sqlite3` | Reports, proposals, review cases, decisions, policy, cover and description work, guarded field effects, preparation work, controls, reviewer access and (in store mode) owner settings and their secrets | Restore a verified database and artifact-store pair, or start clean and regenerate reports |
| Session | `/data/private/review-sessions.sqlite` | Owner session token digests and the failed-login throttle | The owner signs in again |
| Provider recovery | `/data/private/provider-recovery.sqlite` | Provider retry health, recovery jobs and their append-only events | A fresh empty store is created on start; pending recovery jobs, retry backoff and recovery history are lost |
| Provider responses | `/data/private/provider-responses.sqlite` | Provider answers kept for reuse | A fresh empty store is created on start; providers are asked again |
| Reviewer answers | `/data/private/reviewer-answers.sqlite` | Reviewer answers kept for reuse | A fresh empty store is created on start; the reviewer is asked again |
| Cover downloads | `/data/private/cover-downloads.sqlite` | Cover images sources offered, kept for reuse | A fresh empty store is created on start; covers are downloaded again |
| Activity facts | `/data/private/activity-facts.sqlite` | Activity's rendered events and the witnesses they were rendered from | Rebuilt in the background; Activity answers from the canonical path until it is |
| Mount census | `/data/private/mount-census.sqlite` | Book files on each mount, those Audiobookshelf has not added, and size-tied hashes | Each mount is walked again |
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

- **Absent or exact.** A store accepts only a missing file (or, for provider
  recovery, the mount census and the kept-answer stores, meaning provider
  responses, reviewer answers and cover downloads, an empty one), which it
  creates with the exact schema, or its exact current schema. An earlier
  schema, an extra object, altered SQL or a failed integrity check refuses
  before any mutation; kept-answer stores check each row when read instead.
  Nothing is migrated, imported or repaired
  ([ADR-0013](decisions/0013-pre-release-clean-schema.md)), apart from the
  application database's ledger migrations; the Activity-facts file is
  discarded and made again instead. Open-time admission is stated in [Schema
  admission](security.md#schema-admission). The container entry point runs
  `regenerate-derived` before the server opens the application database: it
  updates plain indexes on derived tables in place, regenerates derived state
  from another build, and migrates an earlier ledger format. When an upgrade
  cannot go ahead, the server shows the waiting page and leaves the database as
  it was, though an index update may already have replaced the restore point;
  each reason says how to recover, as
  [Upgrades](../operations/upgrades.md#the-waiting-page) lists. Three cases
  instead exit with status 1: a database with no ledger record or a ledger
  format this build cannot convert, which needs a [clean
  rebuild](../operations/upgrades.md#clean-rebuild), and one whose ledger
  tables, indexes or triggers are altered or missing ([what is
  refused](../operations/upgrades.md#what-is-refused)). When the server's open
  refuses this build's own derived state and the command's checks accept the
  database, the entry point regenerates that state too, [once per
  build](../operations/upgrades.md#working-data-the-server-refuses). The entry
  point also moves every other database of another schema to
  `/data/set-aside/`.
- **Owner-only files.** Every database is created `0600`, and all but the
  application database must be owned by the runtime user. The application and
  catalogue databases refuse a parent directory other users can access. The
  others live in `/data/private`, which must be a private directory.
- **Serialised writes.** Every connection has its own serialisation lock, and
  every write starts with `BEGIN IMMEDIATE`, so a writer takes SQLite's write
  lock up front instead of failing part-way through. The application database
  has one root connection plus dependent connections that share its binding
  (see [Opening and file binding](#opening-and-file-binding)); other stores may
  have several independent connections.
- **No external I/O inside a write.** Network, device and filesystem work
  happens before or after a transaction, never inside one.
- **Never edit rows.** There is no repair, purge, selective restore or pruning
  command. Editing rows, pointers or schema by hand is refused at the next open
  or produces state the runtime will not trust. The product removes some rows
  itself: kept-answer stores, the oldest past the ceiling, rows refused or
  replaced, and a provider answer a clean re-search no longer supports; the
  mount census, earlier walks; the
  session store, ended sessions and login failures; the
  catalogue, earlier generations; provider recovery, superseded jobs; the
  application database, rows of its mutable and derived tables.

## Application database

### Connection settings

The root connection and its dependent writers run with:

- `foreign_keys=ON`
- `journal_mode=DELETE` (a rollback journal; WAL is not used)
- `synchronous=EXTRA`
- `busy_timeout=5000` (milliseconds)

The connection that serves owner requests holds a 64 MiB page cache
(`cache_size`), so a browse read reuses pages an earlier read left;
the catalogue, attached for one read, keeps nothing. SQLite discards the cache
when another connection commits, so it helps between writes, not during
preparation, and sizes a sort's memory from the same setting, so a sort may
hold as much again before it spills to `/tmp`. Each generation has its own
until its requests drain. `regenerate-derived` and a start's upgrade hold
64 MiB too. Others keep SQLite's 2 MiB default.

A sort is not the only use of `/tmp`. In a large library every Covers list
read, in any of its views, builds its list of works there and frees it when it
ends. The space grows with the number of works and with how many of them have
a listed switch: about 3 MiB at 10,000 works with no cover writes, 7 MiB with
a cover write for each, and 61 MiB at 50,000 works with one for each, against
the 64 MiB `/tmp` in `compose.yaml`. A read that finds `/tmp` full is refused.

The repository's connection registers these Python SQL functions:

- `ml_casefold` folds the case, spacing, Unicode form and accents of search and
  browse keys (`search_fold`), so titles sort by their base letters.
- `ml_value_flags` applies the Looks wrong rules to one report.
- `ml_name_form_key` and `ml_name_form_digest` key a name form.
- `ml_pin_fingerprint` fingerprints a field's stored result, which a pin is
  compared with.
- `ml_offer_rule` names the rule, if any, that offers a case's field without
  asking.
- `ml_cover_consideration_current` decides cover currentness.
- `ml_description_automatic_application` gives the Automatic description
  advice setting that stands until owner settings are saved.

A report insert calls the first four, the attention refresh trigger the pin
fingerprint and the case field-fact trigger the offer rule, so a connection
without them cannot make those writes.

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

Tables fall into six kinds, each with a write rule.

| Kind | Write rule | Tables |
| --- | --- | --- |
| Canonical immutable documents | Insert only; triggers refuse `UPDATE` and `DELETE` | `metadata_reports`, `metadata_report_cover_references`, `proposal_sets`, `level_proposal_sets`, `review_cases`, `review_case_level_offers`, `metadata_policy_drafts`, `description_advice_candidates`, `cover_taste_profile_versions`, `cover_taste_verdicts` |
| Append-only audit and decisions | Insert only; triggers refuse `UPDATE` and `DELETE` | `review_case_transitions`, `human_decisions`, `human_decision_events`, `automatic_decisions`, `shadow_decision_outcomes`, `level_decision_notes`, `cover_considerations`, `cover_consideration_events`, `owner_cover_selections`, `automatic_cover_selections`, `owner_authored_descriptions`, `owner_authored_description_questions`, `automatic_description_decisions`, `field_effect_events`, `field_effect_no_changes`, `owner_field_events`, `owner_library_edits`, `owner_links`, `genre_list_changes`, `genre_answer_applications`, `genre_answer_application_works`, `identifier_imports`, `identifier_import_events`, `retained_cover_bindings`, `retained_cover_listings`, `derived_regenerations`, `regeneration_set_aside`, `regeneration_notice_dismissals` |
| Current pointers | Updated in the transaction that publishes or admits their target | `current_metadata_reports`, `current_metadata_report_lineages`, `current_review_case_lineages`, `current_review_packages`, `current_cover_considerations`, `owner_cover_pointers`, `automatic_cover_pointers`, `current_description_advice`, `current_description_decisions`, `review_case_episodes`, `review_case_level_reconciliation` |
| Derived facts | Written by triggers in their source's statement; `review_case_field_facts` is also [re-derived](#derived-facts), and publishing a set writes `proposal_set_genre_lists` | `change_numbers`, `review_case_field_facts`, `shadow_outcome_field_facts`, `metadata_report_browse_facts`, `metadata_report_browse_authors`, `metadata_report_value_flags`, `metadata_report_name_forms`, `metadata_report_media_health`, `metadata_report_genre_names`, `proposal_set_browse_facts`, `proposal_set_genre_lists`, `review_attention_facts` |
| Operational and recovery state | Mutable state machines with their own restart rules, marks and counters | `review_preparation_scans`, `review_preparation_work`, `review_preparation_absences`, `review_preparation_connection_conditions`, `review_preparation_presentation`, `description_preparation_pending`, `description_advice_attempts`, `provider_recovery_outbox`, `metadata_policy_transitions`, `metadata_policy_transition_items`, `metadata_policy_resolutions`, `field_effects`, `field_effect_actions`, `field_effect_cleanups`, `review_preparation_control`, `carry_outcomes`, `cover_automatic_held`, `cover_taste_builds`, `cover_taste_judgements`, `retained_cover_removals`, `reviewer_requests`, `reviewer_task_requests`, `reviewer_open_charges`, `reviewer_spending`, `reviewer_spending_state`, `reviewer_question_bounds`, `reviewer_unconfirmed_runs` |
| Controls, settings and credentials | Singletons or scoped rows changed only by their own command | `metadata_policy_state`, `review_preparation_owner_control`, `automatic_safety_state`, `field_effect_control`, `field_effect_suspensions`, `field_effect_hold_steps`, `field_effect_authorities`, `field_effect_consents`, `field_effect_consent_libraries`, `owner_field_answers`, `owner_answer_ordinal`, `browse_fact_identity`, `ledger_meta`, `library_visit`, `owner_settings`, `owner_setting_secrets`, `reviewer_access`, `reviewer_access_secrets`, `reviewer_spending_limit` |

There are two views. `review_attention_refresh` is used only to drive
attention-fact maintenance (see [Derived facts](#derived-facts)), and
`current_owner_links` gives each work's latest owner link unless that was a
withdrawal.

What the main aggregates mean:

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
  project per-destination case and outcome facts after insert. Storing the
  first resolution of a policy, or reconciling a case to another Book matching
  level, deletes and re-derives the affected case facts in that transaction.
- `metadata_reports_project_browse_facts` projects, per report, one browse-fact
  row (folded title, format, provider-limited flag, provider match state), one
  row per distinct folded author, one `metadata_report_value_flags` row per
  Looks wrong finding (destination and rule), one `metadata_report_name_forms`
  or `metadata_report_genre_names` row per author or narrator form or genres
  value held or sent, with its key and token, and one
  `metadata_report_media_health` row per kind of media-health observation.
- `proposal_sets_project_browse_facts` records each proposal's resolved
  policy id; `proposal_set_genre_lists` the genre list revision of a set read
  under an owner's change, which publishing the set writes in the same
  transaction, also for a set already stored.
- `review_attention_facts` holds one row per current package, report and field
  whose stored inputs ask for the owner. An after-write trigger on each input
  table inserts into the `review_attention_refresh` view, whose
  `INSTEAD OF INSERT` trigger re-derives exactly the affected rows in the
  writer's statement. A cover row keeps what each read needs to make the live
  currentness check
  ([ADR-0084](decisions/0084-persisted-attention-facts.md)).

`browse_fact_identity` records the Unicode version the facts and name keys
were folded under and the Looks wrong rule list the flags were derived by.
Its one row is derived: open refuses any other version of either as another
build's derived partition and names `regenerate-derived`, whether a Python
upgrade changed Unicode data or a build changed the rule list.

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
never load a wide case or comparison row. The image's SQLite would pick the
primary-key index for those joins, so they name these two with `INDEXED BY`,
and open refuses a schema that lacks them. The join from a current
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
- Any exception that ends the work rolls its scope back, not only the ones a
  handler translates. An architecture test refuses a handler that rolls back
  for some exceptions and lets others past. The other stores follow the same
  rule.
- If rollback or release cannot be proven, the scope revokes the connection
  before releasing its lock, and keeps the lock if revocation also cannot be
  proven. A full disk or an I/O fault makes SQLite end the whole transaction
  itself; a query-only connection had no writes to lose, so it stays open.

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

Generation shutdown refuses new reads, waits for accepted and queued ones,
then closes its own connections before the root; only final root shutdown
closes the shared coordinator. A drain timeout keeps the reader and its
dependencies open for a later stop rather than closing them under a read.

### Shared connections

A connection shared across threads runs every statement under its
serialization lock: CPython holds SQLite's connection mutex while it retakes
the GIL to call a registered SQL function, while binding a parameter takes that
mutex with the GIL held, so two threads using one connection at once can
deadlock the process. After changing how a shared connection is used, run:

```text
.venv/bin/python -m pytest tests/integration/test_shared_connection_serialization.py
```

### Activity reads

Activity uses its own query-only connection (`query_only=ON` is verified),
with a 150 ms busy timeout and its own admission coordinator, so no Library
operation queues an Activity read behind it. Once a regeneration
removes the derived rows a ledger row was made against, Activity reads that
row through its display copies
([ADR-0108](decisions/0108-ledger-and-derived-state.md)).

Activity's facts live in their own private file
([ADR-0117](decisions/0117-keep-activity-facts-in-their-own-file.md),
amending [ADR-0082](decisions/0082-runtime-activity-facts.md)): each rendered
event with its SHA-256, search text, order key and witnesses. It grants no
authority and feeds no write.

- It opens like the kept-answer stores; its header names its format, build
  and the application database's ledger binding. Any other file, or one whose
  first start-up check never ended, is discarded and made again: until that
  check ends a file has no rollback journal and is synced every few steps.
- A new reader generation checks every stored witness against its source
  row, in reads of at most 2,048 rows, and renders again only events whose
  witnesses differ. After a restore, witnesses of missing rows are swept out
  the same way. Until then Activity serves the canonical query, and
  each request first takes about a quarter second of those steps. That
  query reads the history's keys unsorted and keeps one page's, so it
  needs no temporary space (#2613).
- A refresh reads only changes: an insert-only table (whose triggers
  refuse update and delete) above its `max(rowid)` and `count(*)` mark, and a
  table that changes in place where triggers stamped it in the derived
  `change_numbers`. A lower mark or number, a reused key, a missing trigger or
  an unexplained count re-witnesses the table whole.
- Each read stands for one slice of a rolling sweep. A slice re-verifies the
  next 256 witnessed rows, finding an in-place edit that keeps mark and
  count; a clean one also renders the next 16 events its witnesses or order
  rows name again, so an event changed or removed in the file is found. An
  unchanged read does not wait for its slice: the projector takes it
  afterwards, rendering for about 0.1 seconds a step. A read takes its own
  slice only when no projector is running (#3069).
- One refresh projects at most 512 affected candidates and later bounded
  reads the rest; a state with any pending is never served, and a third
  attempt serves the canonical query.
- Publication compare-and-swaps the file's version, which a page and its count
  share.
- Each event is checked against its digest when read; one over 12 MiB is
  refused unread. Damage found while serving discards the file, built again
  in the background once per process; a second damage, a full disk or a
  failed write leaves Activity on the canonical query until restart. A backup
  or other process locking the file affects only that request.
- A background projector takes the same bounded steps, each one read
  transaction under the reader's admission, while no request holds the
  reader, so a request, stop or writer waits for one step at most. It starts
  once its generation is admitted (#2122).
- Schema drift or a disabled store falls back to the canonical query: short
  keys ranked, counted and ordered, then full rows for one page, or 64 keys at
  a time in a search.

Activity also keeps its last prepared counts, its status (consents, counts of
writes by state, writes to retry, cleanups, suspensions; #2440) and the
permission check's plan examples (a read of at most 100 rows) on that
connection. It serves them while the revision and file identity are
unchanged, or when only Library visits have committed since (#2517): a visit
writes `library_visit` alone, which none of these reads, and none reads a
clock. The visit reads the
file's change counter and identity under its write lock and, once committed,
records on the root binding that its commit alone followed. The reader compares
the state it reads under its own shared lock. Any other commit, a file whose
identity moved or a reader with no binding counts again. A refusal is never
kept. Settings keeps Book matching's counts by the same rule, for one level at
a time, in their own read transaction on the connection that records the
visits. A save counts its own uncommitted rows and keeps nothing.

The write plan file has its own query-only reader, beside the history and
permission readers, so a download neither waits for nor holds up either. A
download can last minutes, and the store's rollback journal makes an open read
refuse every other commit, so the export reader holds no transaction while
bytes are sent. One bounded read takes the total and the ordered list of
changes, at most 20,000; each chunk of at most 100 rows, about a quarter of a
second of work, checks that its changes are still prepared. A commit
waits at most for one such read. A busy begin is retried for up to 30 seconds
without holding a lock, so steady commits delay a chunk and do not fail the
file. The file is not one snapshot: a change no longer
prepared after the list was read is left out and counted, and one prepared
later is absent. A fault, a lost browser or a closing application ends the
file at the next chunk; an unread download stops after a minute, and the page
says so; a second download waits for the first. Besides the process's shared
document store, keyed by exact text (#1231, #2115), parsed documents are reused
only inside one such transaction, in bounded caches cleared when it ends
(#1336).

### Library and Attention

Library and Attention read membership, counts and row facts in one short
deferred transaction, so a page's rows and totals come from one filtered
relation. Visible rows are projected after that transaction ends, still
inside admission.

Activity's Library progress card reads two grouped statements in one such
transaction: works per library over the Library page's own candidate relation,
and fields needing the owner per library over Attention's own count. Neither
is stored.

Browse documents and cover currentness are reused only for the exact bytes
they were validated from; the limits are in
[Read caches](security.md#read-caches).

### Other stores

The session, provider-recovery, kept-answer, Activity-facts, mount-census and
catalogue databases each have their own connections and locks and never wait on
the application database. Their admission is independent; a recovery call that
enters the application repository uses the application coordinator.

## Durability and recovery

### Journal and sync

Every database but the catalogue, which uses WAL, uses a rollback journal
(`DELETE` mode). The application opener refuses `-wal` and `-shm` files. The
application, session and provider-recovery databases use `synchronous=EXTRA`:
a commit also writes the folder its journal was in, so a power cut cannot undo
it. The other rollback databases hold only copies and use `synchronous=FULL`:
a power cut can undo their last commit. A new Activity-facts file has neither
until [its first check](#activity-reads) ends.

[ADR-0058](decisions/0058-settings-authority-and-first-boot.md#amendment-a-stopped-first-start-begins-again-2552-2565)
says how the application database is created.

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
   It also admits the synced header without records that a commit's final
   journal sync can leave, only as the last of two or more segments
   ([Amendment 2](decisions/0078-preparation-claim-and-crash-recovery.md#amendment-2-admit-a-synced-last-header-with-no-records-2026-12-25)).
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

Scratch copies of an interrupted recovery are cleaned up first.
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

## Session database

`/data/private/review-sessions.sqlite` holds two tables
([ADR-0060](decisions/0060-dedicated-review-session-database.md)):

- `review_sessions`: session and CSRF token digests, expiry and revocation.
  No password or token is stored.
- `review_login_failures`: failed-login timestamps keyed only by a
  verifier-bound HMAC of the client, never an address.

Signing in writes both tables, so they form one aggregate in one database, with
a 5,000 ms busy timeout. A corrupt or foreign file stops startup without being
changed; removing it signs every browser out and forgets at most five minutes
of throttle history (see [Backups and
recovery](../operations/backups-and-recovery.md)).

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

Foreign keys are on. A claim's rollback snapshot is kept only in process;
durable history is the source of truth after restart. Maintainer commands that
only read it open it read-only. The throttling read behind the masthead walks
each waiting scope's current episode of events, so it grows with the length of
the wait and the reports that met a daily quota in it. See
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
- A clean observation's answers are written in one transaction
  that replaces the answer held for the same request unless that
  one was fetched later, then removes the answers fetched longest ago until
  the stored bytes are under 2 GiB. A
  covering index on fetch time and size serves that without reading payloads.
  A hit that is read writes nothing; one the decoder or adapter refuses is
  removed.
- The busy timeout is 1,000 ms. A store that cannot be opened or used leaves
  every request live, with one value-free event; it never stops startup or a
  preparation. A refused file is not changed.

Two Settings generations, or the server and a recovery command, may share it.

## Reviewer-answer database

`/data/private/reviewer-answers.sqlite` holds one `STRICT`, `WITHOUT ROWID`
table, `reviewer_answers`, keyed by the reviewer task (`description_rewrite`,
`cover_observation` or `cover_taste_judge`) and the SHA-256 of that task's
question (for a cover observation, one picture), engine, model and reviewer
profile
([ADR-0112](decisions/0112-keep-the-reviewers-answers.md)). Each row is one
answer that passed admission, compressed, with its SHA-256, length and the
time it was kept in microseconds; no request text, header or credential.

- It opens and reads like the provider-response database: a row failing its
  check is deleted. A kept answer is admitted as a live reply; one refused is
  deleted and asked again.
- An answer is at most 64 KiB, written in one transaction that replaces the
  held answer, keeping the later time, then removes the oldest until the
  stored bytes are under 512 MiB, through a covering index on time and size.
  The scan for set answers skips a failing row and writes nothing.
- A store that cannot be used leaves every request sent.

## Cover-download database

`/data/private/cover-downloads.sqlite` holds two `STRICT` tables
([ADR-0113](decisions/0113-keep-downloaded-covers.md)): `cover_downloads`,
keyed by the SHA-256 of a cover's address as requested and its redirect route,
with the media type, Open Library's final host family, fetch time and content
digest; and `cover_download_contents`, each picture's bytes once by SHA-256.

- It opens like the other two. A read refuses a value over 8 MiB unread and
  checks length, digest, media type and host; a row that fails is deleted.
- Past 8 GiB, the downloads fetched longest ago are removed through an age
  index, then pictures no address names; a covering index serves the size
  sum. The file never shrinks.

## Mount-census database

`/data/private/mount-census.sqlite` holds each media mount's last walk and its
comparison with Audiobookshelf's lists
([ADR-0121](decisions/0121-count-the-files-on-a-mount.md),
[Files on disk](../operations/catalogue.md#files-on-disk)). It is made
after a scan, never while the server is composed. A walk saves 1,000 files a transaction; an unfinished one
restarts.

## Catalogue database

`/data/catalogue.sqlite3` holds the catalogue schema
([current versions](../reference/compatibility.md#current-versions)): a schema
marker, numbered generations with at most one current, up to 10,000 entries
per generation, and the current generation's libraries and the book files of
its items. Opening the catalogue and reading it wait up to 5
seconds for another connection's lock. A refresh takes the write lock with a
zero busy timeout, so a second concurrent refresh returns busy instead of
waiting.

The first time preparation opens a catalogue file in a process, and again
after the file changes, it validates the file in full: a read-only pass with
CHECK constraints, then the integrity and foreign-key checks. Later opens of
the unchanged file compare only the exact schema and its version. A file
counts as changed when its device, inode or change time differs, or when its
write-ahead log holds frames whose device, inode, size or times differ.
See [Current book catalogue](../operations/catalogue.md).

## Changing the topology

Every apparent duplication in the application database has a consumer and
a distinct authority, key, lifecycle or restart rule
([ADR-0057](decisions/0057-sustain-explicit-sqlite-aggregate-topology.md)). A
proposal to merge or remove tables must name the tables removed, the single
transaction that keeps results equal, and how rollback, restart, stale
currentness, idempotency, audit retention and exact-schema rejection still
hold. A derived change regenerates; a ledger change migrates, or rebuilds
clean when it cannot keep its meaning
([ADR-0108](decisions/0108-ledger-and-derived-state.md)).

To see which tables a bounded set of public tests writes, run:

```text
.venv/bin/python scripts/audit_sqlite_row_deltas.py
```

It reports committed row-count changes per table, so it misses updates and
rolled-back work.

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
  again; since ledger format 4 a cover's row too, checked at the later case's
  first complete comparison. `owner_library_edits` (format 8) holds an
  unanswered field changed in the library after the product's last write or
  keep, until answered (ADR-0085). `genre_list_changes` (format 14) holds
  each library's genre list changes, one row per change with its revision,
  applied in order over the shipped list. `genre_answer_applications` and `genre_answer_application_works`
  (format 16) hold each request that applied a name's answer and each work it
  reached, the decision a chosen row binds among them (ADR-0085 Amendment 10).
- `ledger_meta` records the ledger format version (`LEDGER_FORMAT_VERSION`),
  the derived version (`DERIVED_VERSION`) and schema digest, and the derived
  epoch, which proposal identity binds so no case id recurs across a
  regeneration. `derived_regenerations` is the append-only audit of each run,
  `regeneration_set_aside` (ledger format 5) lists by key what each run set
  aside, and `regeneration_notice_dismissals` records one dismissal of each
  run's notice.
- The server's open reads `ledger_meta` first. Derived state from another
  build, an earlier ledger format this build's migrations reach, and plain
  indexes on derived tables that alone differ each refuse and name the
  offline `regenerate-derived` command; a later ledger format refuses and says a newer build upgraded the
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
