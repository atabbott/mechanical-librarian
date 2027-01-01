# Current book catalogue

The catalogue is a bounded, read-only snapshot of the configured
Audiobookshelf book libraries. Review preparation refreshes it before building
[metadata reports](metadata-report.md), and every later stage checks its items
against it.

The `RefreshCurrentCatalogue` operation reads no provider credential and never
writes to the target or media. Preparation runs it one library at a time, in
store mode and file mode alike. Contributors can run it as the
`catalogue-refresh` scenario, and read it with `catalogue-list` and
`catalogue-get`, from the
[contributor workbench](../development/contributor-workbench.md); those three
need a configuration file.

## Generations

- The catalogue holds at most 10,000 entries.
- A new generation is published in one SQLite transaction after the summary and
  detail `updatedAt` values are validated. The previous generation stays
  readable until then.
- A second refresh against the same database returns busy. It does not wait or
  retry.
- When the catalogue is busy as preparation checks a book, preparation tries
  that book again at least 10 seconds later, three tries in all, before
  failing it with the transient code.
- Changes in Audiobookshelf after the observation window are not part of that
  generation.
- A configuration change makes the catalogue report `catalogue requires
  refresh`; it never adapts a current generation silently.

Every scan reads Audiobookshelf's list of the library's works. It reads a
work's details again only when the work is new or its row in the list changed.
A scan compares the row because renaming a tag, genre, author, series or
narrator across the library changes the row but does not move the work's
`updatedAt`. Reordering a work's tracks changes neither, so every work's
details are also read again at least once a day. When preparing a work finds
that its files have changed since the catalogue last read them, the next scan
reads that work's details again without waiting for the daily read. Every
work is read on the first scan after Mechanical Librarian starts or settings
are saved, and after a settings change that affects how the catalogue is read.

