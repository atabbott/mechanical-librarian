# Changelog

Each release has a section here, from 1.0.0 on. The numbered 0.x sections
below it are the checkpoints that built 1.0.0, each matching a GitHub
milestone. None of them was tagged or published.

An entry marked **Clean rebuild required** changes persisted state, so an
existing `/data` volume must be rebuilt; [upgrades](docs/operations/upgrades.md)
says how. An entry marked **Derived regeneration required** changes only what
preparation rebuilds, and the container rebuilds it when it starts. An entry
marked **Ledger migration** also changes the format your answers, settings and
write history are stored in, and the same start converts them. An entry marked
**Index update** changes only the indexes the database is read through, and
the start updates them in place. To see an open Resume request or policy
check before a regeneration closes it, run `regenerate-derived` first, as
[Upgrades](docs/operations/upgrades.md) says: it stops at its report only
for those.
Sections marked "in progress" are still open. The numbers in
brackets are GitHub issues.

## 1.0.0 — First public release

Mechanical Librarian is one container that runs beside Audiobookshelf and
keeps the metadata and covers of your ebook and audiobook libraries correct.
It reads your files and public catalogues, decides each field separately and
asks you only where your judgement helps. It changes Audiobookshelf only
through Audiobookshelf's API, and reads each value back after writing it.

### Start without write permission

A new install writes nothing to Audiobookshelf until you give write
permission for a library in Activity. Until then it prepares your libraries
and records what it proposes and what it decides automatically.

Leave permission off until your libraries are prepared, then read what it
chose. Activity → Events lists the choices. Activity → Write permissions
shows the write plan: each change with the current value, the new value, the
reason and the sources. You can download the plan as CSV or JSON.
Opening it grants nothing.

Permission belongs to each library, so you can start with one. It covers
later changes to that library as well as the changes in the plan. In Policy,
set a field to Ask me to decide it yourself, or to Ignore to leave it
unchanged, before you give permission. You can remove permission and pause
writes in Activity.

Back up Audiobookshelf with its own backup function before you first allow
writes.

### A version number is not proof of write support

Mechanical Librarian works with Audiobookshelf 2.26.0 or later. Writes are
tested against Audiobookshelf 2.26.0, 2.36.0, 2.37.1, 2.37.2 and 2.39.0. It
makes no promise for a version later than the newest one tested.

Running one of those versions, or a later one, does not prove that a field
can be written on your server. Mechanical Librarian checks each field on the
server you run, and Write permissions shows the fields each library can
write.

### What it does

- It reads ebooks as EPUB, AZW3 or MOBI and audiobooks as M4B, M4A or MP3.
- Ebook sources are Hardcover, Open Library, Inventaire, Google Books and
  iTunes Search. Audiobook sources are Audible, Audnexus, AudioSilo,
  Hardcover and Open Library, with iTunes Search for covers when its switch
  is on. Hardcover and Google Books need an API key. Any source can be off,
  for every library or for one.
- Automatic decides a field only with options that passed qualification for
  that kind of media. Everything else with a real choice waits for you in
  Attention.
- Library's views are Works, Covers, Duplicates, Names, Genres and File
  health. Duplicates, Names and File health are read-only. Genres holds each
  library's genre list, and writes to works only when you choose Apply.
- Find this book, or a file of ISBNs or ASINs, links a work to the record
  that is its book.
- With an Anthropic, OpenAI or OpenRouter key, an optional AI reviews covers,
  advises on descriptions and writes a taste profile from covers you pick.
  It never receives the Audiobookshelf key and cannot write. You can set a
  monthly spending limit for it.
- Activity lists every write with the value before and after.
- The workspace is built to WCAG 2.2 AA, and works from the keyboard, on
  phones and at 200% text.

### Install

You need a Linux amd64 host with Docker Engine 25 or newer and Docker
Compose v2.24.4 or newer, Audiobookshelf 2.26.0 or later with an API key, and
your media folders readable on the Docker host. The container needs at least
1 GiB of memory and half a processor core. 2 GiB and one core are recommended.

Download `mechanical-librarian-1.0.0-bundle.tar.gz` and `SHA256SUMS`.
`INSTALL.md` in the bundle has the steps, including how to check the
download.

