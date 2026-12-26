# Find this book

Find this book links a work in Library to the record, at one source, that is
its book. You search one source, choose the record, and every later
preparation reads that record first and asks the other sources about that
book instead of the file's own title and authors
([ADR-0104](../architecture/decisions/0104-owner-identity-links.md)). It is
how a Not matched work, or one whose sources found the wrong book, becomes an
ordinary review case.

## Where it is

A selected work's header in Library reads Evidence, Find this book and More.
History is under More. A work with no case has no Evidence or History, so its
header holds only Find this book. Once the work is linked, a pill in place of
Find this book says the link's state, and opens the link. Neither one adds a
row above the field tabs.

Find this book is not offered on a work that could not finish, or when the
work's library has no source it can search. A work that could not finish but
is already linked still shows its pill, with Withdraw only.

Find this book opens a dialog over Library. Escape or Close shuts it and
records nothing. Focus returns to the button or pill that opened it.

## Searching

The dialog asks for a source, among the ones enabled for the work's library
that can be searched:

| Work | Sources |
| --- | --- |
| Ebook | Hardcover, Open Library, Google Books, Inventaire |
| Audiobook | Audible, Hardcover, Open Library |

You search by title and authors (up to four), or by ISBN, or, on Audible, by
ASIN at the marketplace you pick. The fields start with the work's current
values, and you can change them. Until a first search has been answered, a line
above Search says what is sent, for example "Search sends the ISBN to Open
Library."

Each search sends what you typed to that one source, in the request it already
uses for preparation, with the same key or contact email:

- Hardcover receives the title in the case forms preparation sends, and your
  author names unchanged, or the ISBN.
- Open Library and Google Books receive the title and authors, or the ISBN.
- Inventaire receives the title and authors in one search, then two reads of
  the works it names and their authors' names, or one read of the ISBN.
- Audible receives the title and authors, or the ASIN, at the marketplace you
  chose and no other.

A title or author is 1 to 512 characters with no web address or file path. An
ISBN is 10 digits, or 13 starting 978 or 979, with a valid check digit, which
may be X in a 10-digit one; spaces and hyphens in it are dropped. An ASIN is 10
letters and digits. A value outside these is refused beside its field and kept
as typed.

## Limits

- One search runs at a time in each browser session.
- Each source takes 30 searches an hour from Find this book. The 31st says
  when to search again.
- A search shares its source's pace with preparation. If that source is busy
  with other lookups for 10 seconds, the search is not sent and says so.
- While a source is limiting requests, its quota is used up or it refused the
  key, the search says so, with the time to search again where there is one.
- A search is sent once. One that fails is not retried and is not handed to
  [provider recovery](../operations/provider-recovery.md); you search again.

## Results

A search shows at most ten records. When the source has more, the dialog reads
"More results. Refine the search." A record that cannot be read is left out and
counted. A record shows its title, subtitle, authors, narrators, year,
publisher, language, ISBN or ASIN and running time where it states them, and
its cover where the source names one Mechanical Librarian fetches covers from.
A record with no ISBN or ID cannot be linked, and says so.

Results and covers are held in memory for this browser session for 15
minutes, and a new search replaces them. Signing out or restarting
Mechanical Librarian discards them. Results are never stored, and neither
becomes evidence. A cover's download is kept with the covers preparation
downloads, so it is not fetched again.

None of these closes the dialog and records nothing.

## Choosing

Choose opens a confirmation, "Link this work to {title} by {authors} from
{source}?", with a line for each thing about the record that disagrees with
the work: another ISBN or ASIN, a collection of several books, a language
outside the library's or none of the work's authors. An audiobook whose
running time is outside the usual tolerance shows both times: "Your files run
16 h 6 min; this listing says 16 h 10 min." These lines inform the choice and
do not block it.

The confirmation offers This book, and also This edition (an ebook record
with an ISBN that is not a print or audio edition) or This recording (an
Audible record whose narrators and version do not disagree with the file and
whose running time is within ten minutes of it). A scope that is not offered says
why. Above the buttons, a line for each scope names the fields it uses, such
as "This recording also uses its subtitle, authors, narrators, publisher,
language, and cover." A scope that adds none has no line. The line names what
every such link can offer. A field the record leaves out adds nothing, nor
does a cover while covers are off for that source.

Choosing records the link with your account and the time. The work is marked
to be prepared again, and its library's scan is asked to start. While
preparation is paused, the link waits for it to resume.

## The link

The pill says the link's state. Library's row says the same, with Linked in
place of Linked on {source}.

| Pill | When |
| --- | --- |
| Linked on {source} | the latest preparation read the record through the link |
| Linked, preparing | no preparation has read the current link yet, and the latest one did not fail |
| Link not used yet | no preparation has read the current link, and the latest one could not finish; the link view gives the row's next step |
| Linked, waiting for {source} | the source did not answer; provider recovery asks it again |
| Link contradicted | the record does not agree with the file, with the reason |
| Link needs replacing | the source no longer has the record, merged it into another, is turned off for the library, or the work changed between ebook and audiobook |

