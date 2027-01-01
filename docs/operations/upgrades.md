# Upgrades

Starting the new release's image is the whole upgrade. When the database
needs a regeneration, a ledger migration or an index update, the container
does it before the server starts. A store that needs a clean rebuild is
refused, under the rule in
[Compatibility](../reference/compatibility.md#the-clean-state-rule).

[CHANGELOG.md](../../CHANGELOG.md) marks a change the container applies as it
starts with **Derived regeneration required**, **Ledger migration** or
**Index update**, and a change that needs a rebuild with **Clean rebuild
required**.

## Before every upgrade

1. Read the changelog entries since your build.
2. Let waiting writes finish in Activity.
3. Stop the container (`docker compose down`, without `-v`).
4. Take a complete backup of the stopped `/data` volume, as in
   [Backups and recovery](backups-and-recovery.md). The application database
   and `/data/artifacts` are a pair; keep them together.
5. Keep your deploy-side material: in file mode, `/data/config.json` and every
   secret and TLS file it references; in store mode, your `compose.yaml` with
   its variables, or the `review-bootstrap.json` file, and its TLS material.

## Upgrading

1. Download the new release's bundle and check it, as its `INSTALL.md` says.
2. In the folder you installed from, replace the `image:` line of
   `compose.yaml` with the one in the new bundle's. Make any other
   `compose.yaml` change the release notes name.
3. Run `docker compose up -d`.

Keep the same folder: it has your edited `compose.yaml`. A build from
source also names its data volume after the folder, so a start from another
folder can begin with an empty volume, your data still in the old one. For
that build, stash your `compose.yaml` edits (`git stash`), check out the new
release, put them back (`git stash pop`) and run
`docker compose up --build -d`.

Nothing answers at the address until the database is up to date. When it
needs work, the container first logs a `derived_regeneration` line with
`outcome` `checking`, then
checks the whole database, which can take minutes on a large library and is
where a start uses the most memory. After that a regeneration logs a
`derived_regeneration` line when it starts and when it is done, and an index
update one `derived_index_update` line ([Observability](observability.md)).
If the container keeps restarting and `docker logs` shows only the
`checking` line, it is most likely running out of memory: check the
container's memory limit, which the supplied `compose.yaml` sets to 2 GiB.
A regeneration reads every library
again.

A **Derived regeneration required** entry changes only what preparation
rebuilds from the library, its providers and your decisions. A **Ledger
migration** entry also changes the format your answers, settings and write
history are stored in, and the same start converts them. Either way the start
takes the [restore point](#the-restore-point) first. It keeps your settings,
consents and write history, and each answer and cover choice as
[the report](#the-report) describes, drops everything preparation made, and
leaves preparation to make it again. It closes an open Resume automatic
handling request and a policy change still checking works, as
`--retire-pending` does, and Activity's notice lists what it set aside
([After a regeneration](#after-a-regeneration)). It contacts neither
Audiobookshelf nor any provider.

A **Ledger migration** entry that names what it resets cannot keep those
records. The start changes nothing until you enter the owner password on
[the waiting page](#the-waiting-page), which lists them. Your settings, write
permissions, API keys, owner password and write history are always kept.

Startup opens the existing stores, and restart recovery resumes any work that
was in flight. Reload any browser tab left open: the workspace refuses changes
from a page built for a different bundle.

### Reading the report first

To see an open Resume request or a policy change still checking works before
a regeneration closes it, run `regenerate-derived` yourself on the stopped
volume before you start the new build. It stops at its report only when one
of those is listed; otherwise it regenerates at once and prints the report as
done. It refuses while a server holds the volume. When the upgrade resets
records it cannot keep, the command changes nothing, takes no restore point,
lists what the upgrade resets and exits 1, with or without `--retire-pending`.
Start the container and finish the upgrade on
[the waiting page](#the-waiting-page).

Each library keeps its write permission, which also covers any field the new
build writes for the first time. The notice in Activity names those fields.

1. Stop the container and back up `/data`, as in
   [Before every upgrade](#before-every-upgrade).
2. Change the `image:` line as in [Upgrading](#upgrading), or for an install
   built from source build the new image with `docker compose build`.
3. Run the command:

   ```text
   docker compose run --rm mechanical-librarian regenerate-derived
   ```

4. If it stops at its report, read it, then run it again with
   `--retire-pending` ([The report](#the-report)).
5. When it prints `Regenerated.` or `Updated in place.`, start the server
   with `docker compose up -d`, which runs the image from step 2.

The command exits 0 when it regenerated, updated in place or found nothing to
do, 1 when it
refused, stopped at its report or at a reset, or could not continue, and 2 when given anything but
`regenerate-derived` with or without `--retire-pending`. Whenever it exits 1
or 2, the database is as it was. A run that exits 1 may already have taken a
new [restore point](#the-restore-point) and deleted any earlier copy; an exit
2 changes nothing at all. A run that is interrupted rolls back; run it again.
If it saved its change but could not finish closing the database, it says so
and still exits 0. Starting the server finishes closing it.

### Index updates

An **Index update** entry changes only plain indexes on derived tables, the
indexes the database is read through. When they are the only difference, the
container updates them in place when it starts, before the server opens the
database. It takes the [restore point](#the-restore-point) first, keeps every
answer, write and prepared work, reads no library again and shows no notice.
A write still under way does not stop it. If the volume fills while it takes
the restore point, it leaves the database as it was and the
[waiting page](#the-waiting-page) says the volume is too full. If the volume
or its temporary space fills while it builds the indexes, it undoes the
change and goes on as a regeneration with the same restore point.
`regenerate-derived` does the same update when you run it, printing
`Updated in place.`, with no report and no `--retire-pending`. Any
other index difference is a regeneration or a refusal. The update
keeps the restore point from the last regeneration and deletes its own copy
once it is saved. If it goes on as a regeneration, that run's copy replaces
the earlier one once it is saved. A plain index on a derived table added or
removed by hand is put right the same way.

### Working data the server refuses

If the server refuses a database that is current for this build, because its
working data no longer fits together, the container checks the database and
rebuilds the working data before the server starts. It keeps a
[restore point](#the-restore-point) and your choices. Preparation starts
again from the beginning. If the check refuses the database, nothing changes
and the start stops as before.

This happens once per build. If the server still refuses the database, that
start stops, and later starts show the [waiting page](#the-waiting-page) and
change nothing. Restore your own backup of `/data` from before the upgrade.
Do not put back the restore point from the rebuild. It holds the database as
the server refused it, so the same stop comes back.

### Writes still under way

A write the previous build sent but had not confirmed does not stop an
upgrade. When the server starts, it reads that field back from
Audiobookshelf before writing anything else to it. If the field holds the
change, it is recorded as written. If it holds the value from before, it is
recorded as not written, and your answer is written again if the next
reading asks the same question. If it holds something else, the write stops
for your decision. While Audiobookshelf can't be reached, the field waits and
is checked once it can. Nothing is sent again.

A Resume automatic handling waiting for its scan and a policy change still
checking works do not stop a start: it closes them and lists them. The
command lists them above the report and closes them only with
`--retire-pending`. Where it can tell offline, the reason
says why the work cannot finish now: writes paused, a suspension,
preparation paused, or a library no longer in the configuration. Each reason
ends with what to do; a library no longer configured has to be added back in
Settings on the previous build first.

To let the work finish on the previous build:

1. Put back the previous release's `image:` line and run
   `docker compose up -d`. Built from source, check out that version as in
   [Upgrading](#upgrading) and add `--build`.
2. With the connection reachable, wait until Activity shows the work done.
3. Stop the container, then start the new release the same way.

### The report

Before it changes anything, the command reports per library, naming works
only by item id and field, never by title, author, path or value. A start
keeps and asks again by the same rules without printing it. A list with
nothing in it is left out:

- answers not yet written, as a count, each kept if the next read asks the
  same question and asked again otherwise (an answer under an open Resume
  request or whose write stopped for your decision is asked again, so it is
  not counted);
- answers already written, as a count;
- descriptions you chose that are not yet in Audiobookshelf, each kept if
  the next read asks the same question and asked again otherwise;
- descriptions you chose before 0.40.0 that are not yet in
  Audiobookshelf, each asked again, with Automatic staying off the
  description (a description under an open Resume request or whose write
  stopped for your decision is in neither line, as above);
- cover choices not yet written, each kept if the next read offers the same
  cover and asked again otherwise;
- an original you put back or a larger copy of the current cover, not yet
  written, each asked again;
- writes stopped for your decision, which Activity no longer counts as
  needing you;
- writes Audiobookshelf may have received, as a count: each is checked in
  Audiobookshelf when the server starts and recorded as written or not, and
  none is sent again.

Counts can include answers from earlier reads, so they are upper limits. When
anything is listed above the report, the command stops after it and changes
nothing. Read the report, then run it again with `--retire-pending` to go ahead:

```text
docker compose run --rm mechanical-librarian regenerate-derived --retire-pending
```

With the flag the command closes the open Resume requests and policy checks
it listed, and prints the report again as done. The answer under a Resume it
closes is asked again. A policy change it closes reads as finished with
failures and cannot be retried.

Every run, on start or by the command, closes a write that was never sent,
and keeps your answer: the next
read writes it once if it asks the same question, and asks again otherwise. A
field whose write stopped for your decision is asked again on the next read,
or decided again by Automatic where Automatic chose it.

### The restore point

Before it changes anything, the start or the command copies the application
database, checks the copy against it, and keeps it as
`/data/regeneration-backup/epoch-<n>.sqlite3`, replacing any earlier copy.
Beside it, `epoch-<n>.files` lists the cover files then in `/data/artifacts`
and, of the replaced covers kept for Put back, only those the copied database
can still put back. The folder is private
(`0700`) and the files owner-only (`0600`). A `regeneration-backup` that is
not such a folder, or that holds anything but these files, refuses the run.
The copy is the whole application database, with the owner settings and
their secrets in store mode, so protect it as you protect your backups.

The volume needs free space for four times the application database: the
copy, the rollback journal, and crash recovery's copies of the file and
journal. Each run checks this before its first write, and a volume that
fills while it runs stops it with the same message. After an interrupted run,
while nothing has changed the database since, the copy that run left counts as
free space: the next run removes it just before taking the new copy. Any other earlier copy takes space;
deleting `/data/regeneration-backup` frees it.

While a copy is kept, every file its list names stays, so the copy and the
artifact store stay a pair. A cover file or kept original the list does not
name, whether added since or released before the copy was taken, is removed as
usual once nothing uses it. A copy without a readable list,
such as one an earlier build took, keeps every file, and so does an artifact
store configured anywhere but beside the database. An empty folder holds
nothing back.

After a **Ledger migration**, the build before it refuses the database until
you put back the copy that run took. It says "This database was upgraded by a
newer build. Start that build again, or put back the restore point. Upgrades
has the steps." A build from before that message asks for a clean rebuild
instead; putting the copy back is still all it needs. If that copy was
deleted, or a later regeneration replaced it, put back your own backup from
before the upgrade instead.

To go back to the build before the regeneration:

1. Stop the container.
2. Move `/data/private/provider-recovery.sqlite` out of the volume. The
   previous build refuses a catalogue or session database whose schema it does
   not know, when it starts or when it first uses the file. If it does, stop
   it, move only the refused file (`/data/catalogue.sqlite3` or
   `/data/private/review-sessions.sqlite`) out with any `-journal`, `-wal` or
   `-shm` file beside it, and start it again. It creates the file again; the
   next scan fills the catalogue and every browser signs in again. A
   `catalogue-<time>` or `review_sessions-<time>` folder in `/data/set-aside/`
   from a start of the new build shows which file is likely to be refused; you
   can move that file now to save the second stop.

   A provider-response, reviewer-answer or cover-download database the
   previous build refuses does not stop it: its `provider_response_store`,
   `reviewer_answer_store` or `cover_download_store` line says
   `unavailable`, and what it held is asked for or downloaded again. A
   `provider_responses-<time>`, `reviewer_answers-<time>` or
   `cover_downloads-<time>` folder from a start of the new build holds the
   file that build replaced. To use it again, stop the container, move the
   refused file out with any `-journal` file beside it and, from the volume's
   directory on the host, put that copy in its place, owned by the container
   user:

   ```text
   sudo install -m 0600 -o 65532 -g 65532 set-aside/cover_downloads-<time>/cover-downloads.sqlite private/
   ```

   Without such a folder, move the refused file out with any `-journal` file
   beside it; the previous build creates a fresh one.
3. From the volume's directory on the host, put the copy in place of the
   database, owned by the container user:

   ```text
   sudo install -m 0600 -o 65532 -g 65532 regeneration-backup/epoch-<n>.sqlite3 application.sqlite3
   ```

4. Remove the copies' lists of cover files, expanding the name as root since
   the folder is the container user's. An earlier build refuses them, and
   without them a copy keeps every cover file:

   ```text
   sudo sh -c 'rm -f regeneration-backup/epoch-*.files'
   ```

5. Start the previous build.

Anything you did in Mechanical Librarian since the regeneration is lost.
Values already written to Audiobookshelf stay written.

Mechanical Librarian deletes the restore point 30 days after its newest copy
was taken, when the server starts or while it runs. Settings shows the day,
under Access and diagnostics. Once you are satisfied with the new build, you
can delete it sooner there: Delete restore point is there only while one is
kept, and asks once more. Either delete removes the copies, their lists and
their folder and changes nothing else. A copy counts from the latest of the
time its list records, its file time and when it reached the volume, so
copying or restoring the folder only moves the day later. If the container's
clock jumps forward by more than a minute after the container started, each
copy counts from then, so a copy taken while the clock was behind is still kept
30 days. A delete that is
interrupted leaves the newest copy whole, which Settings offers again, or
nothing. Unused cover files are then removed as usual: released cover
originals within seconds while writes run, and other unused files in
`/data/artifacts` the next time the server prepares a library after a start
or, in store mode, after a settings save.

While the container is stopped, delete it by hand. The container user (UID
65532) owns it, so from the volume's directory on the host run:

```text
sudo rm -r regeneration-backup
```

After you replace or remove a key or change the owner password while the
restore point is kept, Settings offers to delete it, since it was taken before
the change; nothing is deleted until you confirm.

### After a regeneration

Preparation reads every library from the start, reusing stored
provider and reviewer answers, and a preparation pause stays. The first read of
each work keeps your answer on a field when it asks the same question, and
asks again when the choices or the value in Audiobookshelf changed. Where the
field no longer offers a choice, only a changed value or a stopped write asks
again. A title,
subtitle or series answer given before 0.40.0 is asked again when the
choices for another of the three changed. A cover
you chose that is not yet written is asked again unless the work's new covers
include the same picture and Audiobookshelf still has the cover you chose it
over. It is also asked again where the picture's match is contradicted, or is
not confirmed and you did not accept that when choosing, or where a write of
it stopped for you. For a
description you chose from the adviser, the choices are the descriptions its
sources offer and your cleanup choices. One chosen before 0.40.0 is
asked again. Activity keeps your rows, every write and every "no change
required" row, but loses Automatic's other rows from before the
regeneration. Provider recovery jobs from before it fail closed.

Events links to the upgrade notice in Activity’s Progress view. Until dismissed,
it lists any reset records first under "The upgrade reset:". It counts the answers the latest
run kept and asked again, and lists what every run since you last dismissed it
set aside: each Resume request it closed,
with its work and field; a policy change it stopped; and each description chosen before 0.40.0 and each Put back or
larger cover copy it asks again. It also says how many writes Audiobookshelf
may have received just before the upgrade, each checked there as
[Writes still under way](#writes-still-under-way) describes, how many
questions the reviewer was asked that it had not answered before, which fields
the new build writes for the first time, and, while the restore point still
holds the copy the latest run took, the day it is deleted, with a link to
delete it in Settings. A listed work that has been
read again links to the field it asks again in Library, as Attention does.
The Attention rail shows one sentence, never the writes checked in
Audiobookshelf: the new fields', when there are any, or else its first,
which counts what the upgrade reset when it reset anything.

## Clean rebuild

A clean rebuild means starting the application with an absent application
database and an empty artifact store. It is needed when the changelog says
**Clean rebuild required**, or when startup refuses the application database
because it has no ledger record or a ledger format this build cannot convert.
An upgrade that resets some records is not a clean rebuild: it keeps the
database and asks for the owner password on
[the waiting page](#the-waiting-page).

What you lose from Mechanical Librarian: reports, proposals, review cases,
owner and automatic decisions, consents, cover work, guarded-write history and
preparation progress. In store mode you also lose the owner settings, because
they live in the application database. Audiobookshelf is not touched: values
already written stay written. Preparation regenerates reports and review cases
from the library.

### File mode

File mode is selected whenever `/data/config.json` exists.

1. Stop the container and back up `/data`.
2. Move the old `/data` contents somewhere outside the volume and keep them
   offline if their history matters. The new build will not read them.
3. Put back only `config.json`, and the earlier answers and covers if you
   are [keeping them](#keeping-earlier-answers). Leave the secret, password-hash
   and TLS mounts it names as they are. If a changelog entry names a new configuration
   version, write that version instead; see
   [Configuration](../reference/configuration.md).
4. Start the container. It creates fresh stores, and preparation regenerates
   reports.
5. Sign in, then grant consent again in Activity before anything is written.

### Store mode

Store mode is used when `/data/config.json` is absent. Owner settings are in
the application database, so a clean rebuild repeats first-run setup.

1. Stop the container and back up `/data`.
2. Move the old `/data` contents out of the volume, or start with a new empty
   volume. First-run setup only starts on an empty volume, or on one that
   holds nothing but [kept answers and covers](#keeping-earlier-answers).
3. Start the container. Read the new setup claim token from
   `docker compose logs mechanical-librarian`.
4. Complete the setup steps in
   [First-run setup](deployment.md#first-run-setup). The variables in your
   `compose.yaml`, or your `review-bootstrap.json`, are reused as they are.
5. Grant consent in Activity before anything is written.

### Keeping earlier answers

This step is optional and works in both modes. Three files in `private/` hold
what preparation reuses instead of asking again: `provider-responses.sqlite`,
the answers your sources gave ([Held provider
answers](metadata-report.md#held-provider-answers)), `reviewer-answers.sqlite`,
the answers your reviewer gave, and `cover-downloads.sqlite`, the covers your
sources offered. None holds decisions or anything the new build depends on.
Leave `activity-facts.sqlite` and `mount-census.sqlite` behind: they are not
kept files, and the new build writes Activity's facts and walks each mount
again. A volume last run by a build before 0.37.0 has none of them, and one
before 0.40.0 has only the first.

1. Before you move the old contents away, copy whichever of the three files
   exist out of the stopped volume to a directory outside it. Copy each
   file's `-journal` file with it when there is one: it holds a write the
   file needs to undo.
2. In the emptied or new volume, create `private/` with mode `0700` and put
   the files back inside it with mode `0600`, all owned by the container user
   (UID 65532). Put nothing else in `private/`. In store mode, put nothing
   beside it in the volume either; file mode keeps `config.json` there. From
   the volume's directory on the host, with your copies in
   `~/kept-answers`, create the directory and then install each file you
   copied, journals included, one command per file:

   ```text
   sudo install -d -m 0700 -o 65532 -g 65532 private
   sudo install -m 0600 -o 65532 -g 65532 ~/kept-answers/provider-responses.sqlite private/
   sudo install -m 0600 -o 65532 -g 65532 ~/kept-answers/reviewer-answers.sqlite private/
   sudo install -m 0600 -o 65532 -g 65532 ~/kept-answers/cover-downloads.sqlite private/
   ```

3. Continue with the steps for your mode.

In either mode, a `private/` with another owner or mode stops startup. In
store mode, first-run setup also refuses to start if `private/` holds anything
else or any of the files has another owner or mode. When the container
starts, a file at mode `0600` written by a build with another schema is moved
to `/data/set-aside/` and a fresh one is created, unless a `-journal`, `-wal`
or `-shm` file is beside it. A damaged file never stops startup:
Mechanical Librarian asks for or downloads again what it would have held, and
the file's `provider_response_store`, `reviewer_answer_store` or
`cover_download_store` line says `unavailable`
([Rebuilding one store](#rebuilding-one-store)).

## Rebuilding one store

Some refusals affect one store only. Fix only that store.

When a build changes the schema of any database but the application database,
the container moves the old file into `/data/set-aside/` when it starts and
creates a fresh one. A `store_set_aside` log line names the store. The next
scan fills the catalogue, pending provider retries are lost, every browser
signs in again, kept answers and covers are asked for or downloaded again, and
each mount is walked again.
Each folder is deleted at a later start once 30 days old, counted from the
later of the time in its name and when it reached the volume, and from a
clock jump forward the container saw since it started, as for the restore
point. Until then a
cover-download copy holds up to 8 GiB of covers, and the fresh store grows
beside it; delete its folder to free the space sooner.
A provider-response, reviewer-answer, cover-download or mount-census database
with a `-journal`, `-wal` or `-shm` file beside it is not moved: it reads as
`unavailable` for that run, and a later start moves it once nothing is beside
it. One of another schema at any mode but `0600` is never moved and reads as
`unavailable`.

| Refused | What to do |
| --- | --- |
| Session database (`/data/private/review-sessions.sqlite`) | Follow [Session database refused](backups-and-recovery.md#session-database-refused). |
| Incomplete first-run setup state, or an application database an earlier build left half made when its first start was stopped | Start setup again on an empty `/data` volume. |
| Configuration document | Replace it with the current version (`config-v14` or `review-bootstrap-v2`). No conversion is provided. |
| Startup variable | The log names the variable. Correct or remove it in `compose.yaml`, then run `docker compose up -d`. The rules are in [startup variables](../reference/configuration.md#startup-variables). |
| Catalogue (`/data/catalogue.sqlite3`) or provider-recovery database (`/data/private/provider-recovery.sqlite`) | Damaged, unreadable, or not the runtime user's own file: stop the container, move the file aside with any `-journal`, `-wal` or `-shm` file beside it, and restart. |
| Provider-response, reviewer-answer or cover-download database (`provider-responses.sqlite`, `reviewer-answers.sqlite` or `cover-downloads.sqlite` in `/data/private/`) | Damaged, or not the runtime user's own file. It never stops startup: while refused, every provider request goes live, every reviewer request is sent or every cover is downloaded, and a `provider_response_store`, `reviewer_answer_store` or `cover_download_store` line says `unavailable`. To use it again, stop the container, move the file aside with any `-journal`, `-wal` or `-shm` file beside it, and restart. A fresh store is created, and what it held is asked for or downloaded again. |
| Activity-facts file (`/data/private/activity-facts.sqlite`) | Never refused and never stops startup. A file that is damaged, left unfinished because the container stopped while it was first being written, of another format or build, made from an application database whose ledger state differs, or not the runtime user's own `0600` file is deleted and written again in the background, and Activity answers as before meanwhile. This rebuild happens once per run: if the file is refused again, or a write to it fails (for example on a full disk), Activity stops using the file until the container restarts and still answers correctly, more slowly. Fix the cause, such as freeing space, and restart; if the path is a directory, remove it and restart. |
| Mount-census database (`/data/private/mount-census.sqlite`) | Damaged, or not the runtime user's own file. It never stops startup: files on disk cannot be shown, and a `mount_census` line says `failed` with the code `store`. Move the file aside with any `-journal` file beside it. Within an hour a fresh store is created and each mount is walked again. |

On a volume not yet set up after a clean rebuild, setup starts only on an
empty volume or on one whose `private/` holds kept stores. It also starts when
`private/` is empty beside a `set-aside/` folder holding only kept stores a
start moved. If moving a store aside by hand leaves `private/` empty, remove
it, unless that folder is there.

## Changes that need owner action without a rebuild

- **A different Python can need a regeneration.** If the new build's Python
  has different Unicode data, the container regenerates when it starts
  ([Compatibility](../reference/compatibility.md#the-clean-state-rule)), as
  in [Upgrading](#upgrading).
- **An install that mounts `review-bootstrap.json` moves its values or keeps
  the file.** The supplied `compose.yaml` sets `ML_ORIGIN` and does not mount
  the file. Either write the file's values as
  [variables](../reference/configuration.md#startup-variables) in
  `compose.yaml`, giving each mount the name it has in the file, or keep the
  file with [the override](deployment.md#the-bootstrap-file). A mount name
  with a hyphen keeps the file. With neither done, the container does not
  start while a library uses a mount no variable names. Your saved settings
  stay as they were, each library's mount name included, and it starts once
  the variables are there. The upgrade runs before this check, so the
  database may already be updated: to go back to the earlier build instead,
  follow [The restore point](#the-restore-point).

## The waiting page

When a start cannot go ahead, the container keeps running, leaves the
database as it was and shows one page at its usual address that says why and
what to do. A start that stopped during an index update or a regeneration may
already have taken a new [restore point](#the-restore-point) and deleted any
earlier copy, or removed the copy an interrupted run left to make room for
one. The page needs no sign-in and shows nothing from your library.
`/health/ready` answers `503 upgrade_waiting`, so Docker reports the container
unhealthy once its 10-minute start allowance has passed, `/health/owner`
answers `503 needs_owner` at once, and the log has one
`upgrade_waiting` line naming the reason
([Observability](observability.md)). Each start makes one attempt; if another
container holds `/data`, it waits up to 10 minutes first, and up to 10 more
before it moves a store aside; nothing answers at the address until then. After you act, restart the container:
that is the next attempt. The page that lists what an upgrade resets is the
exception: it has a form for the owner password, and Finish upgrade makes
the next attempt without a restart. It allows five password attempts from
one device, and 100 in all, in any five minutes.

| The page says | What to do |
| --- | --- |
| "The /data volume is too full to upgrade the database. Free some space, then restart the container." | Free space for four times the database ([The restore point](#the-restore-point)), then restart. |
| "The database failed SQLite's integrity check, so nothing was changed. Restore your backup of /data, then restart the container." | Restore your backup, as in [Backups and recovery](backups-and-recovery.md). |
| "/data/regeneration-backup is not a private folder Mechanical Librarian made. Move it out of /data, then restart the container." | Do as the page says. |
| "Another container is using /data. When it stops, restart this one." | Let the other container or `regenerate-derived` run finish, or stop it, then restart. |
| "This database was upgraded by a newer build. Start that build again, or put back the restore point. Upgrades has the steps." | As in [What is refused](#what-is-refused). |
| "Mechanical Librarian could not check or upgrade the database, so nothing was changed. Restart the container to try again. If this page comes back, restore your backup of /data." | Restart once; if the page returns, restore your own backup of `/data`. After a rebuild at start, do not use the rebuild's restore point: see [Working data the server refuses](#working-data-the-server-refuses). |
| "User 65532 cannot use the database in /data, so Mechanical Librarian did not start. Do not restore a backup. Make that user the owner of everything in /data and set application.sqlite3 to mode 600, then restart the container. Upgrades has the steps." | Stop the container. In the volume's directory on the host, run `sudo chown -R 65532:65532 .` and `sudo chmod 600 application.sqlite3`, then start it. If you [run it as another user](deployment.md#a-data-folder-on-the-host), use that one. |
| "A database was partly moved to /data/set-aside/. Do not restore a backup. Free space on /data or fix its ownership, then restart the container to finish the move." | Free space, or give the runtime user ownership of `/data`, then restart. |
| "Nothing has been changed yet. This upgrade resets what it cannot keep:" and a list | Read the list, enter the owner password and choose Finish upgrade. Mechanical Librarian starts a few minutes later, and the link on the next page opens it then. To keep everything as it is, start the previous build again. |
| "This database has no owner password yet, so the upgrade cannot finish. Start the previous build, finish setup, then start this build again." | Do as the page says. |
| "The owner password in this database is stored in a form this build cannot check, so the upgrade cannot finish. Start the previous build, set the owner password again in Settings, then start this build again." | Start the previous build and sign in. Open Settings → Access and diagnostics and use Owner password to set the password again ([changing the owner password](deployment.md#changing-the-owner-password)). Then start this build again. |
| "The owner password hash file could not be read, or holds no usable Argon2id hash, so the upgrade cannot finish. Correct the file, then restart the container." | Check that `review.owner_password_hash_file` names the file, that it is a regular file only its owner can read, and that it holds one Argon2id hash. [Forgotten owner password](deployment.md#forgotten-owner-password) shows how to write one. Then restart the container. |

## What is refused

The container does not start the server on the application database in these
cases, in file and store mode alike, and changes nothing. A newer build's
database shows the [waiting page](#the-waiting-page); a clean rebuild, and a
database whose tables for your answers and settings were altered by hand or
by another tool, still exit with one line on standard error and exit
status 1. A database prepared by another build, or stored in an earlier
format this build converts, is regenerated or migrated as the container
starts ([Upgrading](#upgrading)):

| Startup says | Cause | What to do |
| --- | --- | --- |
| "This database was upgraded by a newer build. Start that build again, or put back the restore point. Upgrades has the steps." | A newer build converted your answers and settings to its format | Start that build again, or put back the [restore point](#the-restore-point) its upgrade took; if a later run replaced it, your backup from before the upgrade |
| "This database is from a build this one cannot read, so it needs a clean rebuild. Upgrades has the steps." | Your answers and settings are stored in an earlier format this build cannot convert, or in one from before this format existed | [Clean rebuild](#clean-rebuild) |
| "The database's records do not match this build, so nothing was changed. Start the build that made it, or restore your backup of /data." | A table or trigger that keeps your answers and settings was altered or removed, by hand or by another tool, or the text describing the database's tables is damaged | As the message says; see [Backups and recovery](backups-and-recovery.md) |

Everything listed under
[Not supported](../reference/compatibility.md#not-supported) is refused. Two
upgrade-specific cases:

- Editing rows, pointers, schema or artifact files to force a store open is
  refused at the next open, or produces state the runtime will not trust.
- Restore only into a build whose schemas match the backup; see
  [Backups and recovery](backups-and-recovery.md). Otherwise follow what
  startup says: a regeneration or a clean rebuild.

`scripts/qualification_state_bridge.py` is a maintainer tool for private test
state, not an upgrade path.
