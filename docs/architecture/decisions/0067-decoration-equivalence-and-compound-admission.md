# ADR-0067: Decoration-equivalent title election and compound work-identity admission

- Status: accepted
- Date: 2026-09-02
- Owners: project maintainers
- Supersedes: none
- Superseded by: none
- Amended by: [ADR-0070](0070-isbn-backed-series-identity.md) (Automatic series
  applicability only);
  [ADR-0096](0096-owner-chosen-work-identity-strictness.md) (accepted
  2026-11-15: work-identity admission behind `review.work_identity`)

Amends [ADR-0018](0018-closed-title-creator-comparison.md).

## Context

ADR-0018's #870 amendment left the work-title admission subset empty: no single
transformation family cleared both independently corroborated positive evidence
and same-author boundary evidence, so every table row stayed query-only and the
nullable transformation-lineage field had no canonical value. The sealed #870
corpus nevertheless contained one repeatedly observed shape that no isolated
family describes: a local filename title carrying the complete first-author
prefix followed by an underscore-separated remainder. Admitting either part
alone would open a wide class of same-author collisions; admitting the observed
composition does not.

Separately, the archived #744 snapshot showed titles competing only because one
provider states a decorated form and another the plain form of the same work.
The engine treated these as substantive disagreement, so the owner decided a
difference that carries no bibliographic information, and the affected reports
withheld bibliographic combinations they could safely have formed.

A blinded review of a frozen challenge set drawn from that snapshot (two
independent reviews, 70 of 75 agreeing, five disagreements adjudicated under a
recorded convention) established which collapses are safe and derived the two
guards below. The same evidence showed a stripped colon segment is often the
only independent corroboration an otherwise unelectable subtitle has.

## Decision

**Compound admission.** Work-title admission is granted only by a closed
*compound production*: a named, explicitly reviewed ordered composition of two
or more transformation families. Composition is never implicit. A production
admitting never admits any of its constituent families alone; every row of the
transformation table stays `admission_enabled=False`. One production is
enabled: `author_prefix_then_underscores` — the complete first-author token
prefix, a separator from the closed set, and a remainder containing at least one
filename underscore that normalizes to the provider title under the unchanged
closed comparison. The side is always local. The identity floor is unchanged:
exact complete ordered authors, exactly one provider-local work identity,
original claims untouched, ambiguity rejected, and every translation,
adaptation, abridgement, and variant-marker veto preserved.

The transformation lineage becomes the ordered families plus the derived
production name and side. It is valid only for an admission-enabled production
with side `local`, so no single-family lineage can exist and a persisted lineage
whose production name does not derive from its families is rejected on replay.
The persisted report schema advances `metadata-report-v35` to
`metadata-report-v36`; ADR-0013 rejects v35 at startup and a clean rebuild is
required. Enabling a further production requires its own per-family evidence
and an amendment to this record; the #1260 amendment below revises how many one
amendment may enable.

**Decoration equivalence.** For a title result whose only reason is
`competing_evidence`, exactly two provider-backed WORK alternatives that are
equal after one closed election-grammar decoration match form one equivalence
class whose canonical member is the plain form. Matching is one step only, so
stacked decorations stay competing. The grammar step is exact: removing the
decoration must yield the plain alternative byte for byte, and the current value
must equal one class member byte for byte, so a collapse never rewrites casing
or spacing the review never adjudicated. The two guards below compare under the
closed title comparison. Two evidence-only guards close the class further and
apply to keep and tidy alike:

- *Provider dissent*: every valid WORK-scope provider title claim in the report,
  including claims on candidates that admission or observation rejected, must
  key into the class under the engine's closed title comparison. Any other
  provider work title yields `decoration_equivalence_provider_dissent`.
- *Attestation width*: at least as many distinct provider authorities must
  attest the plain form as the decorated form, otherwise the decoration is
  plausibly integral and the result carries
  `decoration_equivalence_decorated_consensus`. Width is counted over the same
  raw provider WORK-scope title claims the dissent guard reads, not over the
  admitted alternatives: a form stated by a candidate that admission rejected
  still attests it, and counting an alternative's correlations would miss it.
  Local claims are excluded from both sides.

When the current value is the plain form the outcome is a keep with zero writes
(`decoration_equivalent_<family>`); when it is the decorated form the plain
alternative is proposed (`decoration_tidy_<family>`). A parenthesized series
name is tidied only when it is preserved as structured series evidence,
otherwise `decoration_tidy_series_unpreserved`. The tidy tranche is a qualified
automatic decision under the policy identity
`title:replace_target:decoration_tidy`, safety lane `title_layout`, bound to the
F19a successor manifest v5. The proposal policy advances
`fixed-conservative-v18` to `fixed-conservative-v19`.

**Segment corroboration.** A colon segment stripped by the subtitle-segment
match from any WORK-scope title claim, local or provider, inherits that claim's
source correlation and work scope. It never elects a subtitle alone and never
corroborates a subtitle stated by its own source. Segment corroboration elects
nothing among competing provider subtitles; it only fills an empty subtitle
through the automatic `subtitle:fill_empty` projection, under the three guards
below. This supersedes the earlier rule that a colon-derived suffix is never F20
corroboration. An existing segment that corroborates nothing is stated as
`subtitle_segment_uncorroborated`.

Corroboration is decided once, by a single helper both surfaces call, under
three guards:

- *Generic vocabulary*: a segment whose value is a generic provider subtitle is
  rejected as `generic_provider_subtitle` before corroboration runs. The closed
  generic lexicon is `a novel` and `stories`.
