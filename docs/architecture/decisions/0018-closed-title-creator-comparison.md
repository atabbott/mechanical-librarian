# ADR-0018: Close title and complete-creator comparison

- Status: accepted
- Date: 2026-07-29
- Owners: project maintainers
- Supersedes: none
- Superseded by: none
- Amended by:
  [ADR-0067](0067-decoration-equivalence-and-compound-admission.md);
  [ADR-0068](0068-latin-combining-mark-work-identity.md);
  [ADR-0070](0070-isbn-backed-series-identity.md) (Automatic series
  applicability only);
  [ADR-0096](0096-owner-chosen-work-identity-strictness.md) (accepted
  2026-11-15: work-identity admission behind `review.work_identity`)

## Context

Metadata reports retained original local and provider claims but could explain
agreement only through one exact normalized equality. Common Unicode,
typographic, and comma-inverted name forms therefore appeared as disagreement.
Provider author identities and aliases were retained separately from claims, so
using them after parsing risked positional inference or provider-specific
comparison rules. Any broader fuzzy or partial comparison would hide ambiguity
and could increase downstream evidence authority.

## Decision

`closed-title-creator-publication-work-identity-v8` is the only current
comparison policy. It records a
truthful deterministic method on every agreement link:

1. exact source bytes;
2. closed field-specific normalization for retained byte-different non-title
   and non-creator values;
