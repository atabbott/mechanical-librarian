# File health

File health is the sixth Library view, beside Works, Covers, Duplicates, Names
and Genres. It lists every work whose files have a finding, and the book files
in the library folder that are not a work of their own. It is read-only:
nothing is changed in Audiobookshelf or on disk.

A work is listed for one of five causes.

- Something unusual was found in an audiobook, such as tracks that carry
  different tags or a running time shorter than the edition's. A work's Media
  health shows these findings with the rule each one broke.
- An AZW3 or MOBI ebook is protected by DRM, as its header states. Only the
  text is locked. The work is still prepared from the details in the header.
- Preparation stopped on a file problem, such as an EPUB protected by DRM or
  an audiobook of more than 512 audio files. A work whose preparation stopped
  lists only why it stopped, with the step that lets it be prepared.
- Mechanical Librarian does not prepare the work at all. Its format is not
  one Mechanical Librarian reads, the file paths Audiobookshelf reports for it
  disagree, Audiobookshelf names no single ebook file for it, or its title is
  unreadable. Mechanical Librarian reads EPUB, AZW3 and MOBI ebooks, and M4B,
  M4A and MP3 audio.
- Audiobookshelf holds more than one ebook file of the same format in the work,
  such as two EPUB files. Mechanical Librarian can't tell whether that is one
  book, so it decides and writes nothing for the work until it has one file of
  that format. The work leaves Works and is listed here. An answer you gave for
  it is kept and authorises nothing.

The list of findings gives each kind with its number of works. The numbers
count works, not files: an audiobook with four tracks out of order counts
once. A work with two findings counts under both, so the numbers can add up
to more than the count beside the heading. Choosing a kind keeps only the
works that have it. On a phone, choose **Finding** to see the same list.
Search by title, author or library across every page. With several libraries,
choose one in **Library** to narrow the results. The counts beside each
finding still cover all libraries. **Clear filters** shows every work again.

The works are listed 50 to a page, each with its title, authors, library and
findings. The title opens the work where it has a page in Library.
**Locate book** also works for items left out of Works. If the connection has
a **Browser address** in Settings and the item has a usable address, **Open in
Audiobookshelf** opens its page in a new tab. Otherwise, use the library,
title, author or format shown to find the item in Audiobookshelf. File names
and paths stay out of this list.

An audiobook is "Shorter than every edition" when it runs at least 10 minutes
and at least 10% shorter than every edition the sources gave a running time
for. "Longer than every edition" is the same in the other direction. Each says
how many editions were compared. Neither changes which edition was matched.

An audiobook is "Not divided into chapters" when it is one file of an hour or
more with one chapter or none. Where the matched edition's number of chapters
is known, the finding gives it. "Chapters told apart only by position" means
no chapter title says more than where the chapter comes: the chapters have no
titles, share one title, or are titled only by a number, alone or with a word
such as "Chapter" or the book's title. Both are about how the recording is cut
and titled. Neither changes which edition was matched.

Six findings appear here and not yet in a work's Media health: those four, "A
track is missing from the sequence" and "Tracks are out of order". They stay
out of Media health until they have been checked on a real library.

The list changes when a library is scanned again. A kind that was chosen and
no longer has any work says so.

## Files in the library folder

Under the works, the page lists book files in the library folder that
Audiobookshelf has not added, and extra files it holds inside another work. When
there are any, a link at the top of the page gives their number and moves to them.
Mechanical Librarian reads the names, sizes and modification times of the files
in the folder and opens none of them. It compares them with the files
Audiobookshelf lists for each work.

Inside the library folder, Audiobookshelf makes one work of a folder that
directly holds a book file, and adds the book files of every folder inside it
to that work. Two books in one folder are one work, and so is a book beside the
folders of other books. To separate them, give each book a folder of its own
and leave no book file beside those folders, then rescan the library in
Audiobookshelf. The work stays with its old folder, with its book link and
pins, so check them if a different book is left there. Book files loose in the library folder itself are one work
each. If the extra file is a second copy of the same book, move it out of the
library folder.

Each file is listed under its folder with its name, size and reason. "Not added
to Audiobookshelf" means Audiobookshelf's list did not hold the file when
Mechanical Librarian last read it, at least an hour after it first saw the file.
Audiobookshelf may not have scanned since the file arrived; a rescan there adds
it. The other reasons are a format Audiobookshelf does not read, an ebook in a
library set to audiobooks only, and a name it can't read.

The three figures are the book files counted, how many of them Audiobookshelf
holds, and the number of works. A work can hold many files, so the figures are
not expected to be equal. Files are counted once a day, after the library has
been scanned, and the first list appears after the first scan an hour or more
later. The list changes when the library is scanned again, but a file that is
deleted or moved can stay on it until the next daily count. 100 files are
shown to a page.

Some cases are not found. Two different books in different formats in one
folder, such as an EPUB and a MOBI, look like one book in two formats. A Kobo
`.kepub.epub` beside an `.epub` counts as one book. Ebooks beside an audiobook
are not counted as extra. A work whose list of files could not be read is not
checked. Notes and text files, hidden files, unfinished downloads and what a
link points to are not counted. A write made between an extra file's arrival
and the next scan is not stopped.