- *Provider subtitle dissent*: no valid provider subtitle claim anywhere in the
  report, on any candidate and in any scope, may key to a different value.
  Otherwise the corroboration is withheld as
  `subtitle_segment_provider_dissent`.
- *Attestation width*: at least one provider authority must carry the segment,
  and the distinct provider authorities carrying it, plus one where the local
  claim also carries it, must not exceed the distinct provider authorities
  stating a plain title those segments were stripped from. Otherwise the
  segment reads as integral title text and the corroboration is withheld as
  `subtitle_segment_decorated_consensus`.

A withheld corroboration reports its guard on the seams the uncorroborated
diagnostic uses: the subtitle proposal reason when the election is withheld, and
the preview abstention reason when the projection is. The plain absence of any
corroboration keeps `subtitle_local_corroboration_required`.

**Ordering.** F35's colon and series abstentions now run after its
provider-agreement gate rather than before it. This is a behaviour change in
F35: a title F35 would never have elected no longer abstains under
`provider_consensus_title_colon_unused` or
`provider_consensus_title_series_unpreserved`, and reaches the F41 election
instead. Without it the two elections are not disjoint — F35's abstentions
pre-empted the subtitle-segment and series families of F41 entirely.

### Audiobook single-family lineages (#1255)

`leading_sequence_token` and `right_hand_segment` (ADR-0018) are permitted
single-family dispatch lineages on the audiobook ladder only. No compound
production is added: neither family composes with another, and neither admits.

### iTunes listings ending in "(Unabridged)" (#2640)

The wording the owner accepted on 2026-12-25
([ADR-0061](0061-audiobook-provider-posture.md), clause 9) adds one
single-family production, `provider_audiobook_unabridged`, and with it a second
production whose side may be the provider. It ignores one closing
" (Unabridged)" on an iTunes Search listing matched to an audiobook. The rest
of the title and the complete authors must match exactly, and every variant
veto stays. The listing's title claim is kept as the store sent it. No other
source, and no ebook, reaches it, and it admits a cover and no field value.

One lane keeps several iTunes listings, so its lineage names the production
that any of them needed; listings that match as stated need none. A listing
that needs a different production from the first is left out. A report refuses
an iTunes listing held by any other source.

### Band-corroborated productions (#1260)

The owner decided on 2026-10-19 to amend this record's one-production
consequence before admitting the band-corroborated productions. One amendment
may now enable several productions, provided each carries its own per-family
evidence, each closes its own constituent where it is delivered in increments,
and no production composes with another or with an existing production.