3. Unicode NFC, case folding, and ASCII-whitespace normalization;
4. the same form after mapping non-breaking spaces, paired curly quotation
   marks, a lone right single quotation mark between two letters (#1307), and
   en/em dashes; or
5. conservative `Family, Given` inversion for exactly one author-role value.

NFC does not strip or transliterate diacritics. Comma inversion requires exactly
one comma and two non-empty bounded sides and rejects suffix and organization
markers. Variant, translation, adaptation, and abridgement markers do not gain
non-exact agreement.

Creator agreement is candidate-wide and requires the complete ordered valid
same-scope, same-applicability, same-role set. An adapter may persist a neutral
name-to-identity binding only when it parsed that exact structural relationship.
The binding references the exact immutable provider claim. Multiple bound
claims for one identity may act as aliases, but every claim must have one
unambiguous binding and the resulting distinct identity sequence must still
match the complete local creator sequence. An incomplete optional binding set
is non-authoritative and leaves direct complete-name comparison unchanged.
Bindings never replace a claim,
become a provider, or create corroboration. Each lexically matching alias
retains its own closed lexical method; a nonmatching sibling admitted only by
the complete identity binding records `structural_identity_binding`.

Adapters continue to emit original claims and evidence. A domain finalization
seam adds comparison links after the complete candidate is assembled.
Construction and replay run the same finalizer and reject any non-canonical
link or binding. `ComparisonMethod.NONE` is valid only for disagreement,
incompatible, or not-comparable outcomes. The exact-current report and
database schema originally advanced to `metadata-report-v20`.

The #870 amendment adds one separate, domain-owned work-identity admission
decision without broadening ordinary title agreement. Its closed transformation
table distinguishes query-enabled from admission-enabled families. The reviewed
0.18.0 admission subset is empty: no isolated family cleared both independently
corroborated positive and same-author boundary evidence. Every table row,
including `filename_author_title_prefix`, is therefore query-only. Enabling a
future family requires new per-family evidence and a new ADR and persisted-schema
change; changing the table flag alone cannot create a canonical lineage.

Admission retains both sides' original claims, requires the unchanged closed
title comparison, exact complete ordered authors, and one provider-local work
identity, and preserves every translation, adaptation, abridgement, and
variant-marker veto. Dispatch lineage is retained and never creates
equivalence. The nullable v28 transformation-lineage field remains a replay
guard.
Initial qualification, overflow witnesses, persisted readback, retry successors,
and ProposalSet replay invoke the same decision. ADR-0013 rejects v27 and every
other predecessor during ordinary startup.

The #896 amendment ([ADR-0067](0067-decoration-equivalence-and-compound-admission.md))
grants admission through a closed compound production rather than a table row.
Every table row, `filename_author_title_prefix` included, stays query-only; one
production, `author_prefix_then_underscores`, composes the complete first-author
filename prefix with filename-underscore normalization and admits only when the
remainder after the closed separator carries at least one underscore. The
transformation lineage becomes the ordered families, the derived production
name, and the local side; a lineage naming a single family, an unenabled
composition, a mismatched production name, or the provider side is invalid. The
schema advances to `metadata-report-v36`. (Two later productions record the
provider side: `provider_associated_series_suffix`, and
`provider_audiobook_unabridged` for an audiobook's iTunes listing, #2640; both
are in ADR-0067.) The identity floor, the veto
vocabulary, and the rule that query shaping never creates admission equivalence
are unchanged.

The admission baseline retains the pre-amendment target-normalization floor:
NFC, case folding, and collapse of all Unicode whitespace while preserving
punctuation. Query transformations never create admission equivalence.

ADR-0068 adds one closed Latin canonical-combining-mark family to final-rung
query shaping and admission. Exact changed local/provider title and author
ordinals are persisted separately from actual dispatch lineage; non-Latin
letters, orphan marks, compatibility decomposition, transliteration, and
substitutions remain excluded. The schema advances to `metadata-report-v37`;
ordinary startup rejects v36 under ADR-0013.

The #889 amendment permits reordered complete author multisets only while
replaying a retained WORK-lane candidate through an exact permitted dispatch.
Each author still matches through the existing closed lexical relation exactly
once, preserving cardinality and duplicate values. Direct identity admission,
identity bindings, Latin and filename compound productions remain ordered; this
adds no transformation lineage or schema change.

The #1255 amendment adds two rows, after `order_inverted_series_prefix` and
before `subtitle_segment`, and an audiobook-only column to the table:
`leading_sequence_token` and `right_hand_segment`. Both are query-enabled,
admission-disabled and shape the normalized rung, and only
`work_query_ladder(..., audiobook=True)` applies them, so every ebook ladder and
lineage is byte-identical. `leading_sequence_token` removes one anchored
position token -- an optional book, vol(ume), part or no prefix with an
optional "." or "#", one to three digits with an optional one- or two-digit
decimal, then a separator -- when the rest names a letter.
`right_hand_segment` keeps the right side of exactly one spaced dash when both
sides name a letter and the right side is neither a series marker nor only
words from the closed stop list both audiobook title grammars share. On
#1246's no-match tail the two reached 32 items (15 and 17), and they rewrite
rung 1 for 5 of 91 case-bearing items and 47 of 238. Admission is unchanged: a rewritten query
admits only what exact admission against the lane's own title admits. The
schema advances to `metadata-report-v51`.

The #1260 amendment appends one row, `initials_fold`, after every other row.
It is audiobook-only and neither query- nor admission-enabled, so no ladder
and no dispatch lineage changes; a persisted dispatch lineage naming it, or any
other row that is not query-enabled, is refused. It folds a whitespace token of
single letters each followed by a full stop to the letters separated by spaces,
so "J.R.R." and "J. R. R." compare equal and "JRR" does not. It admits only
through ADR-0067's `band_initials_fold` production, inside the tight runtime
band, with titles closed-equal and authors ordered. The admission subset stays
empty at row level. Since #1780 the same fold is also public: ADR-0096's
creator predicates read it, for names that carry a dotted-initial token only.

The #1307 amendment widens step 4 by one mapping, approved by the owner on
2026-10-21: a lone U+2019 right single quotation mark with a letter on each
side becomes U+0027, so "Journey’s" and "Journey's" agree. It is the
apostrophe of a contraction or possessive, not a quotation. A U+2019 beside a
digit, a space or punctuation, a lone U+2018, and a reversed pair stay
disagreements, as before. Stored text, fingerprints and effect preconditions
are unchanged; the mapping applies to comparison, to work-identity admission
and to the closed equality that removes duplicate discovery titles. Because
it changes what step 4 calls agreement, the comparison policy moves from
`closed-title-creator-publication-work-identity-v5` to `-v6`, and a v5 report
is refused with the rest of the clean rebuild.

The same amendment appends two audiobook-only rows after `initials_fold`.
`leading_number` is query-enabled and admission-disabled: on Audible's asserted
lane only, it strips one to three leading digits and a space from a title with
no separator when the rest names a letter, as the last rung
`leading_number_stripped`. Replay permits that rung only on the lane that can
dispatch it, so a lineage naming it anywhere else is refused. `corroborated_title_relation` is neither query- nor
admission-enabled and admits only through ADR-0067's
`band_corroborated_title_relation` production. Its word-overlap title relation
is that production's guard, with runtime and narrator or series corroboration;
it grants no ordinary title agreement, so the closed comparison above still
has no fuzzy matching, token subsets or accent stripping.

## Consequences

### Positive

- Equivalent closed forms remain explainable without changing emitted values.
- Complete creator order and identity binding are validated once in the domain.
- Provider rank, response order, aliases, and repeated queries cannot create
  another evidence source or silently widen downstream authority.
- Provider-specific query grammar cannot define work-title equivalence.

### Negative

- Conservative rules intentionally leave many human-plausible names and titles
  unresolved.
- Earlier pre-release report databases must be rebuilt from a clean schema.

### Neutral or deferred

- No fuzzy matching, edit distance, token subsets, accent stripping, subtitle
  admission, manifestation selection,
  reviewer decision, or production write is added.

## #1355 amendment

Behind `review.work_identity`
([ADR-0096](0096-owner-chosen-work-identity-strictness.md)), a provider record
may also match a cover, or offer a value for the owner to choose in a title,
subtitle, authors, description, genres, tags or series field, by a level's
predicate. Comparison links, creator order and the table above are unchanged,
and a level admission never creates an agreement link.

## #1880 amendment (2026-11-27)

- Status: accepted (accepted by the owner on 2026-11-27).

An audiobook's Audiobookshelf record can say it is a dramatisation. One parser
reads a closed table of suffixes at the end of a credit: the last spaced
hyphen, en dash or em dash, then a table entry compared after whitespace and
case folding, with a name left before it. For the record's authors the table
is the producers `graphic audio` and `graphicaudio`. Work-identity admission,
the WORK lane query and the owner's search compare the name before the suffix,
for every medium; the record and every write keep the stored value. The
comparison policy stays `-v6`: no step of the relation above changes, only
which part of the credit is the local author.

On an audiobook, a credit with a producer suffix, or a genre that folds
exactly to `radio drama`, `audio drama` or `hörspiel`, is a local
`performance_type` claim of `dramatized` with basis `target_metadata`, the
third kind that basis carries after title and ASIN. Like the asserted ASIN it
only refuses. `full cast` alone is not a drama genre.

`recording_variant_conflict` gains the reason
`recording_dramatization_conflict`, after its language and title-variant
reasons. A local dramatised claim refuses a product whose edition statement is
`unabridged` or `abridged`. A local unabridged or abridged claim, from a tag, a
sidecar or the title's marker, refuses a product whose edition statement is
`dramatized`, `dramatised`, `dramatization`, `dramatisation` or one of the
three drama genres; a product's title is not read for it. The title-variant
veto and every other floor are unchanged, and admitting a dramatised recording
to a dramatised listing remains a separate decision. The report schema
advances to `metadata-report-v84`.

## #1878 amendment (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24, with two
  clarifications and two fixes accepted the same day).

