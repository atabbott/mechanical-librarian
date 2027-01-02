# ADR-0070: ISBN-backed identity formatting for automatic series fill

- Status: accepted
- Date: 2026-09-07
- Owners: project maintainers
- Supersedes: none
- Superseded by: none

Amends [ADR-0018](0018-closed-title-creator-comparison.md) and
[ADR-0067](0067-decoration-equivalence-and-compound-admission.md) only for
Automatic series applicability. Their comparison, title election and WORK
dispatch-admission contracts remain unchanged.

## Context

An ISBN response can name another work. Selecting a complete series superset
does not prove that its work describes the target. Refusing every selected
candidate without strict target-work admission closes that path, but also
withholds useful fills when the retained ISBN edition and complete author
identity explain a formatting difference. #895 requires both protections;
query-only title transformations cannot supply identity authority.

## Decision

Keep existing strict target-work admission first. A separate series-only
fallback may accept a selected contributing candidate only through a successful
target-backed ISBN lane. The lane retains its exact local input references and
computed identity, edition/work membership, and complete candidate set. Every
member must independently match the target, state the same nonempty resolved
provider WORK identity, and carry valid EDITION ISBN families all matching the
lane. Missing, malformed, ambiguous or variant identity remains refused. No
candidate is filtered out to obtain admission.

Use the existing complete ordered creator comparison without changing it:
duplicate or incomplete sets fail; conservative comma inversion remains limited
to one author, one comma and two bounded personal-name sides. There is no token
bag, initial expansion, alias matching or author reordering.

The title must satisfy one of three alternatives:

- Existing closed title equality with the candidate's valid WORK title.
- Exact byte equality with its single valid EDITION title, retaining the same
  candidate's complete WORK authors and every variant veto.
- Exactly one direct `parenthesized_series_name` decoration whose clean title
  byte-equals its WORK title and whose preserved component byte-equals a valid
  WORK SERIES claim on that same candidate. The clean title cannot require
  another decoration step.

No report-wide or sibling-candidate attestation, colon stripping, bare position,
year removal, stacked decoration, series alias, or arbitrary prefix is admitted.
This predicate creates no claim, value, identity binding or transformation
lineage. It changes neither WORK dispatch admission nor Ask, non-series policy,
proposal election, selected values/order/references, or populated-target safety.

## Consequences and alternatives

The product can recover only evidence-justified formatting cases; other useful
fills may remain withheld. Global work-identity normalization would broaden
unrelated consumers, while filtering and re-election could create new choices.
Both alternatives are rejected. A qualified successor must bind these source
changes; historical qualification records do not become evidence for the repair.

## Validation

Real-adapter synthetic ISBN reports exercise proposal-to-preview positives and
unrelated-book, complete-lane, source-attestation, variant and author-set
negatives. Ask, non-series, populated-target, decision and effect regressions
remain required. Owner-approved exposed regression uses the existing works and
unchanged truth/scorers, compares complete surviving previews, and retains old
holdout results as historical rather than claiming another fresh holdout pass.

## Amendment 1: one proven record fills an empty field (#1311)