A link from an identifiers file names no source and no title. Its pill reads
Linked from a file, or Linked, waiting for its sources, and its lines name the
ISBN or ASIN: "Linked to ISBN {isbn} from an identifiers file".

The pill opens the Book link view: the record, the scope, the state line,
Change and Withdraw. Change turns the dialog into a search, and choosing
there replaces the link. Withdraw asks first, "Withdraw the link to {title}?
Its evidence leaves this work at the next preparation."

If the link changed in another window, a choice or withdrawal is refused. A
refused choice asks you to search again, and a refused withdrawal asks you to
check the link, then withdraw again. If no answer came back, check whether the
work is linked before choosing again.

## After a link changes

The next preparation reads the record through the link. A Not matched work
leaves Not matched once the linked source, or another source asked about the
linked book, returns records. The preparation panel says the run started
when a book link changed.

Until a preparation reads a new, changed or withdrawn link, the open work in
Library shows no new values to choose. Each field shows its current value, or
your own answer, beside one line; what Automatic chose is not shown:

| Line | When |
|---|---|
| "Finding options for Dune from Hardcover…" | Preparation is to read the link. A link from a file names its ISBN or ASIN. |
| "Link withdrawn. Finding options again…" | Preparation is to run without the link. |
| "Options will appear when preparation resumes." | Preparation is paused, stopped until you act, or a connection check holds the work's own connection. |
| "Preparation could not finish, so …" | The last preparation could not finish. The line gives the next step. |
| "Could not be checked against the new Book matching setting, so …" | A Book matching check gave up. The line says how to retry it. |

Tabs of fields you have not answered say "Finding options", "Paused" or "No
options yet". The link can still be opened, changed and withdrawn, and the
work keeps its place in Attention. When preparation has read the link, the new
options appear on the field you are viewing. A work that had nothing to
decide keeps its page until then; if the link gives it fields to review, they
replace that page without reopening the work. If preparation leaves the work
nothing to decide, as after withdrawing the only match, the page shows its
current values, as it does when you open such a work.

Until then, a decision on the work's case is refused with "Not recorded. The
book link changed. Choose again when preparation has used the link." That
covers choosing, pinning, withdrawing and the description choice. It holds
while preparation is paused. After a preparation that could not finish, or a
Book matching check that gave up, a refusal in Library says so instead and
gives the next step.

A change already decided but not yet sent waits too, whether you chose it or
Automatic did, and Activity shows "Waiting for book link". If you put the
earlier link back, it is written. Once preparation has read the new link,
Automatic decides again. Your own choice is kept where the same options are
offered, and asked again where they are not; a cover you chose is kept when
the same picture is offered and the cover in Audiobookshelf is unchanged.

Evidence that only the link supports never decides a field automatically.
Such a value is left to you, with "Only the book you linked supports this
value, so it is left to you." A cover that only the link supports is offered
for your choice and is never switched automatically. A link never fills an
ISBN or ASIN and never withdraws a decision you made.

Automatic matching accepts a recording whose running time is within 90 seconds
of your files, or up to 149 seconds shorter where the source states whole
minutes. A recording you linked outside that is kept because you saw both
times. The time you saw is Audible's, so such a link may wait until Audible
answers. Its values are offered for review, and while it is linked nothing on
that work is decided automatically. A field with a value to choose that
Automatic would otherwise have settled says "The recording you linked has a
different running time from your files, so this is left to you." Covers are
still suggested, for you to choose.

## Linking from a file

Settings › Libraries ends each saved library's record with Import
identifiers, in both settings modes. It opens a page in the list's place.
Choose a tab-separated file that names each work by its Audiobookshelf item
ID or its path in the library, with an ebook's ISBN or an audiobook's ASIN
([identifiers file](../reference/identifiers-file.md)).

Preview counts the rows and lists the ones that will be linked, with each
work's title and authors, and the ones that will not, with the reason. Nothing
is recorded until you choose the button that links them, such as "Link 3
works". Every row that will be linked then becomes a link as this edition or
this recording, in one import, and each work is prepared again. A row whose
work is already linked is left alone.

A recording linked from a file must have a running time that automatic
matching would accept, because nobody has compared the two times, unless the
chapters explain the difference, such as closing credits your files leave
out. Otherwise the link reads contradicted. Choosing the same recording in
Find this book keeps it only when it runs within ten minutes of your files.

The import's Activity row offers Withdraw this import in its Details. After a
confirmation that names the count, it withdraws each link from the import
that is still current. A link you changed or withdrew since is left as it is.

## History and Activity

A work's History lists each link, change and withdrawal with its time, for
example "You linked this work to {title} on {source}, as this book." or "You
linked this work to ISBN {isbn} from an identifiers file, as this edition."
Activity lists them under the field Book link as Linked, Link changed and Link
withdrawn, with the source, the scope and what happens next. An identifiers
file import has one Activity row of its own, and so does its withdrawal.
