# ADR-0118: Give each library a genre list, starting from a shipped one

- Status: accepted (2026-12-27, the owner's own answer; decision 8's
  exception for Replace and decision 10's AI judge accepted by the owner on
  2026-12-28; Amendment 1 on 2026-12-29)
- Date: 2026-12-27
- Owners: project maintainers
- Issues: #1347
- Amends: ADR-0085 (the genre subset rule and the bulk-editing exclusion, for
  the choices in decisions 7 and 8 only), ADR-0048 (what a genre preview
  projects), and the "Genres and tags" section of the automation policy
  (genres are no longer copied exactly as one source wrote them)
- Supersedes: none
- Superseded by: none

## Context

Genres are copied from one source as that source wrote them, so a library
collects every source's spelling and shelving. On the August ebook snapshot
the largest library holds 356 distinct genre names on 228 books.

Issue #1347 gave each library one list that the owner curates, and excluded a
built-in taxonomy. On 27 December 2026 the owner reversed that exclusion ("Ship
a starter mapping"): the product ships a genre list and a mapping of the
commonest source genres, every install starts with it, and the owner can edit
it. He also said that the genres already in his library were never set by
him, so they are not to be trusted as his.

Measured on 27 December 2026, on the retained snapshots (ebooks, August 2026,
three test libraries; audiobooks, October 2026, 250 items) and on public
Audible listings:

- **Present genres mostly come from files.** In the two large ebook libraries,
  373 of the 376 books with genres hold only genres their own EPUB states. In
  the audiobook snapshot 94 of 214 items with genres hold only a format word
  such as "Audiobook".
- **Audible's top shelf is too broad to map.** Audnexus sends an Audible
  category as a `genre` (the top shelf) and `tag`s (the shelves under it), and
  only the first is read as a genre today. The starter list gives a genre to 22
  of 107 matched audiobooks from the top shelf alone and to 103 of 107 from
  both. A non-English Audible store answered for the other four.
- **The starter list covers books it was not built from.** On 1,898 public
  Audible bestsellers left out of its making (US and UK, all 24 top shelves),
  every book gets at least one genre. Of 11,028 uses of a name, 73% mean a
  genre, 22% are left out and 5% are unknown.
- **Hardcover is thinner.** Over 547 ebooks, 62% of uses mean a genre, 33% are
  left out and 5% are unknown. 98 books get nothing, 79 of them because
  Hardcover says only "Fiction".

No published scheme maps the sources onto one list, and the two book-trade
schemes were not used: the BISAC headings are licensed and Thema 1.7's licence
text has not been read. The starter list was written for this product from the
names the sources send.

## Decision

1. **One list per library.** A library has a list of genres and a table that
   gives each known source name one meaning: one genre on the list, two when
   the name itself states both ("Romantasy" is Romance and Fantasy), or left
   out. A name for a shelf that holds either of two genres ("Science Fiction &
   Fantasy") does not state both and is left out. A left-out name (a format
   word, a name too broad to be a genre, a name that means different things on
   different shelves, a subject, a place) is never written as a genre.
2. **It starts from a shipped list.** The product ships one starter list of 62
   genres, 434 other names for them (20 of them state two genres) and 145
   left-out names, as one reviewed data file with its own version. This
   reverses #1347's exclusion of a built-in taxonomy. The owner reviews the
   whole list before it ships.
3. **The owner's changes sit on top.** The owner can add, rename or remove a
   genre, and map a name to one or two genres, leave it out or make it unknown
   again. Only these changes are stored, and each wins over the shipped row. A
   later release may add names and genres. It changes the meaning of a name it
   already shipped only with an entry in the upgrade notice, and never one the
   owner changed.
4. **How a name is read.** Names are compared by #1347's closed fold: case,
   spacing, quotes, dashes, hyphens and underscores, `&` and `+` as "and",
   apostrophes and full stops dropped. No diacritic is removed and no distance
   is used. A name means the same in every source.
   - A path (`A / B / C`, `A:B`) is read as its last part that means a genre.
   - Several names run together in one value ("Space Opera, First Contact,
     Hard Science Fiction") are read one by one only when every part is a
     known name. With the names that state two genres, this reverses #1347's
     "nothing is split" (owner request, 27 December 2026).
5. **What is read.** For genres, Audnexus's `genre` and `tag` names are read
   together, and Hardcover's names of category Genre as Amendment 1 says. The
   tags field and its rules do not change. Open Library subjects, Google Books
   categories and EPUB subjects stay evidence and propose no genres.
6. **What is proposed.** A source's genres are the genres its names mean, in
   the list's order. When two admitted sources share at least one genre, their
   genres are combined; when they share none, both are offered and Automatic
   abstains. (In the audiobook snapshot 11 works had two mapped sources, and 10
   shared a genre.) Which records are admitted, the language rule and the
   contradiction rule do not change.
7. **Genres already on a book are not taken as the owner's choice.** The
   product cannot tell a genre a person typed into Audiobookshelf from one a
   file or a source put there. So they are counted, read through the list and
   shown with where they stand (on the list, renamed by it, left out, unknown),
   and the owner says by the choice in decision 9 how far Automatic may change
   them. These stay the owner's and no list change touches them: genres the
   owner chose or cleared in Mechanical Librarian, a pinned genres field, and
   an edit in Audiobookshelf held as the owner's (ADR-0085, Amendment 7).
8. **Unknown names come to the owner once.** A name in neither table is listed
   with the number of books that hold or are offered it. The owner maps it to
   one or two genres, leaves it out, or adds a genre, and the answer is
   remembered for the library. An unknown name is never proposed from a source.
   One already on a book stays there until the owner answers, unless the owner
   has chosen Replace. Applying the owner's answer to the books that hold the
   name makes one ordinary owner decision per book, under the design-stage
   security review on #1347 (at most 200 books a choice, each with its own
   fingerprint; a changed, pinned, held or unconsented book is skipped and
   counted).
9. **The owner chooses what Automatic may do to genres already on a book.**
   Policy offers all three, in place of today's "Fill only when empty", "Add
   missing values" and "Replace with source list", which write the source's own
   names. The owner decided on 27 December 2026 that all three are offered: one
   owner has put no time into genres and wants them replaced, another has and
   wants them kept. Counts are for the audiobook snapshot: 250 items, 214 with
   genres, 107 with a usable source list.

   | | What Automatic does | Books written | Books that lose a listed genre |
   | --- | --- | --- | --- |
   | Fill only (default) | Fills a field that is empty or holds only format words | 48 | 0 |
   | Tidy and add | Renames present genres through the list, adds the source's, removes left-out names, keeps unknown names | 133 | 0 |
   | Replace | Puts the source's genres in place of whatever is there | 107 | 9 |

   Fill only stays the default, because it is the one choice that cannot undo
   work an owner has put into genres. An upgrade keeps each library's present
   choice: fill stays fill, add becomes tidy and add, replace stays replace.
   The upgrade notice says that tidy and add now also renames and removes
   names. Under every choice a field is never emptied: a book whose names are
   all left out, with no source to offer a genre, keeps what it has.
10. **Automatic waits for a check.** Until an owner-run check on a real library
    passes, genres read through the list are only offered to the owner, and
    Automatic's existing genre operations do not read the list. The check
    samples books, shows the genres the list would write and records Right,
    Wrong or Not sure for each. Its size and pass mark are the owner's to set
    before it runs. An AI may judge the sampled books first, each from at least
    one public source other than the one its genres came from. The books it
    cannot settle stay in the sample and are the owner's to judge. The result
    says how many each judged, and the pass mark is the same.
11. **Storage and upgrades.** The owner's changes and the record of each
    applied answer are ledger rows (ADR-0108), added by a **Ledger migration**.
    The proposals change, so the upgrade needs **Derived regeneration
    required**. #1347 expected a clean rebuild; none is needed. A list change
    makes the library's pending genre proposals and automatic genre decisions
    stale, and they are worked out again before anything is written.
12. **Bounds.** 2,000 genres and names an owner adds per library, 512 code
    points a name, 32 genres on a book, 200 books an applied answer. Names are
    NFC text under the shared projection grammar; one with a control, format or
    bidirectional code point, a path to a file, a credential or a URI is
    refused, not repaired. Every change is session-, CSRF- and Origin-bound,
    carries the list's revision and is an audit event. No name reaches a log
    line.

## Consequences

### Positive

- A library's genres come from one list whatever source answered, and an owner
  who does nothing still gets a usable one.
- Audiobooks get genres from the shelves Audible files them on, not only the
  top one.
- The owner answers for a name once, not once per book.

### Negative

- The product now carries an opinion about genres and has to maintain it. New
  source names appear as unknown until a release or the owner maps them.
- One meaning per name is sometimes wrong. "Epic" is read as Epic Fantasy and
  could be epic poetry. Names that differ often are left out instead.
- "Fiction" and "Nonfiction" are left out, so a book known only as Fiction
  gets no genre.
- The starter list is English. A name from a French, Spanish, Italian, German
  or Japanese store is unknown until someone maps it.

### Neutral or deferred

- Audible's category id is still dropped. It would tell apart names that sit
  on several shelves, but no book in the held-out test needed it to get a
  genre.
- Mapped Open Library subjects and EPUB subjects could propose genres later.
  That widens which sources speak for a field and needs its own decision.
- One list shared by several libraries, and rules for tags, stay excluded.

## Alternatives considered

### No starter list, only remembered answers

Recommended by the 24 December research. Every owner would first map about 50
names by hand. The owner chose the starter list instead.

### Thema or BISAC as the list

12.1% of distinct ebook genre values and 8.1% of audiobook ones are a Thema
heading or a BISAC code, so either would still need a hand-made mapping, with
licence terms on top.

### A meaning per source

Lets "Military" mean one thing from Audible and another from Hardcover. It
multiplies the rows an owner reads. Leaving out the few names that differ cost
no book its last genre in the held-out test.

### Parent and child genres

Would let "Science Fiction & Fantasy" stand when nothing finer is known. Every
held-out book on a broad shelf also had a finer name, and Audiobookshelf's
genres are flat.

## Validation

- Unit tests over synthetic names for the fold, paths, joined values, left-out
  and unknown names, and a check that no name in the shipped file has two
  meanings.
- Application tests: an owner's genres, a pin and a held hand edit survive
  every list change; a list change makes pending genre decisions stale; a
  field is never emptied; a stale revision, a cross-origin request and an
  answer over the bound are refused before any decision is made.
- Offline replay over both retained snapshots, reporting totals only, that
  reproduces the counts in this record.
- The same counts on the owner's present library before this ships, and the
  owner-run check in decision 10.

## Amendment 1: a Hardcover genre is its readers' votes (2026-12-29, #1347)

- Status: accepted (accepted by the owner on 2026-12-29)

Decision 5 read Hardcover's genre names without their votes, from the first
32 of a book's rows, one row for each reader and name. One reader's vote
counted as much as a hundred, and a book with more rows gave no genre. The
first check of decision 10 did not pass, mostly for that reason. Decision 5
now reads:

> Hardcover's genres are its readers' votes. A genre's votes are those of
> every name that means it. A Hardcover genre is read when it has at least
> three votes and more than half the votes of that book's most voted genre. A
> book with more votes for one name than readers is not read. This holds for
> genres offered to the owner and for Automatic.

A little-read book can lose the genre it had from Hardcover, and gets one
again when three readers have voted. The check runs again, on a new sample,
before Automatic uses the list.
