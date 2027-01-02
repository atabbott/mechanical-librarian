# ProposalSets

A ProposalSet is the immutable list of proposed values for one exact current
[metadata report](metadata-report.md). Preparation creates one for every report
and passes it to [review-case admission](review-case.md). It proposes; it never
decides, plans or writes.

The `CreateProposalSet` operation reopens the exact report and evaluates the
built-in fixed conservative proposal policy. Before publishing, it revalidates
the current target, selected media, Audiobookshelf cover and every referenced
private cover artifact except kept originals. It never contacts a provider or
changes the report. Success is one canonical ProposalSet JSON document; failure
is one value-free diagnostic. The exact ProposalSet schema and policy versions
are listed under
[current versions](../reference/compatibility.md#current-versions).
Contributors run it through the `proposal-create` and `proposal-inspect`
[workbench](../development/contributor-workbench.md) scenarios, which store the
document as an artifact and return a one-line summary. Field-by-field
automation rules are in the
[automation policy](../product/automation-policy.md).

## Contents

Every ProposalSet is bound to the exact report ID, derived target fingerprint,
policy version and resolved policy identity. It holds exactly one ordered
result for each target field the report projects
([target metadata](metadata-report.md#target-metadata)).

Each result has one outcome:

| Outcome | Meaning |
| --- | --- |
| `propose_change` | Exactly one selected safe candidate. |
| `acceptable_choice` | Two or more acceptable publisher candidates, none selected. Not a conflict. |
| `unresolved_choice` | Bounded candidates, none selected because a contradiction or another rule remains. |
| `keep` | Normally one positive preservation alternative. |
| `defer` | No candidate; evidence or capability prevents a decision. |
| `reject` | Reserved for explicit policy rejection; the evaluator never emits it. |
| `ineligible` | No choice. |

The active metadata profile is replayed from its persisted per-library
resolution. Ask leaves results for owner review. Ignore turns the category
into a non-actionable `policy_ignored` result. For subtitle and series this
happens after the title combinations are formed, so the title is decided as
it is on Ask me. The result each would have had on Ask me is kept in
`policy_withheld` for that decision only. It is never offered to the owner or
sent to the reviewer.
Automatic applies only where the active policy and safety posture qualify, and
creates no plan or write. The ID is derived from the canonical bytes, not
stored in the document.

### Alternatives

An alternative keeps only its bounded value, work, edition or cover scope,
assessment, stable evidence references and hashed correlation groups. It never
copies report excerpts, raw provider responses, URLs, paths or image bytes.
Provider access times stay in the referenced report.

An Open Library title or description is never offered as an alternative when
it contradicts the work's established language, which is its package and target
languages or, with neither, one language that two provider authorities state.
A code for several, uncoded or no languages (`mul`, `mis`, `zxx`) names no one
language: a work stated that way has no established language, and an edition
stated that way contradicts none.
That is the case when its edition states only other languages, or when a work in
Latin-script languages gets a value written mostly in another script. The
proposal set records no reason for a value it leaves out. With no established
language nothing is left out, and the same value from any other provider stays.
A title that another source states without its leading article is the same
title, so that choice stays offered in the article form.
Such a value still counts when the outcome is decided, so leaving it out never
makes a change automatic: two descriptions still ask you to choose with only one
of them offered, and on the ISBN route such a title still counts against the
title election. When the current value is then the only one left, it is kept
rather than offered as a choice with nothing to choose, unless the title,
subtitle and series have no safe combination, which still asks you.

### Bibliographic combinations

A separate bibliographic-relationships projection lists the allowed title,
subtitle and series combinations. It never changes an alternative or source
string, and changes a result only in the case the last point below describes.

- Every combination covers all three destinations. A candidate selection
  points to an admitted alternative; a preserve selection binds the exact
  current, missing, null or empty target field.
- Only structured claims from one source representation are grouped. A clean
  title with at least two independent correlation groups may replace a
  decorated title inside an otherwise coherent tuple.
- A subtitle, series name or series number contained in the title is vetoed as
  duplicated text, never split or rewritten, unless the title and that field
  both keep their current values. An empty series has one more exception, under
  [Series](#series).
- Several same-scope titles from one source, or a work title that disagrees
  with the edition title, stay report provenance, not alternatives.
- If there are dependent candidates but no complete safe tuple survives from
  any source, or more than 256 do, each affected destination with alternatives
  is `unresolved_choice` with `no_safe_bibliographic_combination`, and review
  marks all three fields manual. A title elected with
  `isbn_creator_supported_title` stays elected and is not manual. A subtitle
  row whose offer only repeats the title (`subtitle_repeats_title`,
  [evaluation rules](#evaluation-rules)) is offered without asking too, and the
  title and series keep their review
  ([ADR-0097](../architecture/decisions/0097-keep-the-bibliographic-combination-gate.md),
  Amendment).

## Evaluation rules

The evaluator uses no scores, provider priority, weights, fuzzy matching or
AI.

- **Keep** needs positive preservation evidence for a populated value.
- **Replacement** of a populated value normally needs one unique value from at
  least two materially independent correlation groups; otherwise bounded
  choices are `unresolved_choice`. Connections to one upstream adapter are one
  group. Hardcover, Inventaire and Open Library are distinct groups.
- **Single-source choices** are a choice, to fill or to replace, whose reasons
  are exactly `insufficient_independent_corroboration` and whose only
  alternative that does not preserve the target comes from one correlation
  group. They stay the owner's to choose but are not queued, on every medium,
  and Automatic's abstention over one (`insufficient_support`) does not queue
  it either. An explicit Ask, a manual requirement and an unsafe bibliographic
  combination still queue them (#1310).
- **Choices no offered value answers** stay the owner's to choose and are not
  queued (#2252). `review_case_field_facts.offer_rule` names the rule:
  - `isbn_editions`: an empty ebook ISBN, `unresolved_choice` with
    `manifestation_verification_required`, with two or more alternatives of
    which the file attests none or more than one. A file that attests exactly
    one still queues.
  - `asin_confirmed`: a populated audiobook ASIN, `unresolved_choice` with
    `competing_evidence`, where a source's claim preserves the target and
    another alternative is offered. It holds under an explicit Ask too,
    because a confirmed ASIN leaves nothing to answer.
  - `date_year_kept`: a populated audiobook `publishedDate` with any
    `unresolved_choice`.
  - `subtitle_repeats_title` and `subtitle_single_source`: an empty subtitle
    whose only alternative has fewer than two correlation groups and no local
    attestation. The first repeats the current title by the combination
    veto's own tokens, under `unique_typed_candidate` or
    `no_safe_bibliographic_combination`. The second is any other one under
    `unique_typed_candidate`, including one that restates the series.

  An explicit Ask for the field queues every rule but the ASIN's and
  `single_source`'s, which, as #1310's choice, asks only where the policy's
  Ask names its field. Subtitle or Title and subtitle on Ask me turns the
  subtitle rules off, and the subtitle then reads as it would without them:
  the policy's Ask queues it only when neither control is Automatic, and the
  combination's manual review still queues it. Only `subtitle_repeats_title`
  lifts the combination's manual review, and only from the subtitle row. A
  safety pause still queues, and so does Automatic abstaining for a reason the
  rule does not answer, such as a value in another language. A new case whose
  evidence no longer fits the rule queues as any other.
- **Linked fields** stay whole: ordered author and narrator lists, series name
  and sequence, and date and year are never edited piecemeal. Untyped
  contributor evidence never becomes a partial narrator list.
- **Genres** are read through the library's genre list ([ADR-0118](../architecture/decisions/0118-a-genre-list-for-each-library.md)): the shipped list with the owner's changes, which are ledger rows. A set read under an owner's changes has a derived row naming the list revision it was read under; every recomputation of a stored set reads that revision, and a set the current revision reads differently is out of date. Each source's names become the genres they mean, in the list's order, and a left-out or unknown name is dropped. Audnexus `genre` and `tag` claims are read together, Hardcover's `Genre` names alone, and only a genre with at least three votes and more than half those of the book's most voted genre. Sources whose lists share a genre form one alternative. Automatic reads the same alternatives.
- **Description, genres and tags** are never merged, replaced or cleaned when
  populated; candidates may only fill an empty field. Grouped description
  evidence uses an eligible provider's exact text when one exists. A populated
  description that is a plain synopsis with no markup, cut-off or placeholder
  (on an ebook too), or a genre list that is not format-only, passes the floor
  and carries
  `populated_value_meets_floor` beside `populated_subjective_field` (one
  alternative) or `competing_evidence` (several). While the
  library's option for that field only fills empty fields (genres `fill_empty`;
  description `safe_plain_text` or `google_visible_text`), the choice stays the
  owner's but is not queued, and reads as kept by the setting; an explicit Ask
  for that field still asks. While the tags option is `off`, a tags choice is
  never queued; it, and a single proposed list for empty Tags, stays the
  owner's to choose and reads as left as it is by the setting, on every medium
  (#1661).
- **Language** values in one base-and-script class (`English`, `en`, `EN`,
  `eng`, regional variants; codes in any case) form one alternative that keeps every reference and
  states the class's display name, such as `English`. `bh` resolves to `bih`,
  and `und` gives no authority. A current value of that class spelled another
  way gets a `language_display_name` proposal, which Automatic decides like a
  fill. Beside
  another language, an alternative of the current value's class is dropped, so
  only the other language is offered. When the sources all name one
  unrelated language, two independent ones do so on a record that names the
  book's title and author and that its ISBN reached, or for an audiobook that is
  confirmed for its recording (Audible and Audnexus counting once), and the file names no third or unreadable
  language, the proposal is `language_sources_contradict_current`, which Automatic
  decides too; any other conflict is `field_policy_conflict`
  ([ADR-0065](../architecture/decisions/0065-language-equivalence-classes.md)).
- **Publisher** and imprint observations bound to the edition are separate
  acceptable alternatives. A provider observation also needs a compatible
  edition and either an `accepted` ISBN relation on the same candidate or, on
  an audiobook, a candidate admitted as the recording. Work-scoped, unrelated,
  malformed and target-only statements give no authority.
- **ISBN** needs an `accepted` report relationship, or on an audiobook a
  `recording_associated` one, proving valid, edition-applicable evidence;
  unresolved applicability defers. ISBN-13 and ASIN values are never
  manufactured. An empty ISBN may be filled from an exactly bound ebook edition
  claim without a cover image, given a resolved work, compatible publication
  and format facts, and exactly one verified ISBN family; the value follows
  `preserve_exact` or `prefer_isbn13`
  ([ADR-0080](../architecture/decisions/0080-isbn-evidence-without-image.md)).
  An empty ebook ISBN may also be elected from the file's own `accepted` ISBN
  when it is the only ISBN family on offer and a second witness states that
  family. The reason is `file_stated_isbn` when the witness is an `accepted`
  or `associated` edition claim on a source record matched to this work, and
  `file_page_isbn` when it is the package metadata and the copyright page
  together. Nothing is elected when the file labels an ISBN of
  the family print or ambiguous (a catalogue form word such as `pbk.` reads as
  print, another format such as an audiobook as ambiguous), when the back of
  the book states another ISBN (an ISBN there with a format named on its line
  or the line before reads as ambiguous), when the ISBN is a placeholder
  (a repeated digit or the counting sequence), or when
  a source record carrying the family
  is `unrelated`, names another book, or cannot be compared because the work
  lacks a title or a complete author list. A valid
  populated ISBN, an audiobook and an ASIN are left alone. A current ISBN or
  ASIN whose stored text is not a valid one is decided as an empty field is,
  so a valid alternative is proposed in its place. Automatic holds that ISBN
  replacement until its qualification record exists, and is never offered the
  ASIN replacement. Automatic fills an empty ISBN elected for either reason,
  as it does any other. While an owner's link stands, only a record of the
  linked book can confirm the file's ISBN, never the file alone
  ([ADR-0080 amendment](../architecture/decisions/0080-isbn-evidence-without-image.md#amendment-an-isbn-the-file-states-2026-12-24-2253)).
  On an audiobook, exactly one ISBN family with its own `recording_associated`
  relationship can be proposed, for an empty or a populated ISBN.
- **Explicit** needs direct evidence; absence supports neither `false` nor
  `keep`.
- **Placeholders**: an `Unknown` package creator is not an author candidate.
- **Wrong-work** provider evidence cannot supply genre or publication
  authority.

### Titles

Titles that differ only by a dropped leading `The`, `A` or `An` form one
alternative, which states a form with the article. When only the current title
has the article, the bare form preserves it, or, where the current title also
carries a label such as `(epub)` or a series position, the alternative states
the current title's words without the label. Two different articles are two
titles, and a bare form beside both joins neither, except that it still
preserves a current title that is itself the form with an article. Titles
and author names that differ only by a straight or curly apostrophe are the
same, and the library's form is kept. Of spellings that differ only by small and
capital letters, the alternative states the one that
[Automatic policy](../product/automation-policy.md#title) names. Other spelling
stays as it is when alternatives are formed. Every election below compares
titles the same way.

A title may be elected by any of these, each with its own reason:

- **ISBN and creator** (`isbn_creator_supported_title`): a provider title from
  a successful ISBN lane plus positive creator identity. One provider is
  enough, and same-work print and ebook ISBNs may coexist. Competing work,
  author, title or variant evidence withholds it. So does a title that takes a
  volume number off the current one and leaves only the series' name. A current
  title that is the only one offered is kept all the same when every record from
  the book's own ISBN states it and no record that does is of another edition
  (#2999)
  ([ADR-0075](../architecture/decisions/0075-independent-evidence-led-titles.md)).
- **Provider consensus**: every provider title claim states the same clean
  form. Its colon and series abstentions run after the agreement gate. A
  bracketed valid ISBN, `[ISBN 978…]` or `(ISBN 978…)`, is the explicit
  identifier decoration, not a series name.
- **Decoration equivalence**: runs next, on a title held only by
  `competing_evidence`, when the decorated and plain forms both carry provider
  evidence and differ byte for byte only by the decoration, and the current
  value equals one of them. It keeps (`decoration_equivalent_<family>`) or
  tidies (`decoration_tidy_<family>`), subject to closing guards
  ([ADR-0067](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md)).
- **Written form**: runs last, on a title the elections above leave
  unresolved with `competing_evidence` or `isbn_title_material_conflict`.
  Titles compare by one key that folds case, accents, quote marks, whitespace
  and `&` against `and`. It keeps the current title
  (`current_title_most_stated`), takes the title independent sources agree on
  (`sources_agree_title`), or removes one decoration
  (`decoration_tidy_<family>`). Unless two records came from the book's own
  ISBN, the agreed title must be the current one less at most one
  decoration. Either way, a bracket is a decoration only as series text, and
  series text or a position is removed only when the book keeps or states
  the series. It refuses, and the title still asks with the
  reason added, over an edition name (`title_edition_named`), a clean title
  that is the book's own series name (`title_is_series_name`), a bracketed
  series or position not kept (`decoration_tidy_series_unpreserved`) or another
  source-backed title (`decoration_equivalence_provider_dissent`). It writes
  only a spelling a source states, or the current title's letters where every
  source writes capitals. On an audiobook, Audible and Audnexus count as
  one source. It leaves alone a title an
  earlier election asks about with `provider_consensus_title_colon_unused`,
  `provider_consensus_title_series_unpreserved` or
  `decoration_tidy_series_unpreserved`, a title only the book states, a title
  the opening pages state that the new one is not written alike with, an
  opening-page author no record carries, sources that differ in more than how
  the title is written, and a title the book the owner linked does not go by.
  A title it decides that no safe bibliographic combination carries goes back
  to the earlier result
  ([ADR-0067](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md#titles-authors-and-covers-that-differ-only-in-how-they-are-written-2250)).

- **Added text**: runs on what the written-form rules leave asking, and only
  where every title the sources and the book give has the same main title
  (`domain/main_title.py`). A page heading such as "Chapter One", or an
  author's name, that only the book's own pages show is no title. The current
  title is kept (`current_title_most_stated`) when every other only adds text
  to it and a source states it, or adds nothing but a series, sales text, a
  kind of book or an ISBN. The title at least two sources state is written
  (`decoration_tidy_added_text`) when the current one only adds such text to
  it, no other title has more sources, and the library or the book itself
  states the series and number the text names. An edition, a volume, a set, a
  subtitle that would be lost, or a title that is the series' name asks
  ([ADR-0067](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md#text-that-is-only-added-to-a-title-3076)).

A record counts as a source only when it names the book's authors. Authors
are compared person by person, in any order, and a name the record credits
in another role, such as translator, is set aside. A source that returns one
book twice under two work records names one work when the second title is
written alike or is longer by a subtitle, sales line or generic tail, never
by series text or a volume number. A longer form of the current title
that only the book states does not keep the title asking when two sources
state the current title and none states another (#2901). When the file and two
sources state the current title, one of them found by the book's own ISBN, and
only one source states any other, that source's records count for nothing here
and the title is kept (`current_title_most_stated`, #2999).

An ebook's title that only its file's older title speaks against is kept
(`file_title_replaced`, #3099), as after Automatic wrote it. A record with the
book's authors, found by its own ISBN, states the title and no source states
another, or the rules above already keep it on two sources. Every other title
is the same one with text more or less. A file or source that gives another
name, a set or edition, or a series or number the library does not hold still
asks. When the library holds a series the sources give, that series does not
unsettle a title that is kept (#3088).

Authors left unresolved after the contributor-display election are decided by
the same comparison on both media. The current names are kept, including
when a source names the same people in another order
(`contributor_names_written_alike`). A `Last, First` name is turned round
into the list a source states letter for letter, accents included
(`contributor_name_turned_round`). That needs two independent sources, or
the book's own ISBN record alone. A narrator list is kept the same way when
every other value offered is that list joined into one string by commas or
semicolons. None decides against the authors of the book the owner linked.

A collapsed title keeps one alternative; the removed decorated form adds no
evidence for subtitle or series.

A supported title preservation's no-change witness binds that exact outcome
and cannot select a replacement. Title recovery re-evaluates the current
ProposalSet without new evidence
([ADR-0079](../architecture/decisions/0079-supported-title-preservation-and-recovery.md)).

### Subtitles

On the competing seam only the book's own explicit subtitle claim elects
(`local_attested_subtitle`). For an empty subtitle, `A Novel` and `Stories` are
generic from any source, the package included, and are not observed. A colon segment stripped from a title fills a
subtitle only through the automatic projection, and one rule,
`segment_corroboration`, judges it on both seams. A generic segment is
rejected. Otherwise a segment corroborates only if no provider states a
different subtitle (`subtitle_segment_provider_dissent`), at least one provider
carries the segment, and the plain form is at least as well supported as the
decorated one, counting the local title
(`subtitle_segment_decorated_consensus`). An uncorroborated segment reports
`subtitle_segment_uncorroborated`.

### Authors and contributors

Authors need complete creator sets. A neutral package set counts only when an
explicit opening author set or an independent provider set confirms every
member. Local-only fill or preservation is supported; local-only replacement
of populated authors stays manual. An authors alternative states the order
Audiobookshelf keeps: the current authors in their order, then new names
(#2880). So a source that names the current authors in another order states
the current order, and is one alternative with any source that names them in
that order, so the field is kept (#2074). A name the book has is stated in
the spelling Audiobookshelf holds, so a source that corrects only its capitals
states the current value too (#2884).

The canonical contributor display elects a provider form only when two
independent authorities state the same complete list and the local list is the
only equivalent dissent; the local claims stay as provenance. A bracketed
source suffix grants election authority only when it is exactly `[retail]`;
any other bracketed suffix abstains.

Hardcover author names collapse their whitespace runs. A name equal to a book
author name stays as it is; otherwise it is put in display order only when
Hardcover marks it inverted, as one personal `Family, Given` comma (not an
organisation, joined names or a name suffix). A Hardcover author list that
names exactly the book's authors, with at least one only with its words rotated
(such as `Example Ada` beside the book's `Ada Example`), is not offered; its
names stay creator evidence as stated.

### Series

Series alternatives keep every admitted membership; the automatic rules are in
the [automation policy](../product/automation-policy.md). Lists with the same
memberships in different orders are one alternative (#2216). It carries every
source's evidence and keeps the order given by the most distinct sources, where
several records from one source count once; a tie takes the list whose canonical
document sorts first. Numbers are compared as written, so `1` and `1.0` stay
apart, and a list that names a series twice differs from one that names it once.
A list with the same memberships as the current value, in any order, is offered
in the current order, each series as a source spells it, and is never offered as
a reorder. A different number or a different set of series is still a change.
Provider series output with no name is not evidence. A blank or whitespace-only
position from Audible, Audnexus or AudioSilo is read as no number, like a
position the source leaves out, so the rest of that source's list still counts.
A named incomplete or unpositioned membership, a real competing alternative, or
a failed ISBN, WORK or ASIN lookup that could have contributed keeps the field
abstained, and the reason names the failed kind. A series may share its name
with a preserved title (kept, held or set to Ignore) when it fills an empty
series. The name may also be part of that title, as in "Tide Cycle and the Glass
Harbour", when the record that gives the series writes it so too. A label does
not count: a name in brackets, after a colon, comma or dash, with a volume
number, or before a word such as "Novel" (#3000,
[ADR-0097](../architecture/decisions/0097-keep-the-bibliographic-combination-gate.md)).

### Covers

An existing Audiobookshelf cover that could be read is kept
(`current_cover_verified`), whether or not the cover check confirmed it as the
book's. When other sources offer covers it stays an owner choice but sets no
`unresolved_choice` fact, and its consideration's readiness does not queue it,
so no cover setting queues it; its alternatives stay choosable on the work's
page (#1310). An empty target gets a selected cover only when the complete
bounded gallery has exactly one distinct safe artifact. Competing complete
galleries are `unresolved_choice`.

If another source ends incomplete (for example by timeout), a cover with a
usable artifact stays an owner choice (`cover_gallery_incomplete`,
`owner_cover_choice_required`), and one with none defers. Incomplete
acquisition never proves the target empty or invents a second choice. A
source with the same normalized preview as the target cover never qualifies a
replacement through larger dimensions.

## Publication candidate sufficiency

For an ebook, a `publishedDate` candidate needs local publication evidence and
at least two independent provider authority correlations. It is one
`manifestation_publication` alternative, keeping the supporting references.
Several connections to one authority are one correlation. A provider failure
is no vote, not absence and not disagreement. `publishedYear` is a fixed
redundant-context result with no alternatives.

An ebook's provider dates vote only if they apply to the manifestation,
including a matching valid ISBN family that both sides state as ebook or
unknown, not print. An audiobook's can count through its admitted recording,
with no ISBN. Wrong-work evidence stays visible but cannot vote; unknown work
identity neither disqualifies nor supports. Work-first, copyright, modification
and unknown-event dates never vote.

The candidate takes the finest precision (day, month or year) at which every
admitted observation agrees, so a local year with two agreeing provider days
supports only the year; conflicting years give no candidate. A timestamp with
`Z` or an exact signed `HH:MM` offset supports its stated calendar day without
conversion. Naive timestamps and offsets with seconds do not vote. No missing
component is invented. Where the library's date agrees with every admitted
observation and is more exact than the candidate, the alternative states the
library's date, without any time of day, and preserves it.

A candidate whose year differs from the target's current `publishedYear` is
`unresolved_choice` (`date_year_conflict`). A candidate is not a
recommendation or write authority, and Ask routing has no `publishedDate`
destination, so a publication candidate alone creates no Ask owner action.

## Currentness and persistence

External target, media, cover and artifact checks finish before the insert
transaction, which then checks that the report still has its expected digest
and is still current for its whole scope. Any drift inserts nothing. Later
changes are caught when admission checks freshness again.

`proposal_sets` is append-only, with no current pointer, lifecycle or job
state. Identical inputs give the same ID and bytes. Earlier policy versions
and schemas are refused before any change
([clean-state rule](../reference/compatibility.md#the-clean-state-rule)).
