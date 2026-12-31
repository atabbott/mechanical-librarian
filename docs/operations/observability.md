# Observability

Mechanical Librarian reports its state through three anonymous health endpoints,
authenticated status and Activity pages, short value-free JSON lines on
stderr, optional stage timings and an owner-reviewed support bundle. It sends
no telemetry and raises no external alerts.

None of these is audit history. The durable record is the application
database; see [SQLite topology](../architecture/sqlite-topology.md).

## Health endpoints

| Endpoint | Credential | Meaning |
| --- | --- | --- |
| `GET /health/live` | None | `200 ok` when the server responds; `503 checking` while a start checks the database. |
| `GET /health/ready` | None | `200 ready` once the stores are open and Activity's history is loaded; `503 draining` before that and from the start of shutdown; `503 checking` while a start checks the database; `503 upgrade_waiting` while a start waits on the [waiting page](upgrades.md#the-waiting-page). |
| `GET /health/owner` | None | `200 ok` when nothing waits on you; `503 needs_owner` when unattended work has stopped until you act, checked once a minute; the same word as `/health/ready` while not ready. The waiting page answers `503 needs_owner`. |

First-run setup serves `/health/ready` only, not the other two; while a start
checks the database, all three answer in every mode.
The container's own health check reads `/health/ready`; see
[deployment](deployment.md#starting-stopping-and-restarting).

Work waits on you when Audiobookshelf refused a connection's certificate, key
or access; a book failed on a refused key or setting and waits for Scan now or
Retry; a source's lookups wait for Retry now or, after a refused key or
permission, for the source to answer another lookup; Audiobookshelf refused the
permission to write a field you allowed; Automatic was suspended because a
decision could not be recorded; preparation stopped; or a field write stopped
for good: tried 12 times without success or until its history had room for
no more tries, a description whose formatting
can't be written, or a cover whose write failed; or the write worker's passes have failed for 30 minutes with nothing written, until a pass completes or a write lands. A restart clears this report, and the 30 minutes start again if the fault is still there. Any error the write worker does not expect counts, such as a full or failing disk, a database another process keeps locked or a fault in Mechanical Librarian itself; an Audiobookshelf outage or a write being tried again never does. A book, connection, field, write or cleanup that is tried
again by itself, a book or source in a library you
removed, your own pause or suspension, and fields to review do not count. A
server whose word could not be checked for five minutes answers
`503 needs_owner`, and a ready server whose first check failed answers it at
once. The word says nothing else
([ADR-0114](../architecture/decisions/0114-tell-a-monitor-when-work-waits-on-the-owner.md)).

## Operational status

`GET /api/v1/operations/status` (signed in) returns `operational-status-v6`:
readiness, aggregate counts, bounded stage timing and typed incidents. The
counts cover every incident, including any past the 64 listed, and
`summary.needs_owner` follows the same rule as `/health/owner`. An
incident is one of healthy activity, owner action needed, automatic recovery,
field or category suspension, authentication failure or backup failure. Common causes are grouped by connection, library or category;
a currentness conflict stays with its work item and field.

A failed book that is tried again by itself is automatic recovery; one in a
library you removed is not listed. A refused
or unavailable connection is `target_connection`. For a refusal, `category` is
`authentication` (key), `authorization` (permission) or `tls` (certificate
verification or another TLS handshake failure). An unavailable connection
has no category and is checked again automatically. A refused write permission
is `write_permission`; an unavailable field, a lost connection and a held
field are `write_field_unavailable`, `write_connection` and `write_hold`, which
clear by themselves. A write that stopped and is tried again on the hold's
backoff is `write_retry`; once it has stopped trying, or when it can't be
retried, it is `write_stopped`, which needs you (#2245). A write closed for any other
cause, such as one that a later check could not confirm, is history and
is not listed (#2608). Writes that have failed for 30 minutes with nothing written are `write_failing`, which needs you until a pass completes or a write lands. A cleanup that has failed three times and is tried again once a day is
automatic recovery with cause `cleanup_retry`: one runtime incident whose
count is how many are waiting, up to 64 (#2211). A source waiting for Retry now is `provider_recovery`.
Your Writes pause is `owner_pause`, your Automatic pause `automatic_pause` and
your suspension `owner_suspension`; a suspension set because an automatic decision
could not be recorded is `automatic_suspension`.

A library whose scan failed is listed with scope `library` and the failure's
code as its cause: `library_too_large`, `library_unavailable` and
`response_too_large` need you, because the scan fails the same way until you
act, while `response_unreadable`, `catalogue_unavailable`, `persistence` and
`unknown` are automatic recovery, since the next scan can succeed (#2688).
Either clears when a scan of that library succeeds, and neither is listed
while a new scan of it runs. Each failed library is scanned again by itself,
less and less often, down to once a day, and Scan now scans it at once.

## Activity

`GET /api/v1/activity` (signed in) returns guarded-write state and a bounded,
searchable, newest-first ledger. `GET /api/v1/activity/consent-state` returns
only the inputs Library's write-ready notice needs. Neither exposes internal
identifiers, credentials, cover bytes, evidence excerpts or paths.
Reconciliation shows as indeterminate, never as a completion estimate. An
automatic decision that matched the current value appears as **No change
required** and is not pending work. Activity says when writes have failed for 30 minutes with nothing written.

A ledger row's result is history and never changes. A row can carry a note
from current state under it, read for the returned page only and never
cached, searched or filtered (#1711):

- **Asked again**: the owner choice the field's record holds, or the one a
  carried answer was kept from, while the work's current case asks the field
  again. Details says why: the choices or the value in Audiobookshelf changed,
  a later choice was withdrawn, Resume automatic handling did not finish, the
  choice was not written before the upgrade, Book matching changed what the
  field offers, or the choice no longer counts. When Book matching asked again
  over a choice already written and verified, Details adds that Audiobookshelf
  keeps the value already written. A carried answer has no row of its own.
- **Held back**: a planned automatic write while the posture is not Automatic;
  it will not be written unless Automatic is turned back on.
- **Held by you**: an automatic choice on a field your earlier decision holds,
  or on the title or subtitle written with one; it is not written until you
  choose Resume automatic handling.
- **Waiting for check**: a change you chose, not sent, while its work waits to
  be checked under a new Book matching value.
- **Waiting for book link**: a change not sent, or one that stopped, yours or
  Automatic's, while its work has not been read again since its book link
  changed.
- **Waiting for preparation**: a change Automatic chose, not sent, or one that
  stopped and would be tried again, while its work has been read again and
  the new reading is not prepared yet. It is not tried again while it waits.
  If preparation of the work failed, it can wait for days.
- **Waiting to retry**: a write that stopped and is tried again within a day,
  one send each time, up to 12 times.
- **Stopped trying**: a write tried 12 times without success. Details offers
  Try again, which sends it once more; choosing the field again also plans it.
  Once its history has no room for another try, Details says to choose the
  field again from the work's page instead.
- **Stopped**: a cover whose write failed, or a title whose write with its
  subtitle stopped, once you have answered only the subtitle. Choose the cover
  or the title again from the work's page.

The Activity ledger is read-only. Activity offers no queue administration,
blind retry or export. Its only actions are the existing server-checked
consent, pause and recovery commands, and Try again on a write that stopped
trying. Provider recovery phases are in
[provider recovery](provider-recovery.md#what-activity-shows).

## Preparation stopped

If a claimed preparation stage cannot record its own failure, and the database
was not merely busy, preparation shows **Preparation stopped** and logs
`preparation_stopped`. `/health/owner` answers `needs_owner`; `/health/ready`
still answers `ready`, because the pages work. Restart the service: refreshing
the browser, Scan and Resume cannot clear it. Ready books stay browsable and the
last durable progress is kept. Status and support bundles carry `preparation_restart_required` with
the runtime scope, a `prep-` reference, the stage, the primary code and the
attempt, and `settlement_code: persistence` when that applies. The work may not
have a durable terminal row. A clean restart resumes from the last checkpoint
([ADR-0078](../architecture/decisions/0078-preparation-claim-and-crash-recovery.md)).

A claim that loses SQLite's write lock to a long reader commits nothing and
retries on the lane's next one-second wake instead of stopping. A claimed stage
whose target-connection check loses the write lock the same way changes nothing
either: the lane keeps its claim, waits briefly and checks again until the lock
clears, instead of failing the work as `unknown`. The same holds when a lane
opens the database for its next job, starts a scan, saves a finished listing,
or records that a scan or a book failed or that Audiobookshelf stopped
answering. Each retry of any of these logs `preparation_claim_contended`
(below). Many in a row mean another connection is
holding the database past the five-second busy timeout; status meanwhile shows
preparation active with unchanged counts. Any other claim failure reports
**Preparation stopped**, and any other connection-check failure fails the work
as before.

A scheduled scan request that loses the write lock the same way leaves every
scan as it was: the scheduler asks for it again on its next pass, about a second
later, and each retry logs `preparation_scan_request_contended`. Reading the
scans' status first is tried again the same way. This covers
only a plain busy database whose attempt was fully rolled back. Any other
failure of a scheduled scan request reports **Preparation stopped**. An owner's
**Scan now** behaves as before.

When preparation starts, it first recovers work that an earlier run left
unfinished. Then, unless preparation is paused, it takes in libraries added
while it was paused; during a pause those libraries keep waiting. If another
task holds the database at that moment, the step changes nothing and is tried
again about a second later, before any book is worked on. Each retry logs
`preparation_start_contended`. Any other failure of those steps shows
**Preparation stopped**.

The write worker treats a pass that fails as that pass's failure: the next
pass, about two seconds later, tries again. It first settles any change the
failed pass left half done by the rules a start uses: a change claimed but not
sent goes back to wait its turn, and one sent whose outcome was not recorded is
read back from Audiobookshelf rather than sent again. A failure the worker does
not expect logs `field_application_pass_failed` once, and again only if the
next failure is of another kind. `field_application_pass_failed` also names a storage failure that counts, with the first unexpected exception type under the store's own errors in `error`. After 30 minutes in which every pass failed this way with nothing written, `/health/owner` answers `needs_owner` and Activity says writes are failing. A pass that applies or settles a write before it fails shows the store works, so the 30 minutes start over from that failure. The first pass that completes, or that applies or settles a write even if it then fails, clears both. The report is held in memory: a restart clears it, and the 30 minutes start again if the fault is still there. An Audiobookshelf outage does not count. Only a closing database ends the worker.

## Log lines

The service writes single-line JSON events to stderr. These lines are always
on and have no switch. Stderr also carries the web server's own plain-text
lines for start, stop and errors, the one line of a refused start and any
traceback; requests are not logged. Each event write is best
effort: a failed write never changes preparation, dispatch, settlement or
recovery. Event lines carry no title, author, query, URL, response body,
exception text, credential or path; a traceback can.

| `event` | Written when |
| --- | --- |
| `preparation_unknown_failure` | An unclassified preparation exception is observed (WARNING). |
| `preparation_storage_failure` | Extraction could not open or read the catalogue, or could not publish its report (WARNING). `store` is `catalogue` or `reports`; `code` is `transient` when the book is tried again at least 10 seconds later (three tries in all, then it fails as `transient`) or `persistence` when it fails; `sqlite_error_code` is the SQLite error code or null; `attempt` and `recovery_attempt` are the claim's. `reference` matches the work's preparation reference if this attempt ends it. |
| `preparation_stopped` | Preparation stopped until a restart (WARNING). `code` is why and `stage` is where; `settlement_code` is `persistence` when a claimed stage could not record its outcome, else null; `sqlite_error_code` is the SQLite error code or null. `attempt` and `reference` are those of the **Preparation stopped** incident. A lane writes at most one. |
| `preparation_claim_contended` | A preparation lane met a held database while opening it, claiming work, checking a claimed stage's target connection, or starting, saving or settling claimed work, changed nothing and will retry (WARNING, `code: contention`). |
| `preparation_scan_request_contended` | A scheduled scan request, or the status read before it, met a held database, changed nothing and will be tried again on the scheduler's next pass (WARNING, `code: contention`). |
| `preparation_start_contended` | A start step (opening the database, recovering unfinished work or taking in added libraries) met a held database, changed nothing and will retry before anything is claimed (WARNING, `code: contention`). |
| `preparation_discovery_failed` | A library's discovery stopped (WARNING). `code` is the stored reason and `sqlite_error_code` the SQLite error code or null. Neither this event nor `preparation_items_unread` names the connection or library; Background activity shows which library it was. |
| `preparation_items_unread` | A completed discovery left items it could not read (WARNING). `changed`, `no_media`, `oversized` and `unreadable` count them, up to 10,000 each. |
| `field_application_pass_failed` | A write worker pass failed with an error it does not expect, such as a busy or failing database (WARNING, `code: unexpected`, with the exception type in `error` and the SQLite error code or null in `sqlite_error_code`). Logged once until a pass completes or the failure's type changes; the next pass tries again. |
| `field_application_walk` | The write worker finished reading every pending decision (info). `cause` is what started the read: `start`, `wake` (a policy, consent or pause change, a capability check clearing, or a field's write hold lifting), `connection`, `cleanup`, `resume`, `notice` (a changed case it could not read alone, or any notice that arrived while a lost connection or a cover revive held state it had to clear, or while a capability check or a revive was being recorded) or `revision` (its unprompted read after the database changed; while no write permission is given, only after something a waiting decision depends on changed); `pages` and `decisions` count what it read, up to 1,000,000 each. |
| `activity_projector` | The background Activity projector stopped. `code` is `stopped`, `released` or `admission_closed` (info), or `unexpected` (WARNING, with the exception type in `error`). Shutdown adds `join_timeout` (WARNING) if the projector's current step outlasts the join bound; closing still waits for that step. |
| `provider_recovery_schedule` | The review library cannot read the recovery schedule, so it withdraws the retry promise (WARNING, `code: unavailable`). |
| `owner_password_change` | An owner password change reached the sign-in throttle. `outcome` is `changed` or the refusal code; `sessions_ended` counts the other session rows removed, or is null when nothing changed or their removal failed. Info, or WARNING for `persistence`, `runtime` or a failed removal. |
| `owner_sign_out_others` | Sign out other browsers reached the session store. `outcome` is `signed_out`, `csrf`, `unauthorized` or `persistence`; `sessions_ended` counts the other session rows removed, or is null for a refusal or a failure. Info, or WARNING for `persistence`. |
| `identifier_import` | An identifiers file preview, import or withdrawal finished. `action` is `preview`, `import` or `withdraw`; `outcome` is `previewed`, `recorded`, `replayed`, a refusal code or `failed`; `rows` counts the file's rows and `linked` the links made or withdrawn. Never a path, row, title or item ID. |
| `genre_list_change` | A genre list change finished. `action` is the change kind; `outcome` is `recorded`, `replayed`, a refusal code or `failed`; `restarted` is the number of works prepared again. Never a name, a genre or a library. |
| `genre_answer_apply` | A press that applies one genre name's answer, or its retry, finished. `action` is `apply` or `retry`; `outcome` is `recorded`, `replayed`, `stopped`, a refusal code or `failed`; `listed` counts the works sent, `chosen` the works whose genres were decided and `skipped` the works left as they were, also when the press failed part way. Never a name, a genre, a library, a title or an item ID. |
| `derived_index_update` | `regenerate-derived` or a container start met a database whose only difference is its plain indexes on derived tables. `outcome` is `updated`, with `tables` counting the derived tables updated, up to 1,000, or `full` when the volume or temporary space filled and the change was undone. The run then goes on as a regeneration, unless something stops one, which a start logs as `upgrade_waiting`. Never a table or index name. |
| `derived_regeneration` | `regenerate-derived` or a container start regenerated the database's derived state, migrating an earlier ledger in the same run. `outcome` is `checking`, as soon as the database is known to need a regeneration, a ledger migration or an index update and before the whole database is checked; `refused`, when a container start found the server's open refusing this build's database for its content and is about to regenerate it; `started`, before the run's transaction (and before its restore point, except when an index update fell back to a full run and has already taken it); or `regenerated`, once the run is saved. The check changes nothing in the database. It can take minutes on a large library and is where a start uses the most memory. A database that is up to date logs no line. After `checking`, an index update logs its `derived_index_update` line, a regeneration logs `started`, and a start that waits logs `upgrade_waiting`. `refused` comes after `checking` and before `started`, and only on such a start. A start stopped during the check logs only `checking`. An interrupted run logs `started` and no `regenerated`. Never a count, title or path. |
| `upgrade_waiting` | A container start could not go ahead and is showing the [waiting page](upgrades.md#the-waiting-page). `reason` is `no_space`, `integrity`, `backup_unsafe`, `in_use`, `newer_build`, `stopped`, `no_access` (the container's user cannot use the database's files), `set_aside_unfinished` (a store was partly moved to `/data/set-aside/`) or `reset` (the upgrade resets records it cannot keep and waits for the owner password on the page). |
| `store_set_aside` | A container start found a database other than the application database in another build's schema, and moved it to `/data/set-aside/`; the server creates a fresh one when it next opens that store. `store` is `catalogue`, `provider_recovery`, `review_sessions`, `provider_responses`, `reviewer_answers`, `cover_downloads` or `mount_census`. |
| `set_aside_deleted` | A container start deleted a store it set aside at least 30 days earlier, counted as [Upgrades](upgrades.md) says. `store` is one of the `store_set_aside` values. Never a path or a date. |
| `restore_point_delete` | Delete restore point in Settings passed the Host, Origin, session, build and CSRF checks and reached the delete; a request those checks refuse writes none. `outcome` is `deleted`, `absent` (nothing was kept), `changed` (the restore point changed since the page read it), `unsafe` (the folder is not a private folder Mechanical Librarian made, or holds something it did not make) or `failed`. |
| `restore_point_lapse` | The server deleted, or tried to delete, the restore point on its day, 30 days after its newest copy was taken or reached the volume (see [the restore point](upgrades.md#the-restore-point)). `outcome` is `deleted`, `changed` (it changed during the delete), `unsafe` (the folder is not one Mechanical Librarian made) or `failed`; it tries again within an hour. Never a path or a date. |
| `reviewer_answer_store` | The reviewer-answer store could not be used, so a request was sent or an answer was not kept (WARNING). `store_fault` is `unavailable` (not opened), `read_failed`, `write_failed`, `row_corrupt` (a kept answer failed its check and was deleted) or `answer_refused` (a kept answer failed admission, was deleted and the request was sent). It carries only `reviewer_task`, when known. |
| `cover_download_store` | The cover-download store could not be used, so a cover was downloaded or a download was not kept (WARNING). `store_fault` is `unavailable` (not opened), `read_failed`, `write_failed`, `row_corrupt` (a kept cover failed its check and was deleted) or `copy_refused` (the decoder refused a kept cover, which was deleted and downloaded). |
| `mount_census` | A walk of a media mount ended, the day's run that hashes size-tied files ended, or a check of either failed ([Files on disk](catalogue.md#files-on-disk)). `outcome` is `complete`, `partial`, `hashed` or `failed`. `code` is null for a complete walk or a run that read everything; else the limit it met (`entries`, `folders`, `depth`, `folder_entries`, `files`, `time` or, for a run, `bytes`), `interrupted` for a run stopped by a restart, a shutdown or a settings save, which goes on with what is left of the day, `unreadable_folders`, `unreadable_root`, or what failed: `mount`, `catalogue`, `store` or `unexpected`. Never a count, a mount, a library, a path, a file name or a digest. |
| `owner_search` | A Find this book search finished or was refused. `adapter` is the source, `lane` is `title_authors`, `isbn` or `asin`, `outcome` is `cards` or the refusal code, `cards` and `dropped` count the results shown and left out, and `more` is 1 when the source had more. Never the query, a title or a record identity. |
| `owner_link` | A choice, replacement or withdrawal of a book link finished or was refused. `scope` is `work`, `edition` or `recording`, `action` is `link`, `replace` or `withdraw`, and a replacement that did not finish says `link`; `outcome` is `recorded`, `replayed`, a refusal code or `failed`. `adapter` and `scope` are null for a withdrawal, a replay, and a choice that ended before its result was accepted. Never an item, a record identity or a URL. |
| `memory_trim` | The thread that gives freed memory back to the system once a minute could not start (WARNING, `code: start_failed`). The server runs without it, holding more memory, until the next start. |
| `provider_request_failed`, `provider_throttled`, `provider_deadline_stop`, `provider_adapter_fault`, `provider_recovery_job`, `provider_response_store` | See [provider logs](#provider-logs). |

`preparation_unknown_failure` holds only validated code identities,
application frame locations and `sqlite_error_code`: the first SQLite error code
on the exception chain, such as 5 for a busy database or 11 for a corrupt one,
or null when there is none. Only SQLite's documented error codes are recorded,
never the error's text. Match its `reference` to the preparation reference
in status or support evidence when the failure was recorded, or its
`restart_reference` to a **Preparation stopped** reference when it was not.
`observation: before_fail` means the exception was seen, not that an outcome
was committed.

### Provider logs

Provider dispatch and provider recovery write one line per event. A clean
dispatch writes nothing.

| `event` | Written when |
| --- | --- |
| `provider_request_failed` | A transport, unexpected-status or parse failure, or a malformed lane. `outcome_class` separates `malformed_response`, `oversized_response` and `candidate_limit_exceeded`. A provider's ordinary "not found" (`not_found`, or `http_404` or `region_unavailable` when every lane still answered) is not a failure. |
| `provider_throttled` | `quota_rate_limit`, `burst_throttle`, `daily_quota_exhausted`, or `held` when the shared pacer held a lookup without sending it. |
| `provider_deadline_stop` | `stop: before_dispatch` when the deadline left a request unsent; `stop: in_flight` when it ended a retry. |
| `provider_adapter_fault` | The adapter itself failed the lookup (`outcome_class: adapter_fault`). `fault_class` is `report_validation` when the report refused what the adapter built from a response, or `programming` for an error in the adapter; never the exception's text. |
| `provider_recovery_job` | A recovery job changed state; `transition` is below. |
| `provider_response_store` | The [provider-response store](metadata-report.md#held-provider-answers) could not be used, so a request went live or an answer was not kept (WARNING). `store_fault` is `unavailable` (not opened), `read_failed`, `write_failed` or `row_corrupt` (a held answer failed its check and was deleted). It carries only `adapter`, when known. |

| `transition` | Written after |
| --- | --- |
| `started` | a job is claimed |
| `settled` | the canary authorises the other items, or an item succeeds |
| `failed` | a canary failure, an exhausted scope, interrupted retries or an item failure |
| `stale` | a job closes as stale |
| `held` | a target hold is released |

A recovery line is written only after its store change commits.

Dispatch events are de-duplicated per lookup, with a `count`. Every dispatch
and recovery line carries:

- `adapter`, `provider`;
- `item_ref`: `item-` plus 16 hex characters of a SHA-256 over connection,
  library and item, never the item ID;
- `phase` (`discovery`, `link`, `asin_feed` or `recovery`), `lane_kind`,
  `query_family`, `outcome_class`, `http_status`;
- `elapsed_ms`, `deadline_ms` and `deadline_kind` (`provider_share`,
  `aggregate` or `recovery_window`).

Recovery lines add `job_attempt`, `physical_requests` and `dispatch_reason`.
A lookup that used more than one lane reports `lane_kind` as `mixed`. Every key
is allow-listed and every value is a closed word or bounded integer; anything
else is written as `null`. A line is at most 1,024 bytes.

### Log retention

As a rough estimate, expect a few hundred lines per full preparation of a
library of a few hundred books, and about two per recovery attempt. Docker's
default `json-file` driver does not rotate logs: set `max-size` and `max-file`,
or use another retention you control.

## Diagnostic timings

Timings are off by default. Set `review.diagnostic_timings_enabled` to keep the
newest 256 stage records (duration and wait class) in the private data area.
The stages are extraction, provider search, policy evaluation, human wait,
apply, verification, reconciliation, cover, proposal and persistence. The
cover stage is recorded even with no cover reviewer configured.
`persistence` is report publication: the currentness re-check (a target read
and, for an audiobook, a re-digest of its tracks), the write and the read-back.
It has wait class `none` although it includes target I/O. See
[configuration](../reference/configuration.md#diagnostic-timings).

Timings are advisory. A timing-store failure never changes an outcome;
unreadable timing data returns a bounded `503` to the signed-in owner.

## Support bundle

`GET /api/v1/operations/support/preview` shows the exact bundle and its size.
`POST /api/v1/operations/support/export` (signed in, CSRF-protected) builds it
again with fresh redaction. The JSON is at most 64 KiB. It excludes secrets,
authentication state, environment data, databases, metadata values, excerpts,
paths, media, covers and the private recovery store. When a browse read fails
on a SQLite storage or resource error, the bundle keeps only the exception
class, never its message, query, row or path. When connections are refused,
`operational_incidents.target_refusals` lists each refusal category once
without naming the connections. Review the preview before sharing an export.

## Unavailable reads

Library and Attention report **unavailable** when cover policy changes during
a read, when provider recovery changes during a read and again during the one
fresh read the server then makes, or when storage fails. Pending or unavailable
totals are not zero, and an unavailable page authorises no decision or write.
Retrying reads afresh. How reads stay responsive under background work is in
[ADR-0077](../architecture/decisions/0077-owned-responsive-review-reads.md).
