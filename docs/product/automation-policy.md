# Automation policy

For each metadata field, Mechanical Librarian decides automatically, asks you,
or leaves the field alone. It applies the standard in
[Decision quality and human attention](../../PRODUCT.md#decision-quality-and-human-attention).
How you see and change these decisions is in the
[review experience](review-experience.md).

## Principles

- Mechanical Librarian decides each field separately. It never accepts or
  rejects a whole item.
- Embedded file and audio evidence is first-class evidence.
- Reasonable evidence is enough when credible sources agree and no material
  conflict remains.
- No-ops, clearly worse values and inapplicable fields are rejected
  automatically.
- Only choices the evidence cannot settle reach Attention.
- Automatic decisions stay visible in History and Activity.
- Deletion, duplicate removal and other destructive operations are never
  automatic. They need a separate review and your explicit permission.
  Metadata is never written into media files ([scope](scope.md)).
- Curation never blocks reading or listening. Poor metadata, an unavailable
  source or a failed step leaves the item available with its earlier metadata.

The tolerance covers uncertainty about the book only. Checks on credentials,
write permission, current values, supported writes, backups, read-back and
recovery still apply, as do your decisions and your Ask me and Ignore settings
([PRODUCT.md](../../PRODUCT.md#decision-quality-and-human-attention)).

## Automatic, Ask me and Ignore

Each policy field has an option, which says how a value should look or be
chosen, and one of these settings:

- Automatic records a decision without you, but only when that exact option is
  qualified for that kind of media (see [Qualification](#qualification)).
  Otherwise the Policy page says Automatic is not offered.
- Ask me offers you every eligible choice. The field joins Attention only when
  a real choice remains. ASIN has one [exception](#identifiers).
- Ignore leaves the field unchanged. Its proposals are marked
  `policy_ignored`, with no Attention row and no automatic decision. Your
  accepted or typed choice there, not yet written, is still written while
  Audiobookshelf holds the value you saw, except a chosen cover or a
  description you wrote yourself. The title is decided as if Subtitle or
  Series were on Ask me.
  When you set the field to Ask me or Automatic and activate the policy, a
  finished work is prepared again from the evidence already kept, so the
  field is then asked or decided.
- Not supported leaves the explicit-content flag unchanged. It is fixed while
  the flag's option is `unsupported`.

An Automatic decision only records a choice
([ADR-0036](../architecture/decisions/0036-qualified-decision-only-automatic-policy.md)).
Writing it to the library needs write permission, unchanged evidence and
library values, a backup and a read-back check
([ADR-0037](../architecture/decisions/0037-origin-neutral-guarded-field-effects.md)).
Your decision on a field always overrides Automatic and holds the field,
whatever the mode or setting when you gave it, on every later read until you
choose Resume automatic handling and its checks finish. Attention asks a field
you have not answered when you or another tool changed the value Mechanical
Librarian last wrote or kept in Audiobookshelf. Automatic decides nothing for
it, and it offers Resume only after you answer. The field offers Resume while
Automatic is on and it is set to Automatic; the description offers it only
while **Automatically apply ready description advice** is on as well
([ADR-0085](../architecture/decisions/0085-owner-entered-values-withdrawal-and-reselection.md),
Amendments 1 and 7;
[ADR-0115](../architecture/decisions/0115-let-automatic-write-the-chosen-advisers-descriptions.md),
the #2354 amendment). A later read that gives the work a new case keeps your
answer on a field when that case asks the same question, and writes a choice
not yet written once. It asks you again when the choices or the value in
Audiobookshelf changed, even where Automatic decided the field there. With no
choice to make, the field reads as decided, and an answer not yet written is
still written once; if Audiobookshelf has another value by then, or the write
was stopped, the field asks you again. Title, subtitle and series are
each asked again for their own choices and value only, unless Book matching
changed. For a description you chose from
the adviser, the choices are its sources' descriptions and your cleanup
choices. A change of reviewer model alone does not ask it again, and the
work's page shows the kept description as your choice even with no
description adviser set up. Withdrawing a
decision gives the field back to your answer from an earlier read, if there is
one, and Automatic stays off it; otherwise Automatic decides it from the next
read. After Resume automatic handling, Automatic's decision for the field, if
it has one, replaces yours, which can no longer be withdrawn unless the Resume
fails. A decision Automatic made before you last left Automatic doesn't count:
it decides nothing now
([ADR-0036](../architecture/decisions/0036-qualified-decision-only-automatic-policy.md)).
Clearing a subtitle, publisher, genres or narrators is an answer like any
other: it holds the field and ends a pin on it. The cleared field can be
pinned, so a source still offering a value does not ask again
([ADR-0105](../architecture/decisions/0105-going-back-after-a-write.md)).

### Pinned fields

You can pin one field of one work at a value: the one the library has, an
empty one, or one you have just chosen. A pin is an owner decision that writes
nothing itself; a value you chose is still written as usual. While the library
shows the pinned value, the field stays out of Attention whatever its setting
or reason, Automatic decides nothing for it (a title and subtitle split counts
as one), description advice adds nothing, Book matching does not ask it again
and your pin blocks every write. If a later read shows another
value, the field returns to Attention with the pinned value beside it, and
Automatic still decides nothing; pinning the new value or Unpin settles it.
Unpin removes the pin but keeps your answer, so Automatic writes nothing for the
field until Resume automatic handling. Where the field is Automatic and you
only pinned it, Automatic still decides it on that work and later ones where
it has something to decide, and the field then reads as decided. Otherwise a
pin taken back reads as if you had not pinned it, or, for a field set to
Automatic, in Preview as held. Choosing another value ends the pin. A field has no pin while a change that is not your own standing answer waits to be written, after
Resume automatic handling until you choose again, on a description while your
choice of the adviser's text stands, unless a later scan found it written and
carried it forward, where the library's value could not be
read, and on covers
([ADR-0085](../architecture/decisions/0085-owner-entered-values-withdrawal-and-reselection.md),
Amendments 2 and 6).

### Built-in policy

Each field's default option is marked (default) in
[options and defaults by media](#options-and-defaults-by-media). Every field
defaults to Automatic except `tags` (Ask me) and `explicit` (Not supported).
`asin` fills only an audiobook's empty ASIN; an install set up while it asked
keeps asking. A library may override any field, only from a configuration
file: the browser refuses a save that changes an override.
Choosing an option with no
automatic effect while the field is Automatic changes it to Ask me.

### Modes and suspensions

Policy runs in one of three modes: Human review, Preview or Automatic.
Automatic decisions are recorded and written only in Automatic. Preview records
what policy would do without deciding or writing.
Turning on Automatic reprocesses the works already prepared, decides each from
what Preview showed, then writes those decisions under your write permission.
An automatic decision recorded before you left Automatic decides nothing
afterwards, so it keeps no field out of Attention.

Automatic stops when something fails. While automatic decisions are paused or
suspended, work that would be automatic waits in Attention. If recording
automatic decisions fails for one category, only that category is suspended
(`automatic_admission_failed`). Any other recording failure causes a global
suspension (`automatic_authority_failed`), which stops Automatic for every
field. In Policy, Release the hold on Automatic or on one category ends it,
which writes nothing by itself ([review case operation](../operations/review-case.md)).

### Policy preview

The impact preview compares the active and draft policies on at most 20
current works, read at one moment. It changes nothing and does not read
Audiobookshelf again. It covers all 14 fields. A change Automatic would leave
to you is shown as left to you. A cover is described in words,
from the comparison already made; no image is read. On an audiobook, a title
or subtitle that Automatic holds back because it decides the two together is
shown as left to you, and a draft that changes only Subtitle lists the title
too. Activating still checks that the active policy has not changed, or
been reactivated, since.
Neither step grants write permission.
How you read a preview is in the
[review experience](review-experience.md#policy). Activation is in
[review cases](../operations/review-case.md#policy-activation).

## Qualification

An option can be Automatic only when a current qualification record names its
exact operations ([qualification records](rich-metadata-qualification.md)). An
ebook record never qualifies an audiobook option, or the reverse
([ADR-0073](../architecture/decisions/0073-audiobook-decision-qualification.md)).
On an audiobook, Automatic is withdrawn from every field the audiobook record
does not name. Those fields are your choice and never cause a suspension. A
proposed value stays available to you whether or not it is automatic.

### Options and defaults by media

"Fill" needs a field known to be empty. A description holding only a
placeholder, or cut off with "…" where the new text completes it, counts as
empty. "Preserve" records no change. Each operation still needs its own evidence and an up-to-date library value. An
audiobook "none" never takes the ebook entry.

| Policy field | Option | Ebook | Audiobook |
| --- | --- | --- | --- |
| `title_layout` | `preserve` | fill or replace | title: fill, preserve, replace |
| `title_layout` | `title_and_subtitle` (default) | fill or replace | title: fill, preserve, replace; title/subtitle pair |
| `date_precision` | `year` (default) | fill or replace | publishedDate: fill |
| `date_precision` | `full_date` | fill or replace | publishedDate: fill |
| `language_rendering` | `display_name` (default) | fill, respell or replace | language: fill, normalize, preserve, replace |
| `contributor_names` | `preserve` | fill or replace | authors: add, fill, normalize, preserve, replace |
| `contributor_names` | `canonical` (default) | fill or replace | authors and narrators: add, fill, normalize, preserve, replace |
| `publisher_preference` | `publisher` (default) | fill or replace | publisher: fill, preserve |
| `publisher_preference` | `imprint` | none | none |
| `subtitle` | `fill_empty` (default) | fill | subtitle: fill |
| `subtitle` | `corroborated_split` | none | subtitle: fill |
| `subtitle` | `replace_descriptive` | replace | subtitle: preserve, replace |
| `series` | `primary_narrative` (default), `source_order`, `all_qualified` | fill | series: fill, preserve |
| `series` | `add_qualified` | none | series: add, fill, preserve |
| `series` | `replace_qualified` | none | series: fill, normalize, preserve, replace |
| `genres` | `fill_empty` (default) | fill | genres: fill, preserve |
| `genres` | `add` | add, rename or remove | genres: add, fill, normalize, preserve, replace |
| `genres` | `replace` | replace | genres: add, fill, normalize, preserve, replace |
| `tags` | `off` (default) | none | none |
| `tags` | `fill_empty` | fill | tags: fill |
| `tags` | `add` | add | tags: add |
| `tags` | `replace` | replace | none |
| `description_fill` | `safe_plain_text` (default) | fill | description: fill, preserve |
| `description_fill` | `google_visible_text` | none | none |
| `description_fill` | `replace_safe_plain_text` | none | description: fill, preserve, replace |
| `isbn_form` | `preserve_exact` (default) | fill | isbn: fill, preserve |
| `isbn_form` | `prefer_isbn13` | fill or replace | isbn: fill, normalize, replace |
| `cover_order` | `fixed_source_order` (default) | fill | cover: fill |
| `asin` | `preserve_exact` (default) | none | asin: fill |
| `asin` | `ebook_manifestation` | none | none |
| `explicit` | `unsupported` (default) | none | none |
| `explicit` | `adult_product` | none | explicit: fill, preserve, replace |

The Policy page calls `contributor_names:preserve` "Ask me about narrators"
and `title_layout:preserve` "Ask me before splitting a title": on an audiobook
each leaves that change to you. It calls `date_precision:year` "Year only for
audiobooks".

## Evidence

Fixed rules decide. An AI reviewer only recommends among the proposals it is
given ([ADR-0004](../architecture/decisions/0004-ai-is-untrusted.md)).
Mechanical Librarian checks the library's current values to spot no-ops and
later changes, plan a write and check the read-back. As evidence, they are one
source among others. Local evidence can settle a field when policy allows it. A
field that needs independent source evidence goes to you when that is missing.
Everything else works with every source turned off.

Evidence is judged on whether it applies, is independent and is contradicted,
not by one confidence score. It includes the EPUB package metadata, opening
pages and identifiers in the file, and audio tags, chapters and duration.
Spoken credits join once the planned [opening-audio
evidence](opening-audio-evidence.md) exists. Evidence also includes the
library's current values, catalogue records for the same work or edition, and
another format of the same owned item. No embedded or catalogue value is
automatically right for this edition.

Book matching in Policy, set wider than "Confirmed matches only", also counts a
source record with the book's title and author as the same work for the title,
subtitle, authors, description, genres, tags, series and cover. Automatic fills
an empty description, genre list or [agreed series](#series) from such a record
when confirmed matches cannot. Its other values are offered only in fields Automatic does not decide,
and take no part in an automatic choice until the qualification in #1418
passes. Edition details need a confirmed match
([ADR-0096](../architecture/decisions/0096-owner-chosen-work-identity-strictness.md)).

A work you linked to a source record is read through that link, and the
record's title and authors replace the file's own when other sources are asked
([ADR-0104](../architecture/decisions/0104-owner-identity-links.md)). The
records the link brings in count like any other match, at every Book matching
level and for every field, including a recording whose running time only you
accepted ([Find this book](find-this-book.md#after-a-link-changes)). A record
naming another book than the linked one decides nothing, and a title or author
that would go against the linked record is left to you.

Agreement counts only between independent sources. Several metadata sources
repeating one upstream record are one source, and so are package metadata and
front matter from one file. Equal values become one choice after normalising.
Identifiers are compared only within compatible types, after converting between
ISBN-10 and ISBN-13. Deciding one field never decides another.

Ambiguity raises the evidence needed to replace a value: generic or very short
titles, initials for author names, swapped fields, conflicting series orders
and leftover release-name text. Case, spacing and typography differences from
a fixed set, and one author written "Surname, Forename", count as agreement
only when the complete, ordered creators and roles stay intact
([ADR-0018](../architecture/decisions/0018-closed-title-creator-comparison.md)).
A creator with no stated role can only confirm a complete list of named authors
that two sources agree on, and never becomes an author.

A failed, refused, malformed or empty source response is never evidence that a
value is absent, and never vetoes a value supported elsewhere.

### Source lookups

Each report records which source lookups it needs and the state of each
([metadata report](../operations/metadata-report.md)). A failed lookup that may
answer differently later is retried under the [recovery
rules](../operations/provider-recovery.md), which also say what waits for you.
Finished books are [searched
again](../operations/metadata-report.md#after-the-report) on a schedule. One
lookup never blocks unrelated local evidence or another lookup.

### Empty fields

Automatic fills an empty series, description or genre list when one source
record giving the value proves it is about this book and none describes another
work. The proof is the work match or, for a record from a lookup by the book's
own ISBN, the series rule of
[ADR-0070](../architecture/decisions/0070-isbn-backed-series-identity.md). Such
a record also proves an ebook when only the writing differs: up to four labels
on the book's title ("A Novel", a series the record does not contradict), or an
author's initials, accents, word order or middle name (#2900, #2998). A record
that agrees but proves nothing neither helps nor blocks, and one the book's own
ISBN or ASIN lookup returned never counts as another work (for empty genres,
one that names another work competes only if it proves the book). "Culture Book
8" agrees with a record naming that series and position. A failed lookup the
value depends on leaves the field to you, and so does:

- one book's place in a series for a title naming several books ("Books 1-3")
- a book or record named as a prologue, excerpt, sample or part, except a
  record's own "Part 2" when it puts the book second in a series
- a record naming an adapter or calling itself an adaptation
- a translation, unless the book's language is known and the record states
  that language
- a record in a language other than the book's known one (an audiobook
  description or genre list drops that record instead). For a series, a
  stated language outranks the store
- a single series holding an author's name

Fixed words in titles, subtitles, edition statements and contributor roles mark
a part, translation or collection, and one they do not name is not refused.
"Translation" and similar words in a title count only as an edition label, not
in a name such as "Lost in Adaptation".

### Why nothing was chosen

When Automatic chooses nothing for a field, it records the first reason that
applies. The reasons include no usable value, sources that disagree or are too
few, a value for another work, an unproved link to this work, an unusable
current value, a current value no source confirms, and a kind of change
Automatic is not offered for. When the sources do not confirm an ebook's ISBN
for its edition, the reason says so. For an audiobook with an empty ISBN the
order is unreadable or incomplete evidence, conflicting ISBNs, a weak link to
the recording, an unreadable source, then no ISBN. Library and Evidence show
this recorded reason. When no specific reason was
recorded, they say so, unless the field's note in Library already says the
sources disagree; that never means evidence is missing or the sources
conflict. A choice that does not ask may give only its own reason, in Library.
A value changed in Audiobookshelf gives only that reason; otherwise a
suspension is said first.

## Title

A useful title from a metadata source wins when evidence ties it to the same
work and nothing material competes. One reliable source can be enough
([ADR-0075](../architecture/decisions/0075-independent-evidence-led-titles.md)).
A valid checksum alone does not link an ISBN to the work. How titles are chosen
is in the [ProposalSet](../operations/proposal-set.md#titles). Disagreement
among file, package and Audiobookshelf titles cannot by itself veto stronger
evidence. A title that differs only by a dropped leading `The`, `A` or `An` is
the same title. The form with the article is kept or chosen, and the bare form
is never offered. "The" and "A" still make different titles. Titles and author
names that differ only by a straight or curly apostrophe, or by a spelling
their script treats alike ("ö" and "oe"), are the same, and the library's form
is kept. Subtitle and series are decided in their own fields. Material conflicts
over the work, authors or title go to you. A proposed title that drops accents
or other marks from the current title is never automatic. Neither is one that
uses none of the current title's writing systems, such as "Chaika" or "The
Seagull" for "Чайка", or that moves its article behind ("Tower, The"). A title
with no letters, such as "1984", is unaffected, and one that only adds
accents is a replacement. A title withheld this way still counts, so a
different replacement beside it is your choice.
Keeping the current title is unaffected: when sources support it, it is kept
automatically, even if one drops its accents.

When sources spell one title the same but for small and capital letters, the
title is offered as most of them spell it. A title all in capitals is offered
only when no source spells it otherwise. On a tie, a spelling in both small and
capital letters comes first.

Ebook automatic title replacement has three qualified operations:

- `isbn_creator_supported`: an ISBN linked to the work plus a complete ordered
  creator match. It never shortens "Stone Saga, Book 2" to its series' name.
- `provider_consensus_noise`: exactly one local title with one reversible noise
  pattern, the identical clean title from at least two independent sources,
  and no dissent. A colon subtitle is chosen only when its suffix is kept as
  the subtitle field. Of bracketed suffixes, only `[retail]` and a bracketed
  valid ISBN, such as `[ISBN 978…]`, qualify. Automatic abstains on others.
- `decoration_tidy`: two source-backed alternatives that differ by one
  decoration from a fixed list, removed in exactly one grammar step. Every
  source title must take one of the two forms, and at least as many sources
  must state the plain form as the decorated one. If the current title is
  already plain, it is kept and nothing is written
  ([ADR-0067](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md)).

The [written-form rules](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md#titles-authors-and-covers-that-differ-only-in-how-they-are-written-2250)
decide a title these leave asking only over how it is written: it is kept, or takes the sources' agreed or tidied title. Without ISBN records only
spelling or one decoration changes, and series text goes only when the book
keeps the series. Edition names and the book's heading stay. On an audiobook, Audible and
Audnexus count as one source.

A supported title that stays the same records one Automatic no-change decision
with no write or plan, so the checks before a write do not apply
([ADR-0079](../architecture/decisions/0079-supported-title-preservation-and-recovery.md)).
When the only eligible title equals the current one, in any letter case, it is
kept this way only if both cite the same evidence and neither is part of a
combination. Otherwise it stays your choice. When the current title and a
different one each have enough support to be chosen, the title is your choice.

When the ISBN and title conflict on something material, the title stays your
choice even if a proposed value equals the current title. The current title is
kept when two or more sources state it and outnumber every other; your file and
two sources state it, one found by the book's own ISBN, and one source
disagrees; or no other title is offered, nor given by its ISBN. The last two
are for ebooks, and still ask when a record that agrees is of another edition. Automatic records the conflict
without suspending automatic titles.

A series name that equals the title (whole normalised tokens) may fill an empty
series beside a kept title. So may one within the title's own words. That
grants no title change, sequence exemption or series merge.

## Authors and narrators

Authors may be filled, normalised or corrected when identity evidence supports
the people and roles. Order and capitals are kept, new names last: the same
authors in another order or in other capitals are a preservation, never an
Add. A package creator
placeholder cannot qualify an authors proposal on its own. Authorship
conflicts, unmappable roles and ambiguous collective or pseudonym choices go to
you.

`contributor_names:canonical:provider_consensus_display` changes how a name is
written only when two independent sources agree on one exact form and the
local form is the only dissent. Only the contributor-display qualification
record qualifies it, and ordinary `contributor_names:canonical` gains nothing
from that record.

On both media, author lists that differ only in how names are written name
the same people. The current spelling is kept, and only a `Last, First` name
is turned round, as two sources or the book's own ISBN record write it,
accents kept
([ADR-0067](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md#titles-authors-and-covers-that-differ-only-in-how-they-are-written-2250)).

On both media, a proposal that only drops or moves accents of the current names
keeps the current spelling. Any other proposal that drops or moves a name's
accents is never automatic, and one that adds accents is a replacement. The
letters ł, ø, đ, ı, ħ, ŧ and ß count as carrying marks, so "Peter Weiss" never
replaces "Peter Weiß" automatically. Nor does a form of a current name in
full-width or half-width letters ("Ｐｅｔｅｒ"). A list withheld in either way
still counts: when another list leaves out a current name that it has, or writes
that name with other letters ("H. Finch" as "Harold Finch"), neither is chosen
and you decide. You also decide when the chosen list does either while
another offered list has every current name. A
proposal with a credit line ("Narrated by …", "Read by", "Narrator: …") is
never automatic and is offered as the source's exact text. A current value with
a credit line may still be replaced by a plain cast.

Narrator changes need `contributor_names:canonical`, not `preserve`. A narrator
replacement goes to you when the file's own narrator credits share no name with
the source's cast. A file tag naming several narrators is never split.

## Subtitle

Ebook `subtitle:fill_empty` fills an empty subtitle only with a metadata
source's value that another source confirms. That source is the book's own
packaged subtitle, or a colon segment from another source's work title under
the [segment rule](../operations/proposal-set.md#subtitles). A source never
confirms itself. For an empty subtitle, `A Novel` and `Stories` are generic
marketing and never become a proposal, even when the book's own package states
them. When Subtitle is Automatic, the fill decides the subtitle unless an
automatic title and subtitle split already covers it.

Audiobook subtitles may fill an empty value. On either medium,
`subtitle:replace_descriptive` replaces a subtitle that is only an award,
bestseller or adaptation announcement with descriptive text; an ebook still
needs a second source for it. Marketing copy, such as "The million-copy
bestseller", is never written as a subtitle for you. A proposed title is never automatic when any part is such an
announcement. A part follows a colon, an underscore and a space, a spaced dash,
a comma or a semicolon, or sits in parentheses or square brackets. A current
title holding one may still be replaced by a plain title.

On either medium, a subtitle that only restates the series is never filled or
replaced for you. It stays your choice. Such a subtitle is a position the
series rules read, such as "Saga, Book 3" or "Saga #2". It can also be a stated
series name in a fixed frame: "A Saga Novel", "Book 3 of Saga", "The Third Saga
Novel" or "Saga 4". A series name is stated when the book's series field, a
source or a proposed series gives it. Other wording is left alone, so "A Tale
of Saga" can still be written.

An empty subtitle from one source, which nothing in the file confirms, does
not ask, even when it repeats the title or restates the series.

A confirmed title and subtitle split needs `title_layout` and `subtitle` both
Automatic, each with a current decision and write permission. Other
subtitles follow `subtitle` alone. One request
writes the pair, and both read-backs must match. A partial or uncertain result
is read back and settled like any interrupted write.

## Series

Automatic series fills empty fields only and keeps existing memberships. One
metadata source can tie the series to the work. A missing or blank number stays
missing.
Malformed chosen evidence, or a failed lookup it depends on, makes Automatic
abstain. Unrelated sources cannot veto. When exactly one source's list contains
each other proposal as a compatible subset, it may be chosen, also in Ask me,
with its exact order and values. Sources that list the same series with the
same numbers in different orders give one list, in the order most of them give;
on a tie, the same order is kept on every read. A list that only reorders the
current series and numbers keeps the current value. Other lists are never
merged. A leading `The` and a trailing `Series` or `Trilogy` are ignored in comparing
series names. Known positions must agree exactly or as unsigned
decimals. Names are never fuzzy-matched, sources never ranked and numbers
never guessed.

Under `primary_narrative`, `source_order` and `all_qualified`, an ebook with no
series gets every series of the chosen list, in its order, with the numbers the
source gives. An audiobook gets the first listed
([ADR-0119](../architecture/decisions/0119-one-identity-for-each-series.md)).
A list of several is left to you, to accept whole, when:

- another list holds a series this one lacks;
- the title gives one of them another number;
- one is named after an author: it holds the author's name, or is that name or
  a word of it with "verse" or "universe" and one source alone gives the list. This
  also stops a series offered alone, on an audiobook too;
- two of them differ only in ways Audiobookshelf does not keep, such as capitals;
- a record that gives the list is not proven to be this book.

Audiobookshelf keeps series in its own order and may use another book's
capitals. The same names and numbers count as written, and are not read as a
change of yours. An empty series is also left to you when two records proven to
be this book name different ones.

Otherwise, `primary_narrative` and `source_order` first fill an empty series
with the one the evidence agrees on. Two independent sources give its name and
whole number, and more sources than give any other series; or one does, and
the book's title names the series beside its own title, as in "Title: Saga
Book 3" but not "Children of Saga". Audible and Audnexus count as one. Another
number for it in a source, the title or the subtitle, a source title naming a
collection, a name ending in "verse" or "universe", and the refusals under
[Empty fields](#empty-fields) stop this rule. An ebook offered that series only
with others gets the one list that holds them, as above
([ADR-0097](../architecture/decisions/0097-keep-the-bibliographic-combination-gate.md)).

A series source must describe this work. A record already admitted as this work
or recording qualifies. Any other needs a successful lookup by the book's own
ISBN and the same complete, ordered authors. The book's title must also equal
the source's work title, equal its only edition title, or be that work title
plus one parenthesised series name that the same record states
([ADR-0070](../architecture/decisions/0070-isbn-backed-series-identity.md)).
Every record that lookup returned must qualify, except for an empty field
offered one series ([Empty fields](#empty-fields)).

Audiobook series Add keeps current memberships. Replacing the complete set is a
separate option and refuses conflicting series numbers.

## Publication date and publisher

Ebook dates follow the
[publication date rule](../operations/proposal-set.md): local evidence plus two
independent sources that agree with it at the selected precision. Year, month
and day precision survive both date options, the write and later reads. A
library date that already agrees with the sources and is more exact, such as
1997-10-11 beside 1997, is kept.

For audiobooks, publication means original work publication. Recording release,
copyright and edition dates do not vote. Year only fills an empty date with the
year alone. An audiobook that has a publication date keeps it. Publisher fills;
imprint does not. Publisher and imprint roles are compared separately.

## Language

Language names and codes are grouped before a choice is made, on both media
([evaluation rules](../operations/proposal-set.md#evaluation-rules)). Every
language is written as one display name, such as "English" or "Chinese
(Simplified)". A current value of the same language spelled another way, such
as `en`, `en-GB` or "Deutsch", is respelled automatically and never asks you.
Codes are read in any letter case. Beside a different language, a value that
only respells the current one is not offered. Region is not written, and script
disagreements stay your choice. No language is inferred.

A language is replaced when at least two independent sources name one other
language, on records an ebook's own ISBN reached or that are confirmed for an
audiobook's recording, and no source names the
current one or a third. Sources that repeat one record count
once, and each must have this title and author. The file may name the current language but no
third or unreadable one. Any other disagreement, like Norwegian beside
Bokmål or "Multiple languages", needs your choice
([ADR-0065](../architecture/decisions/0065-language-equivalence-classes.md)).

A current value of `und`, in any letter case, counts as an empty field and is
never offered as a choice. An empty language is filled with the language the
work's own file states. When the file states none, or states `und`, the field
is filled when at least two independent sources name one language and nothing
names another. Otherwise it needs your choice. An audiobook is also filled from its matched recording.

## Description

Ebook `safe_plain_text` fills an empty description, or one holding only a
placeholder, from one source record tied
to this exact work, whose text the description adviser also reads
([Empty fields](#empty-fields)). A local or embedded description can be
inspected but never
fills automatically. The text must be plain, must not consist of a
placeholder such as "N/A", a catalogue marker such as `(duplicate)` or a page
and size line, and must not be mostly quoted praise. A text ending at a visible
cutoff ("...", "…" or "--") is dropped, even the only one. Of several, the fixed order Hardcover, Google
Books, Open Library chooses, even with one unavailable. If one comes
from a source outside that order, Automatic abstains. Texts never combine.

An audiobook synopsis prefers a safe, non-empty summary over a short
description, which is used only when the summary is missing or empty. Among
equally preferred sources, a fixed source and record order decides. Length,
wording and votes never rank text. Unsafe or cut-off text is left out unless another
source completes it. Competing
text within one record stops automatic selection. A synopsis that is only a credit line, a
format word, a chapter or track marker, an encoder watermark, empty markup or
`n/a`, `none`, `unknown` or `tbd` describes nothing. It never fills, and under
`replace_safe_plain_text` a current synopsis like that can be replaced.

On both media, a description that opens with "Praise for", or that is mostly
attributed praise, is never automatic or recommended. Mostly means quoted,
attributed passages cover at least half its non-space characters. Nor is a
note under 200 characters opening with "Originally published" or "Includes an
excerpt", or a line under 100 opening with "Sequel to". A current description of
praise is kept.

## Genres and tags

The genres offered to you are read through the library's genre list: the
list Mechanical Librarian ships, with your changes in [Genres](genres.md) on
top. Each name a source sends means one genre on the list, two
when the name states both, such as "Romantasy" for Romance and Fantasy, or
none. A name the list leaves out or does not know is never offered. Audnexus
is read for its top shelf and the shelves under it. Hardcover's genres are its
readers' votes: a genre is read when it has at least three, and more than half
those of the book's most voted genre. Two sources that share a genre are offered as one list in the
list's order. Two that share none are offered side by side.

Automatic reads the same list. Fill only fills empty genres, and an
audiobook's genres of only format words. Tidy and add renames genres through
the list, removes names it leaves out, keeps unknown names and adds the
sources' genres when a source gives any. With none, it waits while a lookup of
the book failed, until a later search answers, and reaches only books that have
a review. A source that returned too many matches has answered. Replace puts the
sources' genres in place. A field is never emptied, and when two sources share
no genre Automatic leaves them to you. Tags copy one complete, ordered list
from a source tied to this work, with nothing added or renamed. Filling empty
genres needs a record that proves the list is about this book ([Empty
fields](#empty-fields)). Changing genres already set, or filling an
audiobook's list of only format words, needs only no contradiction, and
creator names that differ only in a fixed set of display forms count as
none. They do not prove the same work.

For audiobooks, a genre list holding only format words such as "Audiobook" is
empty, so fill-empty may fill it, and adding beside it is a fill. A proposed
list of only format words does not count. This is the one automatic fill beside
an audiobook with no accepted recording, when only one source list is offered,
in the book's language and without format words.

Compatible complete tag lists may be combined per source for fill or Add,
keeping your tags and every reference. Tags are off by default. While they are
off, no tags choice asks for review, whatever the field's setting. Tag
replacement is a separate option and never uses genres as tags.

An Audnexus shelf under the top one is read both as a tag and, through the
list, as a genre.

## Identifiers

Valid typed identifiers may be added under ordinary field evidence. A current
ISBN or ASIN that is not a valid one takes the same evidence, and a valid one
stated that way is offered as a replacement for you to choose. Automatic makes
no such ISBN replacement until its
[qualification record](rich-metadata-qualification.md#separate-records) exists,
and is never offered an ASIN replacement. Automatic keeps a valid identifier,
except with Prefer ISBN-13. It then replaces a valid audiobook ISBN only when
Audnexus states one ISBN for the identified recording, with an ISBN-13 form. It
writes a valid ebook ISBN-10 as the ISBN-13 of the same ISBN only when a source
accepted for this edition states that form.

One valid content ISBN establishes an edition only when an independent
source for that format returns the same canonical ISBN and the item, work and
media agree. Several content ISBNs, other-work claims, sources repeating one
upstream record, and edition, format, narrator, abridgement, dramatisation,
omnibus or cross-media conflicts stay unresolved. A spoken ISBN is audio
evidence, not a content ISBN. Choosing an ISBN does not depend on a cover image
([ADR-0080](../architecture/decisions/0080-isbn-evidence-without-image.md)).

An empty ebook ISBN has a second rule. It takes the ISBN the file itself
states when a source record for the same book states it too, or when the file
states it in both its package details and copyright page. The ISBN must be the only one on offer once ISBN-10 and ISBN-13 forms are joined.
The file must never label it print, hardcover or paperback, or label it
unclearly. Catalogue forms such as "pbk." or "cloth" count as print. The file
must not state it for another format, such as an audiobook or Kindle. The rule
takes no ISBN when the back of the book states a different ISBN, or names any
format on an ISBN's line or the line before it. It never takes a placeholder:
a repeated digit or 123456789X. No source record carrying it may belong to
another book, or go unchecked because this work lacks a title or a complete
author list. The rule replaces a current ISBN only when that ISBN is not a
valid one, and Automatic leaves that replacement to you. It never covers an
audiobook
([ADR-0080](../architecture/decisions/0080-isbn-evidence-without-image.md)).

Audiobook ASIN and ISBN operations need a confirmed link to the recording and
valid canonical values. ASIN fills only under `preserve_exact`. Automatic
leaves it to you when file and record narrators share no name, or the record's
title says Booktrack Edition. An audiobook
ISBN is not publisher-verified. Identifiers Evidence lists as not voting never
confirm a value.

An empty ebook ISBN does not ask when sources offer two or more editions'
ISBNs and the file does not single one out. An audiobook ASIN that a source
confirms for the recording is kept without asking, even under Ask me.

## Cover

A cover must belong to the same work but need not be the same edition, and UK
and US variants are interchangeable. Covers are chosen by fixed, measured rules,
without the optional reviewer
([ADR-0093](../architecture/decisions/0093-measured-cover-rules-and-current-cover-protection.md)).
Only covers confirmed for the same edition or book take part. The rules drop
the wrong shape for the medium (square art for an ebook; book-shaped art for an
audiobook when square art at least 300 pixels on its short side exists), keep
the sharpest copy of the same art, and drop covers under 300 pixels on the
short side. They also drop a cover from an edition labelled in a language the
library does not hold and, for an omnibus, the cover of one of its volumes.
What is left ranks same edition first, then pixel area, width,
height, source order and a stable reference. Sizes are read as the image
displays. The reviewer's notes can explain a cover but never put one forward,
rank it or approve it.

The current cover stays unless it has a fault: the wrong shape, under 300
pixels, unreadable, a sharper copy of the same art available, or an edition
labelled in a language the library does not hold. The faults apply whether or
not the current cover is confirmed; a match alone never replaces it
([ADR-0094](../architecture/decisions/0094-unconfirmed-current-covers-take-part.md)).
Unreadable means Audiobookshelf had no image for the cover or the image could
not be decoded. When Audiobookshelf did not return the cover this time, it is
kept until the next scan. A title that names a different book from most covers
holds the cover until the title is settled, and so does a current cover whose
own source names a different book, until you choose. A title written
differently from a source's, or one decoration away, is the same book
([ADR-0067](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md#titles-authors-and-covers-that-differ-only-in-how-they-are-written-2250)). Size alone never replaces
a readable cover that has no fault. You can keep a current cover Mechanical
Librarian could not read, whichever of these happened, and like any cover you
kept it is never replaced automatically.

Policy → Curation → Current covers says what happens to a current cover when
Cover is on Automatic:

| Replace a current cover | What happens |
| --- | --- |
| Only with a fault (default) | A cover with a fault is replaced. Other covers are kept. |
| When another is preferred | A cover is replaced when another is preferred, including a cover you set in Audiobookshelf. |
| Never | Covers are never replaced automatically. A cover with a fault gets a suggested replacement. |

Saving Current covers compares each prepared cover again on the next scan,
which the save requests.

Prefer the edition's cover, off by default, suggests a cover from the book's
own edition over a cover of the book in general; only When another is
preferred lets it switch automatically.

An audiobook's cover that is confirmed for its book is never replaced
automatically, because the check behind these switches held none
([ADR-0093](../architecture/decisions/0093-measured-cover-rules-and-current-cover-protection.md#amendment-automatic-makes-the-checked-replacements-1418));
its replacement is a suggestion in Covers' To decide.
Replacing also needs room to keep the replaced cover to put back; while that
store is full, the replacement is suggested, unless Audiobookshelf had no image to
keep. Automatic fills only a cover known to be empty, with a confirmed cover and no lookup for that report running or
being checked; lookups waiting to retry do not hold it back. An audiobook also needs its
recording accepted. A cover you choose in To decide
stays yours. Once a cover has been written for a
book, another cover set in Audiobookshelf only gets suggestions. Changing Current covers stops any
automatic change not yet written. When you take a cover over from Automatic
(Keep, Put back or Others on a switched cover), the work offers Resume
automatic handling for its cover on a later check where the measured rules
would fix a fault in it. Resume lets Automatic switch it again, including by
your taste profile. If the fresh checks then find nothing to switch, the cover
stays as it is, and Automatic may switch it on a later check. What you may choose is in the
[review experience](review-experience.md#covers).

Switching on Taste profile lets your taste profile switch covers
automatically too. It is Suggest only by default. Under Automatic, "Only
covers with a fault", when ticked, lets the profile switch a cover only to cure
a fault the measured rules found; cleared, it also lets the profile switch a
cover with no fault. A film or TV cover stays a suggestion while the current
cover and another choice are both good covers: ones with colour that are not a
placeholder. A switch is tied to the profile version that chose it. If you go back to Suggest
only before the switch is written, it is withdrawn and shows as a suggestion
again; if the profile changes first, it is withdrawn and the work is checked
again under the new version. Switched names the profile version behind each
switch.

With wider Book matching, a cover from a source record with the book's title
and author is labelled "Same title and author" for you to choose. Such a cover
never takes part in an automatic choice, including the deterministic switches
and fills: it did not pass #1418's owner-run check
([ADR-0096](../architecture/decisions/0096-owner-chosen-work-identity-strictness.md)).

The previous cover is kept as rollback evidence before any write.

## Explicit

`adult_product` may set `explicit` to true from positive source evidence on
audiobooks. False or absent evidence keeps the current value. It never clears
the flag or certifies clean content.

## Audiobook matching

How a recording is matched is in the
[metadata report](../operations/metadata-report.md). For policy:

- Work facts need an applicable work relationship. Recording facts, such as
  narrators and identifiers, keep their own association requirements.
- One applicable source can suffice. A complete title and author match in a
  canonical ASIN lookup supports work facts even when the recording is
  unresolved. So does an ASIN read from the recording's own tag, sidecar or
  file path. Running time alone and a lookup hint never
  establish which work it is.
- One terminal ` (Unabridged)` may be ignored in matching when the rest of the
  title and the complete authors agree. When the source's running time is
  within 90 seconds of the file's, or up to 149 seconds shorter where the
  source states whole minutes, two more differences may be ignored. One is a
  series decoration that the recording's own series states, such as "(Saga,
  Book 2)" or "Saga Book 2 - Title". The other is "J.R.R." against "J. R. R.".
  Ignoring them never changes the title. Within those limits a translator
  Audible or Audnexus lists as an author may be set aside too, when the other
  authors match completely, the narrators share a name and no stated language
  differs.
- Language, abridgement, full-cast and part conflicts matter. An unknown
  language is not a conflict. Media-health facts never vote on the match.
- Narrator agreement counts only when every plausible source gives the same
  complete cast, and it never confirms an identifier.

On either medium, a title replacement that deletes a series label asks you. It
does not when the series is already set or filled automatically with it, or
when an automatic subtitle split keeps the text. The removed text is read in
parts split at the same separators, including an underscore and a space
("Title_ A Saga Novel"). A series named only by a subtitle label such as
"Saga, Book 4" counts as one this book states.
A label in a language other than English counts, whether a volume word with a
number ("Band 3", "Книга 3", "3. kötet") or a counted volume ("第3巻").

When the recording stays unresolved but each source fully identifies the work,
some work fields are still yours to choose. They are description, genres,
series, series position, a supported title cleanup and the work's first
publication date. A cover is offered when the current one is empty or under 300
pixels on its shorter edge. The new one must be portrait or square and tied to
this work. Narrators are offered only for an empty field, from Hardcover audio
editions Audible cannot confirm, and always as an unsettled choice
([ADR-0090](../architecture/decisions/0090-hardcover-audio-edition-witness.md)).
A library item with no authors cannot identify a work, so authors are never
offered. Automatic becomes Ask me and Ignore stays Ignore, so no field in this
case is automatic, except the [genre fill](#genres-and-tags) over a list of
format words
([ADR-0073](../architecture/decisions/0073-audiobook-decision-qualification.md)).
Your view of it is in the [review experience](review-experience.md#audiobooks).

A current value the rules reject, such as a narrator with a credit line or a
title with an announcement, is not kept automatically. The field says why and
joins Attention only when another value is offered.

## Attention

Attention holds only what you can improve:

- two or more plausible values that compete
- contradictions policy cannot resolve
- a high-impact change that destroys nothing but is outside what Automatic may
  do
- a field other than the cover whose value changed in Audiobookshelf after
  Mechanical Librarian wrote or kept it, when a choice remains
- a pinned field whose value changed, with or without another value to choose
- a field set to Ask me, when a real choice remains (not every choice of tags,
  ASIN, publisher or date)
- a field with a value to choose where Automatic chose nothing, except the
  choices below that do not ask, or that waits while automatic decisions are
  paused or suspended
- an earlier answer asked again
- a held cover

Unless the value changed in Audiobookshelf, some do not ask: a value only one source proposes, with
nothing to confirm it, and those under [Subtitle](#subtitle), [Publication date
and publisher](#publication-date-and-publisher) and
[Identifiers](#identifiers). Such a choice stays yours on the
work's page.

A work written in the last 30 days keeps its case when nothing is left to
decide; it joins Attention only for a field whose value changed.

Operational failures appear in health and job views, not Attention. Automatic
rejections and title cleanup are closed but searchable. How fields are
classified and queued is in
[review cases](../operations/review-case.md#field-classification).

## Decision records

Every automatic decision records the resolved policy and its generation, the
rule, category and option applied, the qualification digest, and the outcome and
proposal it came from. Your decisions, overrides and rollbacks are recorded
separately and shown in History and Activity.