The database accepts only its exact current schema
([current versions](../reference/compatibility.md#current-versions)). When a
build changes it, the container moves the old file to `/data/set-aside/` as it
starts and the next scan fills a fresh one
([Rebuilding one store](upgrades.md#rebuilding-one-store)). A damaged or
tampered file fails closed; create a clean database
([clean-state rule](../reference/compatibility.md#the-clean-state-rule)).

## Entries

Each entry keeps a canonical fingerprint of the Audiobookshelf values that can
affect review evidence or currentness: item and library identity, reviewed
metadata, cover identity, file identity, media presence and media revision.
Playback, bookmark and progress fields are excluded.

When Audiobookshelf supplies a stable EPUB revision, item activity timestamps
do not invalidate completed work. When it does not, or a cover has no
independent revision, the item timestamp is kept as a conservative fallback so
changed bytes never reuse stale evidence.

Each entry also keeps Audiobookshelf's `addedAt` time and, when its media was
read, its media size in bytes (the ebook file, or the sum of the audio files
Audiobookshelf plays) and format, even for an item that is not prepared, such
as a PDF. An entry in a mounted library keeps the mount's name whatever its
classification; only an eligible entry is prepared. None of these is part of
the fingerprint, so none prepares an item again;
[Duplicates](../product/duplicates.md) reads them to compare copies.

For each item in a mounted library the catalogue keeps the book files
Audiobookshelf lists under it, as paths within the library's folder with their
sizes, from the same details. The list is unknown when Audiobookshelf gives
none, gives more than 1,152 files, or gives a file without a usable path or
with one over 4,096 bytes, and when it would take the paths kept for the
library past 32 MiB; an item with an unknown list is prepared as before.
For each library it keeps the library's folders, whether Audiobookshelf holds
audiobooks only in it, when it was last read, and the folders of the
connection's other libraries. [Files on disk](#files-on-disk) reads these.

An item is an audiobook when it holds audio files Audiobookshelf plays
(`audioFiles` members not marked `exclude`); `has_audio` records exactly that.
An empty or wholly excluded list is not audio.

An item holding both audio and an ebook is a recording with a supplementary
ebook, as Audiobookshelf shows it, and is prepared as the audiobook. A single
EPUB beside it is read only as corroborating evidence in the report's
`companion` section; any other ebook shape is ignored and never makes the
recording unpreparable. The ebook files' identities and revisions are part of
the fingerprint, so an edited EPUB re-prepares the item while playback does
not.

Discovery and current-item validation share one normalizer for the EPUB
location and opaque file identity, so nested, flat and path-only records bind
the same inputs. Disagreement or path traversal makes the item ineligible or
fails before any write gate. This parsing grants no media access or write
authority.

## Items that are not prepared

An item whose details are read but which is not prepared keeps the reason in
`excluded`, and needs attention:

- `too_many_audio_files`: more than 512 audio files Audiobookshelf plays.
- `format_not_prepared`: the ebook, or one of the audio files, is in a format
  that is not read.
- `files_not_located`: a file's reported path, name and item folder disagree or
  leave the library's folder, or two audio records are the same file.
- `ebook_shape_not_prepared`: Audiobookshelf names no single ebook file.
- `title_unreadable`: the title is empty, too long, untrimmed or holds control
  characters.
- `several_ebook_files`: Audiobookshelf lists another file of the main ebook's
  format under the item, so it holds several books. The other reasons come
  first.

The first unusable file decides the reason. In a library with no media folder
an item's files keep no reason, and an audiobook with a readable title needs no
attention. The reason is not part of the
fingerprint. [File health](../product/file-health.md) lists these items; one
with too many audio files is also enrolled in the scan and stops there.

A prepared work that becomes `several_ebook_files` leaves its case, and Works,
in the scan that finds it; for any other reason that takes a second scan.
Writes still waiting for it close, and one that may have reached
Audiobookshelf is read back and never sent again. A write can still be sent
between the extra file's arrival and the next scan, and between an upgrade
that brings this rule and its first scan. To put the work right, give each
book its own folder, rescan the library in Audiobookshelf, then scan it again.

Three cases are not found. Two books in different formats in one folder look
like one book in two formats. Ebooks beside an audiobook are its companions.
An item whose list is unknown is not checked. Two copies of one book, such as
`Title.epub` beside `Title (1).epub`, do count as several.

## Files on disk

Once a scan has read every library on a mount's connection, a background
thread walks the mount, then walks it again once a day. It opens folders, not
files, and reads each book file's name, size, dates and identity on the file
system. The result is kept in `/data/private/mount-census.sqlite`, and the page
shows the last finished one while a new walk runs.

- **What counts.** Files with an ending Audiobookshelf reads as audio or ebook,
  and book formats it does not read, such as AZW and FB2. Names starting with a
  dot, `@eaDir` and unfinished downloads are left out. So is a folder that
  holds an `.ignore` file, with everything in it; one in the mount's own folder
  has no effect, as in Audiobookshelf. Links are counted and never followed.
- **When a file is listed.** Audiobookshelf's lists on that connection do not
  hold it, a scan read them at least an hour after a walk first saw the file,
  and it is still there unchanged. A new file therefore shows after a later
  scan, and one in an existing item's folder after that item's details are
  next read, up to a day later. Until then it is counted as recent. An extra
  file inside an item is listed from the item's own list, with no wait.
- **What is not compared.** A file in an item whose list is unknown, or in a
  folder of an Audiobookshelf library that is not set up here, whatever its
  media type, is only counted. When Audiobookshelf's answer does not give such
  a library's folder readably, that is every file no list holds.
- **After a failure.** A mount whose check fails is tried again an hour later.
  The others go on as usual.
- **Library folder.** One of the library's folders in Audiobookshelf must be
  the mount's service path. Otherwise nothing is compared.
- **Limits.** 1,000,000 names, 200,000 folders, 100,000 names in one folder, 64
  folders deep, 250,000 book files, 64 MiB of their paths and 30 minutes. A walk that meets one, or a
  folder it cannot open, still gives its figures, read as "at least". At most
  50,000 files a mount are listed.
- **Failure.** A mount that cannot be opened, or that holds no book file while
  Audiobookshelf lists one there, is tried again after an hour. A
  share that does not answer holds up no request or scan, and a stop by two
  seconds at most.

### Files that hold the same bytes

After each day's walks, the same thread reads the book files whose size
another file on a mount shares, to prove which are copies of one another
([Duplicates](../product/duplicates.md)). It opens no other file.

- **What is read.** A file over 2 MiB is first sampled: its first and last MiB
  are hashed together. It is read whole only while another file's samples still
  match. A smaller file is read whole at once. Paths that are one stored file
  (one device and inode) are links: one is read for all of them. Two files are
  the same file only when the SHA-256 of their whole bytes is equal.
- **How.** Each file is opened read-only below the mount without following a
  link, as preparation opens media, and only while its device, inode, size and
  modification time are what the walk saw. If any of them, or its change time,
  differs when the read ends, the file is kept as changed and proves nothing.
  A path that is not valid UTF-8, holds a backslash or is over 1,024 bytes is
  not opened. The mount need not be read-only, so a read may change a file's
  access time. Only mounts whose last walk finished and was compared with
  Audiobookshelf are read; another waits until it is back.
- **Budget.** A day's runs share 20 GiB and 30 minutes, read a MiB at a time.
  Each run keeps its own bytes and seconds, those of a read that was ended
  included. A read in progress counts them about once a minute, between two
  MiB, without holding a transaction. A crash loses what was read since, and
  more time when the disk had stopped answering. The day's runs are never pruned. A run interrupted by a restart, a
  stop or a settings save goes on at the next check with what is left of that
  day. A file larger than what is left waits for the next day while smaller
  files are read. A file over 20 GiB has only its ends read, never the whole
  file. The day's first read, when it runs out of the day's time, is not
  tried again until the file changes; one that began after others and ran out is read
  first on the next day. A file that could not be opened, or that changed while it was
  read, is tried once on each later day; a failed open counts no bytes. A stop
  ends a run within one MiB. What each read found is kept at once, so no
  finished file is read again. No store is locked while a file is read.
- **What is kept.** The digests, never the bytes, for each file as it was
  read, against its device, inode, size and modification time. A file that
  changes is read again at the next run after a walk sees it; an edit that
  keeps the size and the modification time keeps the old digest. A digest
  counts for a work's file only while the size Audiobookshelf states for it,
  when it states one, is the size read. Digests are compared and never shown, logged or exported.

Nothing is prepared, decided or written from this.

## Items that cannot be read

An item Audiobookshelf lists but cannot give usably is kept as an unread
entry: present, needing attention, with nothing to prepare. Its `unread` code
says why: `no_media` (Audiobookshelf marks it missing or invalid, for example
a book with no audio or ebook file), `unreadable` (its details are not valid
JSON or fail the media, metadata or author checks), `oversized` (its details exceed
`target_response_bytes`), or `changed` (its identity or `updatedAt` moved
between the list and the detail, or the detail answered 404). It is named from
its detail's title, else the list's title, else
`Untitled work`. Every other item in the library is still read.

A whole library fails only for conditions of the library itself, each with a
closed code: `library_unavailable` (no such book library),
`library_too_large` (past the 10,000-item cap), `response_too_large` or
`response_unreadable` (the library list or a page). A 401, 403, other non-200
status (except an item's 404), non-JSON answer or transport error on any request stays a
[connection failure](#connection-failures).

## Privacy

List output carries `eligible`, `ineligible`, `ebook` or `audio` facets and
never a path. An exact lookup may include the service-relative media path. The
catalogue also keeps each mounted item's folder path within its library, and
the paths of its book files. An [identifiers
file](../reference/identifiers-file.md) row is matched against it in memory,
and [Duplicates](../product/duplicates.md) shows it, joined to the mount's
service path, for each compared copy. Errors are value-free, and logs redact
titles, authors, identities, paths and credentials.

## Connection failures

When preparation meets a target TLS, authentication, authorization or
availability failure, it records a value-free condition for that connection
and pauses only that connection's queued work. Completed review packages stay
visible.

When Audiobookshelf does not answer, preparation checks the connection again
by itself after 1 minute, then 5 and 15 minutes apart, then every hour, and the
notice says when the next check is due. **Check connection again** checks at
once. A refused certificate, key or access waits until you fix it and select
**Check connection again**. The probe uses the configured TLS client, requires
a bounded Audiobookshelf JSON response, and shows no endpoint, credential, path
or raw transport error. A restart returns an interrupted check to paused, never to
recovered, and checks an unavailable connection again within a minute.

## Batches

A current generation can be frozen into a foreground evidence batch; see
[ebook evidence batches](ebook-evidence-batches.md).