Status: accepted (2026-12-25, the owner's own answer), as drafted; its
rewording for books linked by hand (#2893) accepted by the owner 2026-12-28.
The change that builds it merges only after the sample under Validation below.

The decision above requires every proposal from the book's own ISBN lookup to
qualify. So an agreeing record the comparison cannot tie to the book, such as
a catalogue record with an inverted author name and no ISBN lane, withholds a
series that another record proves. Descriptions and genres had their own
checks: a description needed a record tied by the strict work match, and a
genre list needed only that no record named another work.

For a series, description or genre list whose current value is missing, null
or empty, one function (`domain/proven_record.py`) decides whether the records
a value cites may fill it automatically.

1. At least one cited record proves the book, and no cited record contradicts
   it (`WorkIdentityContradiction.EXPLICIT`). A record that agrees but proves
   nothing neither proves nor blocks. A record the book's own ISBN or ASIN
   lookup returned never counts as contradicting the book, whatever its title
   or authors say (`own_identifier_lookup`), and it still proves nothing on
   its own. For any other record, initials written with or without full stops
   are one name ("George R R Martin", "George R. R. Martin"), and a library
   title that is only a series and a position ("Culture Book 8", "Culture,
   Book 8", "Culture #8") agrees with a record by the same authors whose own
   series names that series at that position (`record_contradicts_book`). The
   lookup must be the book's own: an ISBN lane asked with the book's ISBNs of
   one family, whose record states only ISBNs of that family, or an ASIN lane
   asked with an ASIN read off the recording. A title search, a lookup fed by
   one, the target's asserted ASIN and a work link do not count.
2. A record proves the book by the strict target-work match or, when it came
   from a lookup by the book's own ISBN, by this ADR's series identity rule.
   Descriptions, genres and the description adviser's input use this proof
   too. Rule 2 of #1311 (#2250) widens the title and creator comparison inside
   this one predicate (`record_proves_book`) and changes nothing else here.
   A record kept through the owner's link proves the book as any other record
   does. [ADR-0104](0104-owner-identity-links.md)'s amendment of 2026-12-27
   (#2893) replaced the gate this item first kept for such records. While the
   link stands, the book is the one it names: a record is compared with the
   linked work's title and authors, in the series identity rule too, and the
   file's own title and subtitle refuse nothing. An edition link's ISBN and a
   recording link's ASIN are the book's own for items 1 and 2, so the linked
   record counts as that lookup's, and the file's ISBN or ASIN only where it is
   the same. A link that gave no work to compare with leaves the linked record
   alone as proof.
3. A failed lookup the value depends on abstains, as it did for series.
4. Whatever the records prove, these refuse, in this order:
   - an adaptation, or a translation unless the book's language is known and
     the record states only languages among it;
   - a record in a language other than the book's known one (an audiobook
     description or genre list keeps #1317's gate, which leaves such a record
     out). For a series, a language the record states decides, so a record
     from Audible's French store that states English is not refused; genres
     still read the store;
   - a prologue, excerpt, sample or part, except that a record's own "Part N"
     is not a part when that record places the book at position N of a series
     ("Sand Part 2" at position 2 of Sand);
   - for a series, a title naming several books that is offered one book's
     position;
   - for a series, a single series whose name holds one of the book's or the
     record's authors.
5. A list of several series keeps this ADR's every-record rule, with the
   strict proof and never a Book matching level's admission, until #987
   decides how several series are written. A field that holds a value keeps the rules above
   unchanged, and so do tags.

The refusals in item 4 are read from closed word lists and roles. A translator
or adapter role counts at any scope, and so does a translation statement. That
is wider than the work-identity veto, which reads WORK-scope roles only. An
English edition of a translated novel that names its translator fills an empty
field when the book is known to be English and the record says it is English.
When either language is unknown it still refuses, since that fails closed.
The book's own title is read for "Part" as before. "Part" heading a hyphenated
word ("Part-Time") is not a part, unless that word is a number word or a
roman numeral ("Part-Two", "Part-II"). A case none of the lists names is not
detected, and the PR says so.

Accepted 2026-12-27 by the owner (#2900): item 2's proof also holds
for an ebook record the book's own ISBN lookup returned (as item 1 reads that
lookup) when the book's title is the record's title plus one decoration of
ADR-0067's closed grammar, such as a series in brackets, "A Novel" or a blurb
after a colon, and the authors are the same people (ADR-0070's ordered creator
comparison, or equal creator sets with dotted initials folded). It adds no
grammar (`decorated_isbn_proof`). It never proves an omnibus or box set
against one volume; a decoration naming a part, volume, collection or preview
("(Volume 2)", "(2)", ": Part One", "(Preview)") or a count of novels or
stories (": Two Novels"); a bracketed series the record's own series does not
state; or a record any other lookup found. It applies only to empty fields,
and item 5's list of several series keeps the strict proof.

Accepted 2026-12-29 by the owner (#2998), for the same own-ISBN ebook record.
The book's title may carry up to four labels around the record's title, not
one. Each is a label the paragraph above allows, or a series and number in
front ("Tide Cycle 02 - "). A series in brackets or in front names a series
the record states, compared without a leading "The" or a closing "Series" or
"Trilogy", and gives its position where both state one; beside a record that
states no series, any series is allowed unless it names a volume, part or
collection. The authors are the same people when each name on one side matches
one on the other and only capitals, accents, "Surname, Forename", the spacing
or full stops of initials, or one or two middle names differ. A record whose
title and authors already agree keeps the proof it had. Where no label comes
off and the title or an author is written another way, or a middle name or
joined initials differ, the lookup must also have found one work only. Every
label is read for what the paragraph above refuses, and these refuse too:

- a boxset, bundle, sneak peek or free chapter;
- an author only one side names, or two people written as one name;
- on a title with more than one label, a label naming a series the record
  numbers whose first number in digits outside that name (years aside) differs
  from it or starts a list ("2 & 3");
- on a title with more than one label, any text after a colon but "A Novel" or
  "Stories" when the record's title is also the series, or stands in the
  book's title twice ("Tide Cycle: The Salt Road (Tide Cycle Book 2)" beside a
  record titled "Tide Cycle").

Accepted 2026-12-31 by the owner (#3075), for the same own-ISBN ebook record.
It also proves the book when both have one main title, in every title the
record states, and the authors agree, whatever text stands around the title on
either side (`main_title_isbn_proof`). The main title is what is left without a
series and number in front, text in brackets, text after the first colon, and
an ISBN or source tag; a leading "The", "A" or "An" that only one side gives,
capitals, accents and punctuation are not compared. The text around it, and
each side's subtitle, decides only against the record. These refuse, on either
side:

- a word for a part, season, preview, collection, count of works ("Two
  Thrillers"), short story, study guide, summary, companion, graphic or
  dramatised version, or abridgement, unless both sides give the same text;
- a volume number that names no series but the title itself ("Volume One",
  "(2)", "Book the Second"), another position in a series the record numbers, or a list or range of
  positions;
- two subtitles, or two bracketed names, that differ, unless one only goes on
  where the other stops and adds no number or word for a later book ("The Lost
  Year" beside "The Lost Year II" refuses);
- a main title that is itself a series some source names, when only one side
  gives a subtitle ("Tide Cycle" beside "Tide Cycle: The Salt Road");
- more than four labels on one title.

An ISBN the file's metadata or Kindle header states is the file's own. One only
printed in the text can be another book's, so there any text only the record
gives also refuses, but "A Novel", a series the evidence names, an edition,
sales text or a tag. The bracketed or leading series no longer has to be one
the record states, except to fill the series: a title that names another series
than the record's leaves the series to the owner. A credited translator no
longer prevents the comparison where item 4 already accepts the translation. A
record that names no author, only some of the book's, more, or one by an
initial proves the book only beside another record of the same ISBN that proves
it with the authors named. Every other record the lookup returned must have the
same main title, state only this ISBN, name nobody else and not be another
resolved work. No other source's record of the ISBN may name somebody else, or
give its edition a title these rules refuse, or any title that holds the main
title among other words. A title that only puts a stated series in front, a
work titled otherwise than its edition (as in its first language), and a series
only the book's own title gives in brackets are no dispute. This proof fills
only what no other proof fills: a record it alone proves replaces no value,
list or text another record would fill, and its description is offered to the
adviser only when there is no other. An edition's own fields (ISBN, publisher,
date, language) never read this proof, and item 5's list of several series
keeps the strict proof.

Proposed 2027-01-02, not yet accepted (#3084): a source may title the edition
an ISBN names apart from its work. When an ebook's own ISBN lookup returns a
record whose edition is titled as another book, no record that lookup returned
proves the book, by any proof above or at any Book matching level
(`edition_names_another_book`). The edition's title is this book's when it has
the same main title as the library's title or the record's work title, with
only a series, an edition or a plain subtitle beside it. An article filed last,
a dash for a colon and "Vol. 2" for "Volume 2" are not compared. It is also
this book's when it is only the name of a series the evidence gives the book,
since sources often file a volume that way; a first book that shares its
series' name is accepted with it. An omnibus, a counted or complete collection,
another volume, a guide to the book, or a series with another book's name after
it is another book. One matching title among several is enough. So a work
titled in its first language beside a matching edition title still proves the
book, and so does a record that gives its edition no title. Another source's
record proves the book as before, and the record the owner linked is the book
whatever its title. An edition titled as several books still stops a list of
series, as ADR-0119 says.

This is not a would-admit relaxation of the scalar engine's abstention gate
(ADR-0092). ADR-0092's closed relaxations lower one support threshold of a
scalar field and are recorded beside an unchanged decision, and the would-admit
note is not used here. This amendment changes the rich-preview engine's
eligibility directly, so it acts at once wherever a series, description or
genre option is already qualified. For that reason it needs the owner's
acceptance and the sample before it merges, and derived state is regenerated
(DERIVED_VERSION, a manual revision).

More empty fields fill where one good record exists. Empty genres now need a
proven record, which they did not before, and an unprovable record with a
different genre list still makes the field ambiguous. A record the book's own
ISBN or ASIN lookup returned that would otherwise contradict the book competes
for an empty genre list only when it proves the book; otherwise its list
neither fills nor competes, as before. A contradicting record
is reported as `target_work_contradicted` before the missing proof.

The owner's replay of this rule on his library (2026-12-27) found every one of
the 12 series it stopped filling correct. The four narrowings above (a
record's own lookup, "Part N" at position N, a translation in the book's
language and a series record's stated language) answer those refusals. The new
reasons are `source_translation_or_adaptation`, `book_part_or_excerpt`,
`series_position_in_collection` and `series_author_grouping`, and
`provider_failure_isbn|work|asin` for descriptions and genres.

Synthetic tests cover each rule and refusal for ebooks and
audiobooks (`tests/unit/test_proven_record.py`). Before merge, the owner
reviews a sample of about 40 series and 20 descriptions this rule fills, and
the F46 audiobook qualification is run again, since it covers the series,
genre and description options. This build cannot replay the retained
snapshots.