Audible and Audnexus list a translator inside a product's authors, with the
role after the name: "Name — Translator" or "Name - translator". The #1880
parser reads it with a second closed table, the translator words
`translator`, `traducteur`, `übersetzer` and `tradução`. A matching credit is a
work contributor claim with role `translator`, the bare name and the credit as
the source listed it; it is no longer an author. A listing whose only author
is a translator states no author and is refused. On an audiobook, a local
author credit that ends in the same suffix is left out of the local author
set when the candidate lists the same translator; the record and every write
keep the stored value.

The translation veto still applies to every ebook and to every translator a
source gives as a structured role. On an audiobook, a translator read from the
candidate's author list does not veto when all of these hold: at least one
author remains; the remaining authors match the complete local author set; the
recording is inside the tight runtime band; the narrators agree; and where both
sides state a language, the languages agree. Every other veto still refuses.
The lift applies only on Audible's title search, and only where reading the
translator as an author, as before this amendment, matches no recording. An
ASIN lookup at Audnexus or AudioSilo reads a listed translator as an author, as
before. A listed translator does not veto a recording that the ASIN in its own
files identifies, which compares no authors, so a recording matched that way
today stays matched. A listed translator also does not veto where the product
would have matched before this amendment, with the translator counted as an
author, on every matching path. A local credit that names the translator
without a suffix still refuses. Initial qualification, retry successors,
persisted readback and ProposalSet replay read the one predicate. A stored
author whom an audiobook listing credits as translator is never proposed for
removal. The comparison policy stays `-v6`; the report schema advances to
`metadata-report-v89`.

## Spelling marks amendment (#2554, #2581)

- Status: accepted (2026-12-25, by the owner)