**Band precondition.** These productions admit only on an audiobook plan's
asserted WORK lane, from an audiobook provider authority, with the candidate
inside the tight band of the item's single local runtime. The band is
ADR-0064's `RUNTIME_BAND_TIGHT_SECONDS`, compared through its
`runtime_agreement`, and the candidate must have no recording language or
format conflict. An item with no single local runtime gets no widening. This
inverts ADR-0064's admission-then-band order for these productions only. The
alternative-title lane (#1255), fed ASIN lanes, the overflow witness, ebooks
and every other authority keep their rules byte-identical.

**Three productions.** Each is single-application or authors-only, with the
side and field stated, and none composes:

- `band_parenthesized_series_name` and `band_order_inverted_series_prefix`:
  the lane's dispatch lineage is the normalized rung with exactly that one family, with or without the narrowing
  retry. The provider title and ordered authors must admit exactly, with no
  transformation, against the title of the ladder query that carries that
  lineage. Reordered authors do not admit. The product's own stated series
  must corroborate the decoration the rung stripped: one membership's name is
  closed-equal to the stripped series name and, where the rung stripped a
  position, that same membership's position equals it as a decimal number. An
  inverted prefix always strips one. A parenthetical strips one when it ends in
  an optional comma, an optional marker from the shared series vocabulary or
  `#`, and a decimal number, so "(Example Saga 3)" and "(Example Saga, Book 3)" need
  "Example Saga" at position 3; any other parenthetical is a name alone. A
  product with no series, a different one, or the name and position on two
  memberships never admits. The original local title carries neither a
  variant marker nor a whole-word recording-format term (dramatised,
  dramatized, dramatisation, dramatization, dramatisations, dramatizations,
  abridged, unabridged, abridgement, abridgment, full cast, full-cast or
  radio); "The Dramatist" is not a dramatisation. A product that
  `provider_candidate_work_identity_contradiction` classifies as an explicit
  contradiction of the asserted title never admits, even where the rung title
  matches. The lineage is one local title application of that family.
- `band_initials_fold`: the titles are closed-equal with no other
  transformation, the author counts are equal and the authors are compared in
  order. Each pair is closed-equal, or closed-equal once runs of single
  letters each followed by a full stop are folded to the same letters
  separated by spaces, and at least one pair needs the fold. Tokens split on
  the whitespace the closed comparison collapses, no-break and thin spaces
  included. "J.R.R." and
  "J. R. R." fold to "J R R"; "JRR" does not change. Every folded name keeps a
  token that is not a single letter. The lineage records one local or provider
  authors application per changed side, with the author's ordinal. The new
  `initials_fold` family is a table row that is neither query- nor
  admission-enabled and is audiobook-only.

**Trailing series sequence: not enabled.** A trailing sequence ("Part II",
"Book 2") strips a position and no series name, so a product's series cannot
corroborate it: "Henry IV, Part II" would admit a same-author "Henry IV" in
any series at position 2. The replay recorded on #1260 found 0 positives for
it. No `band_trailing_series_sequence` production exists, and a lineage
naming one is refused.

**Band-first set rule: deferred.** The proposed rule would admit the one
tight product when every other admitted product lies outside the 600-second
loose band. It ships only with at least one positive and no false admission,
and the replay recorded on #1260 found none, in the engine or in a predicate
scan over every retained page: of the 68 refused pages it reached, 66 had no
admitted candidate and 2 had two candidates inside the band, correctly
refused. It is not implemented.

**Unchanged floors.** The variant, translation, adaptation and abridgement
vetoes; `recording_variant_conflict`; exact fed-ASIN admission (#1257); the
alternative-lane rule (#1255); ebook byte-identity; and the rule that the band
never admits alone all hold. Set admission first runs exactly as before and
widens only when that refuses, so every set it admitted before admits with the
same candidates and lineage.

**Evidence.** The replay recorded on #1260, over the #1086 snapshot and the
retained provider bodies:

- Floors: 91 of 91 case-bearing admissions with 0 on chapter basis, 238 of
  238 duration claims equal to their track sums, the band refusing the same
  21 of 108 candidate-bearing items, and the wrong-title control refusing 38
  of 38.
- All 81 stored audiobook work-lane admissions are identical.
- Title productions: 11 admissions (8 inverted series prefix, 3 parenthesized
  series name), 0 false. Initials fold: 0.
- 4 newly corroborated items gain 22 automatic outcomes, none wrong; hints
  fed fall from 58 to 47, and measured items with no retained Audible
  candidate from 59 to 57.

**Persistence.** The productions advance the report to `metadata-report-v57`.
**Clean rebuild required** under ADR-0013. The lineage shape is unchanged.

**Validation.** Unit matrices for each production in both directions,
including the explicit-contradiction guard and an alternative-lane rung,
dispatch canonicality, lineage round trip and forged-lineage rejection,
report replay with and without band claims, v57 persistence and v56
rejection, and integration through the real Audible and Audnexus adapters.

### Corroborated admission and the band-first set rule (#1307)

The owner approved on 2026-10-21 and 2026-10-22 admitting band-agreeing
audiobook products that exact title admission refuses, through one
corroborated rule rather than a production per refusal shape, together with
the band-first set rule deferred above. A clean rebuild under ADR-0013 was
accepted.

**Where it applies.** Only Audible's asserted WORK lane on an audiobook plan,
and only after every exact path admitted nothing: set admission first runs
exactly as before, then with the #1260 band productions, and only a page every
path refused reaches the rule. The asserted lane walks its whole ladder first,
and the #1255 alternative lane is then asked as before; only when every
alternative lane the plan carries was asked and ended `no_match`, and no ASIN
lane (the carried one included) answered with a product, does the rule read the asserted
lane's refused pages. An exact admission on any lane therefore always comes
first, and report validation refuses a rule admission beside an alternative
lane that was not asked or did not end `no_match`, or beside an ASIN lane that
answered with a product. A rule admission records every rung the walk sent.

The three kinds of lane block the rule differently. An ASIN lane that
answered with a product, the carried one included, blocks it, because an
exact path already answered; that holds as well when the product was kept
only as its identifier, such as a carried product out of band or one the
#1316 narrator gate refused. A carried lookup that failed does not: under #1316 a failed carried lookup is
no answer, so the rule reads the asserted lane's refused pages as if no ASIN
had been carried. A failed alternative lane does block it, because that lane
was never answered as `no_match` and an exact admission there may still be
waiting.

A provider retry (#1257) sees only the lanes it retries. It keeps the rule
only when every planned alternative lane is retried with it or already ended
`no_match`, and no ASIN lane left out of it answered with a product. An alternative lane
suppressed behind a failed asserted lane was never asked, so a retry of the
asserted lane alone runs without the rule. It still walks the asserted
lane's whole ladder, the leading-number rung included, because the report
records every rung that lane sends however the rule ends. The refused pages are not
retained, so a later retry of the alternative lane alone that ends
`no_match` cannot re-arm the rule; the item waits for its next full
preparation. A rule admission
from a page before the ladder's last keeps that page's cover sources. The carried
lane (#1316, ADR-0088) may verify a refused product through the same rule. The alternative-title lane, every other
fed ASIN lane, the overflow witness, ebooks and every other authority keep
their rules unchanged.

**The rule.** One product admits when all of these hold:

- its runtime is inside ADR-0064's tight band of the item's single local
  runtime, read as a whole-minute floor;
- its title is related to the lane title: after accents, case, articles,
  apostrophes and punctuation fold, the titles are equal, the product's title
  and subtitle joined equal the lane title, one contains the other as a
  contiguous run of words, the product's main title before a colon is
  contained in the lane title, or the two share at least half of their
  combined words;
- its narrator agrees with the target's or the recording's narrators, or its
  series position equals the target's for a series whose normalized name is
  equal;
- nothing contradicts it: no disjoint narrator cast, no disjoint author list,
  no different position in the same series on any pair of memberships, even
  where another pair agrees, no recording language or format
  conflict, and no work-identity veto (an abridger, adapter or translator
  credit, or a variant marker in the title).

A language contradiction needs a language the local file states, as
`recording_variant_conflict` reads it everywhere; most audiobook files state
none. Where the library declares its languages (#1315, ADR-0064), a file that
states none is held to them instead. A product in another language then fails
the rule only by lacking a narrator or series agreement, or by its runtime.

A title that runs on past the other with a new word is the shape of a sequel
by the same author and narrator, so it admits only when its series position
agrees; a narrator agreement alone does not admit it. The product title is
read joined to its subtitle, and either side may be the longer: "Example
Journey Home", "Example Journey: The Return" and a separate subtitle "The
Return" all run on past "Example Journey", and "Example Journey Home" runs on
past a product "Example Journey". Decoration does not run on: the stop list
both audiobook title grammars share ("book", "edition", "unabridged", ...),
"a novel" and the series names either side states. A number or roman numeral
is decoration only before the shorter title and only when it is not the
product's own series position: a bare "12 Example Journey" beside "Example
Journey" does not need a series, unless the product sits at 12 in its
series. After the shorter title it is a sequel's mark, so "Example Journey
2", "Example Journey II", "Example Journey: Volume 2" and "Example Journey:
Example Saga, Book 2" need their series to agree. A roman numeral is two to
six letters worth at most 39, so a word that only spells one ("mix", "mi",
"i") runs on like any other word. So "Example Journey: A Novel" and
"Example Journey (Unabridged)" do not need a series. Neither the number rule
nor the numeral bound changed any rescue in the #1294 replay. A local title with a
subtitle the product lacks ("Example Journey: Into the Fold" beside "Example
Journey") does; no measured rescue had that shape.

When several products qualify, each must state a narrator and every pair must
share one, or none admits: an unnarrated edition beside a narrated one could
be any recording. Otherwise the closest runtime, then the lowest identity, is
chosen. The title guard is mandatory. Without it every rule tried admitted
same-author, same-narrator neighbours in the same series.

**Residual risk, pinned by tests.** Two titles that share at least half their
words ("Example and the Iron Gate" beside "Example and the Silver Gate") are
related, and with the same author, narrator and band and no local series to
contradict, such a neighbour admits. No guard was found that refuses it
without also refusing a measured rescue of the same shape; a known local
series position does refuse it. The same holds for an edition in another
language when the file states no language.

**Lineage.** The production is `band_corroborated_title_relation`: one local
title application of the new `corroborated_title_relation` family, a table row
that is neither query- nor admission-enabled and is audiobook-only. The
dispatch lineage is the rung the page was asked on, which must be a rung of
the lane's own ladder. Replay recomputes the rule from the report's own
claims, and a forged narrator or series claim fails it.

**Band-first set rule.** When at least two products admit one by one, exactly
one of them is inside the tight band and every other one is outside the loose
band, the tight one is kept, unless it has a recording-variant conflict or its
narrators contradict the target's. It then replays alone through the path
that admitted it, so its lineage is that path's, and it is recorded as that
path stops: its rungs and hints run only to the rung its lineage names, so
validation still requires an exact admission's count. Because nothing on the
lane names it, validation cannot tell a band-first admission from an exact
one, and the deferral is the only thing that orders it after the exact
paths.

**Per-shape productions: not added.** Title and subtitle join, subtitle
stripping with series corroboration, article fold, right-hand segment and the
band-gated rung title are each a case of the rule. A separate production for
any of them would admit nothing the rule refuses, and would need its own
evidence. The `leading_number_stripped` query rung (#1307) is query-only:
what it finds admits by exact admission or by the rule.

**Evidence.** An offline replay over the #1294 snapshot and the retained probe
bodies, driving the real Audible adapter, compared with the #1316 tree:

- Probe items: 42, with 92 requests against the retained bodies. Rescued: 14, 8 through the rule on the leading-number rung,
  2 through the rule on the normalized rung, and 4 through the floor reading
  on the exact path. Every admitted product is inside the band (largest floor
  distance 69 seconds) and none has a narrator disagreement; 2 of the 15 have
  no known narrator and agree on series position. The one earlier admission
  is unchanged.
- Stored reports: all 125 admitted audiobook identities, 83 of them with a
  recording ASIN, are unchanged. The floor reading adds 6, all inside the band
  (37 to 77 seconds) with no narrator disagreement.
- Cross-item control: 57,570 product and item pairs, 3,043 of them
  same-author. 18 admit, every one the same book: 17 a product the item's own
  pool also holds, and 1 a series-position title naming the product's book.
  Different-work admissions: 0.
- Holdout control: with the chosen product removed, 0 of 203 items admit
  another product.
- Different-recording control: on the 4 items where Hardcover matched the file
  and Audible's candidate is another recording, nothing admits.
- The band-first rule found no positive in this replay; its tests are
  synthetic.

**Persistence.** The report advances to `metadata-report-v61`, which retains
refused products, and the proposal policy to `fixed-conservative-v38`.
**Clean rebuild required** under ADR-0013.

**Validation.** Unit matrices for the rule's admit and refuse cases, title
relation, narrator set agreement, language conflict, band-first, set
admission and lineage canonicality; and the real Audible adapter end to end,
covering the post-walk retry, the leading-number rung, the dispatch bound,
forged-narrator replay refusal, retained refused products and carried-lane
verification.

### Ebook parenthesized series name (#1499)

An ebook titled `Title (Series Name)` is the work its providers call `Title`
by the same authors, and before #1499 it matched none of them: the normalized
rung sent the stripped title, the provider answered with the work, and exact
admission refused it. On an ebook plan, `band_parenthesized_series_name` now
also admits without the band or the runtime. The lane's dispatch lineage is the
normalized rung with exactly that one family. The provider title and authors
must admit exactly, with no transformation, against that rung's title and the
local authors; reordered authors admit. The local title carries no variant or
recording-format term. A product that states its series must state the
stripped name, as on the audiobook path. A product that states none admits
only a decoration that names no volume, part or collection (book, part,
volume, box set, omnibus, trilogy, collected, guide, workbook and similar) and does not end in a bare number, roman
numeral or number word, so `(Volume 2)` or `(Part Two)` never collapses into
the bare title; a series position such as `(Saga, #2)` is still a series name.
The explicit-contradiction guard still refuses. A bracketed subtitle that
reads like a series name and that no source states, such as a volume's own
title, is the residual risk. No other family, rung or production changes for
ebooks.

Over the #744 full-library snapshot, 179 of 2,026 ebooks carry a bracketed
series name the normalized rung strips, and 49 of the 228 that matched no
provider are among them; 46 of those 49 were also rate limited, so only 3
clearly share this cause. Both counts predate the volume and part refusal, so
some of the 179 are now refused. A lane that narrows and then finds nothing,
or that ends rate limited, records no rungs.

### Bracketed identifier suffix (#1496)

A title-and-author work whose title ended in `[ISBN 978…]` stayed the owner's
choice while ISBN-matched works with the same decoration were tidied: the
`explicit_identifier` step read only a bare `ISBN 978…` suffix, and `(ISBN
978…)` was read as a parenthesized series name. The step now also removes a
square or round bracket that encloses exactly one labelled, checksum-valid
ISBN, and the election grammar reads that suffix as `explicit_identifier`
before any parenthesized family. An invalid checksum, an ASIN, other words in
the bracket or text after it stay unmatched. The provider-consensus and
decoration-equivalence guards are unchanged, so one provider alone still
tidies nothing. The same step shapes the work lookup, so such a title is
looked up as its bare title, with no empty bracket left behind. The proposal
policy moves to `fixed-conservative-v42`.
**Clean rebuild required** under ADR-0013.

### Titles, authors and covers that differ only in how they are written (#2250)

The owner accepted on 2026-12-24 that a title, author list or cover that asks
only because of how a value is written is decided by the rules below. They
run only on a title the elections above leave unresolved, so every title
those elections decide is decided exactly as before. They never decide a
title those elections ask about because the clean title would lose a
subtitle or a series (`provider_consensus_title_colon_unused`,
`provider_consensus_title_series_unpreserved`,
`decoration_tidy_series_unpreserved`): it still asks.

**One comparison.** Two values are written alike when they are equal after
folding case, accents, straight and curly quotes and apostrophes,
whitespace, and `&` against `and`. Tokens must match after folding: no fuzzy
match, no source ranking, no AI. One shared key (`domain/written_form.py`)
serves the title rules, the author rule, the front-matter check and the
cover check. The folds that work matching and provider search use are out of
scope and do not change.

**Independent sources** are distinct provider correlations, as the
elections above count them, and a source counts only when its record
carries this book's authors. A local claim is never a source, and a title or
author list that only the book itself states still makes the field ask: no
rule outvotes it. As in ADR-0075's election, a title the book's opening
pages state is replaced only by that heading written alike or less one
decoration the book keeps, and an author the opening pages name that a
record does not carry keeps the title asking.

**Rules, in order.** The current title is the starting point.

1. *Front matter.* An opening-page heading that is a front-matter word
   (copyright, copyright page, contents, table of contents, dedication,
   acknowledgements, acknowledgments, epigraph, title page) is not read as a
   title.
2. *Keep.* The current title is kept, with no write, when at least two
   independent sources state it and they outnumber every other title, or
   when at least one states it and every other title is the current one plus
   one decoration. A title one record names that is outnumbered this way no
   longer makes the field ask.
3. *Take the title the sources agree on.* When at least two independent
   sources state a title and no source states another, it replaces the
   current one. Where at least two of those records came from the book's own
   ISBN, the title may leave out other text of the current one, as ADR-0075's
   election already does, except bracketed text that is not series text, or
   a bracketed series the book does not keep (rule 4). Records found any
   other way must state the current title written differently, less at most
   one decoration.
4. *Take the clean title.* The current title is replaced when removing one
   decoration leaves a title that at least two independent sources state,
   and at least as many as state the current title. One source is enough
   when the removed text names a series the book's own evidence (its files
   and current fields, never a source) states. A
   decoration is series text before or after the title (`Saga 05 - Example
   Title`, `Example Title (Saga Book 5)`, `Example Title: The Saga`), a sales
   blurb after a colon, or a generic tail (`A Novel`, `Stories`). Bracketed
   text is series text only when it is a series label (`Saga Book 5`,
   `Saga, #2`, `Book 5`) or names a series the book's own evidence states:
   `(Unabridged)` or `(Penguin Classics)` is part of the title. Series text
   that carries a series or a position (a bracketed series, a bare `(2)`,
   `: Book 2` after a colon) is removed only when the book keeps or states
   that series, and a position alone names none; otherwise the field asks
   with `decoration_tidy_series_unpreserved`, as the tidy above does.
5. *Authors.* `R. F. Example` and `R.F. Example`, a dropped accent, one
   missing middle initial, and `Example, Robin` against `Robin Example` name
   the same person. The current spelling stays, except that `Last, First` is
   turned round when at least two independent sources support the list and
   one states the turned list letter for letter, accents included; that
   source's list is written. A turned list is written only when
   Audiobookshelf would store it as sent: authors the book already has keep
   their order and capitals, and new names come last. Otherwise the field asks
   (#2880, #2884). The current list also stays when at least two independent
   sources state it and outnumber every other list.
   Where the contributor-display election above (F38) decides, it still
   does.
6. *Covers.* The cover's title check uses the same comparison, and a title
   that differs from a record title only by one decoration does not name
   another work. A verified current cover no longer asks for that reason.

**Never shortened.** Rules 3 and 4 refuse, and the field still asks, when
the removed text names an edition (illustrated, anniversary, deluxe,
omnibus, abridged, collector's: `title_edition_named`); when the clean title
is the name of the book's own series (`Saga: The Second Story` never becomes
`Saga`: `title_is_series_name`); or when another title also has source
support and is neither the current title nor the clean one
(`decoration_equivalence_provider_dissent`).

**What is written.** A replacement keeps a source's own spelling, or the
current title's letters where every source writes the title in capitals. A
spelling only the book's own pages state is never written. A title these
rules decide that no safe combination with subtitle and series can carry
goes back to what the elections above left, with every option.

**Media.** Title rules 2 to 4 apply to ebooks only. Audiobook title
authority is chosen by the effect of a write, not by the rule that proposed
it (F46), so an audiobook title rule would act at once under an option
already qualified on other evidence. Audiobooks join only with their own
measurement. Rule 1 applies to EPUB opening pages, rules 5 and 6 to both
media.

**Authority.** No new option is added and no qualification manifest
changes. Rule 3 writes under `title:replace_target:provider_consensus_noise`,
rule 4 under `title:replace_target:decoration_tidy` and rule 5's turned-round
name under `contributor_names`. Rules 2 and 5 otherwise keep the current
value and write nothing. Ask me, Ignore, pins, owner answers, pause, the
title-layout suspension, consent, backup, plan validation, read-back and
audit are unchanged.

**Why this evidence stands in for ADR-0092's labelled-precision bar.**
ADR-0092 decision 5 lets a relaxation act only on owner-labelled value
precision measured through #1418, because a relaxation can pick a value the
owner never stated. These rules pick no new value: every value they write is
one that independent sources state, differing from the current one only in
how it is written or by text the closed list names, or, from records of the
book's own ISBN, the title ADR-0075's election already takes. The evidence that
matters is therefore whether the rules ever change which book a field names.
It comes from a replay over the owner's own store, which reports each
changed field by rule and how the rules compare with the owner's own answers
and with existing automatic decisions, and from the owner reading the
private list of every changed value before merge. This exception covers
these rules only; every other relaxation still meets decision 5.

**Evidence.** `scripts/written_form_replay.py` over the owner's store, with
the rules off and then on. Fewer ebook titles, authors and covers ask, and
audiobook fields barely move. The title rules agreed with every settled
Automatic title they answered. One settled title differs from an owner
answer; it is in the private list the owner read before merge. The totals
describe the owner's own library and are kept privately.

**Versions.** The proposal policy moves to `fixed-conservative-v64` and the
decision policy to `deterministic-shadow-decision-policy-v39`. **Derived
regeneration required**; no clean rebuild.

### Wider written-form rules (#2901)

Accepted by the owner on 2026-12-27. The rules above now also
decide in four cases where a field kept asking only because of how a value
is written, or because one book was entered twice.

1. *One book entered twice.* A source whose records name more than one work
   counts as naming one work when all of these hold:
   - every record states one title and a complete author list;
   - every pair of records names the same people, compared as in 2;
   - every pair of titles is written alike, or one is the other plus a
     subtitle after a colon, a sales line or a generic tail such as
     `A Novel`.

   A different title, series text, a tail that numbers a volume (`Book 2`,
   `Part II`, `2`), a subtitle after the book's own series name, an edition
   word or a record without an author list still makes them two works.
2. *Authors person by person.* A record carries this book's authors when its
   list names the same people as each of the book's lists (package metadata
   and current authors). People are matched one to one, in any order, under
   ADR-0096's creator comparison: the closed comparison, the dotted-initials
   fold with its collapse guard, and a middle initial stated on one side
   only. A name on the book's list that the record credits in another role,
   such as translator, narrator or illustrator, is left out of the book's
   side. A name that only one side has still keeps the record out.

   Rule 5 likewise matches people one to one, in any order, with its own
   name comparison above. A source that names the current people in another
   order states the current list, and the current list keeps its own order. Rule 5 also turns a `Family, Given` name round on a
   single source when all of these hold:
   - the record that states the turned list is one the book's own ISBN
     found;
   - it states that list letter for letter, accents included;
   - no source states another list.
3. *The book's own longer title.* A title that only the book states no
   longer keeps the field asking when both of these hold:
   - it is the current title plus one closed decoration that names no
     edition, or plus a subtitle after a colon that names no edition and
     numbers no volume;
   - at least two independent sources state the current title and none
     states another.

   The current title is kept and nothing is written.
4. *Narrators joined into one line.* The current narrator list is kept
   (`contributor_names_written_alike`) and nothing is written when every
   narrator value offered beside it is that list joined by a comma or a
   semicolon, in the same order and written alike. Another order, another
   name, or a credit prefix such as `Read by:` still asks.

**Left out.** These rules do not cover a subtitle offered on its own that is
already the end of the title, a full middle name on one side, `St.` against
`Saint`, or honorifics. The first could only safely be decided once the
title is settled, so it stays with the title question. Matching is also
left out: its duplicate-entry rule under ADR-0096 does not change.

**Authority.** No option is added. Rule 5's turned name writes under
`contributor_names` as before.

**Evidence.** As for #2250: a replay of the build before and after over the
owner's store, and the owner's reading of the private list of changed values
before merge. ADR-0092 decision 5's #2250 exception covers this evidence.

**Versions.** The proposal policy moves to `fixed-conservative-v65`.
**Derived regeneration required**; no clean rebuild.

### One source that disagrees, and a title with no rival (#2999)

- Status: accepted (accepted by the owner on 2026-12-29)

The first two rules keep an ebook's current title and never write or offer
one. They leave out audiobooks, whose titles never go through ADR-0075's
election.

1. *One source that disagrees.* The current title is kept when the file states
   it and no other, at least two independent sources state it with the book's
   authors, one of them found by the book's own ISBN, and no more than one
   source states any other title.
2. *A title with no rival.* The current title is kept when it is the only one
   offered and every record from the book's own ISBN states it.
3. *Back pages.* A front-matter heading, such as "Copyright", is not read as a
   title at the back of the file either (#2250, rule 1).

Both keeps still ask when the book the owner linked has another title, when a
record that agrees differs from the book in language, translator, adapter or
abridger or leaves out an author the opening pages name, and when no safe
bibliographic combination carries the title. The authors keep their own rules.
A cover of the other work is held as before
([ADR-0093](0093-measured-cover-rules-and-current-cover-protection.md)).

**Evidence.** A replay of the builds before and after over a full library
copy, with every title it keeps read against the sources.

**Versions.** The proposal policy moves to `fixed-conservative-v71`.
**Derived regeneration required**; no clean rebuild.

### Text that is only added to a title (#3076)

- Status: accepted by the owner (2027-01-01)

These rules run last, on a title every rule above leaves asking, for both
media. They read a title as its main title and the text around it: a series and
number in front, brackets, text after a colon, an ISBN or source tag. Every
title the sources and the book give must have the same main title, article
included, and no added text may name a volume, part, set, edition or another
book. An accent the shorter title leaves out is no added text, so it asks.

1. *Headings.* "Chapter One", "Prologue", "Copyright" and the like, or an
   author's name, are no title where only the book's own pages show them.
2. *Keep.* The current title is kept when every other title only adds text to
   it and at least one source states it. A series, sales text, a kind of book
   ("A Novel") or an ISBN may be all that every source adds.
3. *Write.* The title at least two sources state, with no other stated by more,
   is written when the current one adds only a series, sales text, a kind of
   book, a file's own tag or an ISBN. A series the title names must be one the
   library or the book itself states, with the same number: a source's word is
   not enough. A series Automatic fills is in the library at the next read, and
   the title is tidied then, so a fill that is refused or fails cannot cost the
   book its series. "A Tide Cycle Novel" where no such series is known, and
   "The Final Adventure", may name a series or a story, so they ask. So does a
   title that would be only the series' name. It is written under the
   decoration-tidy option (`decoration_tidy_added_text`).

Rule 2 of #2250 kept a title only against series text and plain decorations;
a bracket such as "(Penguin Classics)" added by some sources now keeps it too.
Sources that differ in authors, language, translator or work, and a linked book
with another title, still ask. The cover check still counts every other title.

**Evidence.** A replay of the builds before and after over a full library
copy, with every title written or kept read against the sources.

**Versions.** The proposal policy moves to `fixed-conservative-v73` and the
shadow decision policy to `deterministic-shadow-decision-policy-v51`.
**Derived regeneration required**; no clean rebuild.

### A title waits for its series, and then stays settled (#3087)

- Status: proposed

These rules hold for every title Automatic may write, on both media unless
they say otherwise.

1. *Wait.* A title that gives up a series label is written only once the
   library holds that series, with every number the label gives. A series
   filled by the same read does not count, because it is a separate write that
   can be refused. The next read finds it and writes the title. Until then the
   title asks. A subtitle written by the same decision may carry the label
   instead.
2. *What a label is.* Beside the labels read before, it is a leading volume
   number ("03 Ember"), a number in words ("Book Three"), a series name without
   its closing "Saga", "Cycle" or the like, and a whole title that is only the
   series' name.
3. *Words that guard the series.* While Automatic fills series, the series is
   empty and a source gives one, a title that loses words such as "Omnibus",
   "Box Set" or "Books 1 and 2" asks, and on an ebook "Full Cast" too. Without
   them the next read could fill a series that belongs to another book.
4. *Stay.* A title that is kept stays kept when the library comes to hold a
   series the sources give. An ebook's title also stays when only the file's
   older title speaks against it. That needs a record with the book's authors,
   found by its own ISBN, and no source with another title, or two sources that
   already keep it. Any other title may only have text more or less. It still
   asks when a source or the file gives another name, number, set or edition.

**Evidence.** Two reads in a row over invented titles on both media, and a
replay of two reads over a full library copy before the merge.

**Versions.** The proposal policy moves to `fixed-conservative-v74` and the
shadow decision policy to `deterministic-shadow-decision-policy-v52`.
**Derived regeneration required**; no clean rebuild.

## Consequences

### Positive

- Titles that differ only by one closed decoration stop consuming owner
  attention, and works already holding the plain form resolve with no write.
- Re-executing the sealed #870 corpus (89 cases) against the candidate admitted
  5 of 5 adjudicated same-work compound cases, rejected
  2 of 2 different-work collisions, with 0 false admissions
  and 0 false rejections; every other family kept its query-only disposition.
- A collapsed title carries one alternative. #1002 retains an evaluation-local
  association from each eligible removed decorated representation to the plain
  alternative after all election guards pass. Complete bibliographic tuples may
  retain independently supported components without adding evidence or borrowing
  source identity. Direct lookup and surviving policy membership remain authoritative;
  series applicability and automatic qualification remain separate gates.
- Subtitles a cross-source segment corroborates become automatically fillable
  instead of stalling as uncorroborated.

### Negative

- The report schema and proposal policy both advance, so every pre-release
  application database needs a clean rebuild.
- The compound rule is not a general composition mechanism. One reviewed
  amendment may enable several productions, provided each carries its own
  per-family evidence, each closes its own constituent where it is delivered in
  increments, and no production composes with another (#1260).

### Neutral or deferred

- Stacked decorations, fuzzy similarity, and three-or-more-member classes stay
  competing evidence and remain owner decisions.
- No effect or write authority is granted: the tidy tranche is decision-only.

## Alternatives considered

### Enabling `filename_author_title_prefix` alone

The #870 review rejected it: the prefix rule alone admits same-author
collisions where the remainder is a different work by the same author. The
compound's underscore requirement is what separates the observed filename shape
from ordinary prose titles.

### Allowing N decorated members in one class

The frozen challenge set adjudicated every multi-alternative case as abstain,
so there is no evidence for a rule wider than one plain and one decorated form.

### Requiring the stripped colon segment to be preserved as a subtitle

The review accepted 17 tidies of which 10 carry a colon segment no provider
subtitle claim states; such segments are decoration dropped from the title. The
two guards already exclude integral-colon titles, so a title-side preservation
requirement would only suppress accepted collapses.

## Validation

Unit coverage for each family in both directions, both guards, stacked and
multi-alternative fail-closed, series preservation, the reordered
provider-consensus abstentions, the compound admission matrix and its negatives
(prefix-only, underscores-only, wrong author, author subset, remainder
collision, separator outside the closed set, provider side), each segment
corroboration guard on the election and the projection seam, persisted lineage
round trip and replay rejection, schema v36 readback and immediate-prior
rejection, the shadow decision rule table and the tidy tranche's persisted
automatic decision, and the frontend labels and comparison notices. The private
qualification runs the F35-route tidy challenge set, the F20 retained-document
subtitle re-score, and the #870 compound corpus re-execution; only aggregates
leave the private lab.

## Level admissions (#1355, #1780)

The dotted-initials fold reaches ebooks only through
[ADR-0096](0096-owner-chosen-work-identity-strictness.md)'s level predicates,
under that ADR's one-work and sibling-veto set rule, and review-only until
#1418: a level-matched cover is labelled for the owner and never elected. A
level admission records no production or transformation lineage. The band
production and its `initials_fold` row above are unchanged. A WORK answer
that set admission refuses is retained as `identity_refused_candidates`, read
only by ADR-0096's level path under the same one-work and sibling-veto rules
over that set; a set its bound or byte budget truncated admits nothing, and
the records are never live evidence.

## Amendment: two more title productions (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24; the sentence on
  #1878 was added, and accepted by a decision card, on 2026-12-25)

This amends "One production is enabled: `author_prefix_then_underscores`", and
supplies the amendment that "Enabling a further production requires". The
band productions have their own amendments above, and `latin_combining_marks`
its own record ([ADR-0068](0068-latin-combining-mark-work-identity.md)). Two
more were enabled without one. Each applies one title change, combines with no
other transformation, and keeps the variant-marker and author checks.

- `local_audiobook_unabridged`, since #1059 (2026-09-14). On an audiobook, a
  library title that ends in exactly ` (Unabridged)`, once, is compared
  without it. The rest must equal the provider's title under the closed
  comparison, with the same complete authors in any order and no author
  repeated on either side. Since #1878 a local translator credit that the
  product also lists is left out of that comparison
  ([ADR-0018](0018-closed-title-creator-comparison.md) as amended). A
  provider's title is never stripped.
- `provider_associated_series_suffix`, since #1045 (2026-09-13), on ebooks and
  audiobooks. It is tried only when the ordinary comparison admits nothing.
  The provider's product must state exactly one series, with a valid name and
  position, and any subtitle it states must be exactly `<name>, Book
  <position>`. The provider's title, or else the library's, must end in
  exactly `: <name>, Book <position>`. Without that ending the titles must be
  equal, with the same complete authors in any order.

The record changes because both rules match books on purpose and neither had
its amendment. Issue #1047 lists the first under "Accepted matching
corrections" and says the owner approved the combined implementation on
2026-09-14. ADR-0073 mentions the second. For the second, no owner decision
was found on record before 2026-12-24.

## Amendment: written-form title rules on audiobooks (#2992)

Status: accepted (accepted by the owner on 2026-12-29) (#2992)

The "Media" paragraph of the #2250 amendment changes:

- Now: "Title rules 2 to 4 apply to ebooks only. Audiobook title authority is
  chosen by the effect of a write, not by the rule that proposed it (F46), so
  an audiobook title rule would act at once under an option already qualified
  on other evidence. Audiobooks join only with their own measurement."
- Becomes: "Title rules 2 to 4 apply to both media. An audiobook title they
  decide is written under the audiobook title operation its effect names
  (F46). On an audiobook, Audible and Audnexus count as one source."

The rest of the paragraph stays. The replay over a full library copy that
[ADR-0073](0073-audiobook-decision-qualification.md) describes stands in place
of the measurement the old sentence asked for.
