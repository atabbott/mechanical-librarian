# ADR-0121: Count the book files on a mount beside Audiobookshelf's lists

- Status: accepted (2026-12-27, the owner's own answer)
- Date: 2026-12-27
- Owners: project maintainers
- Issues: #1344
- Amends: ADR-0031 (its amendment of the same date)
- Supersedes: none
- Superseded by: none

## Context

Audiobookshelf makes one work of each folder, so several books in one folder
become one work with extra files, and it leaves out files whose format or
name it cannot read. Neither shows in Mechanical Librarian, which reads only
what Audiobookshelf lists: a library looks complete while books on disk are
in no work, and a work of several books can be matched, decided and written as
if it were one.

Audiobookshelf already gives the book files of each item in the detail a scan
reads. What it does not give is a list of what it left out. That needs a look
at the folder itself.

The owner's decision of 2026-10-24 on #1344 allows a read of names, sizes and
modification times on a mount, and that of 2026-10-31 adds a file's identity
on its file system, to tell a link from a copy. Neither allows opening a file.

## Decision

1. **The lists are catalogue facts.** The catalogue keeps, for each item, the
   book files Audiobookshelf lists under it, from the detail a scan already
   reads. No request is added.
2. **An item of several books is not prepared.** When an item without audio
   lists another file of its main ebook's format, it is excluded as
   `several_ebook_files`, and its case is retired in the same scan
   ([ADR-0031](0031-persisted-review-preparation.md)).
3. **A walk that opens folders only.** One background thread walks each mount
   once a scan has read its libraries, then once a day. It opens each folder
   below its parent without following a link and reads each file's name, size,
   modification time, device and inode with `lstat`. It opens no file and
   changes nothing. A link is counted, not followed. Entries, folders, depth,
   files, their paths and time are bounded; a walk that meets a bound reads as
   "at least". One that finds no book file where Audiobookshelf lists some says
   nothing about the mount, as below a volume that is not mounted.
4. **Audiobookshelf's rules decide what counts.** Names it ignores, and a
   folder below the mount's own that holds `.ignore`, are left out.
5. **A file is listed only on a claim that holds.** A file is "not added" when
   no list on its connection holds its path, it lies in no item whose list is
   unknown and in no folder of an Audiobookshelf library that is not set up
   here (one whose folder cannot be read could hold any file),
   Audiobookshelf was read at least an hour after a walk first saw
   the file as it is, and it is still there. No time from the file system or
   another machine is trusted. Every other file is counted, not listed.
6. **A store of its own.** `/data/private/mount-census.sqlite` holds each
   mount's last walk and result. The device and inode numbers are kept to know a
   file again. It is made by the first check after a scan,
   never when the server is composed, so a stopped setup can still be resumed.
   The page reads the last finished result while a new walk runs. The store can
   be lost: the next check fills a fresh one.
7. **Names stay on the signed-in page.** A path leaves the store only in the
   answer to a signed-in request. Events carry a closed outcome and code.
8. **Nothing depends on it.** The figures and the list inform the owner. They
   decide, write and prepare nothing. A walk that a network share holds up
   delays no request and no preparation, and a stop by two seconds at most.

## Consequences

### Positive

- The owner sees each book file Audiobookshelf has not added, and why.
- A work of several books is no longer decided or written as one book.

### Negative

- Such a work leaves Works until its files are put right.
- Disks that have spun down wake once a day.
- A copy of the names on each mount is kept in the private folder.
- A mount's first files to check appear an hour or more after its first walk.
- A share that never answers holds one thread until the process ends.

### Neutral or deferred

- Books of different formats in one folder read as formats of one book, and
  ebooks beside an audiobook as its companions. Neither is found.
- An item whose list Audiobookshelf does not give usably is prepared as before.
- Proving that two files are the same needs their content, so it is a separate
  decision: the amendment below.

## Alternatives considered

### Excluding the item after two reads, like an absent one

A library that is read once a day would go on deciding and writing for the
wrong book for a day. The list is a statement by Audiobookshelf, not something
missing from an answer, so one read is enough.

### Trusting the change time of a file and its folders

It would let the first comparison list files. Some shares give a creation time
in its place, and it needs the clocks of two machines to agree. The time a walk
first saw the file needs neither.

### Tables in the application database

A walk writes up to 250,000 rows. They would take the write lock preparation and
decisions need, and join the restore point of data that can be read again.

### Counting when the page is opened

A walk of a large share takes minutes, and a request must not wait for one.

## Validation

- The comparison's rules, the walk's bounds and link handling, the store's
  admission and interruption, and the worker's stop each have tests, and one
  run goes from a real folder and recorded Audiobookshelf answers to the page.
- A test that watches every open shows that only folders are opened.
- With a marker in a file's name, no event, error or support bundle holds it.
- 100,000 local files are walked in under a second and compared in about a
  second. A share is slower: the bound is 30 minutes.
- The owner checks the figures against a real mount before release.

## Amendment: hash the files whose size another shares (#1344)

Status: accepted (2026-12-28, the owner's own answer)

The owner's decision of 2026-10-31 allows a file to be opened to hash it, only
when its size ties with another file's, read-only and within a run's budget.
Duplicates needs that proof: titles and authors say two items may be one work,
not that they hold the same file, and they say nothing of a copy Audiobookshelf
never added or a second copy inside one work.

1. **What is opened.** Only a book file the last walk saw whose size, above
   zero, another file on a mount shares. Paths that are one stored file (one
   device and inode) are links to it: one path is read for all, and a link is
   never called a copy. One name on disk that two mounts show is one file,
   neither a copy nor a link. A path that is not valid UTF-8, or that `local_media`
   refuses (a backslash, or over 1,024 bytes), is not opened and is kept as not
   read. Nothing else is opened. Only mounts whose last walk finished and was
   compared with the catalogue are read; a mount away or not compared is left
   out until it is back.
2. **When.** Once a day, by the census thread, after every mount's walk has
   finished. The budget is a day's: its runs share 20 GiB and 30 minutes. A run
   interrupted by a stop, a restart, a settings save or a crash goes on at the
   next check with what is left of the day. Each run stores its own bytes and
   seconds, those of an ended read included; a read in progress notes both about
   once a minute, with no transaction across the read, and the day's runs are never pruned. The
   simplest skip rule: a read larger than what is left waits for the next day
   while smaller reads go on; a read larger than a whole day's bytes is kept as
   `too_large` (so a file over 20 GiB has only its ends read). A read cut by
   time is `too_slow` only when no earlier read took time from the day; any other
   is `cut` and read first on the next day, before any other of its size, so it is decided within two days and
   holds back no larger file for long. `too_large` and `too_slow` stay until the
   file changes. A file that could not be opened, or that changed while it was
   read, is tried once on each later day. A failed open counts no bytes. The
   comparison is finished only when the last run reached its end and read every
   mount set up.
3. **How.** As preparation opens media: below the mount, component by component,
   without following a link, read-only. The file is read only while its device,
   inode, size and modification time are what the walk saw. It is read a MiB at
   a time; the stop and the time bound are checked before each MiB. If its
   identity, change time included, differs when the read ends, it is kept as
   changed and proves nothing. No change time is stored. The open is read-only,
   but the mount need not be, so a read may change a file's access time. A
   digest stands while device, inode, size and modification time are unchanged:
   an edit that keeps the size and the modification time keeps the old digest,
   so a copy is as current as the last daily look.
4. **Steps.** A file over 2 MiB is first sampled: the SHA-256 of its first and
   last MiB together. It is read whole only while another file's samples match
   its own. A file of 2 MiB or less is read whole at once. Two files are the same
   file only on two equal SHA-256 digests of their whole bytes. Samples only
   rule a copy out.
5. **Resumable without locks.** Each read's result is kept as soon as it is
   known, against the file's identity, so no finished file is read again while
   it is unchanged. No store is locked while a file is read.
6. **What is kept and shown.** The store becomes `mount-census-v2`: it adds the
   digests and the runs. Digests are compared, never shown, logged or exported.
   Duplicates (`review-duplicates-v2`) shows the proof: works of one file are
   one Same file group whatever their titles, and a file not added or inside a
   work is listed in its work's group at its path, naming the work it equals
   (at most 50 such files a group, with the number left out). A digest counts
   for a work's file only while the catalogue's size, when stated, equals the
   size read; catalogue and walk paths pair as the census pairs them, Unicode
   forms included. The answer says whether the day's comparison is finished,
   in progress or not started, and how many files could not be read. An audiobook's copy is a folder that holds a
   copy of each of its files and no other book file that the count sees. A folder of several books is never
   offered to move whole.
7. **Meaning.** The digests inform the owner. They merge, decide and write
   nothing, and change no identity.

The ledger and derived state do not change. A store of the first version is set
aside at start and the mounts are walked and hashed again.

Disks are woken for the run as for the walk. A share that hangs during a read
holds the census thread, as a walk does.
