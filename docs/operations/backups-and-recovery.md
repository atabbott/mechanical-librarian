# Backups and recovery

Back up the complete `/data` volume while the container is stopped, together
with your deploy-side files. The application database and the cover artifact
store are a pair: always back up and restore them together.

There is no import, selective restore, per-record purge or repair command. To
recover, you restore a matching backup, which the container
[regenerates or migrates](upgrades.md#upgrading) when it starts if it is from
another build, or start clean. Never edit
database rows, pointers or artifact files to force a store open.

## What to keep

| Item | Path | Notes |
| --- | --- | --- |
| Application database | `/data/application.sqlite3` | Reports, proposals, decisions, policy, consent, write history. In store mode also owner settings and secrets. |
| Cover artifact store | `/data/artifacts/` | Must match the database. Files are named by the SHA-256 of their content. |
| Kept cover originals | `/data/private/retained-covers/` | The original of a cover an automatic switch replaced, kept while you can put it back. Restore it from the same backup as the application database; Put back needs these files. Each is named by the SHA-256 of its content, then `.retained`. |
| Provider-recovery database | `/data/private/provider-recovery.sqlite` | Restore it from the same backup as the application database. Startup refuses a recovery store whose generation is newer than the configuration. |
| Provider-response database | `/data/private/provider-responses.sqlite` | Optional. Losing it means providers are asked again. Holds provider answers that name your books, so keep it as private as the rest. It may be [carried across a clean rebuild](upgrades.md#keeping-earlier-answers). |
| Reviewer-answer database | `/data/private/reviewer-answers.sqlite` | Optional. Losing it means the reviewer is asked again, and paid again. Holds rewritten descriptions of your books, so keep it as private as the rest. It may be [carried across a clean rebuild](upgrades.md#keeping-earlier-answers). |
| Cover-download database | `/data/private/cover-downloads.sqlite` | Optional, up to 8 GiB. Losing it means covers are downloaded again. Delete it to free the space; it does not shrink on its own. Holds covers of your books, so keep it as private as the rest. It may be [carried across a clean rebuild](upgrades.md#keeping-earlier-answers). |
| Activity-facts file | `/data/private/activity-facts.sqlite` | Needs no backup. A restored copy is checked like any other, or discarded and written again from the application database while Activity answers as before. Holds what Activity shows of your books, so keep it as private as the rest. |
| Mount-census database | `/data/private/mount-census.sqlite` | Needs no backup. Losing it means each mount is walked again and its files whose size another shares are hashed again; files to check and copies that are not works show again after a later scan and the next day's comparison. Holds the names of the book files on your mounts and the SHA-256 digests of those files, so keep it as private as the rest. |
| Session database | `/data/private/review-sessions.sqlite` | Optional. Losing it costs one sign-in. Holds only token and client digests. |
| Catalogue database | `/data/catalogue.sqlite3` | Optional; regenerable. |
| Regeneration restore point | `/data/regeneration-backup/` | Present after a start or a `regenerate-derived` run that regenerated or migrated, until the next regeneration replaces it, you delete it in Settings, or 30 days after it was taken or reached the volume, whichever is later: a verified copy of the application database from before the run, secrets included in store mode. Beside each copy is a list of the cover files that existed when it was taken and the replaced covers it can still put back. Every file on the list is kept while the copy is. See [the restore point](upgrades.md#the-restore-point). |
| Set-aside stores | `/data/set-aside/` | Optional. Databases other than the application database that the container moved aside after a schema change. Each is deleted at a later start once 30 days old, counted from when it was moved or reached the volume, whichever is later. A cover-download copy holds up to 8 GiB of covers; delete it to free the space sooner. |
| Retired reviewer directory | `/data/reviewer/` | Left by builds that ran the contained Codex reviewer, and may hold its sign-in. No reviewer uses it now; delete it rather than back it up. |
| Deploy-side files | outside `/data` | Store mode: your `compose.yaml` with its variables, or `review-bootstrap.json`, and the TLS files they name. File mode: `/data/config.json` and every secret, password-hash and TLS file it names. |

Where each store's schema and recovery rules are defined is in
[SQLite topology](../architecture/sqlite-topology.md).

## Taking a backup

1. Stop the container gracefully with `docker compose down` (without `-v`).
   Shutdown lets in-flight work reach a durable checkpoint first; see
   [deployment](deployment.md#starting-stopping-and-restarting).
2. Copy the complete `/data` volume, preserving ownership (UID 65532) and
   owner-only modes. Startup refuses files with the wrong owner or mode. Copy
   the deploy-side files with it, under your encrypted secret-backup policy.
3. Verify the copy:
   - run `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on the copied
     application database;
   - list the cover digests the copied database's reports reference, and
     check that each one is present in the copied `artifacts/` as a regular
     file, not a symlink, whose SHA-256 equals its name. Do not print or log
     the files' contents.

   ```sql
   SELECT substr(artifact_id, 7) FROM metadata_report_cover_references
    WHERE artifact_id IS NOT NULL AND source_id NOT LIKE 'retained_%'
   UNION
   SELECT preview_digest FROM metadata_report_cover_references
    WHERE preview_digest IS NOT NULL;
   ```

   A missing or mismatched file means the backup is incomplete. The query
   leaves out the originals kept for Put back, which are in
   `private/retained-covers`, not `artifacts/`. The database also references
   the covers that your own cover choices still in use and waiting cover
   writes need. This query does not look for those, so a copy that passes can
   still lack one of them. Checking only
   the files that happen to be present proves nothing, because an empty
   directory passes. Do not discard the original volume on the strength of an
   incomplete backup.

There is no built-in backup verifier. The runtime checks each artifact's
digest on every read, so a damaged artifact is refused rather than served, and
a missing one fails the cover operation that needs it.

## Protecting backups

A complete backup holds library metadata, cited evidence, decisions and write
history. In store mode it also holds service and provider secrets. Keep
backups owner-only and encrypted at rest, set a retention period and destroy
expired copies through your storage system.

The Settings page, the API and support bundles never return secrets, so none
of them is a way to export credentials.

## Restoring

1. Stop the container.
2. Restore the application database, the artifact store and the kept cover
   originals (`private/retained-covers/`) from the same backup.
   Never pair a database with another backup's or another install's
   artifacts: on start the runtime deletes artifacts the database does not
   reference, apart from the files a kept restore point lists.
3. Restore the matching deploy-side files. They must pass the same validation
   as at any start.
4. Start the container. If the backup is from another release, put that
   release's `image:` line in `compose.yaml` first. For an install built
   from source, check out that version as
   [Upgrading](upgrades.md#upgrading) says, which sets your `compose.yaml`
   edits aside first, and build it as you start it:
   `docker compose up --build -d`.

Restore only into a build whose schemas match the backup. Otherwise startup
refuses the stores without changing them, except that it moves a healthy
database of another schema, other than the application database, to
`/data/set-aside/` and starts it fresh, without the backup's pending retries,
sign-ins or kept answers and covers. When only what preparation makes
differs, or your answers and settings are in an earlier format this build
converts, the container regenerates or migrates the database when it starts,
taking the restore point first; otherwise you need a clean rebuild. Both are in [upgrades](upgrades.md). To go back to the build before
a regeneration, restore its
[restore point](upgrades.md#the-restore-point) instead. Remove any `/data/config.json` left over from earlier
use before you restore a store-mode backup. If that file is present, even if it
is invalid, the container runs in file mode and ignores the restored settings.

Restore the whole database, never parts of it: records such as cover
considerations are refused if the reports and artifacts they cite are missing.

Restoring brings back the backup's owner password: in store mode it is in the
application database, in file mode in the restored hash file. A restored
session database also brings back every unexpired session issued under that
password, including sessions signed out since the backup. After such a
restore, press Sign out other browsers
([owner sessions](deployment.md#owner-sessions)), or change the password
([changing the owner password](deployment.md#changing-the-owner-password)),
which ends every other session too.

Restoring does not change Audiobookshelf. On restart, consent, pause and
authority are reloaded from the restored state, and interrupted writes recover
as described below.

Starting clean (an absent database and an empty artifact store) regenerates
reports from the library but loses history and, in store mode, settings.

### Session database refused

The session database opens only when absent, left empty by an interrupted
start, or at its exact current schema.
A container start moves a healthy file of another schema to
`/data/set-aside/` and creates a fresh one. Anything else stops startup
without changing the file. To recover:

1. Stop the container.
2. Move the file out of `/data/private/` (keep it if you need to diagnose it).
3. Start the container. A fresh session database is created.

Every browser must sign in again and at most five minutes of failed-sign-in
throttle history is lost. Do not edit the file in place.

## Rehearsing a backup and restore

The repository has a drill, `scripts/backup_restore_drill.py`, that rehearses
this page and the upgrade restore point end to end. Release qualification runs
it on each release candidate, and you can run it on any machine with Docker.
It never touches an existing installation or its `/data` volume. It works only
on a library it makes itself: a disposable Audiobookshelf 2.26.0 container
with three invented ebooks, and fresh Docker volumes it labels and removes
afterwards. It needs network access to pull the Audiobookshelf image and
build the product images.

Run it from a clean checkout of the build to test. It refuses uncommitted
or untracked changes and a checkout whose commit differs from `--source-sha`.
Write the verdict outside the checkout, as here, or the file it leaves makes
the next run refuse to start:

```text
uv run python scripts/backup_restore_drill.py --source-sha "$(git rev-parse HEAD)" --previous-source-sha <previous release commit> --output ../drill.json
```

- **Backup and restore.** The drill sets the build up through first run,
  prepares the library and uses it as you would: it accepts a value and a
  sharper cover and lets both be written to Audiobookshelf, keeps one field as
  it is, pins one, grants write permission, and pauses writes and preparation.
  Before taking the backup, it checks that every file the build left in
  `/data` is owner-only, because startup refuses files with the wrong owner
  or mode.
  It follows [Taking a backup](#taking-a-backup) for both the `/data` volume
  and the deploy-side files: with the `/data` volume it copies the volume
  that holds the deploy-side files (its `review-bootstrap.json`). It verifies
  the `/data` copy with that section's checks (integrity, foreign keys and
  the cover query) and checks that each kept cover original in
  `private/retained-covers/` is named by the SHA-256 of its content, then
  `.retained`. It deletes both original volumes and, before the start,
  restores both copies into fresh volumes as [Restoring](#restoring) says, so
  the restored container can use neither original. Then it checks two things,
  both in Mechanical Librarian itself, not Audiobookshelf, which a restore
  never changes. First, with the container stopped, before its first start and
  again after it, the drill compares the database's ledger (every answer,
  setting, permission and write history entry, by row digests) with the
  census it took before the backup. Second, with the container running, it
  checks through Mechanical Librarian's API that the owner password still
  signs in, that writes and preparation are still paused, that write
  permission and the pin are still in force, and that a new scan, once
  preparation is resumed, completes with every book checked and none that
  could not finish, and loses no report.
- **Upgrade rollback.** Only with `--previous-source-sha`. The drill uses the
  previous build the same way, starts the build under test on its volume,
  which regenerates and keeps the restore point, and answers one more
  question. It goes back by the steps in
  [The restore point](upgrades.md#the-restore-point). Everything from before
  the upgrade must be back and the later answer gone, as that section says.
  When that start regenerates nothing, because neither the derived-state
  version nor the ledger format moved, there is no restore point: the verdict
  says so, the drill goes back by starting the previous
  build on the same volume, and nothing may be lost, the later answer
  included.

The result is one JSON verdict on standard output and, with `--output`, in a
new file only you can read; an existing file is not overwritten. It holds only
step names, counts and digests, never a title, value, path or password. The
command exits 0 when every case passed and 1 otherwise. A command-line
mistake, such as an `--output` file that already exists, stops it with status
2 before it writes any verdict. A failure is named by a short code such as
`ledger_rows_lost_after_rollback`. On a small 4-core
cloud machine, with the two product images already built, both cases together
took a little over two minutes in each of three runs (125 to 135 seconds).
Building a product image from scratch takes longer. The drill builds the
images itself unless `--image` and `--previous-image` name images already
built from those commits and labelled with the commit.

The drill does not replace checking your own backups as
[Taking a backup](#taking-a-backup) says.

## Guarded field-effect recovery

A field effect is one planned write to Audiobookshelf. Restart reads each
persisted state and never assumes a write completed:

| State at restart | What happens |
| --- | --- |
| `planned`, `retryable` | Crosses every gate again before it can be claimed. |
| `claimed` | Nothing was sent. Returns to `retryable` and needs a fresh claim. |
| `applying`, ambiguous | Reads the target field back, then reconciles. |
| `verified`, `stale`, `superseded`, `abandoned` | Stays terminal. Any pending cover cleanup that is due is tried again. |

Reconciliation compares the read-back value:

- the desired value: the effect is verified, with no second request;
- the value captured before the write: the effect may be queued again, only
  under current consent and with a current plan;
- any other value: the effect is stale and the field is re-evaluated.

Each recovery pass handles at most 100 read-back or re-evaluation actions, then
at most 100 cover cleanups that are due. An interrupted action stays
restartable.

Never repeat an ambiguous write by hand. Another change to the same field
during a write can be overwritten, because Audiobookshelf has no
compare-and-set; the reconciliation outcome in Activity records what happened.
The per-write rules are in
[security](../architecture/security.md#consent-and-guarded-effects).

### Cover recovery files

Before replacing a cover, the runtime captures the current cover to a private,
owner-only file so the write can be reconciled. The file is removed when that
cover's work ends. A removal that fails is tried again on the next passes and,
after three failed tries, once a day until it succeeds. It is not a backup
and not an undo. A failed or invalid capture blocks only that cover.

### Suspended destinations

Some failures suspend writes until they are resolved or, for an unexpected
response, for a while. Suspensions survive restart.

- **Connection suspension.** Expired credentials, an inactive account, loss of
  library or item access, or a timeout, dropped connection, `5xx`, `408` or
  `429` answer during a guarded read or write. A later successful capability
  check clears it, and retried plans proceed.
- **Destination suspension.** A permission failure or an incompatible field
  shape. Other destinations stay eligible. A fresh successful capability check
  clears it if it disproves the cause. After a restored permission, the writes
  that stopped on it are tried again on the next pass; after a field shape
  that works again, they keep the wait they already had. While a stopped
  write waits on the field, Mechanical Librarian asks Audiobookshelf about
  the field again about every ten minutes, and Try again in Activity asks
  at once. An outage during that check changes nothing.
- **`unexpected_effect_behavior`.** Any other non-success response, or an HTTP
  protocol error. A capability check never clears it. It lifts an hour after
  the last such response, and each later hold on the same field lasts twice as
  long, up to a day; a written change to the field starts it at an hour again.
  That field's waiting changes wait unsent until it lifts. A `413` (request
  too large) answer to the write itself holds nothing: only that change
  stops after its retries, and is then tried again like any stopped write. A `413` to the read of the item or cover before
  it is an unexpected response like any other and holds the field.

A write that stops for any of these reasons, after its retries or on its
fourth lost connection, is tried again an hour later, then twice as long after
each further stop, up to once a day. After 12 tries it waits for you: Activity
offers Try again and `/health/owner` answers `needs_owner`. Covers and
descriptions whose formatting can't be written are not tried again; a failed
one waits for you at once
([ADR-0039](../architecture/decisions/0039-continuous-guarded-application.md#writes-that-stopped)).

A denied readiness probe immediately removes that destination from Library and
Attention. Before you grant or extend consent, Activity lists every included
and excluded destination, and the server refuses the consent if a fresh probe
no longer matches what you saw.

Problems that block the runtime itself (permissions, disk space, a read-only
filesystem) have no status of their own. Depending on what they stop, the
[operational status](observability.md#operational-status) answers `503`
`operations_unavailable`, preparation shows
[Preparation stopped](observability.md#preparation-stopped), or a start shows
the [waiting page](upgrades.md#the-waiting-page) or is refused. Fix
the cause and restart. A cleanup removes a cover recovery file or the kept
original of an automatically replaced cover. The first three tries are on the
next passes, seconds apart. After three failed tries it is tried again once a
day, a day after each failed try, until it succeeds. A restart does not try it
sooner. While it waits, signed-in status lists it as automatic recovery with
cause `cleanup_retry` and a count of those waiting. `/health/owner` does not
count it and Activity does not show it. A kept original that a held restore
point names is not removed until that restore point is deleted or lapses, 30
days after it was taken. If its removal has failed three times, it stays
listed until then. Do not edit the database or recovery files to get past
either.
