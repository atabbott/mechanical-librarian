# Duplicates

Duplicates lists the works Audiobookshelf holds more than once, and for each
one the copy to keep and why. It is read-only. Nothing is moved, deleted or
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
numbered collection never joins one of its volumes. A copy is in at most one
group, and every two copies in a group are joined. The level is held in the
page address and never stored.

## Tiers

- Same file: the files' contents are identical.
- Same edition: every copy states one ISBN or one ASIN, or every copy states
  the same publisher and year, and no two copies state different languages. An
  ISBN-10 and its ISBN-13 are one ISBN.
- Same work: any other group.

## The copy to keep

The rules run in this order. Each looks only at the copies the earlier rules
left level, and the first one that leaves a single copy decides.

1. Identical files keep the copy Audiobookshelf added first. If either copy
   has no added date, or both have the same one, either can go and none is
   recommended.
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
never in a Same file group. A group with no recommendation has no Keep chosen
until you pick one.

## What is not listed yet

Until #1344, planned for 0.35.0, the view compares whole Audiobookshelf
items. Extra files inside one item and files Audiobookshelf has not added are
not listed, and the page says so. An item whose folder Mechanical Librarian
can't see, in a library with no mount or with no folder stated by
Audiobookshelf, is not compared; the page counts these items.

## Search, pages and selection

The view uses the Works layout: a list column with the Match level, a search
and 25 works a page, beside the open work's comparison. The search keeps the
works whose title or authors hold every word typed, in either case and with or
without accents or Arabic and Hebrew vowel marks. The search and the page are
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

Keep choices and the selection live only on the open page. They are not stored
and are lost when you leave the view; nothing is sent to the server.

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
can find it to move it.
