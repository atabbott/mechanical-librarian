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
  decision.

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