Eight invisible marks are part of how a name is spelled in several scripts:
the soft hyphen, zero-width non-joiner, zero-width joiner, word joiner and
byte order mark (U+00AD, U+200C, U+200D, U+2060, U+FEFF), and the
left-to-right, right-to-left and Arabic letter marks (U+200E, U+200F,
U+061C) that Hebrew and Arabic titles use. They are kept in a title, subtitle
or name (author, narrator, genre, series) exactly as the library or a source
spells it. A value made only of these marks shows nothing and is refused like
an empty one.

The marks are admitted on three conditions:

- They compare equal everywhere. Step 3 removes them, so "Turmsaga" written
  with a soft hyphen agrees with "Turmsaga" without one. The same removal
  applies wherever a title or name is compared or keyed: work-identity
  admission, title matching, duplicate and owner-link checks, and the owner's
  Library search.
- Every screen shows a library or source value isolated from the text around
  it, so a mark cannot move nearby punctuation or words.
- A mark is written back to the library only as the source spelled it. A
  value the owner types still cannot hold a format character.

A title or subtitle read from an EPUB file drops a soft hyphen, which only
says where a word may break, and keeps the other seven marks as spelled, like
a library or source title. One that holds any other invisible formatting
character is left out, and the book is still read.

The embeddings, overrides and isolates (U+202A to U+202E, U+2066 to U+2069)
can reorder a run of text and stay refused, as does every other format
character. A path, a description and an audio track's file name also still
refuse the three direction marks. Because step 3 now calls more values
agreement, the comparison policy moves from `-v6` to `-v7`.

## Edition words in other languages (#2784)

- Status: accepted (2026-12-25, by the owner)

A closed list of phrases in fifteen languages says that a recording or edition
is abridged, unabridged or a radio play: "Gekürzte Lesung", "Version
intégrale", "抄訳", "Hörspiel" (`domain/edition_words.py`). A phrase counts only
when it is the whole of a title's closing label, a source's edition statement or
a file's performance tag. The label is in brackets, or follows a last colon,
comma or spaced dash.

An abridged or unabridged label refuses what the English word refuses. An
abridged label carries the title-variant veto, on ebooks too, and either one
conflicts with a source record that states the other cut. A radio-play label
conflicts with nothing, and a file's tag that says radio play is not read: on
2026-12-25 Audible's German catalogue listed 36 of 40 products titled "Hörspiel"
as unabridged. A source record that states a radio play still conflicts with a
local unabridged or abridged reading, in every one of these languages as "Hörspiel"
did before. A title with any of the labels is not admitted through its series
decoration. Two audiobooks with the same abridged title match as they do for
"(Abridged)". No label is removed from a title: only the English
" (Unabridged)" may be ignored in matching. The closing words "translation" and
"adaptation" are not read in other languages.

## Another spelling in the same script (#2790)

- Status: accepted (2026-12-25, by the owner)

A source's title and complete ordered authors may also be the library's in
another spelling that their script treats as the same
(`domain/script_spelling.py`). The list is closed:

- a letter spelled out or without its stroke: ä/ae, ö/oe, ü/ue, æ/ae, œ/oe,
  ø/o and ł/l, as ß/ss already was;
- quotation marks of another style («…», „…“, 《…》, 「…」 or 『…』 for "…", and
  ‹…› or ‚…‘ for '…'), 《》 or 『』 around a whole title, and a dropped ¿ or ¡;
- full-width letters, digits and signs, and half-width katakana;
- Arabic vowel marks and tatweel, Hebrew points, and ё for е;
- in a title, a known article behind the last comma: "Turm, Der";
- in a name written only in Han and kana, its spaces.

Such a pair is admitted through its own production, `script_spelling`, which
records every field and side that was read another way. The closed comparison
above, its links and its policy version do not change. A value may drop its
Latin marks as well ("Cafe Mueller" for "Café Müller"), but marks alone stay
[ADR-0068](0068-latin-combining-mark-work-identity.md)'s. "Mueller" is never
"Muller". Every veto applies to the spelling as read, so "（Abridged）" is
refused as "(Abridged)" is.

A product admitted this way counts only where every other reading of its set,
the audiobook ones included, admits nothing, and where no other product of the
set would be admitted alone. So it never displaces or blocks another product.
On the Audible catalogue's own lane, only the last pass over the pages reads it:
the one in which the narrator, running time and author can admit a listing. So
that lane reads no such listing where that rule is off or lacks its evidence.