The image is `ghcr.io/atabbott/mechanical-librarian`. It is signed and has an
SBOM and build provenance.
[Release workflow](https://github.com/atabbott/mechanical-librarian/blob/v1.0.0/docs/development/release-engineering.md#release-workflow)
has the commands that check them.

### Coming from a build made from source

Take the
[steps before every upgrade](https://github.com/atabbott/mechanical-librarian/blob/v1.0.0/docs/operations/upgrades.md#before-every-upgrade)
first. The volume needs free space of four times the application database.

A database from a build made after 26 November 2026 is converted when 1.0.0
starts, after a restore point is taken. It keeps your settings, write
permissions, write history and answers. An answer is asked again when its
question has changed, and a few choices not yet written are always asked
again.
[The report](https://github.com/atabbott/mechanical-librarian/blob/v1.0.0/docs/operations/upgrades.md#the-report)
lists them. An older database is refused without being changed and needs a
[clean rebuild](https://github.com/atabbott/mechanical-librarian/blob/v1.0.0/docs/operations/upgrades.md#clean-rebuild).

To move to the published image, keep the folder you installed from and keep
a copy of its `compose.yaml`. In that file, replace the `build:` block and
the `image:` line with the `image:` line from the bundle's `compose.yaml`.
Under `healthcheck`, set `start_period` to `600s`: older builds had `60s`,
and Docker can then report a long conversion as unhealthy. Your data stays in
the volume that belongs to that folder.

The numbered sections below 1.0.0 list every earlier change, by checkpoint,
in
[CHANGELOG.md](https://github.com/atabbott/mechanical-librarian/blob/v1.0.0/CHANGELOG.md).

### Later releases

Releases follow semantic versioning. An upgrade from any 1.x release to a
later one never needs a clean rebuild. An upgrade that converts or rebuilds
the database takes a restore point first. It is kept for 30 days, or until
the next such upgrade replaces it.
[Compatibility](https://github.com/atabbott/mechanical-librarian/blob/v1.0.0/docs/reference/compatibility.md#versions-and-upgrades)
has the whole promise.

### Known limits

- All your configured libraries together can hold at most 10,000 entries. A
  scan that would pass that number fails.
- Every start checks the whole database, which takes minutes with libraries
  near that size. Until it is done, the address shows a page that says so
  and then opens Mechanical Librarian. With libraries that large, Library,
  Library search and Attention open more slowly right after a saved change.
- PDFs are not prepared.
- Matching is tuned for English.
- With Cover on Automatic, a current cover is replaced only when it has a
  fault, unless you change Current covers in Policy. The old cover is kept
  to put back. An audiobook's cover that is confirmed for its book is never
  replaced automatically, so its replacement is a suggestion. Your taste
  profile switches covers only after you set its Switching to Automatic.
- Duplicates are not removed automatically, and nothing is written into
  media files.
- linux/arm64 has no image.

### Licence and reports

Mechanical Librarian is licensed under AGPL-3.0-or-later. Report a defect in
[issues](https://github.com/atabbott/mechanical-librarian/issues). Report a
vulnerability privately, as
[SECURITY.md](https://github.com/atabbott/mechanical-librarian/blob/v1.0.0/SECURITY.md)
says.

## 0.40.0 — Upgrades without a command

- A WebP cover of up to 3800 by 3800 pixels is now read; the limit was about
  3100 by 3100. Pillow is updated to 13.1.0, which fixes security faults in
  reading and resizing images (#2906).
- **Derived regeneration required.** An ebook with no series now gets every
  series a source lists for it, with their numbers, where it used to ask. It
  still asks when their lists conflict, when a series is named after the author
  or lists a dramatised, adapted or split edition, or when the book may be
  several in one volume. An audiobook still gets the first (#3074).
- Attention stays beside the work in place of the work list, with library,
  field and reason filters. Move through outstanding questions across books,
  skip without deciding, and advance after a confirmed answer while keeping
  the full field ribbon and editor (#3055, #2815).

- **Derived regeneration required.** A source's description that holds both a
  line break and an accent, curly quote or long dash is kept. It was refused,
  and the book lost it. The upgrade reads the source answers it holds again,
  which brings the description back. If you use a description adviser, it may
  be asked again about a book whose source descriptions change (#3091).
- **Derived regeneration required.** Automatic leaves an audiobook's ASIN to you
  when the record's title or subtitle holds the word Booktrack, not only
  "Booktrack Edition" (#3079).
- **Derived regeneration required.** A new install fills an audiobook's empty
  ASIN by itself once the recording is confirmed. Automatic leaves the ASIN to
  you when the file's narrators share no name with the record's, or when the
  record's title says it is a Booktrack Edition. An install you already set up
  keeps its ASIN setting; change it in Policy (#3059).
- Taste profile says it can also switch covers for you, and a book's
  description choices say Automatic can apply the adviser's text. Both stay off
  until you turn them on, and Hide takes either line away (#3060).
- **Derived regeneration required.** A title no longer asks when the sources
  only add a subtitle, series or "A Novel" to it, or when the book's own pages
  show only a heading such as "Chapter One". When your title carries a series,
  sales text or an ISBN that two sources leave out, the shorter title is
  written if the book keeps the series (#3076).
- **Derived regeneration required.** A source record found by an ebook's own
  ISBN now fills an empty description, genre list or series when the main title
  and authors match, whatever subtitle, series or translator is written beside
  them. Records of a volume, part, collection, study guide or adaptation still
  ask (#3075).
- Opening, searching and filtering Activity no longer runs the check of its
  stored history, which now runs between requests (#3069).
- Attention counts answers confirmed in this review and questions skipped for
  later. Restore skips, including the last question, or review the last answer
  and return to your place without undoing it (#3071).
- Added brief transitions for confirmed answers, local detail, save feedback,
  overlays and compact Library steps. Either reduced-motion setting keeps the
  feedback without the movement (#1517).
- **Derived regeneration required.** When two sources that are both this book
  give different series, Automatic now asks. It could write one of them when
  the title held the other's name, as "Tide Cycle and the Glass Harbour" holds
  "Tide Cycle" (#3014).
- **Derived regeneration required.** For a book you linked, a source record of
  another book no longer decides anything, even when the file carries that
  book's ISBN or ASIN. A title, author, language or other value only it gives
  asks instead, with the linked book's value offered, and so does a linked title
  that adds a volume number (#2936).
- Find this book keeps an open query and its results when preparation replaces
  the same work's review (#2935).
- Genres reopens the selected unknown name after Reload or Back, including names
  beyond the first page, and keeps the library and filter (#2966).
- **Derived regeneration required.** A book whose own name holds a word such as
  "Translation", "Adaptation" or "Abridged" can be matched again. The word now
  refuses a record only where it labels the edition, as in "(Abridged)" or ": A
  New Translation" (#3004).
- Subtitle and Publisher can be edited beside their pin under No change when
  owner entry is available. Close keeps the draft in this tab; a changed field
  must be reviewed before recording it (#1527).
- **Derived regeneration required.** Saving a wider Book matching now also fills
  empty descriptions, genres and series on finished books that had nothing left
  to decide. They used to wait for their next read (#2927).
- Returning questions offer “Why again?” beside the field, separating your
  earlier answer, what changed and what to do now (#3072).
- **Derived regeneration required.** A source tag, or an author named by a
  source or the file, with a hidden character no longer stops the whole book
  from being prepared. That tag is left out, and an author, narrator or series
  list holding such a name is not offered (#2948).
- An automatic change that was dropped before it was sent, because the value or
  Book matching had changed, is made after all when the book returns to the same
  state. A change that was sent, or that you refused, is never repeated (#2944).
- Finishing the last work in the Attention queue no longer says "No other work
  needs you." while an earlier one still asks. Review next work opens it (#3044).
- A pin is no longer offered on a choice of yours that is still waiting to be
  written when the book is read again. Pressing it kept the library's value and
  dropped the choice (#3048).
- A pin pressed in one tab no longer lands on a newer choice made in another. It
  is refused, and the page says your choice for the field changed (#3017).
- A card, Keep current value or a number key pressed on a page that missed an
  update no longer drops your choice without a word. Where a newer review
  replaced that one, you stay on the field there and it says nothing was
  recorded (#2949).
- Write permissions no longer shows "Backup not confirmed" because the service
  saved something of its own during the check. If the check is interrupted it
  asks again by itself, and it checks again when a library gets its first
  prepared change (#2990, #2995).
- Settings separates source waits needing you from automatic retries and puts
  recovery beside the identifiable source account. Its save summary lists each
  newly covered library once, with scan timing and known cover-review use
  (#3058).
- Adding back a library is no longer refused when you removed it before turning
  Automatic on. Its books are decided in Automatic once it is added, also when
  you add it at the moment you turn Automatic on (#2953, #3048).
- Library policy shows its active Automatic field count, separate write status
  and prepared automatic changes, with current and new values to inspect.
  Returning from Preview now reviews existing work and permissions before
  turning Automatic on (#3057).
- Two books prepared at the same time that share cover pictures no longer ask
  the reviewer about those pictures twice. The second waits for the first
  answer and uses it, or asks by itself where the first request failed (#3016).
- Opening a work from Names, Genres or File health keeps that work open while
  Library reads an earlier search for it again. It used to open Library with no
  work chosen if the earlier answer did not list the work (#2960).
- On phones, Library uses one view picker and a compact work heading, leaving
  search, filters and the first books closer to hand. Back to works keeps the
  same filtered list and position (#3056).
- **Derived regeneration required.** With Book matching at "Same title and
  any author", a title, subtitle or series that only the wider match offers
  now counts in Library, Attention and the progress totals. The book's page
  already asked about it (#3050).
- Status and support bundles distinguish a refused Audiobookshelf key,
  denied access and a failed TLS connection (#3052).
- After another tab finished setup, Start and Change in setup open Library
  (#3051).
- A cover Audiobookshelf declares in a form that cannot be read is no longer
  treated as missing (#3053).
- **Derived regeneration required.** A record found by an ebook's own ISBN can
  now fill its empty series, description or genres when only the writing
  differs: several labels on the title, such as "The Glass Harbour: A Novel
  (Tide Cycle Book 2)", a series and number in front of it, or an author's
  initials, accents or middle name. Your policy and the other checks still
  apply, and a title that gives the record's series another number, or is marked
  as an extract or a teaser, still asks. Once its series is filled, a title that
  repeats the series can change too (#2998).
- **Derived regeneration required.** An answer of yours that is still waiting to
  be written is no longer dropped when the book is read again and the field has
  nothing left to choose, for example after an upgrade. It is written once
  writing is allowed. If Audiobookshelf has another value by then, the field
  asks you again. Answers an earlier upgrade dropped this way are picked up too
  (#3013).
- **Derived regeneration required.** Ebooks and audiobooks now share the
  automatic rules that had no reason to differ (#2992):
  - On audiobooks, Automatic fills an empty cover and, with "Year only for
    audiobooks", an empty publication year. It writes a regional language such
    as `en-GB` by its name, replaces a language that two sources confirmed for
    the recording contradict, and settles titles that differ only in how they
    are written. One unusable description no longer stops the others.
  - On ebooks, Automatic no longer writes marketing copy as a subtitle, and asks
    before a new title drops a series name the book keeps nowhere else.
    Attention lists such a title on audiobooks too, where it was held back
    without asking. Once the book has a series, the title is written. It fills
    over a placeholder or cut-off description. "Replace a promotional subtitle"
    now works, and "Prefer ISBN-13" writes an ISBN-10 as its ISBN-13 when a
    source states it.
  - A one-line "Sequel to…" note is never the description Automatic chooses.
- **Derived regeneration required.** Automatic no longer writes a source's own
  placeholder, such as "N/A" or "No description available.", as an ebook's
  description. It uses another source's description when there is one, and you
  can still choose the text yourself (#3015).
- **Derived regeneration required.** A series whose name is part of the book's
  own title, such as "Tide Cycle" for "Tide Cycle and the Glass Harbour", can
  now fill an empty series field. It used to be held back as a repeat of the
  title. A series still held for that reason now says so, and no longer that
  the sources disagree (#3000).
- **Derived regeneration required.** An ebook's title is kept without asking
  when your file and two sources agree on it, one of them found by the book's
  own ISBN, and only one source gives another title. A title is also no longer
  asked when the current one is the only choice and the book's own ISBN gives
  no other. A heading such as "Copyright" at the back of a file no longer
  counts as a title (#2999).
- **Derived regeneration required.** With Cover on Automatic, a cover with a
  fault is now replaced, and with "When another is preferred" and "Prefer the
  edition's cover" so is a cover the book's own edition has a better match
  for. The old cover is kept to put back. An audiobook's
  confirmed cover is still only given a suggestion, and so is a cover you set
  in Audiobookshelf after one was written for that book. To keep replacing
  covers yourself, set Current covers to Never before upgrading (#1418).
- **Derived regeneration required.** Your taste profile can switch covers by
  itself: set Switching to Automatic in Covers → Taste profile. An audiobook's
  confirmed cover still only gets a suggestion. So does a film or TV cover
  while the current cover and another choice are both good, and a cover you set
  in Audiobookshelf after one was written for that book. The old cover is kept
  to put back (#1418).
- A new taste profile is tried on up to 12 of your picks before it is used. One
  that goes against most of them is not kept. This adds a few cents to each
  profile (#1418).
- A title, subtitle or series you answered is asked again only when its own
  choices or its own value in Audiobookshelf changed, no longer when another of
  the three was offered something new. A changed Book matching setting still
  asks again. An answer given before this version may be asked once more after
  the upgrade (#2986).
- Saving Book matching while a book is being read no longer leaves it waiting
  to be checked when that reading kept its review, for example because a
  source could not answer. Its automatic changes waited until the next restart
  or save; it is now checked as soon as the reading ends (#2991).
- **Derived regeneration required.** A record your book link brings in counts
  like any other match, for every field. Automatic decides the fields your
  Policy lets it, including beside a recording up to ten minutes from your
  files, where it used to leave them all to you. A book you linked before the
  upgrade is decided again, with nothing to link again (#2893).
- An upgrade no longer pays again for the reviewer answers it kept. When
  a release improves an instruction or moves a model family to its newer model,
  descriptions, cover observations and cover suggestions you have are used as
  they are, and a description you chose stays chosen (#2973).
- Descriptions the adviser writes from now on come in paragraphs instead of one
  block. One already written keeps its form until its sources change or you
  press "Retry description advice" on its book (#2895).
- Book matching starts at "Same title and any author" instead of "Confirmed
  matches only". A value saved in Policy is kept. A file-managed install that
  leaves `review.work_identity` out moves to the wider value: its first start
  checks every work with a review case again, and a choice or pending change
  whose field now offers something else asks again. Set it to `identifier`
  before upgrading to stay as you are (#1418).
- A link's status, such as "Linked, preparing", no longer sits against the line
  below it on a work with nothing to decide (#2894).
- **Derived regeneration required.** Automatic fills an empty series, with its
  number, when two independent sources agree on both and no other series has
  as many, or when one source gives them and the book's title names the series
  too. Collections, numbers that are not whole and conflicting numbers still
  ask you. With Book matching set wider than "Confirmed matches only", records
  with the book's title and author count too (#1746, #1748).
- A database held by another connection for more than five seconds no longer
  stops preparation until a restart: the step waits and is tried again. When
  preparation does stop, the log now says why and at which stage (#2963).
- **Derived regeneration required.** With Book matching set wider than
  "Confirmed matches only", Automatic fills an empty description or empty
  genres from a record with the book's title and author. A short note such as
  "Originally published in 1937" is never the description it chooses, at any
  setting (#2899).
- **Derived regeneration required.** An ebook's language that no source names
  is replaced automatically when at least two independent sources, matched by
  the book's ISBN, name one other language and no source disagrees. A record
  counts only when it names the book's title and author (#2256).
- Automatic fills an empty ebook ISBN the file itself states when a source
  record for the same book states it too, or when the file gives it in both its
  package details and its copyright page. It no longer waits for a sample you
  check, and `scripts/file_isbn_sample.py` is gone (#2898).
- An audiobook whose genres say only "Audiobook" or the like is filled when one
  source list is offered in its language, even while no recording is accepted.
  Every other field on such an audiobook still asks (#2898).
- The foot of Settings says which release or commit is running and links its
  licence and source (#2910).
- **Derived regeneration required.** An ebook with no series is left to you
  when its source lists more than one. Automatic wrote only the first, and could
  not add the others later. You can accept the whole list. One series is still
  filled, and a series already written stays (#2932).
- **Ledger migration.** A work opens its own page in Audiobookshelf from More,
  in a new tab, once Settings, Audiobookshelf has a browser address. The
  address is optional, and separate from the endpoint, which your browser may
  not be able to open. The start converts your stored settings, and nothing in
  them changes (#2876).
- A value read from your own file shows the words it was read from, such as
  the opening-page line with the ISBN, in a case's evidence and in Recorded
  evidence (#2877).
- You can enter a book's series yourself, each a name and an optional number.
  Enter series also offers each series a source gives, the previous series and
  the pinned series. Audiobookshelf keeps the series a book already has first,
  in its own order and capitals, and adds new ones after them. The field cannot
  be emptied (#2110).
- Setup sends a pasted AI key to OpenAI only when it is one of OpenAI's own
  keys. Another service's `sk-` key is refused, with the same message as any
  key Setup does not recognise, and is sent nowhere (#2777).
- A new install needs only `compose.yaml`: the address, trusted proxies, TLS
  files and media folders are `ML_` variables there, read when
  `review-bootstrap.json` is not mounted. The file still works alone. The file
  with a variable, or a variable with an unknown name, stops startup. An
  install that mounts the file moves its values or keeps it, as
  [Upgrades](docs/operations/upgrades.md) says. The release bundle is now
  `compose.yaml`, `INSTALL.md` and the licences (#2370).
- A taste build whose reply leaves no rules, or with fewer than 25 choices
  left once those with missing pictures are dropped, fails and leaves the
  profile in use (#2531, #2532).
- No taste rebuild is scheduled while your rules use all 8,192 characters
  (#2533).
- On OpenAI and OpenRouter the taste judge can no longer return, and charge
  for, a confidence the reply check refuses (#2537).
- An OpenRouter cover reply that names the same field twice is refused, as on
  the other engines (#2535).
- A Retry's answer replaces the kept one even after the server's clock was set
  back (#2536).
- The image carries the licence text of every third-party component in it, in
  `/opt/mechanical-librarian/licenses/THIRD-PARTY-NOTICES.txt`, with an
  inventory in `third-party-inventory.json` beside it;
  [deployment](docs/operations/deployment.md#commands-in-the-image) says how
  to read them. The image build writes both, and fails, naming the component,
  when one has no licence text or is not accounted for. The release bundle
  ships both files under `LICENSES/` (#2307).
- A schema change to the catalogue, provider-recovery or session database no
  longer stops the container: the start moves that file into `/data/set-aside/`
  (deleted at a later start once 30 days old), logs `store_set_aside` and starts
  it fresh. A fresh recovery database loses pending provider retries, and a
  fresh session database every browser's sign-in. A catalogue left mid-write by
  a crash opens with the write undone, instead of refusing every start (#2202).
- An ebook evidence batch whose creation was killed at its last step can be
  run, instead of being refused every time (#2539).
- Activity keeps the row of every cover you chose, kept or left across an
  upgrade. The rows earlier upgrades dropped come back (#2649).
- An upgrade no longer waits on a page when Audiobookshelf may have received a
  write the previous build sent. The new build reads that field back first:
  the change is recorded as written or not, as not confirmed if Audiobookshelf
  refuses the read, or stops for you on another value, and nothing is sent
  again. While Audiobookshelf can't be reached, only that field waits. The
  command's report and the upgrade notice count these writes (#2200).
- `/health/owner` tells an outside monitor, without a sign-in, when work has
  stopped until you act: a refused key, connection or write, a book or source
  that will not be tried again, or the upgrade waiting page. The container's
  own health check is unchanged. Status no longer shows a failed book that is
  tried again by itself as needing you (#2208).
- **Ledger migration.** An unexpected answer from Audiobookshelf around a
  write no longer stops writes to that field for good. A `5xx`, `408` or `429`
  answer is waited out as Audiobookshelf being unavailable, like a lost
  connection. A `413` (request too large) stops only that change, after its
  retries. Any other unexpected answer holds the field for an hour, then twice
  as long after each repeat, up to a day, and for an hour again once a change
  to it is written. A field held before this version is released within an
  hour of the upgrade, so its new changes are written; a change that hold had
  already stopped stays stopped (#2188).
- **Ledger migration.** Building the new release and starting it is the
  whole upgrade. When the database needs a regeneration or a ledger
  migration, the container runs it before the server starts, keeping a
  restore point, and lists in Activity what it set aside. `regenerate-derived`
  stops at its report only while a Resume request or a policy check is open;
  otherwise it runs and prints the report after. A write whose outcome is
  unknown does not stop it; the report counts it (#2155, #2200).
- **Derived regeneration required.** The upgrade notice says how many
  questions the reviewer was asked that it had not answered before, only when
  there are some (#2155).
- A database whose setup was not finished is no longer refused after an
  upgrade regenerates it (#2155).
- An upgrade that changes only the database's indexes is applied when the
  container starts: answers, writes and prepared work are kept, no library is
  read again and no notice is shown. When an upgrade cannot go ahead, the
  container no longer exits and restarts: it stays up, reports not ready and
  shows a page that says why and what to do. A database that needs a clean
  rebuild, or whose ledger was altered, still stops the start (#2163).
- Settings can delete the restore point an upgrade keeps in
  `/data/regeneration-backup`, under Access and diagnostics, only while one is
  kept. Unused cover files are then removed as usual: released originals
  within seconds, other unused files at the next start or, in store mode,
  settings save (#2164).
- **Ledger migration.** An upgrade keeps each library's write permission. A
  field the new version writes for the first time is allowed in every library
  that had permission, and the notice after the upgrade names it. Permission
  still ends when you remove it, or when the active policy no longer covers
  the library (#2184).
- The running server deletes the restore point in `/data/regeneration-backup`
  30 days after its newest copy was taken; Settings and the upgrade notice show
  the day, and the waiting page and setup delete nothing. While it is kept,
  cover cleanup removes unused files added since and keeps the ones it names.
  An index update keeps the earlier restore point and deletes its own copy. One
  already 30 days old is deleted when this build first serves (#2187).
- **Ledger migration.** A cover you chose that is not yet written is kept
  across an upgrade when the work's new covers include the same picture, and
  is written once you allow it. Otherwise the cover is asked again and says
  when you chose it. `regenerate-derived` no longer stops for cover choices
  (#2154).
- **Derived regeneration required.** A cover asked again after an upgrade is
  listed in Attention (#2154).
- **Ledger migration.** A description you chose from the adviser and not yet
  written is kept when the book is read again, after an upgrade or an ordinary
  read, while its sources offer the same descriptions under the same cleanup
  choices and Audiobookshelf still shows what you saw. A new reviewer model
  does not ask it again; one chosen before this version is asked again once.
  `regenerate-derived` no longer stops for them (#2153).
- After an upgrade or a `regenerate-derived` run, the reviewer is not asked
  again for an answer it has kept. Its description rewrites, cover
  observations and taste suggestions are kept in
  `/data/private/reviewer-answers.sqlite`, checked again before each use, and
  a kept suggestion does not count toward the daily limit (#2150).
- `regenerate-derived` no longer stops for a write waiting to be sent or a
  write stopped for your decision. It closes the waiting write and keeps your
  answer, which the next read writes once if it asks the same question, as an
  ordinary read does; the field of a write stopped for your decision is asked
  again. An open Resume automatic handling or a policy change still checking
  works still needs `--retire-pending` (#2162).
- A retry interrupted when the server stopped no longer forgets that its
  earlier request may have reached Audiobookshelf, so a value already there
  is recorded as written (#2162).
- A library read again no longer downloads the covers it already has.
  Downloaded covers are kept in `/data/private/cover-downloads.sqlite`, up
  to 8 GiB, checked again before each use, and fetched again when their
  book is searched again (#2151).
- Find this book shows Open Library cover previews (#2151).
- When Audiobookshelf does not answer, preparation checks the connection
  again by itself after 1 minute, then 5 and 15 minutes apart, then every
  hour, and starts again after a restart. The notice says when the next check is due; Check
  connection again still checks at once. A refused key, access or
  certificate still waits for you (#2186).
- Writes are now also tested against Audiobookshelf 2.39.0 (#2248).
- **Derived regeneration required.** A book that cannot be prepared no longer
  stops its library's automatic scans. It stays listed as could not finish and
  is tried again after an hour, then less often, or at once when its file
  changes or you choose Scan now. A library whose scan still ends with
  failures is scanned again by itself on the same schedule, and Background
  activity says when (#2198).
- A source that keeps failing for a temporary reason is now retried once a
  day for as long as the failure lasts, instead of being given up after five
  tries, and once it answers, the lookups set aside meanwhile are tried again
  at once. A lookup that keeps failing while its source answers others is
  still given up. Sources given up after a long failure start again a day
  after the upgrade (#2206).
- Earlier builds created `/data/private/provider-recovery.sqlite` readable by
  other users (`0644`). It is now created `0600`, and a start takes group and
  other access off an existing one the container user owns. As with the other
  private databases, a start now refuses one that is not a regular file owned
  by the container user, such as a symbolic link, instead of following it. See
  [backups](docs/operations/backups-and-recovery.md) (#2302).
- A library whose scan fails until you act now makes `/health/owner` answer
  `503 needs_owner` and shows in the status as owner action needed: the
  libraries together pass 10,000 books, Audiobookshelf no longer has the
  library, or an answer was over the Audiobookshelf response limit. Before,
  both said all was well (#2688).
- A choice you made on a field and that is not yet written is still written
  after you set the field to Ignore, as long as Audiobookshelf still holds the
  value you saw; it used to read as decided and never be written. A title,
  subtitle or series choice waits while another of the three is asked again.
  A book with nothing else to decide keeps its case while such a choice waits
  (#2721).
- Three Policy options are renamed for what they do on audiobooks: "Keep names
  as written" is now "Ask me about narrators", "Year only" is "Ask me about
  audiobook dates" and "Keep the current layout" is "Ask me before splitting a
  title". Saved policies and books are unchanged (#2723).
- The automation policy page now says that an audiobook description holding
  only a placeholder, or cut off with "…" where the new text completes it,
  counts as empty for a fill, and that
  a library's policy override comes only from a configuration file (#2725).
- **Derived regeneration required.** Setting Series or Subtitle to Ignore no
  longer changes how a book's title is decided. The title is decided as it is
  with that field on Ask me, and the ignored field is still never changed or
  offered (#2722). A subtitle that does not come from splitting the title now
  follows the Subtitle setting alone, whatever "Title and subtitle" is set to.
  Splitting a title still needs both on Automatic (#2729).
- A finished book is looked at again when you turn on a field you had set to
  Ignore. If every change its sources proposed was on ignored fields, it stayed
  out of review until its next scheduled search, up to 90 days later.
  Activating the policy now prepares it again, and the policy preview counts
  it. See [automation policy](docs/product/automation-policy.md) (#2735).
- A cover Automatic chose for a book with none is no longer lost when its
  covers are compared again before the write starts: after you activate a
  policy or save Book matching or the cover reviewer, when a lookup finishes
  or when the book is read again. Automatic now chooses again instead of
  sending the cover to Attention, and a cover already sent there leaves it at
  the next comparison. A write that has started is left as it is (#2329).
- Entering Preview mode while an earlier policy change is still being applied
  now says that the update is still running and to try again once it finishes.
  It used to say that no answer came back, although nothing had changed (#2715).
- When Open Library or Google Books limits requests and names a time to come
  back, recovery now waits that long, up to a day, before it tries the source
  again, as it already does for every other source. The time was ignored, so
  the next try came after 2 to 24 hours whatever the source asked. Find this
  book now gives that time as when to search again. Google Books' burst and
  daily limits keep their own fixed waits (#2442).
- A field left to you now says why in five more cases, such as "No source
  value meets the rules for choosing one for you.", instead of "No value was
  chosen for you, and no more specific reason is known." A cover, and a title,
  subtitle or series not settled together, no longer shows that line and
  shows no other in its place (#2326).
- When Audiobookshelf's certificate is refused, or its address answers without
  TLS, preparation now says the secure connection failed and waits for you. It
  said Audiobookshelf did not answer and kept checking by itself. A connection
  that drops during the handshake is still checked again by itself (#2716).
- A connection to a source that is reset or refused, or a source that cannot
  be reached, is now tried again within the request, as a timeout already
  was. It ended the lookup at once, and recovery tried the source again only
  two hours later (#2726).
- Activity now says "Waiting for preparation" on a change Automatic chose
  when its work has been read again and is not prepared yet. The change read
  "Planned" with no reason, or "Waiting to retry" although it was not tried
  again. Where preparation failed, that lasted for days (#2346).
- When Library's counts could not be loaded, Try again now stays on screen,
  with its keyboard focus, while the page reads them again on its own. It
  disappeared until that read answered, in the finished run's box and in
  Activity's Library progress (#2330).
- Five requests that named something gone, malformed or not ready no longer
  answer 503, the status of a fault: acknowledging a replaced policy change
  (409), activating a policy that does not exist (404), suspending with a
  malformed category (422), returning a field to Automatic with nothing held
  (409) and giving write permission with nothing prepared (409) (#2579).
- An API request whose body cannot be read now answers 400 in the published
  error form. It answered 400 in a form of its own. The published API now
  lists on every operation the statuses answered before its route is
  reached, such as 400 and 413, which some operations left out (#2580).
- A page no longer keeps older content after a change in the background asked
  it to refresh. The refresh could be lost when you pressed Load more while
  it ran, when the page was fetched before you opened it, or when a view was
  closed or switched off and on meanwhile. A page that refreshes on a timer
  also keeps doing so after the computer's clock is set back (#2754).
- When the server failed after saving a choice and the field no longer
  offered one, the page told you to press Try the same choice again, a button
  that was not there. It now reads the field again and says that your choice
  is recorded, that the field was already decided, or only that your choice
  could not be confirmed (#2755).
- A work left open while 50 or more others finished preparation could say it
  is not in the current list of works instead of moving to its newly prepared
  version. It now follows that version however many others finished (#2758).
- When your session was renewed during a search, a choice or a withdrawal in
  Find this book, the page said the source did not answer or that no answer
  came back. It now says your session was refreshed and to press again, as
  other pages do (#2759).
- The short animation that marks a change in a preparation run could play
  again each time the run was reopened, if you had closed it while the
  animation played. It now plays once (#2760).
- When Anthropic or OpenAI did not offer the checked model to an API key, the
  message could name a different model, if your tasks on that service used
  more than one. It now names the model that was checked (#2761).
- After you replace or remove a key or change the password while a restore
  point is kept, Settings offers to delete the restore point, which was taken
  before the change (#2770).
- An edit to a work's tags alone in Audiobookshelf is now noticed: the next
  scan prepares the work again, as it does for an edit to genres, series or
  other details. Before, the work's page kept the earlier tags until something
  else about it changed. Every work is prepared again once, at the first scan
  after this upgrade, because each work's change check now covers its tags.
  It needs no clean rebuild, ledger migration or command (#2374).
- When an internal fault kept a cover question from reaching the reviewer,
  every library poll prepared the cover again once an earlier failed answer's
  wait was over, while the fault lasted. The fault now counts as a failed
  answer: the cover is tried again 1, 2, 4, 8 and 16 hours later, or after a
  reviewer save, Scan now or Retry, like a refused key (#2327).
- While a reviewer service was paused for credit or a spending limit, a check
  that an internal fault stopped before it was sent stayed due, so every
  library poll prepared one cover again. That cover is now tried 1, 2, 4, 8
  and 16 hours after each such failure in a row, then daily, and Activity and
  Settings → Reviewer show that time (#2831).
- Duplicates no longer keeps a work listed as resolved once an item with a
  matching title is not compared because its folder can't be seen, or once
  the work's last copy is gone. The list was checked only when the groups
  changed and is now checked at every read (#2813).
- When Hardcover or Google Books answers that the day's quota is spent and
  the answer is read only after the source's midnight, recovery no longer
  waits a further day. The wait ends at the first midnight after the request
  was sent (#2814).
- Duplicates reads faster and in far less memory when one work has hundreds
  of copies: 1,000 copies took about 70 MB and 0.6 seconds, and now take
  under 1 MB and 0.1 seconds. The same duplicates are listed (#2811).
- While Duplicates reads another Match level, or Names another page, the
  earlier results stay on screen. Their actions still worked on results you
  had left, and now do nothing until the new results show. Back still works,
  as do Match and the search in Duplicates (#2808).
- **Derived regeneration required.** A proposed title that drops the accent of
  a one-letter word and also adds words, such as "Voyage a Paris: Roman" for
  "Voyage à Paris", is no longer automatic, and you decide. It was held back
  only when it added no words (#2809).
- **Derived regeneration required.** On an audiobook with Subtitle set to "Use
  a confirmed split", Automatic now decides alone a title change that alters
  only capitals, spacing, punctuation or symbols, such as "Winter's_Ledger" to
  "WINTER'S LEDGER". It decided no title without a split to make, although
  Preview showed the change. Other title changes are decided as before (#2810).
- When you removed a library's write permission while a change waited to be
  tried again, the change was closed unchecked, even if it had already been
  sent. The book is now read first, and Activity says whether the change was
  written. Nothing is sent without permission, and a change that was not
  written is written once you give permission again (#2812).
- In Duplicates, Copy paths listed the folder of a copy you are not keeping
  even when the copy to keep lies in that folder, so moving the folder would
  have moved that copy too. Such a folder is now left out of the list and of
  the number on the button, and a note says how many are left out. When every
  folder is left out, there is nothing to copy (#2807).
- **Derived regeneration required.** On an audiobook that already has a
  subtitle, with Subtitle set to "Use a confirmed split" and its field on
  Ignore, Automatic could cut "Title: Subtitle" to its first half and lose
  words the subtitle did not say. A title whose words would change is now
  yours to decide, unless the subtitle already says the words it would lose
  (#2838).
- Activity said "The change could not be confirmed after a restart" for any
  change it could not check later, also when the check followed a policy you
  activated or a write permission you removed. It now says "The change could
  not be confirmed, and a later check failed" (#2839).
- On an audiobook with Subtitle set to "Use a confirmed split", Preview could
  show the title, and sometimes the subtitle, as a change Automatic writes,
  although Automatic holds both back when it cannot decide them together, for
  example with Subtitle on Ask me or Ignore. Preview now shows what is held
  back under "Left to you", with its value, and lists the title's row when a
  draft changes only Subtitle. What Automatic writes has not changed (#2846).
- **Derived regeneration required.** With Subtitle on Automatic and "Title and
  subtitle" set to "Ask me before splitting a title", Attention asked about an
  empty subtitle that one source offered although no title was split. It no
  longer does. You can still choose that subtitle on the work's page (#2766).
- A cover you or Automatic chose no longer says that it is being written when
  no write is under way. It says that the change was written and checked, or
  that you can change it once a cover comparison is ready. Only the decision
  shown is said to be written, never an earlier one (#2611).
- Activity said "No action needed" while changes waited for their works to be
  prepared again and you had preparation paused. Its status now says that
  preparation is paused and how many changes wait, with a button to resume
  preparation. A change closed because you withdrew your choice, or because its
  work was prepared again, no longer says only that a newer choice replaced it
  (#2260).
- A cover comparison asks the reviewer only about the pictures it has not
  described before, in one request counted once, and sends nothing when it has
  described them all. Answers kept before are used picture by picture (#2277).
- **Derived regeneration required.** Each metadata source lists its libraries
  as tick boxes in Settings. A source added or turned back on is ticked for
  every library it serves, and saving scans each library that gained one
  (#1495).
- Choosing an audiobook's subtitle before its automatic title and subtitle
  were written together could stop every change behind them. Your subtitle and
  the later changes are now written. The automatic title is not written alone:
  it waits until you withdraw your subtitle choice or choose the title. A title
  and subtitle that cannot be prepared hold back no other change (#2875).
- When sources spelled the publisher a book already has in different small
  and capital letters, Automatic decided to keep it but tried the decision
  again on every pass, for ever. It is now settled once, and one left from
  before settles on the first pass after the upgrade. Nothing is written
  (#2916).
- When the write of a title and its subtitle stopped and you chose only the
  subtitle, Activity did not say that the title was left unwritten. The change
  now says so, and to choose the title again from the work's page (#2270).
- When writes had failed for 30 minutes, Activity blamed Mechanical Librarian's
  database, which was not always the cause. It now says that writes keep
  failing, lists the disk and the database as things to check, and names the
  container log line that holds the error (#2752).
- **Ledger migration.** Settings → Reviewer takes a monthly limit in US
  dollars, off until set. Each reviewer question is counted before it is sent,
  at the cost the service reports, its listed prices or the most it could cost,
  and each model shows what its questions for your works would cost (#2278).
- **Derived regeneration required.** With a limit, books are prepared without
  new reviewer questions once the next does not fit, until the month ends or
  you raise the limit. Questions a scan finds wait for its end and go out if
  they fit, or Activity offers Ask until the limit. A service that does not
  confirm what 3 questions in a row cost is paused (#2278).
- A database held by another connection just as a reviewer question ends no
  longer leaves its description unfinished, or the month counting the most the
  question could cost, until a restart. Questions waiting for a scan's end are
  still weighed as that scan's when the hold falls there (#2968).
- A write limited each author, narrator, genre, tag or series name to 1,024
  bytes, which a name of about 342 Chinese or Japanese characters passes. If
  you accepted such a value, no write went out for any book. Every name of up
  to 512 characters is now written, in any script. A value too large to write
  at all is left unwritten, and holds back no other change (#2110).
- A value read from a book's own files names where it was read, such as "Audio
  file tags" or "EPUB metadata", and Audiobookshelf's own value reads
  "Audiobookshelf record". Both read "Local library record" before. A value
  only the book's own files suggest says so, not "Only one source" (#1797).
- Every search of a finished book stored a new report, also when it changed
  nothing, so the database kept growing on a server left alone. A search that
  changes nothing now stores no report. The book, its answers and the time of
  its next search are as before. Reports already stored stay (#2684).
- A scan no longer repeats a source lookup that found too many results. The
  answer is now kept like any other, so the next scan reaches the same outcome
  without a request, which also spares a source's daily allowance. The search
  every 90 days still asks the source again (#2879).
- A lookup whose source had refused its key or permission could be given up
  without the source being asked again: an ebook's on its first retry, and any
  book's when the retry after Retry now met a temporary failure. The source is
  now asked (#2881).
- Lookups stopped by a refused key or permission are retried once the source
  answers another lookup, in every library that uses it, without Retry now. If
  that check does not end the refusal, that library's next one comes no sooner
  than 24 hours later. The source's waiting line says so. The source stops
  counting as waiting on you as soon as it answers, and counts again if it
  refuses (#2676).
- iTunes covers download again. Every one was reported unavailable, because
  Apple's image servers repeat a header of their own. A book gets them the next
  time its sources are searched (#2923).
- The books of a library added after you saved a Metadata policy could not be
  prepared until you saved another. They are now prepared under the active
  policy (#2941).
- Saving a Metadata policy was refused after you removed a library that had
  books in review. It is now saved, and a library you add back is prepared
  under the policy active then (#2942).
- Saving a Metadata policy could be refused while a changed book was being
  prepared again, or stop preparation until a restart while a book's covers
  were being compared. Neither happens now, and a book in progress is prepared
  under the new policy (#2942).
- Preparation could stop, and stay stopped after a restart, when a book left
  its library just after you saved a Metadata policy (#2942).
- A database could be refused at the next start after you removed a library,
  added it back during a pause, and then saved a policy, ticked a source or
  confirmed Automatic (#2938).
- Scan now and Resume could fail after a change in Settings while a library's
  finished books were being worked through again, as after a policy save
  (#2939).
- A taste profile starts within a minute or two of your 25th pick while a
  library is being prepared. It waited for every book, for hours after an
  upgrade that reads them all again, under "Writing your taste profile"
  (#2979).
- Covers you had already chosen no longer count as new choices when their books
  are read again, so an upgrade does not pay for another taste profile made
  from the same choices (#2979).

## 0.39.0 — Owner trust (in progress)

- Settings, Policy and field drafts stay in the tab as you browse (#3022).
- Correct a title starting with its current text (#3022).
- On phones, a completed run leaves more room for books (#3022).
- Policy has a section picker and a discard action (#3022).
- Settings keeps later edits and save results on return, asks before leaving
  a key save, and protects acknowledged saves from older reads (#3018).
- When a work is replaced, Library clears its old drafts on your return (#3022).
- **Derived regeneration required.** Audiobookshelf keeps the capitals it
  already has for an author, so a write that changed only capitals was never
  confirmed. Your names entry now records an author the work already has in
  Audiobookshelf's capitals, and automatic suggestions no longer offer a
  change of capitals alone, which you can still make in Audiobookshelf itself.
  On a work whose authors Mechanical Librarian has already written, the value
  before your change and suggested authors are offered only when
  Audiobookshelf would store them as shown, and your names entry remains the
  way back (#2884).
- You can now pin an advised description after its choice has been asked
  again. When a later change to the cleanup options or the description
  adviser asked your choice again, nothing was waiting to be written, but
  Pin was still refused as if it were (#2873).
- **Derived regeneration required.** Audiobookshelf keeps the authors a work
  already has in their order and adds new names after them, so a write of
  authors in another order was never confirmed. Your names entry and automatic
  suggestions now arrange authors in that order. For ebooks, the same authors
  in another order are no longer suggested (#2880).
- The review page now shows the newer answer when a choice you made on a work
  has since been changed elsewhere. Before, it kept showing your recorded
  choice while you worked on other works, so coming back could still mark
  your earlier one after another tab or browser had made a different choice
  for that field. Retry description advice also keeps showing "Requesting
  retry…" when you leave a work and come back before the answer arrives,
  where it used to show as ready again and a second press was refused
  (#2680).
- A choice being written to Audiobookshelf could come back in Attention as
  asked again. If a library check read the work after the write had started
  but before Audiobookshelf showed it, the check saw the old value, so the
  field was asked again as "the value changed" with the old value shown as
  current, until the work was next read. Your choice was still written
  correctly and only once. Now a reading taken while the field's own write is
  under way waits for the write's result, and once the write is confirmed your
  choice stays settled and nothing is asked (#2695).
- **Derived regeneration required.** A description you chose that was not yet
  written could be left waiting for good after a settings save, neither
  written nor asked. A reviewer save that leaves the description adviser as it
  was now leaves your choice to be written. A changed cleanup option or
  adviser asks it again in Attention, with your earlier choice still shown
  (#2175).
- **Clean rebuild required.** The application database keeps the owner's
  decisions, choices, controls and write plans apart from what preparation
  rebuilds. One record of each field's latest answer keeps Automatic off it on
  every later read until Resume automatic handling, which a field set to
  Automatic offers while Automatic is on; a new read asks again a field you
  made a choice on, where it offers a choice. Withdraw works beside
  Automatic's decision (#2038).
- A field asked again says why, with your earlier answer and its day, on the
  field, in Attention and in Activity's Details. An answer kept from an
  earlier read adds no Activity row, and History names the day it was kept
  from. After an upgrade, a notice on Activity and in Attention counts the
  answers kept and asked again until you dismiss it. A failed Resume automatic
  handling is said even where Resume is not offered, and Retry failed works
  shows only while failed works remain (#2039).
- **Clean rebuild required.** After this rebuild, an upgrade that changes only
  what preparation rebuilds keeps your settings, consents and write history,
  and each answer and cover choice as its report lists. Startup says when one
  is needed: stop the container and run
  `docker compose run --rm mechanical-librarian regenerate-derived` (#2040).
- A later read, an upgrade included, keeps your answer when it asks the same
  question and writes a choice not yet written once; it asks again when the
  choices or the value in Audiobookshelf changed (#2038, #2040).
- A library whose write was stopped while SQLite was still writing its journal
  now starts again, and a partly written store is rolled back. Before, it
  refused with "database recovery state is unsupported" (#2052).
- Duplicates shows separate counts for items and files left out. It asks
  before clearing selections or Keep choices when you leave. A group that
  disappears on refresh or a choice you undo by restoring the recommended
  copy no longer triggers the prompt (#3021).
- In Library, the line saying a work is being checked against a new Book
  matching setting, or could not be checked, now sits above the field tabs
  with the comparison notice, spaced from them, instead of touching the tabs
  between the selected tab and its field. Evidence and Find this book now
  line up under Needs you and Automatic (#2057).
- With enlarged text on a wide window, a work's Evidence, Find this book and
  More now start in line with the cover's left edge, without a stray line and
  indent before them (#2071).
- File health finds books by title, author or library across every page.
  Phones show a compact finding picker. Locate book helps you find an item
  in Audiobookshelf even when it has no page in Works (#3023).
- A screen reader now hears each cover card's title, its reason line when it
  shows one, and Recommended or Suggested when the card is, as well as the
  action the card's name already gave (#1837).
- A screen reader now hears what each metadata choice card shows besides its
  value: Recommended, Your choice, Automatic's choice or Pinned, and its source
  and recommendation lines, as well as the action the card's name already gave
  (#2069).
- **Derived regeneration required.** When one source names an audiobook's
  authors in their stored order and another names the same people in another
  order, or two sources each reorder them, Authors is kept instead of asking
  you to choose between two identical values (#2074).
- **Derived regeneration required.** Open Library covers now offer the cover
  Open Library lists first on the record, which is the one it shows, instead
  of the record's oldest (#1757).
- **Derived regeneration required.** When a scheduled search no longer lists
  a book Hardcover, Open Library or Inventaire had matched, that source is
  asked for the record directly, and the match stays if the record is
  unchanged, so the book is not asked about again (#1353).
- A field Automatic decided says "You can change it here." only where the field
  offers a choice or a value of your own, as your own decisions already do
  (#2034).
- A pinned field whose value changed elsewhere is now asked even when nothing
  else about the book is left to decide. The book keeps its review open while
  the pin reads changed, instead of closing it and never asking, including
  once the 30 days after a write have passed (#2035).
- Policy › Curation's Current covers, Description advice and Book matching
  now line up with the policy fields: one width, one control column, labels
  level with their controls and one heading and text size. Each Save sits
  inside its section and looks ready only when something changed (#2015).
- A checkout now pins Python 3.15, the image's version, so `uv run` reads a
  copy of the install's database with the same Unicode data. When a script
  still runs under another Python, the description advice labels, cover
  observation smoke and reviewer cost tools name both Unicode versions and the
  Python to run with, instead of asking for a copy you already have (#2018).
- Preparation tries a book up to three times, at least 10 seconds apart, when
  Mechanical Librarian's catalogue or application database is briefly busy,
  instead of failing it as Preparation failed. A lasting storage failure now
  shows Progress could not be saved, and the container log records the SQLite
  error code (#2024).
- Choosing a description adviser, changing Book matching or changing the
  policy now prepares the books it affects after a library's newer scan has
  finished, instead of leaving them queued while Activity said Preparation
  idle. A library with a book that could not finish, other than one with no
  file in Audiobookshelf, now says Preparation needs attention and is not
  scanned again automatically until Retry or Scan now (#2023).
- **Clean rebuild required.** One book Audiobookshelf cannot give, such as a
  book with no audio or ebook file, no longer stops its whole library: it is
  listed under Could not finish with its reason and next step, and every other
  book is prepared. When a whole library cannot be read, Background activity
  says why (#2013).
- In setup, the three "Get a key" links open in a new tab. After Check key and
  use OpenRouter the card shows the chosen model with the form folded, or a
  refusal under the button that keeps the typed key. Sign in with ChatGPT
  always ends; on a host whose sandbox cannot run, setup and Settings say so
  and the container log names the failed check (#2011).
- Genres names the synonyms of a genre and shows more works holding a name,
  four at a time. Looking through the list leaves Apply unchanged (#3025).
- The Policy preview reads a field whose sources only repeat its current
  value as No change under both policies. It no longer lists such a field as
  left to you with the sources said to disagree, or counts it as affected
  (#2021).
- Guided setup, and switching a source on in Settings, now turn on cover
  evidence for Audible, iTunes, Hardcover, Open Library and Inventaire, so
  their covers are offered for each book. Settings shows the Cover evidence
  switch for all five so you can turn any of them off. Covers already saved
  off stay off until you change them (#2014).
- Audnexus lookups no longer report a dropped field for its ratings summary,
  which no choice uses (#2014).
- A field whose sources only repeat its current value no longer says the
  sources disagree or shows a warning about combining details; it says no
  source offered a different value. Evidence on a field's current or recorded
  value is the same link the choices use, and the spacing above and inside
  Recording match is even (#2012).
- After you pin a field and take the pin back on a work Automatic had not
  decided yet, turning on Automatic now shows that your earlier decision holds
  the field, with Automatic's choice and Resume automatic handling, on the
  same work. A field set to Ignore says "Set to Ignore in Policy." with a
  link, instead of claiming no source offered a value (#2009).
- In Preview, a field your earlier answer or a taken-back pin still holds
  reads Decided and says turning on Automatic leaves it as it is. A field
  no longer says no source offered a different value when one did (#2007).
- Activity separates Events, Write permissions and Progress. Permission review
  keeps selections between views and shows each library’s checked plan counts.
  Library keeps routine write status compact and opens source details from a
  short cue. View stopped changes clears filters that could hide them (#3024).
- Activity marks an automatic choice your earlier decision keeps unwritten
  "Held by you" until you choose Resume automatic handling (#2007).
- History and Activity show a description's paragraphs, bold, italics and
  lists as it was chosen and written. Description advice there reads as the
  text that is written, not the adviser's own markup (#2003).
- **Clean rebuild required.** A chosen description is written to
  Audiobookshelf with its paragraphs, bold, italics and lists instead of as
  one line joined by dots. Before your change can put back a formatted
  description unless it has a link or formatting Mechanical Librarian can't
  write (#1995).
- In Preview, a field your answer, hold or pin keeps Automatic off no longer
  shows Automatic's earlier choice or says turning on Automatic decides it
  again. That includes an answer given before the work was changed and
  changed back (#1996).
- After you leave Automatic and turn it on again, a field your earlier
  decision holds still says so and offers Resume automatic handling. Before,
  it could read No change with no way to hand it back to Automatic (#1999).
- After you leave Automatic, Withdraw works on a field you answered while
  Automatic was on, instead of being refused with a line pointing to a Resume
  the field no longer showed. A withdrawal says only "Withdrawn." when
  nothing will ask about the field again (#1997).
- A description's bold, italics, paragraphs and lists now show as
  formatting, not as tags, wherever the workspace shows a description.
  Markup that cannot be read safely is still shown as written (#1992).
- After you choose Resume automatic handling, a field no longer tells you
  to use Resume to release your decision, and its pin line says to choose a
  value and then pin it, since choosing alone doesn't pin (#1988).
- After a write over a description stored with formatting, the field no
  longer offers Before your change, which was recorded and then never
  written. It says to restore the earlier description in Audiobookshelf. The
  pin line after a write now says you can pin after the next scan, and the recorded line
  names the genres or names you chose (#1984).
- Activating a policy, or leaving Automatic, no longer reports a work the
  app has just written as failed. The work is read again from
  Audiobookshelf, so its new case starts from the written value (#1986).
- A library whose books once took part in a policy change can again be
  prepared after one of those books leaves Audiobookshelf. Before, every
  later look for new books in that library failed (#1986).
- Pressing your written choice again no longer leaves the field waiting for
  a write that never comes: it does nothing, and from another open tab it is
  refused as already current (#1980).
- Choosing the value Automatic or the description adviser already wrote
  records your choice and holds the field without waiting for a write: the
  field says No change needed, and Activity lists it (#1991).
- **Clean rebuild required.** A write that lands after a work returns to an
  earlier case counts as that case's own, and one still waiting holds off a
  pin. History shows what each decision replaced, even within a second (#1973).
- Attention now opens when pressed just as Library's first work is selected.
  Search keeps the cursor when a preparation run opened from setup loads after
  you click into it. In Covers, the selected tab stays in view when its counts
  arrive (#1959).
- **Clean rebuild required.** When a refresh or a changed file leaves a book
  unidentified, its old case now closes too: it no longer accepts choices,
  and a change waiting on it for Audiobookshelf is dropped rather than
  written later. Once the book is identified again, its case opens afresh
  (#1953).
- Policy's finish tray no longer covers the end of the chapter index, so its
  last controls stay in reach. Keyboard focus outlines on value choices, field
  tabs and phone-width controls are no longer cut off, and Settings keeps focus
  on Change password and Sign out other browsers while they send (#1960).
- When a choice is refused or can't be confirmed, the reason now shows right
  under the choices, with Try the same decision again or Reload current case,
  and the page scrolls just far enough to show it. Before, it appeared below
  the source values, out of view. When the work can't be reloaded after a
  choice, the page's button now says Reload current case (#1944).
- In store mode, Settings can change the owner password. It asks for the
  current password, keeps this browser signed in and signs out every other
  browser (#1385).
- Settings can sign out every other browser from Access and diagnostics, in
  store and file mode, and keeps this browser signed in (#1385).
- **Clean rebuild required.** Straight after a write, Enter a value offers the
  value it replaced, and a work written in the last 30 days stays in Library
  with nothing to decide. You can clear a subtitle, publisher, genres or
  narrators, and enter authors and narrators by name. A cleared field stays out
  of automatic handling until you choose Resume automatic handling. A character
  or name count shows only once a value is over its limit (#1523).
- After the description adviser's text is written, the description's first
  card reads Before your change and writes back the description it replaced.
  Once you keep the value a field had before your change, its card reads Keep
  current value again (#1976).
- Description advice asked for while preparation runs, or together with a Book
  matching change, now reaches every work. Before, a work that Book matching's
  check projected again, or whose scan ended with failures, kept its request
  waiting with no scan to serve it, and a request for a case since replaced, or
  for a work with no description to advise on, was never cleared. Scan now
  pressed during a run's third rediscovery waits for the next poll (#2062).
- Saving Current covers while a library's scan runs now compares its covers
  again even when that scan ends with failures. Before, the scan the save asked
  for was dropped and the covers waited for Retry or Scan now (#2078).
- Library and Attention wait about a second, not a quarter of a minute, while
  a 10,000-book library's scan finishes finding its works. Startup recovery and
  a Book matching change no longer spend the same time on that library (#919).
- Choosing the description adviser, or a description it finishes, no longer
  fails with "review preparation producer changed during active work" when an
  earlier scan of the library ran under different settings (#2080).
- Codex is gone. Cover review, description advice, taste profiles and
  suggestions use an OpenRouter model or none; a task that used Codex is off
  until you choose an OpenRouter model for it in Settings. The image no longer
  carries Codex or Bubblewrap, Compose uses Docker's default seccomp profile,
  and `/data/reviewer` is unused and may be deleted (#2056).
- A maintainer-run model qualifier scores a candidate reviewer model on a
  private case pack against your frozen answers, task by task, beside today's
  recommended model. A preflight prints the requests and the most the run can
  cost before anything is sent, and the run stops under a spending cap
  (ADR-0110, #2092, #2094).
- The model qualifier can score a model that llama.cpp serves on your own Mac.
  It reaches that server only on the same machine, and each result records the
  server build and the model files. The app cannot use a local model (#2365).
- **Ledger migration.** Through the reviewer access API, each AI task can use
  a pinned Claude or GPT model family directly, with a write-only key per
  service; OpenRouter choices stay and a saved Codex choice turns off (#2097).
- **Derived regeneration required.** Description advice and taste suggestions
  can record Anthropic or OpenAI as the service that wrote them (#2097).
- Setup's reviewer step is now AI advice (optional): one box for an
  Anthropic, OpenAI or OpenRouter key. Setup names the service from the key,
  checks it and points all four tasks at that service's recommended models
  (on OpenRouter, GPT-6 Luna, with Claude Sonnet 5.5 for the taste profile),
  so advice preparation starts for all four tasks after Start. Skip for now
  turns all four off and keeps saved keys. Settings → Reviewer lists Services,
  one key each, and Tasks, one model choice each: off, a Claude or GPT family
  with its model and prices, or an OpenRouter model (#2056).
- A library whose Activity history takes more than five seconds to load starts
  normally; startup no longer fails with "book matching alignment failed"
  (#2122).
- In a contributor `batch-run`, an ebook whose report is too large to hold
  its evidence now fails on its own and the run carries on, as an audiobook
  already does, instead of stopping the run. A provider that refused access
  while such an ebook or audiobook was prepared still stops it (#2129).
- Evidence keeps the pages you have read when the next page fails. Retry
  Evidence or History in place. History says when the reviewer did not
  assess a cover’s visual quality (#3026).
- A work's Recorded evidence reads a performance as Unabridged, Abridged,
  Dramatised or Full cast, and shows rows that read the same once, so an
  audiobook its record marks as a drama twice lists one Dramatised row
  (#2073).
- A single-file audiobook whose facts do not all fit in its report is now
  prepared with the facts that fit, leaving out the ones read last, its sidecar
  files' before its own, instead of failing as too large to read as one book.
  A book of several files still fails that way (#2130).
- An audiobook with more files, audio or tag text than Mechanical Librarian
  reads as one book now says "Audiobook too large to read", not "Too many
  audio files", and asks for fewer or smaller files or shorter tags (#2136).
- Tooling: a read-only workbench script measures, per source, how often a
  record that matched a book is still matched, listed but not admitted, no
  longer listed or replaced when the book is searched again, with what each
  book kept, the evidence for which sources get a direct lookup of a dropped
  match. The rebuild checks run it too (#1353).
- A cover you chose whose saved picture file is gone no longer holds back
  other changes. Its write was closed, but after a restart every change chosen
  after it waited too, until you decided that cover again or the book was read
  again. Activity also no longer says that writes are failing because of such
  a cover (#2862).
- On Policy, a button pressed just as the page or a chapter opened could lose
  keyboard focus to the chapter on a slow device. It now keeps it (#2922).

## 0.38.0 — Owner-directed matching

- **Clean rebuild required.** Find this book, in a work's header in Library,
  searches one source by title and authors, ISBN or ASIN and links the work to
  the record that is its book. Preparation then reads that record first and
  asks the other sources about that book. Evidence only the link supports is
  never decided automatically. History moves under More (#1477).
- **Clean rebuild required.** Import identifiers, at the foot of each library
  in Settings › Libraries, previews a file of works and their ISBN or ASIN and
  links every row it can in one import. The import's Activity row offers
  Withdraw this import (#1478).
- A book link whose next preparation could not finish now says "Link not used
  yet", and its link view gives the work's next step, instead of saying it is
  being prepared (#1941).
- **Derived regeneration required.** In Find this book you can now link an
  Audible listing as This recording when its running time is up to ten minutes
  from your files. The confirmation shows both times and which fields each link
  uses. The recording's values are then offered for review, and nothing on that
  work is decided automatically (#2220).
- After you link a book, change the link or withdraw it, the open work in
  Library no longer offers the old options. It says it is finding new ones,
  or that preparation is paused or could not finish, and shows them in place
  when they are ready (#2219). A work left with no match then shows its current
  values, and its row and counts follow (#2220).
- After you link a book, or change or withdraw its link, a change not yet sent
  waits, shown in Activity as "Waiting for book link", until the work is read
  again; if the link returns, it is written. One you chose that is already
  being sent finishes (#2246).
- A cover you chose that is not yet written is kept when its work is read again
  and the same picture is offered, and asked again otherwise. Before, it was
  checked only after an upgrade, so it was neither written nor asked again
  (#2240, #2176).

## 0.37.0 — Provider economy

- Mechanical Librarian keeps each source's answers and reuses them when it asks
  the same question again, so preparing a book again sends far fewer requests.
  A failed lookup keeps nothing and is asked again, and the weekly search for
  an unmatched audiobook always asks live. The answers are kept in
  `/data/private/provider-responses.sqlite`; losing it only means asking again
  (#1064).
- A clean rebuild can keep those answers, so a rebuilt library does not ask
  every source again for every book.
  [Upgrades](docs/operations/upgrades.md#keeping-earlier-answers) says how
  (#1064).
- Every finished book is searched again every 90 days, spread evenly across
  the library. Its review case changes only when the new answers would propose
  something different, and a failed search changes nothing (#1916).

## 0.36.1 — Persistence health (in progress)

- Your decision on a field now keeps Automatic off that field on every later
  read of the work until you choose Resume automatic handling, including a
  correction made after Automatic's own change and answers given in Preview,
  while paused or under Ask me. Before, Automatic could write over them.
  Withdrawing a decision removes the hold it set (ADR-0085 Amendment 1).
- Stopping writes for a library, or granting them again for a changed set of
  fields, now closes a change that was waiting for Audiobookshelf to come back,
  instead of leaving it waiting beside a new one, and a cover's restore point
  is removed. A change whose write permission was already withdrawn stops when
  Audiobookshelf cannot be reached, instead of starting to wait (#1543).
- Activating a changed policy now closes a change that was waiting for
  Audiobookshelf to come back, instead of leaving it waiting for good, and a
  cover's restore point is removed; leaving Automatic does the same for an
  automatic field change, while an owner's waiting change still writes once
  Audiobookshelf can be reached (#1599).
- A change waiting for Audiobookshelf to come back on a work that could not be
  prepared again after leaving Automatic now closes at the next policy
  activation, and a cover's restore point is removed, instead of waiting for
  good (#1657).
- A change waiting for Audiobookshelf to come back now closes when a rescan
  replaces or retires its review case, or the work leaves the library, instead
  of waiting for good, and a cover's restore point is removed (#1658).
- When the browser cannot read a decision's confirmation, it now says the
  outcome is uncertain and reloads the case instead of offering Try the same
  decision again, which would read the same confirmation (#1688).
- When the browser loses or cannot read the answer to saving a policy
  snapshot, it now says the snapshot could not be confirmed and that validating
  again is safe, instead of a general uncertain message (#1692).
- When the browser cannot read the answer to validating a policy draft or
  previewing its impact, neither of which changes anything, it now says the
  validation failed or the preview is unavailable, instead of a general
  uncertain message (#1731).
- A lost answer to validating a policy draft or previewing its impact now
  reads as that step failing, not as an uncertain change. The preview message
  says nothing changed (#1754).
- Resume automatic handling now shows that fresh checks were requested, also
  after a reload. An unconfirmed request is a warning that says whether the
  reloaded work shows it, and offers the request again. If the requested
  checks end with failures, the work says so and offers the request again
  (#1755).
- A page that cannot load now says what went wrong and what to do, instead of
  an API status and code, which are under Technical detail (#1756).
- Policy's impact and preview lines read as plain sentences instead of phrases
  joined by a dash, and the Policy heading has no intro line (#1760).
- The policy preview-mode API now says preview instead of shadow:
  `/api/v1/metadata-policy/shadow`, `…/shadow/enter`,
  `…/shadow/confirm-automatic`, `…/shadow/leave-preview` and
  `…/shadow/outcomes` are now under `/api/v1/metadata-policy/preview-mode`,
  and their response versions start with `preview-`. A script that calls the
  old paths gets 404. Stored outcome sets keep `shadow-outcome-set-v11`; no
  rebuild is needed (#1739).
- Every request but `GET`, `HEAD` and `OPTIONS` now has its body size limited
  before sign-in, at 2 KiB unless its route needs more, with `413
  body_too_large` above it, and a body that has not arrived 30 seconds after
  its headers closes the connection. The Google Books key now travels in a
  header instead of the address, and the dependency audit also runs weekly on
  `main` (#1887).
- Library, Policy and Activity share one page header and heading scale. A
  field's choices sit in one panel under Keep current value and Choose a new
  value, without queue position, choice count or the one-tap hint. Covers adds
  Open in Works, Policy says what Automatic does on ebooks and audiobooks, and
  Activity hides a one-page pager. Phones get a 16 px margin, and the masthead
  scrolls away when taller than a sixth of the window (#1894).
- Activity now opens and searches on a library whose history has outgrown its
  in-memory copy. Before, the first such read filled the temporary space and every
  Activity page then failed until a restart (#2249).
- Activity searches and pages no longer take over 30 seconds once the history
  outgrows memory: its facts live in their own private file,
  `/data/private/activity-facts.sqlite`, checked against the database at each
  start. It needs no backup and no rebuild; a damaged or outdated file is
  written again in the background while Activity answers as before (#2108).
- An Activity page that is not already held in memory no longer takes several
  seconds on a large library while the Activity facts file is being built
  after a start or upgrade, or is switched off. It now reads only what the
  page needs. Pages show what they showed before, and no rebuild is needed
  (#2507).
- Activity pages and searches now answer on a long history (about 10,000 works
  and up) while the Activity facts file is being checked or built after a start
  or upgrade. Before, every Activity page and search failed with an error for
  those minutes, about seven at 10,000 works, because the read could not fit in
  the container's temporary space. Pages and results are the same as before,
  and no rebuild is needed (#2613).
- Activity pages and searches on a long history are faster. Each request
  built Activity's status (write permission and the counts of writes, retries,
  cleanups and holds) again, even when nothing had changed: 0.5 to 1.1
  seconds on a test library of 10,000 works and 100,000 writes. It is now
  kept in memory until the database changes, so only the first request after
  a change takes that time and later ones take under a millisecond. Pages,
  counts and results are the same as before, and no rebuild is needed (#2440).
- The first Activity request after a change is faster. Its status counts leave
  out writes that are waiting, and that check read each write's stored record
  several times, now once where it can. With 50,000 writes waiting on a test
  library of 10,000 works, the count took 0.9 to 1.0 s, now 0.6 to 0.7 s. Counts
  and which write goes next are the same, and no rebuild is needed (#2709).
- **Derived regeneration required.** After a saved change, Activity checks again
  only what changed, not every write, policy change, cover consideration and
  description attempt: about 75 milliseconds instead of about 1 second at
  10,000 works. Pages, counts and search results are the same. A change outside
  the product is still found by the background check. The start regenerates on
  its own; you run nothing (#2756).
- Searching Activity is faster. Finding the matching events and their count,
  one part of the page load, took about 0.8 to 1.2 seconds at 10,000 works and
  100,000 writes, now 0.1 to 0.25. Events, count and order are the same.
  Activity rewrites its file in the background; you run nothing (#2855).
- Rebuilding Activity's file after an upgrade writes far less to the disk. At
  10,000 works and 100,000 writes it wrote about 48 GB to make a 1.8 GB file,
  now about 14 GB. A restart early in a rebuild starts the file again; you run
  nothing (#2856).
- A schema change to the provider-response, reviewer-answer or cover-download
  database no longer leaves it unused until you move it: the start moves that
  file into `/data/set-aside/` (deleted at a later start once 30 days old),
  logs `store_set_aside` and starts it fresh. What it held is asked for or
  downloaded again (#2244).
- A restore point and a set-aside folder are kept 30 days from the later of
  when they were made and when they reached the volume, and from a forward jump
  of the clock the server sees, so a clock that was behind no longer deletes
  them early (#2769).

## 0.36.0 — Standing owner instructions (in progress)

- **Clean rebuild required.** Each value in a field's choices has a pin. Pressing
  it chooses that value and pins it: while Audiobookshelf shows the pinned value,
  Mechanical Librarian does not ask about the field again and Automatic leaves it
  alone. If the value changes there, the field asks again and shows what you
  pinned. A field with nothing to decide is pinned in the `No change:` panel.
  Covers have no pin. Library counts pinned fields; the guide shows a pin (#1346).
- **Derived regeneration required.** Genres offered for your choice are read
  through a shipped list of 62 genres. Each source name becomes the genre it
  means, or two where it states both ("Romantasy" is Romance and Fantasy). A
  name the list leaves out or does not know is not offered, Audible's shelves
  under the top one now count, and two sources that share a genre are offered as
  one list. A Hardcover genre needs at least three votes from readers, and more
  than half those of the book's most voted genre; Hardcover is asked about each
  book again, and books with many tags now get genres. Automatic now reads
  genres through your genre list under Fill only, Tidy and add (formerly Add
  missing values) and Replace. Tidy and add tidies a reviewed book's genres even
  when no source gives it one, once every lookup of the book has answered; a
  source that returned too many matches has answered, and a later search that
  clears a failed lookup ends the wait. After the upgrade, a genres answer is
  asked again where the list reads that book's genres differently from its
  sources' names (#1347, #2983).
- **Ledger migration.** Library has a Genres view for each library's genre
  list. It lists first the names your works hold or your sources send that the
  list does not know, with how many works use each. Map a name to one or two
  genres, leave it out or add it as a genre, and rename, add or remove genres.
  The genres offered for your choice follow your list. A change to the list
  changes no work's genres by itself (#1347).
- **Ledger migration.** In Library → Genres, Apply writes your answer for a
  name to up to 200 works that hold it at a time, in place of the name. Each
  work gets your own choice for its genres, written and checked like any other.
  Pinned works, works you changed, works without write permission and works
  that would hold more than 32 genres are skipped and counted, and Activity
  shows each apply (#1347).
- Tooling: two workbench scripts check the genres one library's genre list
  would write on a random sample of its works. One writes a private sheet,
  with a new seed each time, where you say Right, Wrong or Not sure for each
  work. An AI can judge first and leave you the works it cannot settle. The
  other scores only the works that sheet asked about and says whether the
  check passes (#1347).

## 0.35.0 — Library health findings (in progress)

- File health lists the book files in a library folder that Audiobookshelf has
  not added, and extra files it holds inside another work, reading only names,
  sizes and modification times. A work with more than one ebook file of a format
  has the new finding "Several ebook files in one work": nothing is decided or
  written for it until each book has a folder of its own and the library is
  scanned again. The first scan after the upgrade reads every work again (#1344).
- Duplicates proves which copies are the same file, by comparing the content of
  book files of equal size once a day, read-only. Works that hold one file are
  one group whatever their titles, and a copy Audiobookshelf has not added, or a
  second file inside a work, is listed beside the work it matches. A link is
  never counted as an extra copy, and the page says while comparing has not
  finished. The library folders are counted again after the upgrade (#1344).
- **Derived regeneration required.** File health lists a one-file audiobook of
  an hour or more with one chapter or none, and an audiobook whose chapter
  titles say no more than their position. A work's Media health leaves both out
  until they have been checked on a real library. "Chapters differ from the
  edition" now says when a set of files is cut one chapter per file (#1521).
- **Derived regeneration required.** File health lists an audiobook at least
  10 minutes and 10% shorter, or longer, than every edition compared. A work's
  Media health leaves both out until a check on a real library passes. "Shorter
  than the edition" is now stated once for each edition, not once for each
  source, and not at all when one source does not find it short (#1343).
- Library has a fifth view, File health: every work whose files have a finding,
  with the number of works for each kind. An audiobook of more than 512 audio
  files is now a work that could not finish, and it counts in a scan's total. A
  work in a format that is not read, or not prepared for another file reason,
  is shown with the reason. A DRM-protected EPUB says so. **Derived
  regeneration required**; the catalogue starts fresh and the next scan fills
  it (#1343, #2430).
- **Derived regeneration required.** File health lists an AZW3 or MOBI ebook
  whose header says it is protected by DRM, with what to do about it. The work
  is still prepared from the details in its header (#2845).
- **Derived regeneration required.** The audiobook part-number check now reads
  the disc and track numbers Audiobookshelf parsed from each file's tags and
  name, and compares them within each disc. It used to read the play position,
  which always runs 1 to n, so it could not see a missing or repeated part.
  A work's Media health leaves its findings out until a check on a real
  library passes (#1343).
- **Derived regeneration required.** Library has a fourth view, Names. For
  each library it lists the authors, and separately the narrators, stored
  under more than one form of a name: forms that differ only in capital
  letters, spacing, quotation marks, dashes or a "Family, Given" order. Each
  form lists its works. Nothing is merged or changed, and initials, accents
  and other spellings are not grouped (#1522).
- An audiobook's Media health, in Recorded evidence and on its case, names
  each metadata file beside the audio that was not fully used, and says why
  (#1795).

## 0.34.0 — Living library (in progress)

- An audiobook's case says on Evidence why its recording was accepted: the
  source's running time, the file's, and that they are within 90 seconds of
  each other. When the titles matched only once something was removed or
  ignored, such as a series name in brackets, it says what. A Title choice
  that removes that series name when the case offers no Series choice says so,
  and says whether Series already has the name (#1300, #2746).

## 0.33.0 — First library (in progress)

- **Derived regeneration required.** AZW3 and MOBI ebooks are now prepared.
  Only the file's header is read: its title, authors, publisher, description,
  ISBN, publication date and language, never its text, images or cover.
  Review shows these values as Kindle file metadata. The book is searched for
  by the title and authors Audiobookshelf has and, when the header's differ,
  by the header's too. The header's ISBN is shown but is not searched for on
  its own. Every change to these books waits for you until the qualification
  that covers them has been run (#1482). A file whose header cannot be read
  is listed as Media too complex to read, or as Unreadable media if it could
  not be opened or it changed while it was read (#751).
- Activity's Waiting for permission, and the prepared changes the permission
  offer counts, no longer include an automatic field choice decided under
  rules that a newer version has since changed. Permission never writes one.
  Activity counts them per library beside it, as Not written because the
  rules changed, and Events still shows each one after a restart. One no
  longer stops the writes queued behind it or the permission check (#1261).
- **Clean rebuild required** only for an install whose setup was interrupted.
  Setup now asks for libraries before sources, so its stored state is
  `setup-state-v5`, and startup refuses an unfinished `setup-state-v4` setup. A
  finished install is unaffected (#1516).
- First-run setup has six steps. Every book library and the sources that suit
  it start ticked, setup checks each library's folder itself and asks only
  about folders it cannot find, and Start opens Library signed in. Google Books
  needs an API key while it is on, in setup and Settings: an install that has
  Google Books on with no key must add a key or turn Google Books off before
  Settings can be saved (#1516, #1765).
- After setup, a guide on an example field opens in Library when your first
  field needs a decision, then opens that field. It records nothing and does
  not come back (#1338).
- Library's preparation panel moves less. Its status line plays its wipe only
  when the run's state changes, and its stage bars glide to each new count
  unless reduced motion is set. Each recent completion is one row: the title
  is the link, labelled Prepared or Couldn't finish. The rate reads in works a
  minute (#1516).
- Settings → Reviewer counts its example costs and cover requests in works, as
  setup does (#1852).
- Setup and Settings round the cover cost the same way and count in works
  (#1863).
- The preparation detail fits a 320 px window at 200% text (#1864).
- Checking write permissions now shows the write plan under each library's
  fields: each prepared change's current and new value, who chose it and why.
  Download CSV and Download JSON save the whole plan, up to 20,000 changes, as
  it is made; nothing is stored or granted (#1336).
- The policy preview now covers title, authors, narrators, publication date,
  publisher, language and cover. Each changed work shows its current value
  beside the active policy's and the draft's, grouped by what the draft does.
  A cover is described in words (#1524).
- The masthead shows background work as an icon that fills while libraries are
  prepared and marks what needs you, and the theme switch and Sign out are
  icons. Its popover lists source lookups waiting to retry, with Retry now and
  what it did. Library and Settings show a notice only when a source needs you:
  nothing will retry it until you act, or it has waited 24 hours (#1494).
- A finished run's box in Library says where the whole library stands, such as
  "1,840 of 2,026 works settled · 174 need you", each count linked to its
  lens, until you dismiss the run. Activity has a Library progress card with
  the same counts per library and the works that need you per field. Counts of
  works group their digits (#1335).
- **Clean rebuild required.** Library has a Looks wrong lens, after All,
  for works whose current title, authors or narrators have a shape that is
  usually a mistake, such as a title that is only "Disc 1" or in capitals. Each
  row names what was found, and the count follows the Works count as "37 look
  wrong". Nothing is changed. The findings are stored with each report, so the
  database records `value-flag-rules-v1` (#1334).
- **Clean rebuild required.** While works have arrived since your last visit,
  Library has a New lens after All, with their count. Every device shares the
  same last visit (#1351).
- Library takes single keys for review: J and K move between fields and works,
  1 to 3 choose a value, E enters your own value, U withdraws your decision on
  the open field and ? lists the keys. Keys in the Library toolbar turns them
  off in this browser. A phone or tablet shows neither the numbers nor Keys
  (#1337).
- Settings → Appearance has a Theme choice: Follow system, Light or Dark. It
  applies at once and is saved in this browser. Follow system returns to the
  system theme after a choice here or with the theme switch (#1341).
- When setup refuses an owner password the moment its step opens, focus stays
  in the password field instead of moving to the step's heading (#1934).
- Library has a Duplicates view: works Audiobookshelf holds more than once,
  including copies not prepared such as an AZW3, each copy's details and
  path, and the copy to keep with the reason. It is
  read-only. The catalogue now keeps each item's size and added date, so move
  `/data/catalogue.sqlite3` aside and restart; the next scan refills it
  (#1342).
- Library's Duplicates view uses the Works layout: as wide as Works, with a
  list column that scrolls on its own and holds Match, a search and 25 works a
  page. Select this page selects the works shown; Select all selects every work
  with a copy to keep on every page, and the selection line says how many are
  on other pages. The summary moves under the comparison (#2194).
- Library's Covers view uses the Works layout too: as wide as Works, with a
  list column that scrolls on its own and holds the tab's count, the tabs, a
  title or author search and 25 works a page; All's wall of 50 covers sits
  beside it. Switched opens one switch at a time beside its list, with Show
  under the search. Previous and Next replace Show more covers (#2194).
- Tooling: two workbench scripts check your library's correctness on a
  random sample of works. One writes a private sheet that shows 50 works one
  at a time, each field's value with Right, Wrong or Not sure, and times each
  work. The other reads the labels it saves and prints each field's share
  right with a 95% range, and the time a work took (#2778).

## 0.31.0 — Coverage: admission rules and reviewer-informed covers (in progress)

- A subtitle field that Automatic held back because the sources disagree with
  the split, or do not support it, says so once under its question. The
  Notice box no longer repeats it in other words (#1818).
- **Derived regeneration required.** Audible and Audnexus list a translator
  among a book's authors, as "Name — Translator" or "Name - translator".
  Matching now reads that credit as a translator. A translated audiobook can
  match when the listing's other authors are exactly its own, the running
  times are within 90 seconds, they share a narrator and any language both
  state is the same. An audiobook's author in Audiobookshelf ending the same
  way is left out of the comparison only when the listing credits that
  translator, and stays as stored. No stored author an audiobook listing
  credits as translator is proposed for removal. No earlier match is lost.
  Translated ebooks still never match (#1878).

- **Clean rebuild required.** With Book matching set to "Same title and any
  author", a source record that lists only some of the book's authors, or all
  of them and others, now counts as the same book. One that leaves out one of
  the book's authors and names another still does not (#1355).
- **Clean rebuild required.** Covers has a Taste profile tab. Once you have
  chosen 25 covers, an OpenRouter vision model you pick in Settings → Reviewer
  writes rules about the covers you choose and pass over. The profile changes
  nothing yet. `review.cover_taste_build_daily_requests` (default 8) caps its
  requests a day (#1372).
- **Clean rebuild required.** Codex can write the taste profile too: choose it
  or an OpenRouter model in Settings → Reviewer › Taste profile (#1372).
- **Clean rebuild required.** You can edit, add and remove taste profile
  rules. Your rules stay as you wrote them through rebuilds, and rules you
  removed are not written again (#1372).
- Covers offers 25 guided picks while no taste profile exists, and explains
  itself on a first visit (#1372).
- **Clean rebuild required.** Mechanical Librarian can compare each work's
  covers with your taste profile, through Codex or an OpenRouter model.
  Nothing shows its answers yet. `review.cover_taste_judge_daily_requests`
  (default 5,000) caps its requests (#1372).
- To decide suggests cover switches from your taste profile under Switch
  suggested, Strong first, each with the rules behind it and Edit taste
  profile. Settings › Suggestions chooses the model, and Taste profile counts
  the suggestions you confirmed (#1372).
- **Clean rebuild required.** Taste profile can switch covers automatically
  once its check passes; until then Automatic only suggests switches. Switched
  names the profile version behind each switch. A cover you took over from
  Automatic offers Resume when the measured rules would fix a fault in it on a
  later check (#1372).
- Taste profile has Switching: Suggest only or Automatic. Choosing Automatic
  first shows up to 5 switches it would make, from at most 100 covers, to mark
  Looks right or Keep current. Switched filters by profile version. Setting
  Current covers to Never also sets Switching to Suggest only (#1372).
- **Clean rebuild required.** Choosing, putting back or automatically
  switching a cover over one Audiobookshelf already holds no longer fails
  before it writes. The write binds the current cover's exact bytes, even when
  they are not a readable image (#1853).
- **Clean rebuild required.** A replaced cover that is not a readable image can
  be put back, and reads "Image unavailable". A current cover that is not
  confirmed, or has no readable image, is suggested for replacement when it
  has a fault. One whose source names another book is held for you, and one
  Audiobookshelf did not return is kept until the next scan (#1362).
- Keeping a current cover Mechanical Librarian could not read is recorded, and
  like any kept cover it is never switched automatically (#1865).
- Covers lists a cover you chose but not yet written under All as Your choice,
  and its wording, thumbnails and counts match the book page (#1866).
- **Clean rebuild required.** A book Hardcover finds now offers its editions'
  covers in review. Only editions in the library's languages, with at least
  300 px on the short side, are fetched, so a library with no languages gets
  none. Audiobooks get the square covers of Hardcover's audio editions.
  Edition covers are never chosen automatically. An item fetches up to twelve
  provider covers, eight from Hardcover (#1778, #1380). A Hardcover connection
  whose covers are off fetches none.
- **Clean rebuild required.** Hardcover now finds a widely published ebook by
  its title and author instead of refusing it for having many editions. It
  matches the title whatever its capitals, searches with the EPUB's own authors
  when Audiobookshelf names none, and no longer repeats a search it has just
  sent (#1777).
- **Clean rebuild required.** A source lookup that failed inside Mechanical
  Librarian reads as **Failed in Mechanical Librarian** in Sources and, when
  nothing matched, in Library's Not matched lens, instead of "Could not be
  reached" or "Providers unavailable", and it is not retried. Inventaire no
  longer fails that way when it finds more than one work (#1498).
- **Clean rebuild required.** An ebook whose title carries its series name in
  brackets, such as "Title (Series Name)", now matches the work its providers
  call "Title" by the same authors, unless the brackets name a volume, part,
  collection, trilogy, guide or workbook, or end in a number. When an ebook's
  lookup at Open Library, Google Books, Inventaire or iTunes finds nothing, its
  report records which searches were sent. An ebook whose providers found only
  other works now reads "Found, but not this work" in Library's Not matched
  lens instead of "No provider matched", and its report says so for that
  source (#1499).
- An ebook is looked up only in Google Books, Hardcover, Inventaire, Open
  Library and iTunes Search. Audible, Audnexus and AudioSilo get no ebook
  request or retry and no longer appear in an ebook's lookups (#1486).
- **Clean rebuild required.** A title that only drops a leading "The", "A" or
  "An", a bracketed ISBN suffix on a title-matched work, and a packaged "A
  Novel" or "Stories" subtitle no longer reach you. A language spelled `en`,
  `eng` or, on an ebook, `en-GB` is respelled to its name, such as "English",
  automatically (#1496).
- **Clean rebuild required.** A Library of Congress control number in an
  EPUB's opening pages is no longer read as an ISBN, Hardcover author names
  that differ from the book's only by spacing, a `Family, Given` comma or word
  order are no longer offered as other authors, and Open Library titles or
  descriptions in another language or script than the work's are no longer
  offered as choices. Those values still keep a change from being automatic, so
  a field may still ask you to choose, with fewer options (#1497).
- **Clean rebuild required.** An EPUB whose cover declaration is malformed
  now records, as shadow evidence only, whether its own cover could be
  recovered from a legacy cover entry, a guide reference or a cover page. The
  cover stays absent, and nothing is chosen or shown from it yet. A declared
  cover the EPUB lists as encrypted is never read and shows as an unsupported
  image format (#1357, #1569).
- Closing the Attention queue right after opening it no longer moves focus to
  the closing queue or scrolls the page to it first (#1563).
- A browser change that may have been saved although its response failed is
  no longer reported as failed or refused: the page reloads the current state
  and asks you to check it before pressing again. A decision offers Try the
  same decision again, which cannot record it twice. A saved reviewer-access
  change now answers with its saved view (#1571).
- Closing the Attention queue with its toolbar toggle keeps focus on the
  toggle, as Close and Escape do (#1566).
- **Clean rebuild required.** Older Open Library covers, which Open Library
  serves from the Internet Archive, are now fetched and judged like any other
  cover instead of being reported unavailable (#1752). A "no cover" marker in
  an Open Library cover list no longer hides the record's real covers (#1753).
- The shared status and reason words read plainly and the same on every
  screen. Activity and History say Failed, Waiting to retry, Closed, Replaced
  and Stopped instead of "failed safely" and the like; comparison conditions
  say "sources" instead of "providers" and put the request to choose in its
  own sentence; source statuses, preview outcomes, evidence roles and reviewer
  errors drop internal words; and the policy preview gives each automatic
  refusal the same sentence the review case gives it (#1765).
- A tab left on the previous build now offers to reload, instead of a retry
  that cannot succeed, when description preferences, the current cover
  comparison, write permission readiness or saved settings fail to load or
  save, and focus moves to Reload, Try again or what loaded after every retry
  instead of falling to the page (#1742).
- Library's work list, work summary, preview and Attention queue read plainly.
  A failed book says what to do next, source rows drop internal words, empty
  sections no longer show, and a failed load says to try again or restart the
  service. An empty Library with no library connected links to Settings to add
  one. The Sources heading wraps on a phone with large text (#1765).
- The masthead's status notices, the newer-build notice and the page-failure
  states say what happened in plain words. The library connection notice names
  Audiobookshelf and what it refused, paused work is "Paused" rather than
  "Safely paused", waiting source lookups are "waiting" rather than
  "deferred", and a page that failed to load no longer shows the raw request
  error (#1765).
- The Library write notice says what writes wait on in one sentence ("Nothing
  is written until you give permission.") instead of repeating its button, and
  the write sentences shared with Activity use full stops rather than
  semicolons (#1765).
- The preparation detail in Library says each state once, in the masthead's
  words: a paused run reads "Preparation paused" whatever paused it, books
  show the same stage names as the masthead, and the paragraphs explaining how
  the stage counts work are left to the product page (#1765).
- **Clean rebuild required.** While its Cover evidence switch is on, iTunes is
  asked for an audiobook's cover again, one search per audiobook. It supplies
  nothing else about the audiobook. An iTunes failure never puts an audiobook
  under "Some lookups gave no usable answer" in Library. An audiobook that only
  iTunes found stays in the Not matched lens (#1779).
- **Derived regeneration required.** Audiobooks can get iTunes covers again.
  The store sends more listings than asked for, and nearly every answer was
  refused for its length. The listings whose title and authors match the
  audiobook are now picked out, at most five, and a listing's closing
  "(Unabridged)" is ignored. Ebooks are searched as before (#2640).
- The review case page says what happened in your words: history reads "You
  chose a proposed value." and "Automatic kept the current value." instead of
  "Owner selected…" and "Automatic policy…", entries no longer repeat their
  heading in a sentence, and Evidence and History drop "retained", "durable"
  and "observations". The notice that the app was updated now says "Reload",
  like every other reload button (#1765).
- The sign-in page has one heading, "Sign in to review your library", without
  the eyebrow, tagline and paragraph about write permission around it, and the
  forgotten-password steps say what to do in short sentences (#1765).
- Policy reads in your words. Each field has an option and a setting
  (Automatic, Ask me, Ignore or Not supported) instead of a "representation"
  and a "review mode"; the chapters lose their captions; the impact preview
  counts undecided works; lost answers say "No answer came back"; and
  "authoritative", "retained", "reconciled" and "safely" are gone (#1765).
- Activity reads in your words. The page is "Activity", without an
  introduction; writes are paused with "Pause writes"; a stopped change says
  the same word as its result; a policy change names each field, setting and
  option as Policy does; lost answers say "No answer came back"; and
  "authoritative server", "safely", "provider" and "owner" are gone (#1765).
- Retrying description advice while preparation is paused is now confirmed
  instead of reported as failed. The retry was already saved and runs at the
  first library scan after preparation resumes (#1784).
- Library's field decisions read plainly. Evidence, automatic statements,
  cover checks and decision failures drop internal words, a lost answer says
  what to check, the writing box says whether a change was written, and a
  cover comparison that could not be loaded names the button that tries again
  (#1765, #1791).
- Settings reads plainly. Field hints show the accepted range instead of a
  sentence about the field, the theme, reviewer and languages lines are
  shorter, a lost save says "No answer came back", and errors say what to
  enter instead of naming an internal identifier. "Settings → Reviewer" and
  "Settings → Audiobookshelf" in reviewer errors and the library connection
  notice are links to that section (#1765).
- Settings → Reviewer reads plainly. The cover reviewer and description
  adviser drop internal terms such as "contained reviewer profile", "work
  packet" and "engine", Codex profile and memory problems say what to fix, a
  lost answer says "No answer came back", and the Codex rows say no cost is
  shown because Codex uses your plan's allowance (#1765).
- Server messages read plainly. Two setup source descriptions drop "work
  identity" and "corroborate", the OpenRouter notes state the free-model limits
  and data use in short sentences, key and Open Library email errors say what
  to enter, a source that refuses access says what to check, and the wrong-address
  and missing-files pages say what to open or rebuild (#1765).
- Description work saved while preparation is paused now starts as soon as
  preparation resumes. Before, it waited for the next library poll, and a
  library whose last scan had failures was not polled at all. Resuming also
  retries that library's failed items (#1785).
- Description advice asked for during the first preparation, and a Current
  covers save, now start the scan of a library whose first scan has ended.
  Before, that library waited for the whole first preparation and the next
  poll, or for Retry when its first scan had failures (#1816).
- Library has a Covers view beside Works for going through every book's
  cover: To decide, Kept, Switched (automatic switches, with the cover before
  and now) and All, 50 books at a time. One tap records a choice and opens the
  next book, and a book whose covers changed is refused on its own. Keeping an
  automatic switch releases the replaced cover's copy (#1633).
- Tooling: a read-only workbench script lists Library links to the ebook
  series fields where only Hardcover names a series and it differs from yours,
  so you can label them in the qualification run (#1811).
- Tooling: two more read-only workbench scripts list Library links to fields
  you can label. One lists the fields each ADR-0092 relaxation would fill. The
  other lists empty description, genres and narrators fields that Hardcover or
  Open Library offers a value for. The admission-rule ledger's A6 analysis now
  counts your decisions on each relaxation's fields (#1876).
- Tooling: a read-only workbench script lists Library links to the
  descriptions where the adviser's text could be written automatically, and
  scores your decisions on them per adviser against your bar of a Wilson 95%
  lower limit of 0.90. ADR-0099 proposes using automatic description advice
  only once an adviser passes (#1886). It also reads an install whose
  settings come from `config.json`, given a copy of that file (#1898).
- **Clean rebuild required.** Nothing is taken from Audiobookshelf's own
  `metadata.json` or `metadata.abs`. A sidecar is set aside if its folder holds
  another audio or ebook file, or it lacks the audiobook's title and an author
  or narrator. Collection sidecars and CUE sheets naming other audio are too.
  One whose ASIN differs from the file's keeps only series and description.
  Sidecars that disagree drop that field (#1481).
- **Clean rebuild required.** An audiobook sidecar whose author differs only
  in how initials are written, such as "R.F." for "R. F.", is still set aside,
  and its report now gives that as the reason (#1780).
- **Clean rebuild required.** An audiobook sidecar file that starts with a
  byte-order mark is now also read without the mark. What that adds is recorded
  in the report and not used until a run measures how often such files occur
  and whether they agree with the audio file's tags (#1796).
- A paused field's reason is no longer repeated beside it as a comparison
  condition (#1802).
- **Clean rebuild required.** An automatic cover switch can be put back. While
  the replaced cover's copy is kept, Covers' Switched row and the book's
  comparison offer it as **Replaced cover**, and **Put back** writes it to
  Audiobookshelf through the same guarded write as any cover choice; the copy
  is released once that write is confirmed. If the cover was changed in
  Audiobookshelf first, the row says so and the copy stays. A switched work is
  prepared again at the next scan, which one write asks for, and Put back is
  offered once it is. A cover that could not be read, including one too large
  or not an image, reads **Image unavailable** instead of **No cover** in
  Covers and on the book page, and a rotated cover reports the size it is
  shown at (#1363).
- **Clean rebuild required.** Policy has a Book matching setting. Set wider
  than "Confirmed matches only", a cover from a source record with the book's
  title and author is labelled "Same title and author", and one whose author's
  initials are written differently, such as "R.F." for "R. F.", can be chosen.
  None is chosen automatically. The default changes nothing (#1355).
- A cover you cannot choose because a source says it belongs to a different
  book or edition, or names a different author or contributor, now reads
  "Contradicts this book" with that reason, instead of "Match not confirmed"
  or "Same book". The Other covers gallery now counts its covers instead of
  calling them all available (#1790).
- **Clean rebuild required.** With Book matching set wider than "Confirmed
  matches only", a field that needs you also offers values, such as a
  description or series, from source records with the book's title and author.
  None is chosen automatically. A work whose check against a new setting could
  not run says so in Library, with how to retry. Each report now keeps the
  records a title and author search found but did not match, so they can be
  offered (#1355, #1780).
- **Clean rebuild required.** Covers follow measured rules: a readable cover
  with no fault is kept without asking, and a cover with a fault (wrong shape,
  under 300 px, unreadable, a sharper copy, another language's edition) is
  suggested in Covers with that fault named. A larger copy of the same picture,
  such as the one in the book's EPUB, can replace a cover that is under 300 px
  or much smaller. Policy's new Current covers says when a cover may be replaced; the
  replace-if-larger cover option is gone. A configuration file must be
  rewritten as `config-v11` (#1363).
- With automatic description advice on, a description whose sources all
  repeat the current text is no longer replaced by the adviser's result,
  which you could not have chosen or reversed there. The result stays shown
  for reference, and the review API refuses choosing it directly too (#1892).
- A description whose sources all repeat the current text now offers the
  adviser's text and Keep current while description advice is shown for it.
  The field reads Optional and stays out of Attention, Keep current undoes
  your choice of the adviser's text, and Automatic may write it there too
  (#1905).
- Automatically apply ready description advice writes the text of whichever
  description adviser you chose, with any model, and can replace a description
  you have. If the switch is already on, writing starts as each book is next
  prepared. Some changes prepare every book with something to review, such as
  an upgrade that reads the library again or a new adviser. Turn the switch off
  first if you do not want that (#2229).
- **Derived regeneration required.** An ebook title that differs from its
  sources only in how it is written, or by series text the book keeps, a
  sales line or an ending such as "A Novel", is now kept or tidied without
  asking. A title naming an edition still asks. Authors written differently,
  such as `Last, First`, no longer ask, nor does a cover over such a title.
  A "Copyright" or "Contents" heading is never read as the title (#2250).
- **Derived regeneration required.** More titles, authors and narrators that
  differ only in how they are written are now settled without asking. A
  source that lists one book twice no longer counts as naming two books.
  Authors are compared person by person, in any order, and a surname-first
  name can be turned round on the book's own ISBN record alone. When two
  sources agree on a title, a longer form that only the book states no
  longer keeps the title asking. A narrator tag that joins the names into
  one line counts as the same list (#2901).
- **Derived regeneration required.** An empty ebook ISBN can now come from the
  file. It is taken when a source record for the same book states it too. It is
  also taken when the file's package details and copyright page both state it.
  Automatic writes none of these until you have checked a private sample of
  about 40 and a qualification record is added. Until then the field needs you
  and says why (#2253).
- **Derived regeneration required.** A current ISBN or ASIN that is not a
  valid one now shows as it is stored, and a valid one a source states is
  offered in its place. Automatic makes no such replacement until a sample is
  checked, and says why. Thirteen digits that do not start 978 or 979 no longer
  count as an ISBN, in Find this book too (#2429, #2452).
- **Derived regeneration required.** A rights notice above an ISBN at the back
  of a book, such as "by any means, electronic, mechanical, photocopying",
  no longer names a format, so it no longer stops the file's ISBN being
  taken. A format named elsewhere on the ISBN's line or the line before,
  such as "Hardcover" or "Electronic edition ISBN", still does. Automatic
  still writes none of these until your sample is checked (#2525).
- **Derived regeneration required.** Four kinds of field no longer ask you and
  stay choosable on the work's page: an empty ebook ISBN with two or more
  editions offered, an audiobook ASIN a source confirms (also under Ask me),
  an audiobook's existing publication date, and an empty subtitle only one
  source offers. A value only one source suggests no longer asks while
  Automatic is on either (#2252).
- **Derived regeneration required.** Automatic fills an empty series,
  description or genre list when one source record proves the value is about
  this book and none describes another work. A record that agrees but proves
  nothing no longer stops the fill. Empty genres now need a proving record,
  except an audiobook's genres that hold only format words. Four cases are
  left to you: one book's place in a series for a title naming more than one
  book, a sample or part of a book, a translation or adaptation, and a series
  named after an author. A record the book's own ISBN or ASIN lookup found is
  not taken for another book, "Part 2" at position 2 of a series is not a
  part, and a translation in the book's own language fills
  (#1311). A record the book's own ISBN lookup found also proves an ebook
  whose title adds only a decoration such as a series in brackets,
  "A Novel" or a blurb after a colon, when the authors are the same people
  (#2900). Initials with or without full stops are one name, and a library
  title such as "Culture Book 8" agrees with a record that names that series
  and position.

## 0.30.0 — Audiobook matching and editions (in progress)

- **Derived regeneration required.** An audiobook whose author in
  Audiobookshelf ends in a producer credit such as " - Graphic Audio", or whose
  genre is Radio Drama, Audio Drama or Hörspiel, counts as a dramatisation.
  Matching compares the author without the credit and never pairs a
  dramatisation with a recording listed as unabridged or abridged, or the
  reverse (#1880).

- Find this book says a linked or withheld recording is a different version of
  this audiobook, where it said abridged for every kind of version (#1880).

- **Clean rebuild required.** When an audiobook's recording was matched by a
  title other than its own, the book's page now says how: by this folder's
  name, the title tag in its audio file, the title of the EPUB in its folder,
  that EPUB's title and author, or the EPUB's ISBN, whose book Hardcover lists
  the recording as an audio edition of. It quotes what was searched and notes
  that the running time closely matches. The note appears on the Evidence
  page, in Recorded evidence and in Library's Whole-work context. In Sources,
  the EPUB's ISBN lookup now reads "ISBN lookup (EPUB in this folder)". The
  Library and case-evidence responses move to `review-library-v5` and
  `review-case-evidence-v5`, whose sources flag that lookup (#1723).

- **Clean rebuild required.** When an audiobook's folder also holds an EPUB,
  that EPUB now helps find and confirm the book. Its ISBN asks Hardcover for the
  book and the audiobook editions Hardcover lists for it. An Audible product
  that is one of those editions can then match even when its title differs
  from your folder's, as long as its running time agrees with your recording
  and its narrators don't contradict yours. The EPUB's title is also searched
  before the folder name and the title tag, and when the audiobook has no title or
  author, the EPUB's title and author are searched instead. The EPUB's own
  details are never offered as the audiobook's (#1468).

- **Clean rebuild required.** A value that only one source suggests, with
  nothing else to confirm it, such as a different publisher or title from one
  catalogue, no longer asks you. The book's page says only one source suggests
  it, and you can still choose it there. A field set to Ask me still asks
  (#1310).

- **Clean rebuild required.** When your setting for descriptions or genres
  only fills empty fields (including Visible Google text), a book that already
  has a usable description or genre list keeps it without asking you; you can
  still choose a proposed value on the book's page. A placeholder, cut-off or
  marked-up description, or a genre list that only names the format, such as
  "Audiobook", still asks, and so does a field set to Ask me. With tags turned
  off, no tags choice asks you (#1310).
- With tags turned off, a book with no tags that a source offers tags for now
  says tags are off and left as they are, instead of "There is nothing to
  decide for this field", and you can still choose the proposed tags on its
  page (#1661).
- **Clean rebuild required.** A readable current cover is kept without asking,
  even when a better cover is recommended or an earlier cover choice went
  stale. Other sources' covers stay choosable on the work's page, which offers
  to prepare a comparison when none is current (#1310).
- **Clean rebuild required.** The image now runs Python 3.15, and Python 3.13
  to 3.15 are supported. Python 3.15's newer Unicode data means an existing
  application database is refused at startup until it is rebuilt (#1639).
- **Clean rebuild required.** When Audible cannot match an audiobook but its
  book is matched exactly, you can also choose the book's first publication
  date from Hardcover, a cover for an empty or tiny one, and, for an empty
  narrator field, the narrators of a Hardcover audio edition Audible cannot
  confirm. Each is your choice; nothing changes automatically. Such a cover
  reads "Same book · recording not confirmed" (#1642).
- Tooling: a read-only workbench script measures, per field and provider, how
  often Hardcover's and Open Library's exact book matches agree with admitted
  recordings and owner decisions, the evidence for letting the work route fill
  empty fields without asking (#1642).
- Tooling: the cold-start report also reads an install whose settings are
  saved in the app, given a copy of its `review-bootstrap.json`, and a new
  read-only workbench script runs the cold-start report, the work-route
  measurement and the Hardcover series sample over one folder of copies,
  saving each result in a new owner-only folder (#1875).
- Tooling: the cold-start report counts one automatic decision per field of a
  work, the latest policy's, and gives the number earlier policies left
  separately. Until now a policy change made it count both. Its format is now
  `cold-start-report-v11` (#2342).
- Tooling: a read-only probe signs in to a running install and measures how fast
  its pages answer, cold and warm. It can send nothing but reads, the sign-in
  and the sign-out. See
  [settled-library report](docs/operations/settled-library-report.md) (#2341).
- **Clean rebuild required.** An audiobook asks AudioSilo only when neither
  Audible nor Audnexus has already matched its recording by running time;
  otherwise Sources shows AudioSilo as **Not needed**. Open Library gets one
  search per audiobook instead of several. Fewer lookups are sent and no match
  is lost. An Audnexus answer that a recording isn't sold in one region is
  recorded in the report's diagnostics as a region miss rather than an unknown
  failure (#1309).
- **Clean rebuild required.** Hardcover's audio editions are read for every
  matched audiobook work and compared with the file. The report records when
  an edition with a different narrator matches the file and the Audible match
  does not. A Hardcover edition never counts as a second source (#962).
- When Hardcover's audio editions say the Audible match is the wrong recording,
  or Audible found no recording, the editions' ASINs are looked up on Audnexus
  and AudioSilo. A product that matches the work and the file's running time
  is offered in review like any Audible match: its ASIN, narrators and the
  other details it states. Hardcover itself fills nothing (#962).

- **Clean rebuild required.** A placeholder or cut-off audiobook synopsis is
  filled under the default option (a cut-off one only by its own full text),
  and an "About the book" header line no longer counts as a difference.
  Marketing lines are never chosen as subtitles, and genres or synopses from a
  store in another language wait for your choice (#1317).
- **Clean rebuild required.** A subtitle that only repeats the series, such as
  "A <Series> Novel" or "<Series>, Book 3", is never written for you and stays
  your choice. A title cleanup that would drop such a label after an underscore
  ("Title_ A <Series> Novel") now asks you first (#1616).
- **Clean rebuild required.** Every language is written as one display name,
  such as "English"; a current `en` or `eng` is offered for review, never
  rewritten. The `preserve` language option is gone (#1314).
- **Clean rebuild required.** An Audiobookshelf item holding audio and an EPUB
  is prepared as an audiobook, with the EPUB's details kept only as supporting
  evidence. The audio filter lists only items that hold audio (#1319).
- **Clean rebuild required.** A library can declare its languages
  (`languages`); Audible searches those stores first, and an edition whose
  language or cut contradicts the recording is not matched (#1315).
- **Clean rebuild required.** An audiobook with no admitted recording is
  searched again weekly; its open review case changes only when the new search
  admits a recording (#1451).
- **Clean rebuild required.** An audiobook whose Audible title differs in shape
  (joined subtitle, leading number, series-position title) matches when runtime
  and narrator or series number agree and nothing contradicts it (#1307).
- **Clean rebuild required.** A matched audiobook edition is looked up directly
  on the next preparation, so it is not lost to a sibling edition; one
  recording's regional ASINs offer one choice (#1316).
- **Clean rebuild required.** AudioSilo answers listing many regions keep the
  queried ASIN's entry instead of failing, and an AudioSilo lookup miss is no
  longer a failed request (#1308).
- Setup lists iTunes with the book and ebook providers and suggests it only for
  libraries with ebooks (#1458).
- Settings edits a store-managed library's languages: add by name, reorder,
  remove, first preferred. A file-managed deployment shows its list (#1466).
- At 200% text, Settings' language picker shows its whole label and the save
  tray scrolls with the page once taller than a third of the window; setup's
  step list, the masthead's background-work popover and Activity's pager
  controls stay in view and full size (#1491, #1503).
- When setup's step list is too narrow to hold a step's name beside its Change
  button, as it is beside the steps with 200% text, the button moves under the
  name, so words such as "Audiobookshelf" stay whole (#1508).
- An audiobook whose own ASIN (in a tag, a sidecar or a bracketed file or
  folder name) names a recording that doesn't match is also searched on Audible
  by title and author, so it can still match its real recording. An audiobook
  whose own ASIN matches sends no extra request. A tagged or bracketed value
  with no digit, such as `[UNABRIDGED]`, is no longer read as an ASIN (#1879).

## 0.29.3 — Review fixes and hygiene (in progress)

- **Derived regeneration required.** Automatically apply ready description
  advice now writes the adviser's text only where your policy sets Description
  to Automatic, the default. Before, it also wrote under Ask me, where you can
  still choose the text in Library. Resume automatic handling is offered for
  a description only with the switch on and Description set to Automatic. A
  description decided under Ask me and not yet written is asked in Attention
  again. One already written is not touched (#2354).
- The upgrade notice now counts a question to the reviewer once, when it is
  sent, even when its answer is then set aside. A question never sent, such
  as one stopped by a failed key or model check, is no longer counted. Your
  Retry and Try again are still not counted, nor is a kept answer. No
  choice, write or kept answer changes (#2189).
- **Derived regeneration required.** The upgrade notice now counts a
  description question the app asks the reviewer again by itself, after a
  pause for credit or a daily limit ends. These were sent but left out; covers
  asked again this way were already counted. Only your Retry and Try again
  stay uncounted. The container rebuilds its derived data by itself when it
  starts. No question, answer, choice or write changes (#2833).
- **Ledger migration.** Cover comparisons and description suggestions each
  have a daily limit, `review.cover_observation_daily_requests` and
  `review.description_rewrite_daily_requests`, 5,000 by default. At a limit
  nothing more is asked until UTC midnight, books are prepared without that
  advice, and Activity and Settings → Reviewer say so. After midnight each
  question left out is asked once more (#2773).
- **Ledger migration.** Write permission now belongs to the Audiobookshelf
  library ID it was given for. If Settings names a different ID for a
  library, on the same server or another, nothing is written there until you
  give permission again, and Activity says why. A new server address with
  the same library ID keeps permission, and so does this upgrade (#2418).
- **Ledger migration.** A scan of 1,000 unchanged works sends Audiobookshelf
  12 requests instead of 1,012. It reads a work's details again only when the
  work is new or its row in the library list changed. Every work is still read
  at least once a day, and on the first scan after a start or a settings save.
  Scans run every 5 minutes by default, not 15. The start converts your stored
  settings and keeps a saved interval, such as 900 seconds. It moves the old
  catalogue database aside and starts a new one (#2373).
- **Derived regeneration required.** A reviewer service out of credit or at
  its spending limit is paused: books are prepared without its advice, and
  Activity and Settings → Reviewer say so, with Check again. While a cover
  comparison waits, one question is tried 1, 2, 4, 8 and 16 hours on, then
  daily. Once the service answers, the covers and descriptions it left are
  asked again. Any other refusal reads "refused the request" (#2279).
- Tooling: a read-only workbench script says whether a copied install has
  finished its work and whether anything waits for you. It also counts, per
  library and medium, the questions asked per 100 books, the automatic
  decisions by what they did, the abstentions, the extraction failures and how
  each provider's lookups ended. Rebuild checks saves it as
  `settled-library-report.json` (#2340). It also counts as still to run a work
  that a written cover or a new book link marked to be prepared again, and a
  chosen cover the scheduler is about to retire (#2665). An item with no file,
  one that could not be read or was too large, an audiobook of too many files
  and a chosen cover in a library you have not let it write covers to now
  count as waiting for you, so the install can still read as finished while
  any of them is listed (#2913).
- EPUB files up to the documented 256 MiB limit for one archive
  (`source_archive_bytes`) are now read. Before, a file larger than about
  100 MB was refused with "The file is too complex for Mechanical Librarian
  to read.", and its embedded cover was reported as an invalid declaration.
  Reading a very large EPUB now uses up to about 300 MB of memory while it
  is read. No rebuild or setting change is needed (#2572).
- Import identifiers in Settings, Libraries now works when the workspace is
  opened over plain HTTP at a network address. There, in every browser,
  Preview always ended with "This page couldn't be shown. Try again." The
  preview, the link and withdrawing an import now work. HTTPS and localhost
  were not affected (#2589).
- In Safari, choosing another field of the open work no longer moves the
  page up. It moved about 300 px on a phone, so the field tabs and the
  choices jumped away. The page now stays where it was, as it does in Chrome
  and Firefox (#2590).
- Three layouts in Safari now match Chrome and Firefox. Cover cards in a
  cover comparison are level at 1025 px and wider, where they had uneven
  heights with empty space above Evidence. The "Switching by taste" link in
  Policy, Curation is its normal height, where it was about 200 px tall.
  Activity's Details button fits its row at 761 to about 829 px wide, where
  it was cut off at the card's edge (#2591).
- In Safari, a page now opens after one of its files fails to download once,
  for example while the container restarts behind a reverse proxy. The
  automatic reload never asked for that file again, and the page said
  "Reloading did not help. Check that the Mechanical Librarian service is
  running, then reload." The reload now asks for the page's files afresh.
  Pages load as fast as before (#2596).
- In Firefox and Safari, moving keyboard focus to a control that sits behind
  the floating bar for unsaved changes now scrolls the control clear of it.
  The control used to stay partly covered, as with "Save cover settings" and
  the Audiobook operations choices on Policy, Curation. Chrome already did
  this and is unchanged (#2672).
- In Safari, a cover choice grows with its cover when a phone is turned or the
  window is widened. The cover was drawn over its details and the Evidence
  button until the page was opened again. The "Switching by taste" row in
  Policy, Curation no longer has empty space under its link (#2727).
- A change that ends in an unexpected error is always undone and lets go of
  the database. Before, some of them could leave it held until a restart, and
  a change reported as saved after that could be lost (#2538, #2594).
- A power cut no longer undoes the last step you saved. The database kept its
  undo file until the disk had recorded the removal, up to a few seconds
  later, so an answer, a pause or a setup step the page had confirmed could be
  gone after the restart, and a change that had reached Audiobookshelf could
  read "Prepared change closed" in Activity. Each save now waits for that
  record too (#2587).
- A service killed in the moment after Start preparation is saved, before its
  first scan is recorded, now shows the first preparation's progress when it
  starts again. It prepared every book before too, but showed none of it
  until the run ended (#2588).
- An answer you replace within a moment of saving it is no longer written to
  Audiobookshelf. Before, if you changed an answer while Mechanical Librarian
  was checking that field before writing it, the earlier answer could still be
  written. An automatic write you answer over in that moment is dropped too,
  so Activity no longer counts it as retrying (#2663, #2664).
- A language that Audiobookshelf holds as a code or another spelling, such as
  "eng", "english" or "EN", is now rewritten as Automatic decides it, for
  example "English", on ebooks and audiobooks, as the policy says. "en-GB" is
  rewritten on ebooks; on an audiobook a regional spelling still waits for
  you. A language already spelled exactly as decided is not written (#2714).
- Text boxes on the sign-in and setup pages have the darker edge the
  workspace's text boxes already have, so their outline is clear in both
  themes. Hint text in search boxes and fields, such as "Search works...", is
  darker in light and lighter in dark, where it was hard to read. A work's
  More menu now stays on screen: with large text on a phone, and on a work
  that has no Find this book, it ran off the left edge and History could not
  be read (#2353).
- The stylesheet follows the design page again in four places. The text boxes
  for your own value, Find this book, Settings and the Activity page number
  stand on the same bright ground as the search boxes. An open dropdown list
  and the Attention drawer cast the standard soft shadow, which in the dark
  theme replaces a pale glow. A cover's key number and the dot beside the
  preparation summary no longer cast a shadow of their own (#2431).
- An EPUB that fails the same way on every scan no longer ends as "internal
  failure", which tells the owner to scan again. One whose compressed
  opening document is corrupt is read without evidence from that document
  ("no applicable evidence"), and one whose archive has a file name holding
  a control or text-direction character is refused as a malformed package
  ("parser refused"). Folder entries are not affected (#2439).
- A book whose reading helper the machine stopped, for example for lack of
  memory, or that ran out of time on a busy machine, is no longer reported as
  "The file is too complex for Mechanical Librarian to read." with the advice
  to replace the file. It now reads "Preparation stopped before the review
  was ready." and says to scan the library again (#2573).
- **Derived regeneration required.** An audiobook in more than one file whose
  files cannot be read within ten minutes now says "Audiobook took too long to
  read", and asks you to check their storage and how busy the machine is. It
  used to say the audiobook had too many files, audio or tag text (#2597).
- [Deployment](docs/operations/deployment.md#resource-limits) now gives the
  least machine: 1 GiB of memory and half a processor core, with 2 GiB and one
  core recommended. It also gives the storage speed an audiobook in more than
  one file needs (#2597).
- An open page now shows that a book's preparation ended with its report, as
  when no source matched it, even if the read that follows the save fails.
  Before, the page showed the old state until the next Library update or
  until its tab was shown again. When the save itself fails, the page is not
  told the preparation ended (#2349).
- **Derived regeneration required.** Four kinds of book content are handled
  instead of ending the book as "internal failure" or "unknown": a
  contributor keeps every role, up to all ten, joined with "+" and shown on
  the report page; a series position
  thousands of digits long is reported as oversized and withheld; text that
  looks like the product's own withheld-text marker is withheld like other
  unsafe text, in the opening and back pages; and a package identifier
  in non-ASCII digits, such as fullwidth or superscript ones, is never read
  as a valid ISBN, with a labelled one kept as an invalid ISBN (#2439).
- **Derived regeneration required.** An EPUB whose title or subtitle holds an
  invisible formatting character no longer ends as "internal failure",
  "unknown" or "unreadable media", and an audiobook's companion EPUB with such
  a title is no longer skipped, so its facts now arrive and existing reports
  are rebuilt. A soft hyphen is dropped; any other invisible character that is
  not a spelling mark leaves the title out (#2522).
- **Derived regeneration required.** A book whose title, author, narrator,
  genre or series name holds an invisible spelling mark (a soft hyphen, a
  Persian or Indic joiner, a Hebrew or Arabic direction mark) is now listed and
  prepared. The name is kept as spelled, matched and searched without the mark,
  and shown so it cannot rearrange nearby text. EPUB titles keep these marks,
  bar the soft hyphen. Other invisible characters are refused (#2554, #2581).
- A list of authors or narrators that holds a name with an invisible spelling
  mark, such as the joiner in a Persian name, can now be changed: a name the
  field already lists is taken as spelled, and earlier names with such a mark
  are offered under "Use previous names". Two names that differ only by a mark
  count as one. A mark in a name you type or change is still refused (#2802).
- Policy and Settings use plainer names. Sixteen Policy options are renamed,
  for example `Main series` and `Keep names as written`, and Activity shows
  the same names. You check an API key and test a model. Messages say
  `Restart Mechanical Librarian`, and when Automatic stops itself, that is a
  hold you release (#2426).
- Activity says what it does in plainer words. Writes are on or off, and you
  give write permission. A change is written, not applied, and ends `Written
  and checked`. The list is headed `Events`, a write plan has steps, and what
  is waiting reads `On hold` (#2425).
- Library and the review screens now use one set of words. A work that waits
  on you reads `Needs you`, and one with nothing left reads `Settled`. You
  make a choice, not a decision. A work is an entry in your library, and a
  book is the published book it is matched to. Messages spell out `cannot`
  and `could not` (#2424).
- When a source could not answer as a book was searched again, Automatic could
  write a field that source disagreed on, and questions you had answered were
  asked again. This happened if another source had already failed at the
  earlier search. Such a search now changes nothing and is tried again within
  the week (#2357).
- The protection for a source that could not answer covered only the scheduled
  search of a finished book. Other readings of the same file under the same
  book link, such as after an upgrade, after you edit a title or author in the
  library, or after a refresh you request, could still decide the book afresh
  without that source. Any such reading now keeps the earlier report, decides
  and asks nothing new, and is tried again within the week (#2713).
- **Ledger migration.** Automatic no longer writes over a value you changed by
  hand in Audiobookshelf after Mechanical Librarian wrote it or found it
  already right. Automatic decides nothing for that field until you answer, and
  the field is asked with the Audiobookshelf value as current. Your answer then
  holds it like any other until Resume automatic handling. A change by another
  tool counts the same, and covers are unchanged (#2367).
- **Derived regeneration required.** A field asked because its value was
  changed in Audiobookshelf is listed in Attention. Its question says
  `This value was changed in Audiobookshelf, so it is left to you.` (#2367).
- A start on a database whose records were changed by hand or by another
  tool no longer stops with a traceback. It says the records do not match
  this build and nothing was changed, as `regenerate-derived` does. A start
  that cannot read `/data/config.json`, or store mode's setup settings at
  `/run/secrets/review-bootstrap.json`, also stops with one line (#2379).
- `policy-preview`, `cover-review`, `review-activity` and `provider-recovery`
  read their settings only from the `--config` file. Without that file, as
  on a store-mode install, each now says it needs a configuration file,
  names the path, says it runs only in file mode, and exits 3. They printed
  "Review server failed safely." and exited 1 (#2386).
- **Derived regeneration required.** The audiobook and EPUB readers now finish
  or refuse an unusual file within their limits. Such a file ends with its own
  outcome, for example too large to read, and the rest of the book still reads.
  A chapter whose long title is shortened is kept, not dropped. Some audiobook
  files that could not be read before now are. Cover readers' answers are
  checked and bounded. A JPEG or PNG cover up to the stated limit of 4096 by
  4096 pixels is now read, not refused as unreadable. A WebP cover is read up
  to about 10 million pixels, such as 3100 by 3100; a larger one is still not
  read and is now reported as too large, not unreadable (#2406).
- In Covers, Switched's Show menu now narrows the whole list, not only the page
  on screen, and lists every taste profile version and fault in the tab
  (#2383).
- Covers offers the 25 picks only once enough works have two different covers
  to finish them. Until then Taste profile says how many works are needed and
  To decide shows no entry (#2384).
- Automatically apply ready description advice no longer writes adviser text
  with nothing visible in it, which could leave a description blank. You can
  still choose that text yourself (#2347).
- A description holding a character code that Mechanical Librarian cannot turn
  into a character no longer stops the reading. A book whose description advice
  holds one now opens. That advice shows as text that can't be read safely and
  cannot be chosen. A source description holding one is recorded as unusable,
  and the rest of that source's answer is still read (#2491).
- `regenerate-derived` stops with nothing changed when the database's
  reviewer access record is one the server would refuse, instead of
  regenerating a database that then cannot be opened (#2415).
- An upgrade of a large database stopped while its commit was finishing could
  leave a database every later start refused, asking you to restore a backup.
  The next start now rolls the interrupted upgrade back and runs it again
  (#2519).
- A first start stopped while it created its databases no longer leaves a
  `/data` volume that every later start refuses. The application database is
  made under another name and moved into place only when complete, the next
  start removes what a stopped one left, and a session database left empty is
  made again. An application database an earlier build left half made is
  still refused, and its volume must be emptied (#2552).
- Stopping the container while **Start preparation** is being saved no longer
  leaves a volume that every later start refuses. Setup resumes with every
  answer kept, and you press Start preparation again. A volume an earlier
  build left this way resumes too (#2565).
- When only the last step of an upgrade's commit fails, the upgrade reports
  what the database keeps: rolled back and unchanged, or saved and not
  finished closing, as a saved run is (#2415).
- A cover you chose that is not yet written is checked when its work is
  read again and covers are compared. Some readings compare no covers,
  for example when the work is kept unchanged because it was written to
  recently. After such a reading Covers still showed Your choice, though
  nothing had checked it, nothing was written and you were not asked. Covers
  now does not show it as your choice while the work's current reading
  compares no covers. The choice is kept, and the next reading that offers
  covers checks it. A work read again while a source was still answering
  also had its cover compared before that source finished, and that
  comparison does not check your choice. If the source's retry then failed,
  no new reading came, and Covers kept showing Your choice until you pressed
  Try again on the cover. A source waiting for its next retry is not
  answering. The first library scan that finds no source answering for
  that work now compares its cover once more, which keeps your choice or
  asks again. It does this once, not at every scan (#2268).
- Adding a library in Settings while preparation is paused no longer stops
  preparation or, on an install that has prepared before, leaves the app
  reporting its database as unavailable or incompatible at the next start.
  The added library now waits until preparation is resumed (#2471).
- Settings no longer saves an Audiobookshelf endpoint that has no `http://`
  or `https://`, or names no host, such as `192.168.1.10:13378` or `http://`.
  Nothing is saved, and the field says what an endpoint needs, with an example.
  Before, the first was answered as settings being unavailable, and `http://`
  alone was saved. An endpoint saved before this check does not block saving
  other settings (#2576).
- A cover you chose that is not yet written was kept when its work was read
  again and the same picture was offered, even if the cover in Audiobookshelf
  had changed since, for example because you uploaded another there. Its
  write then replaced the newer cover. The choice is now kept only while
  Audiobookshelf still holds the cover you chose it over. Otherwise the cover
  is asked again, in Attention and under To decide in Covers, with your
  earlier choice, and nothing is written over the newer cover. After a
  `regenerate-derived` run the app can tell a changed cover only by its file,
  so a new picture saved under the same file name is still kept, which #2333
  tracks (#2332).
- A change Automatic decided from an earlier reading of a work is no longer
  written once the work has been read again. It waits until preparation
  finishes with the new reading, and Automatic then decides the field from
  that. Before, it could still be written in between, or for as long as a
  failed preparation was not tried again (#2325).
- A provider retry that got an answer is no longer recorded as a failure,
  given up for good, because the other preparation lane was busy, a rescan was
  still finding the library's items, or the service was stopping. Recovery
  waits for that lane, or keeps the item and finishes it later without asking
  the provider again (#2301).
- A provider retry that got an answer is kept, and finished without asking
  again, while the Audiobookshelf connection is paused (#2336). One whose work
  changed while its answer was being saved ends as out of date, not as a
  failure (#2316). A Not matched work no longer says it will be checked again
  once its retries are given up (#2343).
- A write stopped because the Audiobookshelf account lacked permission for a
  field goes ahead within about ten minutes of the permission being given. One
  that has stopped trying goes ahead at once on Try again. Before, either
  waited for the field's next change (#2454).
- The support bundle keeps its preparation failures however many other
  problems are listed. Before, a long list could leave them out (#2540).
- When the database cannot be read, the support preview and export say the
  bundle is unavailable instead of failing with a server error (#2542).
- iTunes Search and Hardcover are now paced inside their published limits:
  iTunes starts at most one search every 3 seconds, and Hardcover requests
  are spaced by the fields each one holds, counted against its 60 a minute.
  An empty 403 from iTunes is Apple's rate limit, so the lookup now waits
  and retries instead of stopping. An iTunes lookup that stopped this way
  before the upgrade stays stopped: press **Retry now** once (#2300).
- An automatic cover replacement keeps the original only while there is room
  for it. A restore point's list names only the originals its copy can still
  put back, and a released original it holds takes no room. Put back reaches
  the newest 1,000 automatic switches whose originals fit in 1.5 GiB. A
  removal that failed three times is tried again once a day (#1418).
- Removing a cover recovery file (the private copy kept while a cover
  write is checked) is now tried again once a day too after it fails
  three times. Signed-in status lists every cleanup waiting for its
  daily retry as automatic recovery, cause `cleanup_retry`, with a
  count. `/health/owner` does not count it and Activity does not show
  it. A restart does not try it sooner (#2211).
- A screen reader now hears a Library row's library and format, such as
  "Household ebooks · Ebook (EPUB)", in the row's name, and its link label,
  such as "Linked, preparing", as its description. The Activity filters are
  announced as the group "Filter activity by type", and an open Evidence
  control is named "Hide evidence for …" to match what it shows. Nothing on
  screen changes (#2337).
- A cover comparison that asked no reviewer (no AI model is connected, or the
  cover is an audiobook's) now reads "Manual cover comparison" in plain text,
  not "Visual review is unavailable." in a shaded box, and Activity no longer
  lists "Cover advice unavailable" for it. A reviewer that could not answer
  still shows the warning. An audiobook's cover no longer offers
  "Retry visual review": audiobook covers are never reviewed visually (#2320).
- A question whose sources disagree no longer also says "No value was chosen
  for you, and no more specific reason is known." The field's note "The
  sources disagree. Choose the value yourself" says it once. A current value
  that no source confirms now gives its reason: "No source confirms the
  current value, so changing it is left to you." (#2321).
- Pressing Tab just after typing a Library search now keeps focus on the
  control you moved to. Library used to move focus to its header when the
  search was applied, about 150 ms later, so your next key went there
  instead. The same holds after Clear search, in Library or the Attention
  queue, and after closing Attention with its toggle. Opening Attention
  still moves focus to the queue's heading (#2287).
- Resuming preparation now reads every work whose book link changed while
  preparation was paused: a work you linked, a link you changed or withdrew,
  and links from an imported identifiers file. Such a work waited, with no
  new options to choose, until the next library scan (#2259).
- **Derived regeneration required.** Series no longer needs your choice again
  when a source lists a work's current series, with the same numbers, in
  another order. The current order is kept and a reorder is never offered. A
  series that Audible, Audnexus or AudioSilo lists with a blank number now
  counts, with its number missing, and that source's other series count too.
  Works asked again because of the order settle by themselves (#2364).
- **Derived regeneration required.** One volume's cover is no longer suggested
  for an omnibus or used to fill or replace its cover. A work is an omnibus
  when its title says so, as in "omnibus", "trilogy", "box set" or
  "Books 1-3", unless the title names one volume, such as "Book 2", or its
  series gives one position. A cover is one volume's when every source that
  titles it gives a title with no such word, or one that names one volume,
  such as "The Example Trilogy, Book 1". You can still choose it (#2385).
- **Derived regeneration required.** When a current cover's only fault is a
  short side under 300 px, Mechanical Librarian now suggests a copy of the
  same picture of at least 300 px before any different picture. Until now, it
  suggested the cover it ranked first, which could be a different picture.
  This changes suggestions only: no release yet replaces such a cover without
  your choice (#2381).
- An EPUB whose ZIP directory can be read two ways is now refused as
  malformed before any member is read, instead of being read inconsistently
  or ending as an internal failure. That covers an archive with a second
  directory record that its end record does not ask for, and a member listed
  under two different names. Ordinary and ZIP64 archives read as before
  (#2403).
- A choice of yours that is waiting to be written still shows as your choice
  in Library after its work is prepared again. While writes were paused, a
  field showed only its current value, and a cover said no value was chosen
  for you. Nothing was lost, and both were written once writes resumed
  (#2264).
- **Derived regeneration required.** A language of `und`, in any letter case,
  means the language is not known, and counts as an empty field. When a work's
  file states no language, the field is now filled once at least two
  independent sources name one language and nothing names another. An ebook
  marked `UND` whose sources say English is written as "English" without
  asking you. One source alone still asks, and so does any disagreement, such
  as a Dutch tag against English sources. An audiobook's regional tag such as
  `en-GB` still asks (#2251).
- Setup's AI advice step no longer shows an empty key box after a key is
  saved. It leads with the result, for example
  `Anthropic key saved. All four tasks use Claude Sonnet.`, then Replace key,
  which opens the key box. Keep current key closes it again (#2142).
- Pressing Enter in the key box of setup's AI advice step now checks the key,
  as Check key does (#2142).
- A value you accepted is now written while automatic decisions are paused or
  suspended, even when an automatic write was already queued. That write used
  to be tried first and refused, and nothing behind it went out. It now waits
  until Automatic is resumed or recovered, holds no other write back, and is
  not counted among the writes Activity shows as ready (#2338).
- When a source answers a request by asking to wait longer than a minute,
  that request now stops instead of retrying within seconds. Recovery waits
  as long as the source asked, up to a day, before it tries that source again;
  a retry already scheduled keeps its time. Other lookups still go to the
  source at its usual pace (#2432).
- Once Google Books or Hardcover says its daily quota is spent, no more
  lookups are sent to it until the quota renews. Before, preparation sent at
  least one for every later book, or one every 100 seconds to Google Books,
  and each was refused. Those lookups now wait for the reset. A restart or a
  settings save asks the source again (#2652, #2662).
- An item whose tag, genre, narrator or series name in Audiobookshelf holds an
  invisible character, such as the joiner inside some emoji or a soft hyphen,
  now gets its proposals. Before, it got none. The character is ignored only
  when values are compared, so a source value that differs by nothing else
  counts as the same, and the value is still stored and written unchanged
  (#2359).
- **Derived regeneration required.** A new cover reviewer model or service
  compares covers again, as Activity shows; other reviewer saves compare no
  cover whose answer was given. A failed cover answer is asked again after a
  reviewer save, at Scan now, or by itself 1, 2, 4, 8 and 16 hours on. Kept
  or left covers stay decided; an unwritten choice stays if its picture is
  offered again, but a larger copy or Put back is asked again (#2289).
- **Derived regeneration required.** When a Book matching change copies a
  failed cover answer into a new comparison, the wait before its next try is
  counted from the original failure and no longer starts again. After Scan
  now or Retry, a cover reviewer that cannot be reached or that fails is
  tried once, then only 1, 2, 4, 8 and 16 hours later or after a reviewer
  save, instead of at every scan. A
  reviewer save made during a scan no longer asks it one extra time (#2292).
- Covers lists a work whose comparison recommends no cover under Choose,
  as the opened work shows it, not under Switch suggested. An audiobook whose
  recording is not admitted and whose cover is missing was listed there (#2281).
- Pressing Scan now or Retry a third time on a library with a cover whose
  reviewer answer failed no longer stops preparation for every library, a
  stop that a restart did not clear. Each press scans that library afresh,
  and an install that had stopped prepares again by itself on this build.
  After a reviewer save, such as a new cover reviewer model, where storing
  some answers failed once, the retry an hour later no longer leaves the app
  reporting its database as unavailable or incompatible at the next start;
  it opens normally (#2350).
- Three cases no longer leave Mechanical Librarian stopping at every start
  with `first boot state is unavailable`, which also kept you from opening
  Settings. One was pressing Scan now on a library with a failed cover
  review while preparation waited because Audiobookshelf no longer listed
  the library, for example after it was deleted and added again and
  Settings still named the old library ID. Another was pressing Scan now,
  or Resume on a work, while preparation was still running or waiting, if
  Mechanical Librarian then stopped running before preparation finished.
  The third was Mechanical Librarian stopping just after preparation picked
  up one of several works whose retries had come due at the same time. In
  each case it now starts normally and preparation carries on. An install
  that already stops this way repairs itself the first time this build
  starts, as the entry for #2462 says (#2444).
- The app no longer reports its database as unavailable or incompatible at
  its next start after the host clock is set back during preparation, a
  rescan or Scan now in the second a book's failure is recorded, saving Book
  matching around a failed book, or a book going stale while Scan now waits.
  Installs stopped by the same-second case or an ended run's unfinished book
  now open; others are not repaired (#2479-#2482, #2434).
- Saving Book matching while a library is being prepared is no longer refused
  with the error "review preparation persistence failed" after one of the
  library's books failed and a later scan in the same run no longer found
  that book because it had been removed from the library. The save was lost
  before and is now kept. The app still started normally afterwards (#2505).
- The app no longer reports its database as unavailable or incompatible at
  its next start after Audiobookshelf could not be reached while preparation
  was listing a library or reading a book, including a book in a library the
  visible run did not show, or after a later connection check found it
  reachable again. It now starts normally. A database the next start already
  refuses is not repaired by this build (#2568).
- Removing a library in Settings while it was being prepared, pausing
  preparation, then adding it back, with or without a Book matching change
  saved in between, no longer leaves a database the next start reports as
  unavailable or incompatible. The app now starts normally, and Book
  matching's check of that library's books runs at Resume. A database
  already refused is not repaired by this build (#2569).
- Preparation no longer stops until the app is restarted, with the error
  "review preparation persistence failed", when Audiobookshelf cannot list
  a library after the sources were changed during preparation. The scan now
  ends with those books not read again and preparation carries on. The app
  still started normally afterwards (#2508).
- Changing the sources in the same second as pressing Scan now while a
  library is being prepared no longer leaves a database the next start
  reports as unavailable or incompatible. The app now starts normally. A
  database already refused is not repaired by this build (#2570).
- Saving description advice twice in the same second, or pressing Resume
  after saving it, can no longer be refused with the error "review
  preparation persistence failed". The save was lost before and is now
  kept. The app still started normally afterwards (#2509).
- The app no longer reports its database as unavailable or incompatible at
  a later start after a book already read was sent back to an earlier
  step: by a Book matching change and a new listing of its library, or by
  a later step that failed for a moment (a metadata source or the reviewer
  out of reach, say) and was retried. A database already refused is not
  repaired by this build (#2599).
- Settings no longer refuses to save, saying the settings are unavailable,
  when a library is added back before the app has settled a Book matching
  change saved while that library was removed. Book matching's check now
  leaves libraries Settings no longer lists; one added back is checked when
  that save takes effect, or at Resume if preparation is paused. Nothing was
  lost and the database still opened (#2657).
- Scan now pressed while some of a library's books are being prepared again,
  for example after Resume, is no longer silently dropped when that library
  was scanned three times in an earlier run. The app also no longer reports
  its database as unavailable or incompatible at its next start after Scan
  now on a finished library with a failed book while another library is
  still being prepared, or after a library's preparation finishes or is
  queued again by Resume in the same second as its previous finish (#2417).
- Three more cases no longer leave Mechanical Librarian stopping at every
  start with `first boot state is unavailable`, which also kept you from
  opening Settings. Each needed Mechanical Librarian to stop running while
  preparation was still running. One was activating or retrying a policy.
  Another was a source's retry bringing back a new search result. The
  third was a Preview mode result for a work that had changed since. In
  each case it now starts normally and preparation carries on (#2445).
- An install that stops at every start with `first boot state is
  unavailable`, because the app's working data no longer fits together, now
  repairs itself. Before the server starts, the container checks the
  database, then rebuilds the app's working data once and keeps a restore
  point. Your choices are kept. Preparation starts again from the beginning,
  and a choice not yet written is kept or asked again, as in any
  regeneration. The rebuild happens once per build. If the server still
  refuses the database after it, that start stops as before, and later
  starts show the waiting page instead of rebuilding again. A newer build
  tries once more. If the volume is too full, the waiting page says so and
  nothing is changed. Where the database was altered, comes from a newer
  build, holds saved choices the check itself refuses, or is held by another
  container, nothing is changed, the earlier restore point stays and the
  start stops as before (#2462).
- A start that cannot use the database because of its owner or mode, as when a
  backup was copied back as root, shows a page that says so and how to put it
  right, instead of advising to restore the backup again. The log reason is
  `no_access`, and `regenerate-derived` has the same line. A `/data` mounted
  read-only stops with one line instead of a traceback (#2285).
- Stopping the container while it starts always stops it, with exit status 0.
  A stop at some moments of a start was lost, so the server ran on until Docker
  killed it, or ended the container with exit status 1 (#2860).
- A newer build tries that rebuild once more also when it has the same
  version number as the build before it, as every build has until 1.0.0. If
  this build already rebuilt the database, a start on a full volume says at
  once that the database could not be checked or upgraded, instead of first
  asking you to free space (#2679).
- A container start that finds the database needs a regeneration, a ledger
  migration or an index update now logs
  `{"event":"derived_regeneration","outcome":"checking"}` before it checks
  the whole database. Before, nothing was logged until the run itself
  started. On a large library that is minutes later, and the check is where
  a start uses the most memory, about 650 MiB on a library of 10,000 works.
  A container stopped for lack of memory, for example under a 512 MiB limit,
  restarted for ever with an empty `docker logs`. Now a start that keeps
  restarting with only the `checking` line is most likely running out of
  memory, so check the container's memory limit. The supplied `compose.yaml`
  sets 2 GiB. `regenerate-derived` logs the same line, and a database that
  is up to date logs nothing (#2574).
- **Derived regeneration required.** A language code in capitals or mixed
  case, such as `EN`, `En` or `en-us`, is now read as that language. An ebook
  whose language is `EN` and whose sources say English is written as
  "English" without asking you, and so is an audiobook's. A code with no display name is written in its
  usual case, such as `en-Shui`. An unknown language, script or region still
  asks, and an audiobook's regional tag such as `EN-GB` still asks (#2251).
- An empty Attention queue now says so in words. Under a search it names the
  search, for example
  `No works matching “tolkien” need a decision.`, beside Clear search, which
  shows the whole queue and keeps Attention open (#2224).
- `regenerate-derived` no longer stops with a traceback when it cannot finish
  closing the database after its run. After a saved update or regeneration it
  says it could not finish closing the database and exits 0, and starting the
  server finishes closing it. Otherwise it says it could not continue and
  nothing was changed, and exits 1 (#2180).
- A cover choice in a work's History no longer shows the cover's internal
  ids under From, To or Kept. It says what you did with the cover, for
  example that you chose a proposed cover, and the day of an earlier choice it
  was kept from (#2177).
- A cover chosen or kept in a work's History now shows its picture beside the
  entry (#2276).
- On a wide window, a work's link pill no longer touches the Automatic
  count above it. "Linked on Hardcover" fits on one line wherever the title
  leaves room. The title keeps its width and no field moves (#2233).
- **Derived regeneration required.** Some audiobooks with a missing or small
  cover would not open in Library or Covers. This happened when the files carry
  their own ASIN but no running time. Such a book now opens. Until its
  recording is confirmed, no cover is recommended, and a small current cover is
  kept. You can still choose any cover it offers (#2239).
- A field write that stops is tried again an hour later, then twice as long
  after each further stop, up to once a day, one send each time. After 12
  tries it waits for you: Activity offers Try again and `/health/owner`
  answers `needs_owner`. A description whose formatting can't be written and a
  cover whose write failed wait for you at once. Writes that stopped on a
  permission are tried again once you restore it, and writes that stopped when
  you withdrew consent are planned again when you grant it. Signed-in status
  is now `operational-status-v4` (#2245).
- Review complete now counts and lists a description you chose from the
  description adviser. It left the description out, and said "0 fields
  recorded." when that was the work's only choice (#2227).
- In Covers, Reload on a book that was prepared again opens it as prepared
  again only if that book is still open when the answer comes. If you moved
  to another book, page, search, Show filter or tab meanwhile, you stay where
  you are (#2241).
- **Derived regeneration required.** Library search now finds a work whose
  title or author has extra spaces, or another kind of space, when you type it
  with single spaces. This holds in Works, Covers and Attention. Titles and
  authors still show as written (#2238).
- **Derived regeneration required.** Search now finds a title or author whose
  letters are stored in the other Unicode form from the one you type, as
  titles taken from macOS file names often are. `istanbul` also finds
  `İstanbul`, and `KIZIL` finds `Kızıl`. This holds in Library, Covers,
  Activity and Duplicates (#2556).
- A title ending in an ISBN is now compared without it after a tab or any
  other space too. One like "The FortISBN 978..." is left whole: t, n, r, f
  or v before "ISBN" was taken as a separator (#2667).
- Hebrew and Arabic titles, authors and offered values now show their
  punctuation and numbers on the correct side. A title ending in "?" showed
  the mark before its first word, and one starting with a number showed the
  number after its last. Search boxes, Find this book and the box for your
  own value take the direction of what you type (#2558).
- When a later upgrade runs before you dismiss the upgrade notice, the notice
  keeps listing what the earlier one set aside. It now says a copy of the
  database from before the latest upgrade is kept, and only while the restore
  point still holds the copy that upgrade took (#2195).
- Dismiss in a page left open while you put back the restore point and
  started the build again no longer dismisses the new run's notice: the page
  shows the new notice instead (#2232).
- **Derived regeneration required.** A Hardcover date of January 1 now counts
  as the year only, because Hardcover gives it when the month and day are
  unknown. An offered date no longer shows a day no source knows, and a day
  other sources agree on is no longer held back. Evidence still shows the
  date Hardcover gave (#2218).
- **Derived regeneration required.** Sources that list the same series in
  different orders now give one option, in the order most of them give. Where
  only the order held it back, Automatic can now fill an empty series, and add
  to or replace an audiobook's series if your policy says so. A field whose
  options merged is asked again, with that book's title and subtitle, and your
  earlier answers are kept on record (#2216).
- Review keys 1 to 9 choose the value with that number; they stopped at 3
  (#2216).
- The policy preview no longer says Automatic will replace an audiobook's
  series when the new list only reorders the current one or adds to it.
  Automatic leaves that to you, and the preview now says so (#2230).
- The policy preview now shows every other change Automatic leaves to you as
  left to you, with the reason: some changes to an audiobook's tags, subtitle,
  description, ISBN and ASIN, and any value only the book you linked supports.
  Policy also loads its recent Preview results again when a work has such a
  value (#2231).
- The cover observation smoke accepts a Claude or GPT reviewer on your
  Anthropic or OpenAI key, not only an OpenRouter model (#2225).
- Clicking a long description's text, or any empty part of a choice, now
  chooses it. Before, only the line under the description did. Dragging over
  the text still selects it, and Read full description, Evidence and the pin
  still do only their own job. The second click of a double-click no longer
  chooses a value on the next field (#2217).
- Opening many tabs no longer leaves a new tab on "Loading library…" or a
  choice on "Recording choice…": a tab in the background no longer holds a
  connection, and catches up when you return to it (#2213).
- Focus stays on Save after description, matching or current-cover
  preferences are saved, and Show more covers moves it to the first book it
  adds while you stay on that tab (#2199).
- Starting an earlier build over a database a newer build upgraded now says
  so: "This database was upgraded by a newer build. Start that build again, or
  put back the restore point." It no longer asks for a clean rebuild (#2152).
- Covers no longer flashes "The server couldn't answer" while a library is
  prepared: a cover page and a taste profile read now wait their turn
  instead of refusing each other (#2158).
- A Series choice states each evidence fact once and each source's series
  with its position, `The Cosmere (35)`, on the card and in Evidence. The chosen card's
  edge stays whole with Evidence open, and says `Chosen automatically` (#2112).
- The masthead stays on one row above 760px. Every Attention row has the
  same edge, and the open one is marked by an accent edge and its work's
  filled number. Retry description advice and a cover card's visual checks
  no longer touch the edges around them (#2143).
- **Derived regeneration required.** When only the database's indexes differ
  from the new build, `regenerate-derived` now updates them in place in
  seconds. Your answers, settings, write history and prepared work are kept,
  and no library is read again. Later changes to indexes alone are marked
  **Index update** (#2149).
- Activity notes when a row's result no longer tells the whole story. An
  owner choice the field is asking about again reads "Asked again", and a
  planned automatic write reads "Held back" while Automatic is off, so it
  is clear it will not be written unless Automatic is turned back on.
  Details explain each (#1711).
- The masthead names only the Library link as the current page on Library,
  a review and Attention; the Mechanical Librarian brand link no longer
  claims it too (#1488).
- Choosing an item from the Attention queue keeps the chosen work's header,
  which takes focus, fully on screen and clear of the masthead at enlarged
  text (#1487).
- Each Attention queue row's name for screen readers ends with its work's
  title, so the same field in two works is no longer announced identically
  (#1361).
- Codex sign-in from Settings or setup shows the link and one-time code the
  bundled Codex CLI prints, instead of failing at once. The link opens in a
  new tab, and the code stays still while you select it and has a Copy
  button (#1493).
- When the bundled Codex CLI gives up on device sign-in itself, Settings and
  setup say the sign-in expired and offer to start again, instead of reporting
  a permission or process failure (#1529).
- Retry now no longer parks a provider scope that has no outstanding lookups,
  so lookups that fail there later are retried and Activity stops asking for a
  correction nothing needs (#1375).
- Resuming automatic handling, or lifting a title suspension, now also gives an
  automatic title decision to a work re-read while handling was paused; an
  owner's hold carried to it shows as held (#1364).
- Opening Mechanical Librarian's address while signed in goes to Library, and
  a link opened while signed out returns to its page after sign-in. Sign-in
  returns only to a page of this workspace (#1371).
- Activity's header and summary say how many stopped changes wait on you,
  such as a description to restore in Audiobookshelf, instead of reading "No
  action required" (#1430).
- The Works panel's lenses sit in one row that scrolls sideways, the pager
  offers only the moves that exist (none for a single page), and search is a
  rounded field with a × inside to clear it (#1520).
- Library names one current page: the current lens is marked current within
  it. Choosing an Attention item on a phone keeps Back to works in view, and at
  enlarged text Attention's work titles no longer break mid-word (#1530).
- A work's collapsed list of fields with nothing to decide is headed "No
  change:" and their names, counts waiting or unavailable fields separately,
  and says no source offered a different value (#1514).
- A cover write held up because Audiobookshelf could not be reached now waits
  and is applied once the connection is back, up to three times, like every
  other field, instead of stopping. No clean rebuild is needed (#1415).
- A field decision shows the question, one line with the field's own reason,
  and the values: a proposed value names its sources, and generic lines,
  empty sections, idle library cards and "No recommendation retained" are
  gone. Reminders that writes are protected remain only in the guided first
  review and Activity's permission control (#1519).
- **Clean rebuild required.** A work that returns to an earlier content, for
  example after you choose the previous value again, reads as new: it no
  longer shows its earlier decision as written while the library holds
  another value. Return to automatic also stops a field showing as held
  (#1358).
- A work whose preparation could not finish is no longer counted under "No
  attention needed". Library gives such works their own Could not finish lens,
  lists them after the works needing a decision, and names their count beside
  Works. No clean rebuild is needed (#1413).
- An optional description or genre choice says once why no review is needed
  (the proposed values only shorten or extend the current one), instead of
  also showing a note that the sources disagree or that a change needs you
  (#1450). Notes that only explain the choice, such as that accepting only
  changes how a language is written, still show (#1557).
- Activity's advice for finding a stopped change also says to clear filters
  when a search or event type is active. A write that closed because the item
  changed reads "Item changed; closed safely", and other closed writes read
  "Closed safely", instead of "Stale" (#1542).
- A preparation step that briefly loses the database write lock while
  checking its library connection now waits and carries on, instead of
  marking the work as could not finish (#1547).
- The Audiobookshelf field-effect canary composes the installed application
  around one shared operation admission, as the product does, so its
  preparation lanes queue instead of meeting at the database (#1561).
- A cover advisory retry or comparison whose result cannot be confirmed now
  reloads the case and says it may have been requested, instead of saying it
  failed safely (#1572). The warning for a failed retry or comparison stays
  shown when the reload brings a new comparison, or fails and then recovers,
  until the next press, a success, or a move to another work (#1595).
- Reviewer access, description preference and description advice buttons
  keep focus while their request runs, look disabled and ignore a second
  press, instead of dropping focus to the page. A reviewer access or Library
  decision failure now shows directly under the button it describes, and a
  failed connection check is announced once (#1584).
- An audiobook whose language is a regional tag such as en-GB, left to you
  under Automatic, says that dropping the region is never done for you on
  audiobooks, instead of "no more specific reason is known" (#1593).
- Sign out always lands on the sign-in page, instead of sometimes on a
  sign-in page that offers to return to where you were (#1588).
- Settings' reviewer access no longer fails to load after a Codex sign-in when
  the Codex auth store cannot be read; a contained profile whose paths contain
  a NUL character is reported as unreadable (#1597).
- A tab left open on the previous build after an upgrade now shows the reload
  notice on its next read, not only on a write, and offers to reload instead
  of "Try again". Saving a policy snapshot, changing the description adviser,
  resuming automatic handling and signing out now say a result that cannot be
  confirmed may have taken effect, and show the current state or ask you to
  reload it (#1577).
- A tab left on the previous build now offers to reload, instead of a retry
  that cannot succeed, when Library's works, the Attention queue or its next
  work, more of an Activity row's recorded transitions, or a field's recorded
  observations fail to load (#1602).
- Settings and setup no longer show Codex as ready to sign in after its
  sign-in failed, expired, was cancelled or interrupted, or when its sign-in
  cannot be read, while Codex is not selected. They show that outcome and
  offer to restart sign-in, and a completed sign-in can be used without
  signing in again (#1598).
- Settings and setup no longer go on showing Codex as ready to use after
  selecting it, a Codex review or Check finds its sign-in no longer works:
  the next time reviewer access is read they show the sign-in failed and offer
  to check it again or sign in again. A check that succeeds shows Codex as
  ready to use again, including after Mechanical Librarian restarts (#1614).
- Cancelling a Codex sign-in no longer stops a working sign-in that was
  already installed from being used: Check, Use Codex and Codex reviews accept
  it again once the cancelled sign-in has stopped, without signing in again,
  clearing the sign-in or restarting Mechanical Librarian (#1622).
- Switching from Automatic to Preview without changing the policy keeps every
  work in Attention and Library, and keeps your answers: a decision you had
  not yet written stays decided and is still written. An automatic decision
  recorded before the switch, including a cover or description, writes
  nothing in Preview. No clean rebuild is needed (#1568).
- After you cancel a Codex device sign-in, or it finishes, expires or fails,
  Settings › Reviewer shows the outcome and offers to check or restart the
  sign-in, or to use Codex, without a reload, instead of a lone Cancel
  sign-in. Starting or cancelling a sign-in keeps keyboard focus on the next
  control, and setup names each sign-in status in words, with its remedy
  (#1607).
- In setup, on a host that cannot run Codex, Cancel any active sign-in keeps
  keyboard focus while it runs and after it reports (#1615).
- When Use Codex is refused, or you check the Codex sign-in, Settings ›
  Reviewer and setup show the sign-in's new state on the same page instead
  of "ready to use" until a reload: a refused selection shows the sign-in
  failed with Codex's own remedy, an old warning no longer stays under "ready
  to use", and a check that meets a sign-in running in another tab shows its
  code. Keyboard focus moves to the next control (#1617).
- In setup's reviewer step, when Start or Restart device sign-in, Check
  existing sign-in, Use Codex, Cancel sign-in or Cancel any active sign-in
  fails, or the sign-in poll fails, its message now appears directly under
  that button instead of at the top of the form, and it clears once the next
  sign-in step succeeds. A refused Codex sign-in on Use Codex still shows
  above the refreshed option, as in #1617 (#1618).
- A decision or chosen description recorded while Mechanical Librarian is
  shutting down or applying changed settings now shows as recorded, instead
  of failing in the browser although it was saved (#1674).
- In setup, when Verify and continue, the providers Continue or Skip
  providers, the libraries Continue, Check or Retest mounts, or Continue
  with or without a reviewer fails for a reason that is not about one field,
  its message now appears directly under that button instead of at the top
  of the form; a refusal about a field still sits beside that field. A failed
  Continue no longer enables Codex controls a blocked host disables (#1664).
- In Settings › Reviewer, a failed description adviser command now shows
  its message directly under the button you pressed, and those buttons keep
  keyboard focus while they run. A refused Check of the Codex sign-in shows
  one message instead of two, and Try again's focus ring is no longer cut
  off (#1663).
- In setup, Use Codex, Check existing sign-in, Start or Restart device
  sign-in, Cancel sign-in, Validate and use OpenRouter, and each step's
  Verify and continue, Continue, Skip providers and Check mounts button keep
  keyboard focus while they run, instead of dropping it to the page (#1678).
- In setup, Kick off preparation keeps keyboard focus while it runs, and a
  failed kickoff shows its message directly under that button; a kickoff
  refused because setup changed in another tab now reloads the latest step.
  On Choose libraries, "Select at least one…" sits under Continue, and the
  message for an invalid library name sits beside that name's field, which is
  opened if needed (#1677).
- **Clean rebuild required.** Confirming Automatic now decides the works already
  prepared from what Preview showed, including works first prepared in Preview
  and a field decided before you left Automatic, and writes them under your
  write permission. An earlier automatic decision no longer keeps a field out
  of Attention, so pausing automation after leaving Automatic lists every field
  the work page asks for. Library's preparation card says the pass was
  "Started when Automatic was turned on" (#1573, #1601).
- Switching from Automatic to Preview now re-prepares every work when the
  only automatic decisions are covers or descriptions, as it already did for
  other fields, and Turn on Automatic waits until that finishes. An automatic
  description counts even when the policy makes nothing automatic (#1574).
- In Preview, a field Automatic chose before you entered Preview mode no
  longer reads as having no other value: the case shows that earlier choice
  beside the current value and says Automatic doesn’t write in Preview and
  decides the field again when you turn it on (#1575).
- Remote cover downloads now refuse a host whose IPv6 answer carries a
  private, loopback or link-local IPv4 address, such as a NAT64 address, or
  lies outside public unicast space (#1758).
- On an ebook, a field set to Ask me with a proposed value the queue does not
  ask about, such as an ASIN or a tag list for empty Tags, is now an optional
  choice you can take, as on an audiobook, instead of reading "Nothing to
  decide for this field." (#1707).
- Setup now dims a button while its step runs without fading its focus
  outline, and tells screen readers "Selecting Codex…", "Starting sign-in…" or
  "Cancelling sign-in…" while the reviewer step's Codex buttons work. Pending
  buttons in Settings, Policy, a field's own value and Activity keep a
  full-strength focus outline too (#1698).
- When an audiobook file's chapters, tags and sidecar files are too large for
  the inspector's answer, the facts read last are now left out until it fits,
  instead of the file failing as an internal error. An audiobook whose report
  still cannot hold its facts fails on its own, as too large to read as one
  book, instead of stopping the run (#1798).
- The source-limit notice no longer lists a source with no automatic retry
  left and nothing waiting, never says "0 lookups waiting", offers Retry now
  only while lookups wait, and names each reason after the source without
  "It" (#2111).
- With writes off, the write worker reads pending decisions a hundred at a
  time, rests once it has read them all, then checks only the works you
  decide on, so Library reads no longer wait behind it (#2115).
- **Derived regeneration required.** Opening a work, Library, Attention and
  Library's progress now read only the rows they show instead of every cover
  comparison, cover event and description suggestion in the library, so they
  stay quick as the library grows (#2116).
- Library, Attention, Library's progress, an opened work and the motion
  setting no longer count how far Book matching has come on every read; only
  Settings and Policy, which show it, do (#2116).
- Opening a work now asks for that work first, so its field choice no longer
  waits behind Library and Attention, and the next work in a run of decisions
  is fetched ahead so it opens at once. A page load no longer reads the open
  work twice (#2117).
- Opening a work, and the write worker's check of a waiting automatic
  decision, now reuse a stored report, case, proposal set or outcome set they
  have already validated instead of validating it again at each step, so
  both take less time (#2115).
- Library, Attention, Library's progress, Settings and Policy can now reuse
  up to 64 MiB of the database held in memory between requests, where 2 MiB
  sent most of each read back to the filesystem. This helps while nothing is
  being prepared (#2116).
- A workspace link opened from another site, a local file or a chat opens
  signed in instead of asking for the password again; a change sent from
  another site is still refused (#2109).
- **Derived regeneration required.** With an audiobook linked through Find
  this book and Tags on Automatic with "Fill only when empty" or "Add missing
  values", Automatic wrote a tag list even when one tag came only from the book
  you linked. Such a list is now left to you, with "Only the book you linked
  supports this value, so it is left to you." A list whose every tag another
  source gives, or the field already holds, is written as before (#2331).
- The provider-response, reviewer-answer, cover-download, catalogue,
  provider-recovery and session databases under `/data` no longer stop the
  container start with a traceback when the text describing their own tables
  is damaged into unreadable bytes. The first three are left unused for that
  run, so requests are sent and covers downloaded again. The other three get
  their usual refusal (#2411).
- Damage to the text describing the application database's tables is now
  refused the same way as records altered by hand or by another tool. Damage
  that left the text readable used to get the start line saying the database
  needs a clean rebuild. A clean rebuild discards the decisions, consents and
  settings it holds, and the remedy for damage is to restore a backup (#2411).
- Reading a kept original cover that is not in the cover store no longer
  leaves a file open each time, which could stop a long-running server opening
  files (#2411).
- A named pipe where a cover file or kept original should be is now refused as
  not a regular file, including one put in place of a kept original after it
  was checked and before it is kept again. The read used to wait for ever
  (#2411).
- A withdrawn cover download is no longer served again after a later write to
  the same address that left it in place, or after the same download is kept
  again. It stays unused until it is removed or replaced by a download fetched
  later (#2411).
- Import identifiers no longer fails the whole preview on a row of thirteen
  digits with a matching check digit that do not start 978 or 979, such as
  `1234567890128`. That row alone is refused with "Needs an ISBN of 10 digits,
  or 13 starting 978 or 979, with a matching check digit", and the other rows
  preview (#2411).
- In Import identifiers, an audiobook row of thirteen digits with a matching
  check digit that do not start 978 or 979, such as `1234567890128`, now reads
  "Needs an ASIN of 10 letters and digits" instead of "This is an ISBN, and an
  audiobook needs an ASIN" (#2411).
- In Import identifiers, an ebook row whose ISBN-10 ends in a lower-case x,
  such as `080442957x` or `0-8044-2957-x`, is now linked as that ISBN, like
  one ending in a capital X. It used to be refused with "This is an ASIN,
  and an ebook needs an ISBN" (#2452).
- `config.json` and `review-bootstrap.json` no longer accept the numbers `1`,
  `1.0`, `0` or `0.0` where a field must be exactly `true` or exactly `false`,
  such as a mount's `read_only` or a disabled source's `enabled`. They were
  read as the boolean. A file that uses one is now refused at start with the
  usual configuration refusal, so replace the number with `true` or `false`
  (#2411).
- The image now carries compiled Python. The running container cannot keep
  any, so until now the server at each start, the health check every 30
  seconds and the reader started for each ebook, audiobook and cover compiled
  everything they loaded. On amd64 a start fell from about 4.7 s to 1.8 s, a
  health check from 1.3 s to 0.4 s and an ebook reader's start from 0.8 s to
  0.2 s. The image is about 53 MB larger (#2324).
- Removing a library added during a pause, once the rest of the run has
  finished, no longer leaves the app reporting its database as unavailable or
  incompatible at the next start. Preparation shows the run finished (#2502).
- A scheduled scan that comes due while the database is busy with another
  task, such as opening the Activity page on a library with a very long
  history right after the app starts, is tried again a moment later.
  Before, preparation stopped for every library until a restart (#2463).
- The server starts sooner on a large library: its check of the whole database
  at start no longer reads a work's stored report, case, proposals and outcomes
  again for each field left unchanged. Every check still runs, and a damaged
  database is refused as before. On a synthetic library of 10,000 works the
  server was live in about 155 seconds instead of about 220 (#2368).
- **Derived regeneration required.** Three kinds of title and number now match
  as they should. "Example (Example Trilogy, #1)" is read as that volume, not
  as the whole trilogy, in Duplicates, Book matching and the sidecar check
  (#2545). A curly apostrophe after an accented letter matches however the
  accent is stored (#2543). Duplicates counts an ISBN-10 and its ISBN-13 as
  one ISBN, so such copies are the same edition (#2544).
- When a new search finds that a source no longer has a record, the answer held
  from before is removed. Until now it was kept, and the next ordinary reading
  of the book used it again and brought the record's values back (#2529).
- An Inventaire work listed in more than one series no longer has its number
  given to one of them. Inventaire doesn't say which series the number counts
  in, so the number is left out and no series is proposed from it. The names
  still help to match the book (#2530).
- One Audiobookshelf item whose details hold broken text, such as half of an
  emoji, no longer stops the scan of its whole library. Its broken values are
  left out, and it needs attention if its title, an author, a file or its
  folder is broken. A field that now holds a value Mechanical Librarian can't
  write is treated as changed, not as a write with an unknown outcome (#2582).
- A redirect to an address that can't be used is now an ordinary failed answer
  from a source, a reviewer or Audiobookshelf, and a source that gave one is
  tried again. Until now it ended in an unexpected error (#2583).
- An OpenAI, Anthropic or OpenRouter reply that is nested too deeply, has a
  part of no named type or holds broken text is recorded as a reply that could
  not be used, instead of as a fault or an unavailable reviewer (#2584).
- An audiobook's ASIN is looked up in the next Audible store when a store
  doesn't sell it. Until now the lookup stopped at the first store, and a book
  whose ASIN no store sells was never searched for by title (#2639).
- A library is read in full when Audiobookshelf's own count of its books is too
  low. Until now none of it was read until Audiobookshelf restarted or a book
  was added or removed (#2621).
- An ISBN that Hardcover lists in digits other than 0 to 9 is left out, like
  any other ISBN that isn't valid, and the rest of the answer is read. Until
  now it made the whole answer unreadable (#2717).
- One ISBN that isn't valid no longer makes a whole Google Books, Open Library
  or Inventaire answer unreadable. That ISBN is left out and the rest of the
  answer is read, as Hardcover's already is (#2734).
- An AudioSilo or Audnexus chapter list that can't be read is now counted
  among the parts of the answer that were left out. Until now only some of
  them were (#2747).
- An answer to a choice now stays with the work you made it on. When you
  opened another work before the answer arrived, that work could say your
  choice was recorded or had failed, or show as complete, while the first
  work said nothing, and a second choice for the same field could be sent.
  Resume after fresh checks and Retry description advice now keep to their own
  work in the same way (#2527).
- Settings saved after a change in another tab no longer fails with no value
  named when a source was turned off in one tab and used in the other, or a
  source was added in both. The source that is off leaves every library and
  adds no covers, as it does when you turn it off yourself (#2528).
- Preparation no longer stops until a restart if another task holds the
  database just as it starts. It tries again about a second later to recover
  interrupted work and take in libraries added during a pause (#2466).
- Stopping or restarting the service no longer ends now and then in a
  segmentation fault: the store closes only after the once-a-minute refresh of
  the `/health/owner` answer has finished (#2619).
- Activity no longer counts a library removed from Settings: its stopped
  write no longer reads "A stopped change needs you" (#2604), and its
  prepared changes are no longer "Awaiting permission" beside "Nothing else is
  written until you give permission" (#2605). `regenerate-derived`'s "Writes
  stopped for your decision" now also counts a write that used all its
  retries (#2617). Settings no longer says "Works are being checked against
  the new setting." for good about books of a removed library (#2647).
- Status lines that were not true in some states are no longer shown then. A
  linked work is told "Options will appear when preparation resumes." only
  while its own preparation is held, not while another connection is checked
  (#2601). The Preparation popover no longer promises that works that could
  not finish are tried again after an hour while preparation is paused
  (#2602). Review complete says Mechanical Librarian "started writing" each
  field only when every listed field is written and writes may start
  (#2609). A held field no longer asks you to choose Resume automatic
  handling once you have (#2610). Policy says recent Preview results were not
  decided or written only in Preview mode, and only when Automatic decided
  none of them before Preview began (#2612). The taste profile's
  daily-limit and unconfirmed-charge lines go once their time to try again
  has passed (#2615).
- The container's health check now allows a start 10 minutes before it can be
  reported unhealthy, up from 1 minute: a start checks the whole database, and
  on a large library a normal start was reported unhealthy part-way through. A
  container that shows the waiting page is `starting` for those 10 minutes
  (#2492).
- With a long history, an idle server no longer reads every stored write on
  each pass of its write loop to look for one waiting on a lost connection
  when none is lost, nor every choice you made to look for one waiting to be
  checked again (#2467).
- Covers opens To decide, Kept and Switched faster in a large library. Each
  request built the list of works two or three times, once for the page and
  again for the counts, and read every stored write to find the cover writes.
  It now builds the list once and reads only the cover writes. On a synthetic
  library of 10,000 works, reading each of these tabs took about a third of
  the time or less. What they show is unchanged (#2493).
- **Derived regeneration required.** A title replacement that deletes a series
  label now asks you when the label is in a language other than English. Until
  now only English labels such as "Book 3" and "Vol. 2" counted, so "Salzwiese
  (Marschsaga, Band 3)" could become "Salzwiese" automatically when nothing
  else kept the series. A volume word with a number now counts ("Band 3",
  "Tome 3", "Libro 3", "Книга 3", "3. kötet"), and so does a counted volume
  ("第3巻", "제3권"). This only asks you more often: nothing new is matched or
  written (#2557).
- **Derived regeneration required.** An ebook whose title carries a bracketed
  volume in a language other than English is no longer matched to a source
  record for the bare title that states no series. "Turmsaga (Band 2)" used to
  be matched to the record for "Turmsaga", which is the first book. The
  English "(Volume 2)" was already refused. "(Band 2)", "(Teil 2)",
  "(Tome 2)", "(Tom 2)", "(Том 2)" and "(第2巻)" are now refused the same way.
  A bracketed series name, such as "(Turmsaga)" or "(Turmsaga, #2)", is
  matched as before. This only makes matching stricter (#2562).
- **Derived regeneration required.** With Title set to Automatic, a proposed
  title that drops accents or other marks from the current title is never
  written for you. Neither is one that uses none of the current title's
  writing systems. Until now, one source found by ISBN could turn "Die Räuber"
  into "Die Rauber", "Chłopi" into "Chlopi", "ガラスの塔" into "カラスの塔" or
  "Чайка" into "Chaika". A translation such as "The Seagull" for "Чайка" is
  refused the same way. Authors and narrators already had this protection.
  The letters ł, ø, đ, ı, ħ, ŧ and ß now count as carrying marks, in names as
  well as titles, so "Peter Weiss" no longer replaces "Peter Weiß"
  automatically. A title with no letters, such as "1984", is unaffected, and
  a title that only adds accents is still treated as a replacement. A withheld
  title still counts as a proposal, so a different replacement title proposed
  beside it is not chosen for you either and you are asked to decide. When your
  sources support the current title, it is still kept automatically, even if
  one source drops its accents (#2555).
- **Derived regeneration required.** Automatically apply ready description
  advice no longer writes a rewrite holding a link, an email address or an
  invisible character, such as a zero-width space, that no source description
  has; you can still choose it in Library. A rewrite keeping a source's link is
  written as before. One decided but not yet written by an earlier version is
  asked in Attention again; one already written is not touched (#2771).
- **Derived regeneration required.** With Title set to Automatic, a source
  found by the file's ISBN no longer takes the volume number off a title that
  would keep only its series' name. Until now "Stone Saga, Book 2" could become
  "Stone Saga", and "Turmsaga, Band 2" "Turmsaga". You are asked instead, also
  for "Stone_Saga_2", "Stone Saga, Book 2 (Stone Saga)" and, when a series is
  named, "02 - Stone Saga". A title that keeps the book's own name is still
  tidied: "Stormfall (Stone Saga, Book 2)" becomes "Stormfall" (#2768). A source
  that writes a space where your title has an invisible joiner, as in Persian,
  is read the same way.
- **Derived regeneration required.** A Language field that holds a language's
  own name, such as "Deutsch", "Français" or "日本語", is now read as that
  language. It is respelled as the English name, as codes such as `de` are, and
  you are no longer asked about it. An audiobook labelled in another language,
  such as "(Gekürzte Lesung)" or "(Version abrégée)", no longer matches a
  recording its source lists as unabridged, and one labelled "(Ungekürzt)" no
  longer matches one listed as abridged. A source that lists a radio play in one
  of these languages no longer matches a recording labelled abridged or
  unabridged (#2784).
- **Derived regeneration required.** A title label such as "(Abridged)",
  "(Unabridged)" or "(Full Cast)" is now recognised when it holds an invisible
  mark, such as a right-to-left mark or a soft hyphen. An audiobook labelled
  "(Abridged)" this way no longer matches a recording its source lists as
  unabridged, and "(Unabridged)" matches the same title without the label. The
  same holds for edition words in statements, tags, credits and genres (#2819).
- **Derived regeneration required.** A book is now matched when a source spells
  its title or author another way in the same script, such as "Die Raeuber" for
  "Die Räuber", "Полет" for "Полёт", "Tower, The" for "The Tower", other quotation
  marks, or full-width digits. The author must match too. Your own spelling stays
  and you are not asked about it, though an article is still offered at the front.
  A name or title that spells out one of your letters never replaces it (#2790).
- **Derived regeneration required.** Search now ignores accents: `Rauber` finds
  `Räuber`, `lodz` finds `Łódź` and `oeuvres` finds `Œuvres`. Arabic and Hebrew
  text with vowel marks is found without them. Titles sort with their base
  letter, so Ä is listed with A, not after Z. This holds in Library, Covers,
  Attention, Activity and Duplicates. Titles still show as written (#2794).
- **Derived regeneration required.** Automatic no longer removes or rewrites an
  author or narrator when another source still gives the name you have, and was
  refused only for writing names without their accents. You decide instead
  (#2820).
- **Derived regeneration required.** Automatic no longer writes an author or
  narrator in full-width or half-width letters over the same name in ordinary
  ones, with or without its accents (#2823).
- **Derived regeneration required.** Automatic no longer removes or rewrites an
  author or narrator while another source gives every name you have. You decide
  instead (#2824).
- **Derived regeneration required.** An audiobook whose title is labelled
  abridged, such as "(Abridged)" or "(Gekürzte Lesung)", no longer matches a
  recording Audible lists as unabridged, and the reverse, so it no longer takes
  that recording's title and details. A book labelled wrongly loses its Audible
  match. Radio plays, dramatised books and books without a label match as before
  (#2797).
- **Derived regeneration required.** Automatic no longer moves an article behind
  a title, as in "Tower, The", because a source lists it that way (#2796).
- **Derived regeneration required.** An audiobook your library names as a
  dramatisation, such as a radio play or a GraphicAudio recording, now matches
  its own store listing. Stores call such recordings unabridged, and that alone
  refused them. The listing must say that it is a dramatisation, in its
  publisher, title or subtitle (#2787).
- **Derived regeneration required.** A title that sources spell with different
  capitals is offered as most of them spell it. One of several words is not
  offered all in capitals while a source spells it otherwise. Before, one
  source's "SALT ROADS" was offered and could be written over "Salt Roads"
  from three others (#2728).
- Saving Settings while books are being prepared no longer uses up the attempts
  of the book being read. The server that takes over now waits for the one it
  replaces to finish the step it is on. Before, three saves in a row could show
  that book as failed for an hour (#2626), and a save that changed a library's
  sources could stop preparation until a restart (#2632).
- Saving Settings while a change is being written to Audiobookshelf no longer
  sends that change twice. In a rare order, the second copy could put an older
  value back over a newer choice (#2633).
- Library and Attention no longer fail to load when they are opened just as a
  Settings save takes effect (#2627).
- A Settings save overtaken by one from another tab is now refused as out of
  date, as any other stale save is, and your edits stay on the page. In one
  order it was reported as a server fault and the edits were lost (#2628).
- **Derived regeneration required.** Automatic no longer writes an audiobook's
  title back and forth when two sources state it differently and one agrees
  with the library. The title is your choice instead (#2634). A source that
  states the current title in other letter case no longer suspends automatic
  titles for every book: the title is kept, and an audiobook's is no longer
  asked about when that is the only difference. A title that no automatic
  rule covers is your choice, and no longer suspends them either (#2635).
- **Derived regeneration required.** Automatic decides the same for a value
  whether its accents are stored as separate characters or its spaces are
  doubled or non-breaking, in the library, in the file or at a source. Before,
  such a difference alone could offer a longer title, reorder an author's name,
  miss a series, or write a title, author or genre that is otherwise left to
  you. A source that repeats a name is counted the same in whatever order it
  lists them (#2670).
- **Derived regeneration required.** A title or an author's name that differs
  from the library's only by a straight or curly apostrophe is the same, and the
  library's form is kept. Before, Automatic could swap the apostrophe, drop a
  title's "The" with it, and swap it back at the next check (#2638).
- **Derived regeneration required.** A library date that agrees with the sources
  and is more exact is kept. Before, one source that gave only the year could
  replace a full date with it (#2674).
- **Derived regeneration required.** A source's plain-text description may hold
  line breaks, and they are kept. Before, such a description was refused whole
  as unreadable, so it could neither fill nor support a description (#2637).
- **Derived regeneration required.** A library title that carries a label, such
  as "An Orchard of Bells (epub)", keeps its "The", "A" or "An" when Automatic
  takes the label off. Before, a source without the article could take the
  article away too. A series label on such a title is now left to you when the
  series itself is not filled, as on any other title (#2724).
- One audiobook record no longer counts as two sources that agree on the
  narrators when the same source is connected twice. The narrators stay your
  choice, as with one connection (#2697).
- Writes to Audiobookshelf no longer stop until a restart when one pass of the
  write worker meets an error it did not expect, such as another task holding
  the database. The next pass tries again; a change sent while its record could
  not be saved is read back from Audiobookshelf, never sent twice (#2623).
- A change sent to Audiobookshelf whose answer was lost is no longer dropped
  when you activate a policy or leave Automatic before Audiobookshelf can be
  reached again. It is read back once Audiobookshelf answers, recorded as
  written when it landed, and never sent again, so you are not asked the same
  question about a value Audiobookshelf already holds (#2566).
- Writes that keep failing are now reported. After 30 minutes of failed write
  passes with nothing written, on a fault that is not an Audiobookshelf outage,
  such as a full disk or a locked database, Activity says "Writes are failing"
  and `/health/owner` answers `503 needs_owner`. Nothing is lost: the worker
  keeps trying, and a pass that completes or a write that lands ends the report.
  After a restart, a fault still there is reported again in 30 minutes (#2711).
- On a large library, Library no longer recounts every prepared change each
  time it is opened. The check for write permission that it waits for reads
  only the counts it states, and opening Library no longer discards the count
  kept from the last time. After any other saved change it still counts again
  (#2517).
- **Derived regeneration required.** A library title stored with separate
  accent characters, or with a doubled space, no longer stops that book's report when a source answers with
  several recordings of it (#2636). A stray space or line end around a value
  from a source no longer discards the value, so it can support or dispute
  what is written (#2637).
- On a large library, Library and Settings no longer count again how far Book
  matching has come each time they are opened. The count is kept until another
  change is saved; recording that Library was opened does not discard it
  (#2517).
- On a large library, Library, Library search, Needs attention and Attention
  open sooner right after a saved change: the count of prepared changes they
  wait for now sets aside the changes already written before it looks at the
  rest (#2699).
- While no write permission is given, a library check that finds nothing new no
  longer makes the server evaluate every waiting change again. On 10,000 books
  that took over two minutes of CPU after each check (#2653).
- Status lines now say only what is true in their state. The masthead says a
  source is limiting lookups when no lookup waits behind it (#2600). A removed
  library's failed work says to add the library back in Settings → Libraries
  (#2603). A write stopped because its permission ended says so (#2606). A
  write already under way while writes are paused says it finishes (#2607). A
  cover choice that was written and checked says so (#2611). Policy says when
  Automatic is paused or held (#2614). Sign-in, setup, the upgrade page and
  changing the password say when the limit over every device was reached
  (#2616). While writes are paused, Activity and Library say prepared changes
  wait for Resume writes (#2260), and with no library holding permission, Activity says writes are
  off. The masthead no longer asks for you over a book that is tried again by
  itself (#2803). Status no longer lists a write that could not be confirmed
  after a restart as planned work (#2608).
- On a large library, listing the waiting changes takes less work. Each page of
  100 read the whole library; one read now lists up to 10,000, and is used
  until something is saved. On a synthetic library, listing 10,000 took about 1
  second of processor time instead of 26. Checking each change takes as long as
  before, so a whole pass fell only from 166 to 154 seconds, and a pass that
  itself saves gains nothing (#2822).
- On a large library, changes reach Audiobookshelf sooner. Mechanical
  Librarian read its whole database twice before each write. It now reads it
  before the first write after a start, when another program's change shows,
  and when the last check is 15 minutes old. For that long it can miss damage
  from a silently failing disk, or from a program that writes into the file
  during a save (#2654).
- After a start, each waiting change is evaluated once instead of twice, and
  each stored document is written out once to check it instead of three or four
  times. On a synthetic library, a whole pass over 10,000 waiting changes takes
  about 47% less processor time: 88 seconds against 166, measured side by side.
  Every answer is the same (#2829).
- While a start checks the database, the browser shows a page that says so and
  then opens Mechanical Librarian; before, the address did not answer. The
  health endpoints answer `503 checking` meanwhile. An install set up in the
  browser also starts sooner: each start checked its whole database twice, and
  now checks it once (#2852).
- After an upgrade, preparing the library again before the server starts is
  faster: it no longer reads every answer you gave once for each answer. On a
  synthetic library of 10,000 works with history it takes about 2 minutes of
  processor time instead of 8. It uses about 65 MiB more memory while it
  runs, about 750 MiB in all. The result is the same (#2853).
- A server with nothing to do uses less of the processor when the library has
  history. It read every stored change 28 times a minute to see whether a
  stopped one was due to be tried again; it now does so after something is
  saved, when one is due, and otherwise every 15 minutes, so an idle server
  can report damaged stored changes up to 15 minutes later. On a synthetic
  10,000-book library idle use fell from about 10% of one core to 3% (#2854).
- On a large library, the check of the whole database that comes before the
  first page after a start takes a quarter to a third less work. On two
  synthetic libraries of 10,000 books it fell from 128 to 96 and from 188 to
  121 seconds of processor time in the container. It looks at the same things
  and refuses the same damaged databases with the same messages (#2852).
- A link you chose from a search now says the same after a source recovers as
  it would have at once. When Audible failed, another source's copy of the
  recording ran more than 90 seconds longer or shorter than your files, and
  Audible then had no record of it, the link said it needed replacing. It now
  says the running time does not match (#2349).
- A source that fails is no longer recorded as having no match. An Audible or
  iTunes answer with no list of results, and one from Google Books to your own
  search that gives no count, now counts as unreadable. An Inventaire search
  that finds the book but gets no answer when it reads the author ends with that
  failure, and is tried again as other unanswered searches are (#2585).
- A question that OpenRouter blocks, for moderation, one of your guardrails or
  your region, no longer says that your API key was refused. OpenRouter has
  accepted the key when it answers this way, so the message now says that the
  service refused the request, and to retry later or choose another model
  (#2800).
- **Derived regeneration required.** A description left out because the daily
  limit was reached now says so, in its field and in Activity, and that it is
  asked for again when the limit resets. It no longer sends you to Settings or
  offers a retry that would be refused. A description that was sent and failed
  still offers one (#2798).
- A taste profile build or suggestion that a service refuses for lack of
  credit now pauses that service, as a cover comparison or description does.
  Before, another work was tried every 10 minutes and lost its suggestion; now
  a refused suggestion is asked again. A taste answer ends the pause too, and
  Try again on a profile is sent at once (#2817).
- A description you chose from the adviser, kept for a later reading of the
  work and not yet written, now shows on the work's page as your choice even
  where no advice was prepared for that reading, as when the description
  adviser was removed since. It shows the text that will be written (#2172).
- The container now gives memory the server has freed back to the system once
  a minute. On a synthetic library of 1,500 books it held 194 MiB instead of
  291 two minutes after a full re-read, and 262 instead of 312 ten minutes
  after it. The re-read took about 4% longer (#2255).

## 0.29.2 — Delivery reliability and hygiene

- **Clean rebuild required.** Automatic authority binds only the operations
  each qualification permits, so ordinary source changes no longer rotate it;
  decisions made under an earlier qualification are refused (#1396).
- Settings accepts an OpenRouter description model with no listed request fee,
  and automatic descriptions no longer apply placeholder, praise-heavy, cut-off
  or marked-up rewrites. No clean rebuild is needed (#1400).
- OpenRouter checks work however large the model list grows; timeouts,
  oversized answers, data-policy refusals and too many images each get their
  own reason and remedy in Settings and setup (#1330, #1331, #1332).
- Setup describes iTunes as a check of an ebook's title and author against
  iTunes audiobook listings. An audiobook inspection with no recording facts
  fails that item instead of being planned without them (#1303).
- A later provider throttle can lengthen a retry wait but not shorten it, so a
  pacing pause no longer uses up a recovery attempt (#1318).
- A review case's history shows decisions and description choices in the same
  order on every read (#1209).
- The activity projector's events now reach the service log as JSON lines
  (#1304).
- Renovate moves Node, Python and uv pins together in one pull request; a new
  Node major or Python minor version waits for approval (#1177, #1448).
- The standalone Attention page is gone; Attention lives in Library. An old
  `/attention` bookmark opens Library with Attention open (#700).
- The Audiobookshelf field-effect canary proves title, authors and language
  through real automatic decisions again, and its catalogue fake answers an
  operator book that carries its own ISBNs as a real catalogue would
  (#1427, #1545).
- Activity's page number field keeps focus when a filter change finishes after
  you have moved into it (#1554).

## 0.29.1 — Clarity and accessibility

- At 200% text the write-permission panel, Policy's preview actions and the
  Review complete card stay on screen; that card's heading comes into view
  clear of the masthead, and Activity keeps the focused pager control in view.
  Activity names languages, setup's dark mark meets contrast, and Activity
  chips, Details and setup's Change buttons are full targets (#1490, #1491).
- The masthead holds still as its status changes and scrolls away once taller
  than a quarter of the window. Library opens with its write handoff in place
  and stays current on reviews and Attention; saving settings moves nothing.
  At 200% text Activity, Policy, Settings and setup refusals stay in view, and
  words break only where they must (#1291).
- Review choices form one keyboard-navigable radio group, field tabs state
  their status in words, and a cover records in one tap with its pixel size and
  sources (#1290).
- Text meets WCAG AA contrast in both themes, controls are 44px targets, and
  focus stays put or returns sensibly after commands, failures and drawers
  (#1288).
- Setup and sign-in failures name what went wrong, the address and one remedy;
  setup suggests providers per library and confirms each step (#1287).
- The workspace opens in your saved or system theme without a light flash, uses
  the self-hosted Inter typeface and one style for main actions (#1289).
- Labels, states and reasons read in plain words: running times in hours and
  minutes, languages by name, sizes in MB and one date format (#1286).

## 0.29.0 — Owner trust and control

- Claiming a new instance needs the setup claim token the container prints in
  its log, so a network visitor cannot take ownership. Clean rebuild required
  for incomplete setup only (#1383).
- Wrong passwords slow only the client sending them, and new owner passwords
  need at least 12 characters. Clean rebuild required for the session database
  only, which signs every browser out once (#1384).
- A write Audiobookshelf could not be reached for is retried once the
  connection is back, without sending twice, and Activity says why a change
  waits or stopped (#1402).
- A write in progress completes when the system clock steps backwards, and a
  store holding rows outside the schema's rules is refused when opened (#1386).
- **Clean rebuild required.** You can enter a title, subtitle or publisher,
  choose genres to keep, change or withdraw a decision, and choose a replaced
  value again as Previous value (#1285).
- **Clean rebuild required.** Works no provider matched have their own Library
  lens, Not matched, with one reason each, and no longer count as No attention
  needed (#1407).
- **Clean rebuild required.** Descriptions Audiobookshelf stores escaped are
  recorded as verified and are no longer proposed again as their own text
  (#1424).
- **Clean rebuild required.** Accent-dropping or credit-prefixed contributors,
  promotional titles and praise-heavy descriptions are never written
  automatically; each stays your choice (#1283).
- **Clean rebuild required.** Activating a policy keeps each library's write
  permission, and a lapsed permission is shown with its reason (#1370).
- A policy activation with failures no longer blocks the next one, retry and
  Dismiss reach a clean end, and the impact preview marks rules it did not
  evaluate as "Not previewed" (#1369).
- Library counts come from one library-wide summary and name their unit, and
  the masthead and run summary describe preparation in the same words (#1284).
- Library and Settings show which sources limit or refuse lookups, how many
  wait and when they retry, with a link to add a key (#1282).
- Activity gathers a preparation's no-change checks into one "Checked N fields,
  no changes" row and loads again after a verified long write (#1281).
- The selected work stays on screen after edits, decisions and searches, and
  focus returns to the right place after retries and setup refusals (#1365).
- Reviewing write permissions keeps the checked libraries through refreshes,
  and an action after a session refresh succeeds on the first press (#1279).
- Checkpoint numbers state what each checkpoint delivers; the history is
  renumbered once (#1321).

## 0.28.0 — Audiobook discovery and admission

- Audiobooks are looked up only with Audible, Audnexus, AudioSilo, Open Library
  and Hardcover, and Hardcover and Open Library skip audiobooks known only by
  ASIN. Ebooks are unchanged (#1247).
- One slow or unavailable provider uses at most 20 seconds of an item's
  provider window, so later providers and cover downloads still run (#1248).
- **Clean rebuild required.** Audiobooks match an Audible recording despite
  series decorations or dotted-initial authors when runtime agrees within 90
  seconds; dramatisations and translations still do not match (#1260).
- **Clean rebuild required.** An audiobook Audible cannot find by title is
  searched by folder name, file title tag and shorter title forms, and a
  recording found that way is kept only when runtime matches (#1255).
- **Clean rebuild required.** A runtime-matched audiobook Audible refuses on
  title is looked up by ASIN on Audnexus and AudioSilo, and kept only when the
  answer names the same book (#1257).
- **Clean rebuild required.** Audiobooks enter the attention queue under the
  same conditions as ebooks; tag and ASIN fills alone no longer count (#1249).
- **Clean rebuild required.** Automatic audiobook metadata no longer drops a
  series from a title, replaces narrators with an unrelated cast or rewrites
  reordered authors (#1252).
- **Clean rebuild required.** An unresolved audiobook also offers its series,
  series position and a cleaned-up title from matched book evidence (#1253).
- **Clean rebuild required.** Descriptions with HTML closing tags are read
  instead of marked malformed, and credit lines, format words and placeholder
  languages no longer count as audiobook evidence (#1251).
- **Clean rebuild required.** Each audiobook report records why every provider
  lane ended and how far Audible's search went. The `schema-adopt` command is
  removed (#1258).
- Provider failures, throttles and recovery jobs write one value-free JSON line
  each to the service log (#1299).
- A startup failure reports the original error instead of an unrelated one
  (#1235).


## 0.27.1 — Application responsiveness

- **Clean rebuild required.** Library, search, Attention and work detail no
  longer slow as decisions accumulate, and repeat visits are faster (#1202).
- Activity keeps up with large batches of new history and answers sooner after
  a restart, while preparation runs alongside it (#1231).
- Opening Activity no longer makes preparation or owner writes fail with
  "database is locked", or stop preparation until a restart (#1225).
- Preparation slows far less while Library or Attention is open (#1224).
- Permission readiness and the pending-change list no longer slow as decision
  history grows (#1205).
- Library's write-ready notice appears with the first rows after a restart
  again (#1236).
- Library and Attention keep current rows in place, dimmed, while the next
  page, lens or search loads, and prefetch what the owner hovers or focuses
  (#1192).
- Reloads and return visits reuse the browser's copy of the application and of
  cover previews, and the application is served precompressed (#1193).

## 0.27.0 — First-run and review usability

- First-run setup lists what the deployment must supply, states password rules
  up front, and shows each refusal on its field with a cause and remedy
  (#1008).
- Settings keeps one draft across seven sections with a shared review-and-save
  tray; one theme rule and a cleaner phone layout span the workspace (#1034).
- **Clean rebuild required.** Setup and Settings recommend GPT-6 Luna for cover
  review, name the reviewer's model and show measured request costs (#1069).
- **Clean rebuild required.** Preparation reports per-run and per-stage
  progress, keeps failures apart from completed work, and survives restarts
  (#1012).
- **Clean rebuild required.** Owners can confirm a retained cover with a weaker
  match and revise it; acquired covers survive provider timeouts (#1078).
- **Clean rebuild required.** Empty ebook ISBNs, descriptions, series and
  genres, and audiobook descriptions and genres, fill from proved evidence
  (#1077).
- **Clean rebuild required.** Photo credits no longer replace authors,
  equivalent languages pose no false choices, and unchanged titles keep
  automation (#1083).
- **Clean rebuild required.** Policy preview and Library show refusal reasons,
  and owner actions take priority over background work (#1072).

## 0.26.0 — Audiobook decisions

- **Clean rebuild required.** Audiobooks with an admitted work identity get
  review cases for narrators, ASIN, series, description, language, title,
  authors (#966).
- Audiobook decisions apply through the guarded Audiobookshelf path; every
  library consent lapses on upgrade and Activity offers it again (#968).
- **Clean rebuild required.** Qualified audiobook Automatic choices cover
  title, authors, narrators, language, series and genres; writes are off by
  default (#967).
- **Clean rebuild required.** Audiobooks of several files are prepared as one
  item, and items with odd file names or no case complete normally (#965).
- **Clean rebuild required.** Complete chapter timing can support owner review
  when a provider omits the recording's running time (#1004).
- **Clean rebuild required.** An audiobook's media-health section states what
  each file's headers hold; a zero-byte file ends as unreadable media (#144).
- **Clean rebuild required.** Audible and iTunes covers get their own switch,
  and a provider cover is used only for an edition that provider observed
  (#957).
- Preparation and continuous application no longer stall on a recovery wake or
  on one no-change decision, and Activity stays available meanwhile (#993).

## 0.25.0 — Audiobook foundation

- **Clean rebuild required.** Single-file audiobooks yield local evidence such
  as ASIN, narrator, series, running time and chapters, via isolated `ffprobe`
  (#749).
- **Clean rebuild required.** Audible, Audnexus, AudioSilo and iTunes are
  keyless audiobook providers in Settings and setup; needs a `config-v7` file
  (#749).
- Malformed ASINs, invalid sidecars and contributors without a narrator role
  are no longer believed as audiobook evidence (#935).
- Prepared audiobooks no longer block scans in mixed-format libraries, have
  their own size limit, and are not re-read when unchanged (#936).
- The container check runs real-probe tests against the shipped `ffprobe`, and
  ADR-0061 records the audiobook provider posture (#929).

## 0.24.0 — Evidence economy and decided fields

- **Clean rebuild required.** Inventaire is a keyless ebook metadata and cover
  provider in Settings and setup; needs `config-v8` and new settings files
  (#883).
- Audiobookshelf can be reached over HTTP and the workspace served over HTTP or
  HTTPS; fresh deployments default to loopback HTTP under `config-v9` (#844).
- **Clean rebuild required.** Optional description advice is configured apart
  from cover review, with automatic application off by default (#892).
- **Clean rebuild required.** Titles differing only by decoration or accents no
  longer compete, and ebook titles are corrected apart from subtitles (#896).
- Automatic series fill refuses unproved work identity, keeps populated fields
  and never invents series numbers (#895).
- **Clean rebuild required.** ISBN, tag, description, author and language fills
  need proved work identity, and equivalent forms collapse into one choice
  (#897).
- **Clean rebuild required.** A sole confirmed ebook cover stays reviewable
  when sibling lookups time out, and is replaced only by a better-ranked one
  (#999).
- **Clean rebuild required.** Providers try ISBNs before title-and-author
  search and spend scarce quota where it helps; Library explains provider
  evidence (#882).

## 0.23.0 — Covers and responsiveness

- **Clean rebuild required.** The best confirmed cover is recommended without a
  reviewer; missing reviewer evidence reads unavailable, never clean (#864).
- **Clean rebuild required.** The owner can choose one optional cover reviewer:
  Codex device sign-in or an OpenRouter key and model (#872).
- Contained cover reviews stay within their process limit, and stale reviewer
  profiles are rejected at startup with a reason (#866).
- **Clean rebuild required.** One preparation run carries from setup into
  Library with stage progress, recent outcomes and reconnect state (#869).
- Owner login is remembered for up to 30 days and no longer waits on scan
  writes; upgrading signs existing owners out once (#862).
- **Clean rebuild required.** Google Books, Hardcover and Open Library requests
  are paced, waiting out bursts and resuming at the daily reset (#876).
- Activity reads stay responsive with immediate live updates, and deep Library
  and Attention pages stay reachable (#853).
- **Clean rebuild required.** An empty Subtitle fills automatically only when
  the book's own packaged metadata attests the provider value (#744).

## 0.22.0 — Full library

- First-visit owner-password setup and authenticated Settings cover
  connections, providers, libraries, limits, reviewer, server and appearance
  (#745).
- **Clean rebuild required.** Library offers owner choices only when an
  eligible alternative exists, and early works appear before preparation
  finishes (#830).
- Library links to readable per-work Evidence and History again (#829).
- Activity shows one row per change, searches displayed values, and survives
  one unreadable event (#788).
- Library explains terminal preparation failures, and preparation status stays
  available while preparation writes (#831).
- Library and Attention refresh as soon as an automatic capability is suspended
  (#794).
- Series memberships stated in an EPUB's package or front or back matter are
  recovered as evidence (#375).
- One malformed Audiobookshelf title no longer pauses a healthy connection
  (#797).

## 0.21.3 — Write-path truth and signal integrity

- A refused guarded write reports its real cause, startup recovery attempts
  every pending plan, and permanent refusals answer 409 (#677).
- **Clean rebuild required.** Provider-recovery and cover-stage failures name
  the actual fault, such as a full disk (#715).
- Type checking now covers tests and scripts, and test ports, mutation results
  and CI qualification report their real state (#693).

## 0.21.2 — Documentation economy

- The container declares a health check, caps memory and processes, and
  publishes on `127.0.0.1:8443` by default; LAN exposure is the owner's choice
  (#738).
- Moving between routes no longer takes keyboard focus the reader already
  placed (#760).
- Documentation and the changelog are smaller, with one authority per rule, and
  a gate checks links and entry length (#717).

## 0.21.1 — Engineering health

- Path-based security decisions use the routed path rather than the `Host`
  header (GHSA-86qp-5c8j-p5mr), and Starlette and FastAPI are upgraded (#702).
- Failed field-effect claims report their own cause, so `claim_conflict` means
  a real concurrency conflict (#656).
- Faults are no longer mistaken for ordinary outcomes such as a wrong password,
  and malformed responses are refused as invalid rather than crashing (#698).
- A nested repository call undoes only its own writes instead of committing the
  caller's partial work (#658).
- Library's attention line reads "1 field needs attention" (#705).
- The test suite runs on pytest, and the backend is formatted, type-checked,
  dependency-audited and verified as merged `main` and as the container (#661).

## 0.21.0 — Real-library correctness and recovery

- Library is the per-work decision workspace with provenance and Evidence
  inline, reversible browsing, search as you type, and every work reachable
  (#642).
- Covers show whole at their own aspect ratio, cover-reviewer advice is ready
  in review, and a recorded choice can be changed until it applies (#644).
- Changes reach the open tab as they happen, and Library and Activity offer
  `Enable writes` naming every destination it covers (#641).
- Activity says what each change did in the owner's words, and Policy no longer
  reports an activation the owner never made (#636).
- An automatic decision that keeps the current value is recorded as `No change
  required` without a write (#599).
- **Clean rebuild required.** Subtitle, series, ISBN, author and
  publication-date decisions need stronger evidence and keep truthful
  owner-facing reasons (#595).
- A lost Audiobookshelf connection pauses only its own work and resumes from
  the retained checkpoint; Library shows only completed review packages (#638).
- Library and Attention stay responsive at 2,000 works, and idle preparation no
  longer rescans the whole database (#802).


## 0.20.1 — Protected interface implementation

- The protected Library review workflow opens on the first reviewable work.
  Choosing between the current and a proposed value takes one step, and a clear
  review-complete point comes before the next work. Recording a decision stays
  separate from applying it.
- The Library policy notebook shows one active policy and one draft in four
  chapters. A single action validates, snapshots and previews the whole draft
  before a reversible activation.
- Policy impact previews count only real changes and show each chapter's exact
  changed-field count. Each policy option explains its source, effect and
  abstention boundary in place.
- The owner-only Activity ledger is a paged, date-bounded and searchable record
  of review decisions, policy changes, safeguards, guarded writes and
  verification.

## 0.20.0 — Complete qualified ebook metadata decisions

- The metadata policy gains a rich-field vocabulary for manual preview:
  subtitle, series, list operations, bounded description text, and exact
  ISBN/ASIN choices.
- Series, exact ISBN, genres and tags, and safe plaintext descriptions can be
  set to decision-only Automatic. Tags are off by default, and every other rich
  option stays manual.
- Subtitle is not qualified for Automatic, `explicit` stays human-only, and
  narrators and cover are excluded.
- Rich metadata evidence is kept for manual review without widening automatic
  authority.

## 0.19.0 — Owner-confirmed semantic cover decisions

- The installed review product supports owner-confirmed cover decisions. A
  cover field shows the current cover and up to 12 safe alternatives, and the
  owner can keep it, pick an alternative, or take no action.
- When configured, the contained cover observer and the deterministic cover
  policy run as advisory evidence only.
- The source-only cover workbench is consolidated into one maintainer review
  package.

## 0.18.0 — Semantic cover decision workbench

- A source-only contributor workbench classifies each retained cover's identity
  as verified, plausible, unknown or conflicting. It makes no provider calls
  and has no write authority.
- Report-bound covers become deterministic, metadata-free PNG previews that are
  byte-identical across platforms. They pass to a sandboxed contained reviewer
  under fixed size limits.
- A small, closed vocabulary of visual observations feeds a deterministic cover
  policy. That policy can avoid promotional text or tie-in branding and can
  prefer a minimal composition. Unbound or invalid results fail closed.
- The contained reviewer retries one known transient CLI abort once, and every
  other failure stays terminal. Exact-head pull-request CI jobs run only for
  candidate commits.

## 0.17.0 — Interface fidelity restoration

- The authenticated interface returns to its Variant M design: an editorial
  shell, one Library destination with a paginated Attention queue that puts
  attention first, and phone layouts that keep the same information.
- Review detail records a decision for the current value or a specific value
  directly, with no submit step. If a response cannot be reconciled, the fields
  stay blocked until a fresh read.
- Policy is a notebook that shows one chapter at a time (Identity, Publication,
  Curation, Unsupported content). Activation follows an explicit sequence:
  validate, preview, impact, activate.
- Activity is again a readable guarded-work ledger, with explicit consent and
  readiness, scoped pause and revoke, and grouped recovery.

## 0.16.0 — Release-candidate simplification

- Library, Attention, review detail, Policy and Activity run in one persistent
  authenticated React shell at their existing URLs. Node is excluded from the
  wheel and the container.
- The only installed command is the authenticated `review-serve` launcher.
  Catalogue, report, batch, proposal and contained-reviewer tools move to a
  source-only contributor workbench, and the retired shadow-review workflow is
  removed.
- Browser workflows go through one application boundary of named operations.
  Unconfigured controls report `unavailable` instead of a persistence failure.
- Activity consent covers the eligible fields when others are unavailable, and
  it names the exact destinations. A returned automatic field stays on manual
  hold until the requested scan completes.

## 0.15.0 — Continuous guarded application

- Explicitly consented Audiobookshelf libraries receive continuous guarded
  application. Human and qualified automatic decisions share one 14-destination
  kernel with exact-field value guards, pause and revocation, durable manual
  holds, and restart recovery.
- Each Audiobookshelf write reads current state first and is checked by reading
  it back. An authentication failure suspends the connection, and a permission
  or field fault suspends only the affected destination.
- Audiobookshelf has no compare-and-swap, so a documented same-field
  lost-update window remains.
- The single container has startup, readiness and liveness checks, graceful
  draining, scoped incidents, and previewable redacted support bundles. It runs
  non-root with one volume, one HTTPS port and read-only media.

## 0.14.0 — Quiet background metadata decisions

- The owner can ask for a library to be prepared progressively in the
  background. Scans run at first start and on an interval through a persisted
  two-lane pipeline that survives restarts, still decision-only and write-free.
- The metadata policy has a draft, a preview and an activation step. An exact
  reviewed draft activates in one atomic cutover, and affected cases return
  through review.
- Qualified policy defaults create decision-only automatic dispositions. Owner
  pause, safety suspension and recovery keep unresolved fields in human
  Attention.
- The shell gains a compact activity popover with pause, resume and retry.
  Public CI is split into fast-source, installed and browser jobs behind one
  gate.

## 0.13.0 — Authenticated human-exception review

- `review-serve` is an HTTPS-only authenticated review server with a validated
  certificate, an owner-only key, opaque SQLite sessions and Argon2id
  verification.
- The owner can browse Library lenses and an exact-field Attention queue. They
  can record `accept`, `keep_current` or `reject` on an unresolved field, and
  the decision and its audit event commit together.
- Each case, Library page and Attention page is read from one consistent
  snapshot. Evidence loads in pages, and a retried decision replays its
  original acknowledgement.
- The interface follows the Variant M design from phone to desktop widths. The
  theme is kept in a presentation-only cookie.

## 0.12.0 — Shadow decision qualification

- `shadow-decision-preview` produces one deterministic decision per proposal
  for a current ReviewCase. It chooses manual on ambiguity, conflict or
  incomplete evidence.
- A fixed catalogue of allowed shadow-review actions with exact citations is
  built before any provider call. Insufficient or out-of-catalogue support goes
  to manual review.
- New field policies cover several fields: - publication dates, kept at their
  strongest supported precision - language and publisher, with ISO 639 aliases
  and an acceptable-choice outcome - dependent title, subtitle and series
  combinations
- The qualification reviewer runs with disposable provider state, kept apart
  from the primary credentials, and accepts reviewer JSON with minor formatting
  differences.

## 0.11.0 — Reviewer evidence quality

- Google Books joins Hardcover and Open Library as a report-only metadata
  provider. Each distinct valid local ISBN family is searched in its own lane,
  alongside one title-and-author lane.
- Provider failures use one closed, safe failure taxonomy. Narrowly classified
  transient failures retry within fixed bounds, and Hardcover GraphQL errors
  count as unavailable, never as success.
- EPUB evidence recovers contributor roles, publication dates, subtitle,
  publisher and imprint from front and rear matter. ISBN recognition is
  stricter, and an `Unknown` creator never replaces the authors on its own.
- Publication dates keep their precision and compatibility. Titles and creators
  that differ only by closed normalizations (case, whitespace, punctuation,
  `Family, Given`) count as agreement.

## 0.1.0 to 0.10.0 — Foundations

- Configuration names explicit Audiobookshelf connections, libraries, read-only
  mounts and provider connections. A read-only current-book catalogue supports
  bounded refresh and inspection.
- `metadata-report` builds immutable, replayable evidence reports from
  Audiobookshelf, an isolated EPUB inspector and Hardcover, stored append-only
  in SQLite. The runtimes from before 0.4 are removed.
- EPUB evidence keeps the ordered package, opening-matter and bounded
  rear-matter evidence, duplicates, and publisher and imprint roles.
  Book-producer credits are excluded from contributors.
- Each ISBN claim is classified as accepted, associated, unrelated, invalid or
  unresolved. Acceptance is claim-local, and collisions between provider works
  stay unresolved.
- Open Library is an independent evidence provider. Report-only cover evidence
  and a bounded cover gallery keep private, content-addressed originals and
  previews.
- Catalogue evidence batches support preview, immutable manifests and serial
  execution. An Open Library batch is limited to five entries.
- `proposal-set-create` creates immutable, explainable proposals for the 16
  Audiobookshelf destinations. Review admission keeps exact-current cases, and
  a qualification-only, sandboxed Codex shadow-review path is added.
- Databases accept only an absent or the exact current schema, with no
  migrations. Installed-wheel qualification builds and tests from the exact
  source.
