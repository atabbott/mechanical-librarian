# Duplicates

Duplicates lists the works whose book is held more than once in the library
folders, and for each one the copy to keep and why. It is read-only. Nothing is moved, deleted or
written: you move the copies you do not want out of the library folder, then
rescan the library in Audiobookshelf. The view is the third Library view,
beside Works and Covers.

## Which copies are one work

A copy is any current catalogue item whose folder Mechanical Librarian can
see: its library is mounted and Audiobookshelf states the item's folder. That
includes a PDF, an item that needs attention and one not prepared
yet. An item with included audio is an audiobook, even with an EPUB beside
it; every other copy is an ebook. A group never mixes the two: an ebook and an audiobook of one
work are listed under "Ebook and audiobook pairs", apart from the groups.

Two copies are one work when their titles and authors agree at the chosen
Match level. Titles are compared after Unicode normalisation, case folding,
collapsing white space and reading typographic quotation marks as straight
ones. Authors are compared the same way, with dotted initials folded ("J. R.
Example" is "J R Example").

- "Same title and every author" needs equal titles and the same set of
  authors.
- "Same title and any author", the default, also joins a title with one
  decoration the other lacks, such as a year or a series in brackets or a
  subtitle, when one author list contains the other. Two lists that each name
  an author the other lacks are not joined.

When more than 64 copies share a title, with or without one such decoration and
counting ebooks and audiobooks together, that title joins only copies with the
same title and the same set of authors, at either level. It joins no copy
without an author.

At both levels a title marked as an abridgement, translation, adaptation or
other variant joins only an identical title, and an omnibus, box set or
numbered collection never joins one of its volumes. Works whose files are
proven to be the same file (see [Copies that are not works](#copies-that-are-not-works))
are one group whatever their titles and authors, and a group that holds them
joins any other group either of them is in. A copy is in at most one group, and
the copies in a group are joined by title or by file, directly or through
another copy in it. The level is held in the
page address and never stored.

## Tiers

- Same file: the files' contents are identical. Either a current report read
  both files, or Mechanical Librarian hashed them in the library folder and
  their SHA-256 is equal (see [Copies that are not works](#copies-that-are-not-works)).
- Same edition: every copy states one ISBN or one ASIN, or every copy states
  the same publisher and year, and no two copies state different languages. An
  ISBN-10 and its ISBN-13 are one ISBN.
- Same work: any other group.

## The copy to keep

The rules run in this order. Each looks only at the copies the earlier rules
left level, and the first one that leaves a single copy decides.

1. Identical files keep the copy Audiobookshelf added first. If either copy
   has no added date, or both have the same one, either can go and none is
   recommended. When a group has one work and its other copies are files that
   are not works, that work is recommended: "The files are identical.
   Recommended because it is the only copy that is a work in Audiobookshelf."
2. A copy Mechanical Librarian has not read: none is recommended, since it
   may hold any edition, language or length.
3. Copies in different languages: none is recommended.
4. The fullest edition details: the most of ISBN or ASIN, publisher and year.
5. The preferred format: EPUB before other ebook formats; M4B, then M4A, then
   MP3, then other audio formats.
6. For audiobooks, the longer running time in whole minutes.
7. The larger file. An audiobook's size is the sum of its audio files.
8. Otherwise the copies are a tie and none is recommended.

The title, authors, format, size and added date come from the catalogue. The
identifiers, publisher, year, language, narrators, running time, number of
audio files and file contents come only from a current report for the copy's
current file. The running time, number of audio files and file contents were
read from the file; the others are the item's own fields in Audiobookshelf, not
values found in the file. A copy with no such report has not been read: a PDF,
an item not prepared yet, or one whose file changed since it was read.
It is compared on the catalogue's facts, its other rows read "Not read", and a
row is marked as differing only when the copies that were read differ. It is
in a Same file group only when its file was hashed in the library folder. A group with no recommendation has no Keep chosen
until you pick one.

## Copies that are not works

Once a day, after the library folders are counted ([File health](file-health.md)),
Mechanical Librarian reads the book files whose size another file in a library
folder shares, and keeps the SHA-256 digest of their bytes. It opens no other
file. Files are opened read-only and never changed, but the mount itself need
not be read-only, so reading a file may change its access time. A file over
2 MiB is first sampled at both ends and read whole only while another file's
samples match. Two files are the same file only when their whole bytes hash
alike, and only if neither changed while it was read. A path whose name is not
valid UTF-8, holds a backslash or is over 1,024 bytes is not opened.

A digest is kept against the file's device, inode, size and modification time.
An edit that keeps the size and the modification time keeps the old digest
until the file changes in another way. A copy is as current as the last daily
look: a file moved, changed or added since then is compared at the next one.

The reads of a day share 20 GiB and 30 minutes. A run that was interrupted, by
a restart, a stop or a settings save, goes on at the next check with what is
left of that day. A read in progress counts its bytes and time about once a
minute, so a crash loses only what came since, and more time when the disk had
stopped answering. A file larger than what is left waits for the next day
while smaller files are read. A file larger than 20 GiB has only its ends read,
never the whole file. A read that began with the whole of a day's 30 minutes and
still ran out of them is not tried again until the file changes; a read that
began later in a day and ran out is read first on the next day. A file that
could not be opened, or that changed while it was read, is tried again once on
each later day. A library folder is left out of a run while its last count
failed or could not be compared with Audiobookshelf; its files are read once it
is back. While a library folder that is set up was left out of the last run, or
no run has read it yet, the comparison has not finished.

A digest counts for a work's file only while the size Audiobookshelf states for
that file, when it states one, is the size that was read. Audiobookshelf's
paths and the folder's paths are paired as File health pairs them, so a name
written in another Unicode form is still the same file, as long as only one
file on disk and one in Audiobookshelf can be meant. An audiobook counts only
when every one of its files is in this library folder, and not when it holds an
audio file Audiobookshelf leaves out of the recording.

A file that holds a work's bytes but is not a work of its own is listed in that
work's group, after the works:

- "Not added to Audiobookshelf": a file in the library folder that Audiobookshelf
  has not added (see File health). For an audiobook, a folder of such files
  is listed only when it holds a copy of every one of the audiobook's files and
  no other book file that the count sees, whatever their names and order. A
  cover, a text file, or a hidden file or folder in it does not keep it off the
  list.
- "Extra file in a work": a second file inside a work, such as `Title (1).epub`
  beside `Title.epub`.

Each also says which copy it is the same file as, for example "Not added to
Audiobookshelf. Same file as Copy 1.", when that copy is in the answer. A work
with such a copy and no other copy is a Same file group of its own. A copy that is not a work has no Keep choice;
it shows its library, format and size, and its other rows are empty. The library
of a file not added is the one whose folder it lies in; the row is empty when it
lies in no library's folder, or in one that two libraries share. Its path
is the file, or the audiobook's folder, to move. A group shows at most 50 such
copies; a line under it says how many more are not shown, for example "3 more
copies are not shown, and their paths are not copied." Links among them are
named as links.

Two paths of one stored file, a hard link, are never read twice. The second
path is a link, never an extra copy: its column is headed "Copy 4, a link", and
the counts name links apart, for example "3 copies, 1 link", only when there
are any, for example "2 works, 2 links" when there are only links. The other path
says "Link to the same file as Copy 4."; the link says "Link to the same file as
Copy 1. Removing it frees no space." When a link's line already names the copy
it is the same file as, the line above says only where it is, such as "Not
added to Audiobookshelf."

Two library folders can show one folder on disk, for example when two
Audiobookshelf servers share it. A file seen both ways is one file, not a copy
and not a link, and is not listed as either. Its two works share a group only
when their titles and authors match, and moving one work's folder then takes
the other's too.

Works whose files are one can have other titles and authors. The comparison
then shows a "Title" row and an "Author" row, each only when the works differ
in it, marked like the other rows that differ.

The notice beside the work count lists items in folders Mechanical Librarian
can’t see, items with no main file and files it couldn’t read. Each has its
own count. “View details” goes to the full explanation below the list.

Under the list, the page says:

- while the day's comparison has not finished: "Mechanical Librarian has not
  finished comparing the files in the library folders. Copies it has not
  compared yet are not listed." With no group, the list then reads "No work is
  held more than once in the files compared so far."
- how many files could not be read: "1 file could not be read, so it is not
  compared." or "3 files could not be read, so they are not compared."
- how many items hold several books and none is their main file: "1
  Audiobookshelf item holds several books and none is its main file, so it is
  not compared." These are counted apart from the items whose folder can't be
  seen.

An item whose folder Mechanical Librarian can't see, in a library with no mount
or with no folder stated by Audiobookshelf, is not compared; the page counts
these items. When the digests can't be read, the groups are worked out on
titles alone and no work is listed as resolved.

## Search, pages and selection

The view uses the Works layout: a list column with the Match level, a search
and 25 works a page, beside the open work's comparison. The search keeps the
works whose title or authors, or any of its works' titles or authors, hold
every word typed, in either case and with or without accents or Arabic and Hebrew vowel marks. The search and the page are
held in the page address. "Select this page" selects the works on the page shown.
"Select all" with a number, such as "Select all 12", selects every work in the
result that has a copy to keep, on every page. The line above the copy button,
which reads for example "Copy 3 paths", says how many of the selected works are
on other pages. With a search, both act only on the works that match it.

A folder is left out of the copied list, and of the number on the button, when
moving it would also move a copy to keep: two copies share the folder, or it
holds the folder of the copy to keep. The copies to keep of works that are not
selected, or that a search hides, count too. A note under the button says how many
folders are left out; look at the files in those folders yourself. When every
folder is left out there is nothing to copy, and the note says why.

## Keep choices and Resolved

Keep choices and selections last while Duplicates stays open. You can change
the search, page or Match level without losing them. When a refresh at the
original Match level removes a group or changes its copies, its choices
clear. A group missing from a full 5,000-group result may be beyond the
limit, so its choices stay. Choosing the recommended copy again undoes your
choice for that work. If you still have selections or
Keep choices when you leave, you can stay or clear them and leave. Neither
action moves a file or sends your choices to the server.

Groups are worked out each time the page reads them. The page receives at most
the first 5,000: Same file, then Same edition, then Same work, each in title
order. Its counts, search and "Select all" cover only those, and it does not
say when there are more. Ebook and audiobook pairs, and resolved works, each
stop at 5,000 too.

The running service remembers the last groups it showed for each Match level.
When a later read finds the groups changed, an earlier group whose work now has
one copy is listed as resolved, until the groups change again or that copy is
gone. A work is not listed as resolved while an item with a matching title is
not compared because its folder can't be seen. After a restart nothing is listed
as resolved until the groups next change.

Each copy shows its path, the folder Audiobookshelf names for the item, so you
can find it to move it. A work that holds more than one ebook file of its
format ("Several ebook files in one work" in File health) shows its main file
instead: its folder holds other books, so it is never offered to move whole. Its
main file is the one listed file that is not one of those other books and is of
their format, a Kobo epub (`.kepub.epub`) being a format of its own.