The rule matches; it never writes. Where a source differs from the library
only by such a spelling, capital letters and spaces aside, the library's title
or author name stands and nothing is asked. A source that corrects capital
letters or spaces alone is offered as before, and so are two more corrections:
the article in front, and the usual width of a character. A source with the
article behind, or with full-width letters, does not change a title that has
neither. Automatic selection treats a title, author or narrator that spells out
an umlaut or ligature of the current one as it treats one that drops an accent
(#1283, #2555). It treats every title with its article behind so too, also before
a subtitle or label ("Tower, The: A Novel"), unless the current title has it
there: the title is never written, and still counts against another source's
(#2796). A matched book's other fields follow their own rules.

Romanised names, simplified against traditional Chinese, Russian patronymics
and Arabic-Indic digits are not matched. Whether two narrators, series or
duplicates are the same is decided as before.

## What an Audible listing says of the cut (#2797)

- Status: accepted (2026-12-25, by the owner)

Audible states for each product whether it is abridged (`format_type`), in the
answers already asked for. A title whose own label says abridged or unabridged,
in any language read above, refuses an Audible product that states the other,
with the reason `recording_variant_conflict`. So a book labelled wrongly loses
its Audible match.

The statement is compared with that label and with nothing else. It is kept as
its own kind of evidence, `recording_cut`, not as an edition statement, because
Audible lists radio plays and dramatised recordings as unabridged (#2787): they,
and a "(Full Cast)" title, match as before. Any other value, such as
`original_recording`, states no cut and is not kept. One source's statement
never counts for another's record.

## A dramatised recording and its own listing (#2787)

- Status: accepted (2026-12-27, by the owner)

Stores list dramatised recordings as unabridged, so `unabridged` or `abridged`
alone does not say that a product is a plain reading. A local dramatised claim
no longer refuses such a product when the product itself says that it is a
dramatisation: its publisher is in the closed producer table, or its title or
subtitle holds, as whole words, `dramatized`, `dramatised`, `dramatization`,
`dramatisation`, `radio drama`, `audio drama` or `hörspiel`, or ends in a label
that says so in another language read above. A product that says neither is still
refused, and a local unabridged or abridged claim still refuses a dramatised
product. The running time and every other check are unchanged.

## #2452 amendment (2026-12-25)

- Status: accepted (accepted by the owner on 2026-12-25, #2452).
- Now: "`closed-title-creator-publication-work-identity-v7` is the only
  current comparison policy."
- Becomes: "`closed-title-creator-publication-work-identity-v8` is the only
  current comparison policy."

A title's trailing explicit identifier is cleaned only when it is a valid
ISBN, and thirteen digits are an ISBN only when they start 978 or 979 (#2452).
No other step of the relation changes.

## When a word marks a variant (#3004)

- Status: accepted (2026-12-31, by the owner)

"Variant, translation, adaptation, and abridgement markers" above are the words
`abridged`, `abridgement`, `abridgment`, `adapted`, `adaptation`, `translated`,
`translation` and `variant`. Such a word marks a variant only where it labels
the edition, not where it is part of the book's name ("Translation Harbour",
"Lost in Adaptation", "Abridged Too Far"). It labels the edition:

- inside brackets: "The Glass Harbour (Abridged)";
- after the title's first colon, em dash or spaced dash: "The Glass Harbour: A
  New Translation";
- anywhere in a subtitle;
- in front, as "The Abridged" or "An Abridged" before a name; or
- in closing words that follow a name and that only an edition uses:
  - `abridged`, `adapted` or `translated` followed by "by", "for", "from",
    "into" or "with", also as "abridged and edited by";
  - one of those words or `variant` before "edition", "text" or "version";
  - "new", "modern", "contemporary", "literal", "prose", "verse" or "revised",
    with or without "English", before `translation`, `adaptation` or an
    abridgement;
  - after a comma, one or more words before `translation`, `adaptation` or an
    abridgement, unless "and" or "or" joins them: "The Glass Harbour, Example
    Translation";
  - `adaptation`, `translation` or `variant` as the last word after a dash with
    no spaces: "The Glass Harbour-Translation"; or
  - `abridged`, `abridgement`, `abridgment`, `adapted` or `translated` as the
    last word.

A leading article is not a name, so "The Translation" and "Translated from the
Night" mark nothing. Every veto that reads these words (ADR-0067, ADR-0070,
ADR-0096) reads them this way. A translator or adapter credit, a translation
statement and a known language are read as before.
