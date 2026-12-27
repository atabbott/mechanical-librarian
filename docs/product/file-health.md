# File health

File health is the sixth Library view, beside Works, Covers, Duplicates, Names
and Genres. It lists every work whose files have a finding. It is read-only:
nothing is changed in Audiobookshelf or on disk.

A work is listed for one of four causes.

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

The list of findings gives each kind with its number of works. The numbers
count works, not files: an audiobook with four tracks out of order counts
once. A work with two findings counts under both, so the numbers can add up
to more than the count beside the heading. Choosing a kind keeps only the
works that have it, and All shows every work again.

The works are listed 50 to a page, each with its title, authors, library and
findings. The title opens the work where it has a page in Library. File
names and paths are not shown.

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
