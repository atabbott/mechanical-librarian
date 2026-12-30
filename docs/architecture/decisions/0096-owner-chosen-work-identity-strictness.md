# ADR-0096: Let the owner choose how strictly title and creator agreement establishes work identity

- Status: accepted (accepted by the owner on 2026-11-15)
- Date: 2026-11-07
- Owners: project maintainers
- Issues: #1355, #2899
- Amends: ADR-0018 and ADR-0067 (work-identity admission: behind
  `review.work_identity`, work-scope fields may also admit by a level's
  predicate), ADR-0059 (which candidates are identity-confirmed for covers),
  ADR-0093 (the eligible set and its order)
- Adopts: ADR-0092, placement amended (see the activation amendment)
- Amended by: [ADR-0108](0108-ledger-and-derived-state.md) (accepted 2026-11-26: a
  carried owner answer keeps its cause and stays supersedable by a later
  `matching_changed` row, which ends its carry; terminal decisions are not
  re-checked against level offers a regeneration dropped),
  [ADR-0097](0097-keep-the-bibliographic-combination-gate.md) (its agreed series
  amendment, accepted 2026-12-27: an empty series a wider level's records agree on)
- Supersedes: none
- Superseded by: none

## Context

A provider record informs a work-level field only once it is bound to the
work. Today the binding depends on how the record was found and on the field.
The main paths are:

- A non-cover work field admits a record from a title and author search
  through that lane's closed title and creator set admission (ADR-0018,
  ADR-0067, ADR-0068), and a record from an ISBN search through an ISBN family
  match with exact title and creator agreement.
- Series also has an ISBN fallback whose title and creator comparison is not
  exact.
- Audiobooks also admit through a retained recording admission, a matching
  local ASIN and the ASIN lane.
- A cover candidate is verified only by an accepted or associated identifier,
  or by a retained recording admission. Without either it is `unknown`, or,
  for an ISBN-lane record whose title agrees and whose creators are not
  opposed, `plausible_match`. Neither is eligible.

On the retained full-library snapshot every blocked cover work had matched
some provider, but the records found by title and author were never bound to
the work for covers. In the 2026-10-25 evaluation sample, 4 of 17 description
fields needing attention were refused as not shown to describe the work, each
with one synopsis for the right book.

An offline replay on 2026-10-24 swapped the identity rule while running each
snapshot's own source; baseline replays reproduced the persisted outcomes
exactly (1,955 of 1,955 non-cover cases, 1,761 of 1,761 on the #744 ebook
library, 2,424 of 2,424 cover identities). Precision was measured on natural
controls: positives are records with accepted identifier evidence; negatives
are unrelated identifiers, contradictions or a different accepted work.

| Predicate | Coverage of positives | Precision | Precision, excluding same-book duplicate provider ids |
|---|---|---|---|
| Exact title and all creators | 0.407 | 0.955 | 0.985 |
| Decoration-grammar title and any creator | 0.510 | 0.957 | 0.984 |
| Today's work-lane predicate | 0.414 | 0.953 | 0.981 |

Different books by the same author matched on title in 2 of 15,103 pairs,
both library duplicates. Coverage is limited mainly by records that state no
creator. Audiobooks have no natural negatives, so their precision cannot be
measured this way.

On the full library's ebooks, the title-and-creator rule gives 685 cover fields an
eligible same-work alternative, including 593 of 625 that had none, and gives
190 works an automatic series or description write that would need F20
re-measurement. Everything else, and every audiobook, is unchanged.

## Decision

### One setting with three levels

`review.work_identity` is one closed configuration field. Configuration
admission refuses any value but these three:

| Level | Admits for work-scope fields |
|---|---|
| `identifier` | exactly what the product admits today; Context summarises the main paths |
| `title_and_creator_exact` | also a record whose title is equal under the closed title comparison and whose creator set equals the target's |
| `title_and_creator` (default) | also a record whose title is equal under the decoration grammar of ADR-0067 and that shares at least one creator with the target |

The levels are monotone: each admits everything the level before it admits.
Choosing a level never removes an admission `identifier` makes.

Each added rule is one closed domain predicate over already-admitted claims,
with no fuzzy distance and no stripping of diacritics. At every level it
refuses:

- a record that states no creator;
- an inverted creator form that only the query used (#1380);
- an omnibus or box set against one of its volumes;
- any record that an existing contradiction or veto refuses. Every one of
  them keeps precedence over title agreement, including retained identifier,
  edition, work, manifestation and creator contradictions, ADR-0018's
  translation, adaptation, abridgement and variant-marker vetoes, and an
  audiobook recording variant conflict.

### Initials fold (#1780)

Both predicates also compare creators after one fold, ADR-0018's #1260
`initials_fold`: after NFC and casefold, a whitespace token of single letters
each followed by a full stop becomes the letters separated by spaces, so
"R. F. Example", "R.F. Example" and "R F Example" are one creator. It applies
only inside a name whose dotted tokens are letters and that keeps a token of
two or more letters, so whitespace or Unicode differences between names
without initials, names of initials only, and initials beside digits or
punctuation never agree by it. Letter count and order still matter. The folded
comparison runs beside the unfolded one, never instead of it, so the fold only
widens; if folding would merge two of one side's creators, only the unfolded
comparison runs. There is no NFKC, confusable mapping or other dot character.
It composes with no transformation family or ADR-0067 production; at
`title_and_creator` it is read beside that level's own decoration-equal
titles.

Shadow first applies to the fold as to the levels. Sidecar belonging
(ADR-0061) compares creators exactly until #1418 qualifies the fold; a
document whose creators agree only after the fold is recorded as
`initials_spelling` and still refused, so #1418 counts what the fold would
admit there (a document that is a collection against every exactly agreeing
reference stays `collection`). On the #744 ebook snapshot's natural controls,
the fold adds 22 retained candidates in 17 reports at
`title_and_creator_exact` (14 positive, 0 negative, 8 unlabelled).
`title_and_creator` gains those and 3 unlabelled candidates whose titles agree
only by decoration. On the #1294 audiobook snapshot it adds 1 unlabelled
candidate.

### Scope

Only work-scope fields read the level: title, contributors, description,
genres, series, cover and the other work-level fields. Manifestation-scope
fields (ISBN, publisher, publication date, page count, narrator and ASIN)
never read it and keep their current identity rules; that is not configurable.
Both media read the level.

For covers, a candidate admitted only by the level's predicate gets its own
closed identity outcome, `title_creator_work_match`, recording the level and
rule. It covers records from title and author searches as well as ISBN-lane
records. In ADR-0093's order it ranks after every
`verified_manifestation_match` and every `verified_work_match`.

### Lineage

Every admission records the level and the closed rule that made it, as
ADR-0067 and ADR-0068 do for theirs, so review, Activity and replays can show
why a record counted.

### Shadow first

Until the owner-run qualification held by #1418 passes (owner labels on a
sample of the covers the predicates admit, the F20 re-measurement for the new
series and description writes, the cover election qualification re-run with
considerations reclassified, and the choice of default), an admission that
only a level's predicate makes reaches owner review, cover candidates and the
shadow record, and never an automatic decision, whatever level the owner
chooses. The one exception is an
[empty description or genre list](#amendment-the-chosen-level-fills-empty-descriptions-and-genres-2026-12-27-2899).
The rule holds for ADR-0093's deterministic switches and fills and for
ADR-0095's automatic mode: such a candidate may be proposed, never applied
automatically.

The shadow record is ADR-0092's would-admit note, adopted without change,
with `work_identity:<level>` as the rule it names. That ADR's definition,
including the new decision-policy version and decision-set schema the note
needs, applies as written.

### The setting

The setting has no environment or hidden source. Its store-managed equivalent
changes only through the session-, CSRF- and Origin-bound settings command
with an optimistic revision; a file-managed value is read-only in the
browser. A change makes pending work-scope decisions and cover effects stale,
and none executes under the old level.

The shipped default is `title_and_creator`, chosen by the owner from #1418's
measurements. An install that has saved its own value keeps it.

### Re-qualification

Under ADR-0087, authority is bound to permitted operations. The new series
writes widen what F20's permitted operations may perform, so that authority
rotates only with fresh aggregate evidence, the F20 re-measurement under
#1418. For the description and genre fills the #2899 amendment states what
stands in its place. The cover classifier reference rotates and
considerations are reclassified. A decision minted under an earlier digest is
invalid, which under ADR-0013 is a clean rebuild; superseded records stay
readable in Git history and grant no authority.

## Consequences

### Positive

- Evidence the product already retrieved can inform covers, series and
  descriptions, at a strictness the owner picks.
- At a wider level only an empty description, genre list or agreed series is
  filled automatically before owner labels qualify the rest.
- #1380's edition covers and #1481's sidecar check have one predicate to
  bind to instead of defining their own.

### Negative

- At either title-and-creator level some records count as negatives on the
  natural controls: about 4.5%, of which about two thirds are duplicate
  provider records for the same book. Today's predicate measures about the
  same (0.953). Those records reach owner review and proposals.
- Audiobook precision cannot be measured without owner labels.

### Neutral or deferred

- No new provider request, disclosure or model input: the predicates read
  evidence already retrieved. Public measurement is aggregate only.
- #1744's candidate rule, admitting the single alternative whose evidence is
  identity-bound when no competitor's is, is a value-choice relaxation under
  ADR-0092's bar, not an identity level. If it is taken up, it reuses this
  ADR's lineage and the would-admit note.
- Clean rebuild required under ADR-0013: the configuration schema moves to the
  successor of `config-v9`, and the report, proposal, decision and shadow
  policy versions that bind identity change.
- On acceptance, `security.md` (Decision and write authority › Automatic
  decisions, Parsers and hostile input › Text, Provider cover admission and
  Cover observer), `configuration.md`, `automation-policy.md` and the
  changelog change in the activation pull request.

## Alternatives considered

### A literal identifier-only level as the default

The issue describes `identifier` as today's behaviour, and today non-cover
work fields already admit work-lane records by title and creator. A literal
identifier-only rule would remove those admissions on the default, which
nothing asks for.

### Keep `identifier` as the default

It would leave empty descriptions, genres and series to an owner who never
opens Policy, although #1418's measurements support filling them. An owner
who wants confirmed matches only can choose that in Policy, or with
`review.work_identity` in a file-managed install.

### Fuzzy title matching

It would raise coverage at the cost of the closed comparison every existing
title rule relies on.

## Validation

- Domain tests for each level's predicate over synthetic controls: exact
  title with all creators; decoration-grammar title with any creator; a
  record that states no creator; an inverted creator name; a provider record
  that agrees on title with a different creator; a different book by the same
  author with the same title; an omnibus or box set against one of its
  volumes; and a retained contradiction beside title agreement. Monotonicity
  between levels is tested.
- Configuration admission refuses an unknown level, and the regenerated
  configuration schema and OpenAPI document match.
- Browser tests: the level in Policy, its read-only state when file-managed,
  and the stale notice after a change.
- An integration test shows a title-and-creator admission in owner review, as
  a cover candidate and in the shadow record, with no automatic decision at
  any level, including ADR-0093 switches and ADR-0095 automatic mode.
- The implementation re-derives the 2026-10-24 figures on the #744 ebook
  snapshot and reports any difference. An offline replay over the #744 and
  #1294 snapshots reports, per field and level, which automatic decisions
  would change value.
- The owner-run qualification held by #1418, whose owner-labelled sample
  counts omnibus and volume confusions separately.

## Amendment (activation, #1355 and #1780)

Activation A (#1355) puts the setting and covers live; activation B (#1355,
#1780) carries the other work-scope fields and the retained refused answers.
The bullets below are A's; "Activation B" extends them.

- **The report is level-free; consumers bind the level.** A metadata report
  records no level. The cover identity document records the level it was
  classified under (`work_identity_level`), the cover policy report embeds
  that document, and the cover consideration's replay reference includes the
  level, so a consideration of another level is not current. Changing the
  level re-adjudicates each current comparison from retained evidence. It
  makes no new reviewer or provider request: the observer's earlier output is
  reused, because the image and the reviewer's answer do not depend on the
  level.
- **One seam.** `provider_candidate_level_admission` is the only provider
  record consumer of the levels. It is silent at `identifier`. At a wider
  level it compares the report's stored title and AUTHORS, never a query
  spelling, with the record's single valid work title and its valid work
  author creators. Covers evaluate every bound record the report represents,
  including one the live rule already admits.
- **Set rule and contradictions.** The seam runs over every retained set that
  holds the record, never one record at a time. A work identity with a vetoed
  sibling is refused, and when records of more than one work identity meet
  the level in one set, none is admitted (`ambiguous`). Any contradiction
  refuses at every level: an unrelated identifier, an edition-work
  contradiction, an accepted identifier whose publication is contradicted (an
  ISBN that merely differs or is absent is not a contradiction), an audiobook
  recording variant conflict, a creator disagreement with no agreement, or
  the classifier's explicit contradiction. On the level path only, the
  classifier and the creator agreement read the dotted-initials fold; every
  live caller keeps the default.
- **Scope.** Covers read the level from this activation. Language stays a
  manifestation fact. Description advice and sidecar belonging (ADR-0061) do
  not read the level.
- **Cover reasons and outcome.** Every unverified provider-bound cover
  candidate carries the level facts at every configured level:
  `work_identity_level_met` with the rule `work_identity:<strictest level
  met>` (and `creator_initials_folded` when only the fold made it), or
  `work_identity_level_refused`, or `work_identity_level_ambiguous`. The
  one-work rule counts only the records meeting each level, so a record that
  is one work at the exact level but ambiguous at the wide one is met at the
  exact level, and ambiguous only where the wide level is configured. These
  replace #1778's listed-edition shadow reasons and rule, so every designation
  uses one vocabulary. When the configured level is at or wider than the rule,
  the outcome is `title_creator_work_match`, and a creator disagreement the
  fold resolves is no longer a reason; otherwise the outcome and reasons are
  the identifier ones, plus the level facts. At `identifier` every outcome is
  unchanged. In ADR-0093's order the outcome ranks after every verified
  outcome.
- **Cover policy and card.** The cover policy admits the outcome as a row but
  never elects it. A level-matched cover keeps `match_not_confirmed` with the
  display-only reason `title_and_author`; it is manual-eligible, not
  selectable, has no rank key, and still needs the unverified-match flag on
  the owner's choice until #1418 qualifies it. Live election, ADR-0093's
  switches and fills, and ADR-0095's automatic mode never see it.
- **Would-admit placement (amends ADR-0092 decision 4).** For covers the note
  is the consideration's closed `would_admit` member, `{rule,
  candidate_reference}`, set when the shadow election with level matches as a
  third tier recommends a level match the live election does not. It is
  stored and shown nowhere until #1418. A note stored beside an unchanged
  live decision set needs no decision-policy version, hash or decision-set
  schema move, because the live set's bytes and `_RULE_TABLE` (hashed into
  `DECISION_POLICY_SHA256`) do not change. A note placed inside the set would
  still need them, as decision 4 says. B's `level_decision_notes` follows the
  same rule.
- **The setting.** `matching.work_identity` is a group of the owner settings
  document (`owner-settings-v5`); `review.work_identity` (`config-v10`) is its
  file-managed equivalent. Saving it writes no Activity row. It asks review
  preparation to project again every current-case work whose cover
  comparison was classified under another level (trigger
  `matching_changed`), and the settings view counts the works checked,
  being checked and given up; saving again retries those that gave up. A
  pending cover effect chosen under another level closes stale with
  `matching_changed`. Each comparison records its level as the top-level
  `work_identity_level`, so one with no classified preview is counted and
  re-checked too. The re-check reads stored data only: it never sends a work
  back to extraction, so no file, Audiobookshelf or provider read follows a
  save, and no case is replaced. A work that failed at a stored-data stage
  (provider, proposal or admission) is retried there; any other current
  work that is neither queued nor running is bound back to its current case
  and projected again, which prepares the comparison from the stored report
  and observer output. Description advice does not depend on the level, so
  on such a projection it reuses an earlier attempt and starts none: the
  check makes no model request. A case whose report is no longer current for
  its item, or for its item's file, is counted as neither being checked nor
  given up: only the next scan, which replaces it, can bring it up to date.
- **Lineage.** A cover row records the rule `work_identity:<level>` for the
  strictest level met, plus the reason `creator_initials_folded` only when
  the dotted-initials fold was needed to meet it, as ADR-0067 and ADR-0068 do
  for theirs. A record met without the fold carries no comparison reason.
- **No authority rotation.** Live decisions are unchanged at every level, so
  no qualified authority rotates (ADR-0087). The cover classifier reference
  rotates, and the identity, policy and consideration documents move to
  `cover-identity-report-v2`, `cover-policy-report-v3` and
  `cover-consideration-v7`: a clean rebuild under ADR-0013.
- **Evidence.** On the #744 and #1294 snapshot copies, a replay at
  `identifier` reproduces every persisted cover identity (4,449 and 274
  candidates). At `title_and_creator`, 704 and 23 unverified cover candidates
  become level matches, 9 and 0 of them newly choosable because the fold
  resolves a respelled initial, and 10 and 0 depend on the fold. No automatic
  decision changes.

### Activation B

- **Retained refused WORK answers.** A WORK answer that set admission refuses
  keeps its products in the provider's `identity_refused_candidates`: at most
  five per provider and 524,288 bytes per report, dropped first when a report
  would pass its byte limit. Each WORK lane names the identities it added, at
  most twenty (`identity_refused_new`), and
  `identity_refused_truncated` counts the ones dropped. Any admitting lane
  empties the set. They are answers already received: no request is added and
  no cover of theirs is fetched. They live and are removed with their report.
  Only this seam reads them; the provider stays `no_match` and no live reader,
  support bundle or diagnostic sees them. The seam runs the same identifier
  classification for them on the level path alone, so the unrelated-identifier
  and manifestation refusals apply, and a set that lost any record admits none
  of it (`truncated`, counted by the ledger and never stored).
- **Live at `identifier`; the level set beside it.** At every level the live
  ProposalSet, live decision set and every automatic decision are derived at
  `identifier`, byte for byte as with no level, except the empty description
  and genre list the #2899 amendment fills. At a wider level a level set is
  derived from the same report, in which the level's admissions count as
  representing the work for S7's destinations only, and stored in
  `level_proposal_sets` (`level-proposal-set-v1`) with its lineage
  (`work_identity:<level>` and `creator_comparison`), so the ProposalSet schema
  does not move.
- **Notes and substitution.** Where the level set's decision would choose for
  a field the live decision leaves to the owner (the live `ShadowOutcomeSet`
  disposition, whatever the posture), a would-admit note is stored in
  `level_decision_notes`, beside the live set, with the decision engine and
  proposal policy that formed it. A live manual field whose level alternatives
  differ is substituted in `review_case_level_offers`
  (`review-case-level-offer-v1`), keyed by case id, under the field's live
  proposal id. Title, subtitle and series are substituted together or not at
  all, and a field decided automatically keeps its live proposal. Notes are
  shown nowhere until #1418.
- **Offer digest and the valueless row.** An owner decision binds the digest
  of the field offer it was made in (`human-decision-v4`,
  `offered_alternatives_digest`). Retained validation accepts a selection from
  the live offer, or from a stored level offer whose digest equals the bound
  one. When reconciliation changes a field's offer under a current decision, a
  valueless `withdraw` row with `cause: matching_changed` is appended. It adds
  no Activity row, revokes the decision's unclaimed authority, closes its
  pending effect stale, and History says the field asked again because Book
  matching changed what it offers.
- **The level gate.** `review_case_level_reconciliation` records the level
  each case was last reconciled at; no row reads as `identifier`.
  `review_preparation_control.work_identity_level` holds the configured level
  in both modes; a store save and, when they differ, startup request the check.
  Until a case is reconciled at that level, every owner decision command on it
  is refused with `offer_changed` (`unreconciled_case`), which also asks for
  that case's check, and owner work-scope effects wait. A non-cover choice
  whose bound digest no longer matches is refused with `offer_changed`
  (`digest_mismatch`). Description advice selection is not level-gated; its effect
  waits. The check has no ordering promise, because every unreconciled case is
  gated. A field that gains level alternatives where live had none counts as
  needing the owner in the works list and Attention.
- **Readers.** Only the retained-decision validator and its readers, the
  executor's authority check and the review API read the stored offers; no
  automatic decision, consent, planning or write path reads level storage.

## Amendment: partial author lists at `title_and_creator` (2026-11-15, #1355)

The owner accepted this ADR on 2026-11-15 and decided that at
`title_and_creator` a record counts when one author list contains the other,
in either direction, while two lists that each name a co-author the other
lacks do not. `identifier` and `title_and_creator_exact` are unchanged, the
label "Same title and any author" stays, and nothing a wider level admits is
chosen automatically until #1418, except as the #2899 amendment says.

- **Nested lists.** At `title_and_creator` only, a record whose author list
  contains the target's stored AUTHORS, or is contained in them, is compared
  against its own author list, so its title, provider work identity and
  variant checks still run. The classifier then returns only an explicit
  contradiction or an unavailable verdict, never "not contradicted".
- **Overlapping lists.** Two lists that share a creator while each names one
  the other lacks are a level-path contradiction at `title_and_creator`,
  whatever claim set the record states, including a record with no complete
  claim set that the classifier cannot read.
- **Creator by creator.** Lists are compared creator by creator under the
  comparisons the classifier already accepts for equal lists (the closed
  creator key and comparison, and a middle name or initial stated on one side
  only), with the initials fold and its collapse guard, by a one-to-one
  matching. The Decision table's "shares at least one creator" therefore
  reads, for provider records, "one author list contains the other", and the
  activation amendment's "Set rule and contradictions" holds per level.
- **Covers.** Cover level facts gate each level by that level's own
  contradictions. A cover bound to a nested record is met at
  `title_and_creator` at every configured level, and its outcome changes only
  where `title_and_creator` is configured. A record met at the exact level
  beside one the exact level refuses is met only at `title_and_creator`, so a
  configured exact level keeps the identifier outcome. A cover bound to an
  overlapping record is refused at `title_and_creator`, and where
  `title_and_creator` is configured that refusal stands even beside another
  bound record met at the exact level.
- **Unchanged.** The `title_and_creator` predicate still asks for one shared
  creator, and sidecar belonging (ADR-0061) does not change. At
  `title_and_creator` the authors field may offer a subset record's shorter
  author list, or a superset record's longer one; it is only offered.
- **Evidence.** On the #744 and #1294 snapshot copies a replay of the
  composition admits 15 and 1 more records at `title_and_creator` (6 distinct
  provider records over 4 books, and 1 record of 1 book), loses none and adds
  no one-work ambiguity. The 2 overlapping translator credits on #1294 stay
  refused.
- **Versions.** `level-proposal-set-v2` and `review-case-level-offer-v2`
  replace v1, and the cover classifier reference rotates: a clean rebuild
  under ADR-0013. Live decisions are unchanged at every level, so the
  metadata report, proposal policy, shadow decision policy and decision-set
  versions do not move.

## Amendment: the write plan names a level choice's source (2026-11-15, #1336)

- Status: accepted (accepted by the owner on 2026-11-15)

The write plan (#1336) lists each prepared change with the sources that gave
its new value. A value the owner chose from a stored level offer is in no live
proposal, and the record it cites may be a retained refused answer, so its row
named no source. The plan row joins the activation amendment's "Readers": for
a recorded owner choice it finds the alternative in the offer that choice
bound, and from a retained refused answer it reads the provider's name only.
It reads no other part of the record and offers nothing. What is written, and
whether it may be written, do not depend on it. The review page already names
the same source for the same choice.

## Amendment: the levels also group library items (2026-12-01, #1342)

- Status: accepted (accepted by the owner on 2026-12-07).

The Duplicates view groups copies of one work in the owner's library with the
same two predicates. Two items of one kind (ebook or audiobook) are one work
when the chosen level's predicate joins their catalogue titles and authors.
At `title_and_creator` this amendment's earlier rule holds: one author list
must contain the other, and two lists that each name an author the other
lacks do not join. At both levels the omnibus-against-volume refusal and the
variant-marker veto apply. No provider record, contradiction or identifier
takes part, because both sides are the owner's own items.

The view's level is its own, separate from Book matching
(`matching.work_identity`), with its own default, `title_and_creator`. It is
chosen in the view and held in the page address, never stored, so changing it
prepares nothing again. `identifier` has no predicate and is not offered.
Grouping is disjoint: a set of items the predicate does not join pairwise
splits into its exact classes, so no item is in two groups. The tiers and the
copy to keep are product rules, stated in
[Duplicates](../../product/duplicates.md), not part of this decision.

## Amendment: a description's formatting is read from stored level answers (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "Only this seam reads them", said of the retained refused answers,
and "no automatic decision, consent, planning or write path reads level
storage" under Readers. The #1336 amendment above already lets the write plan
read a source's name from a retained refused answer.
[ADR-0107](0107-write-description-formatting.md) added another reader. When
the owner accepts a description from a level offer, write planning reads that
stored offer to find the claims it cites, then reads those claims' formatted
copy, which may be in a retained refused answer. If the copies agree, that one
is written; otherwise plain text is. The review page reads the same copy to
show it.

This reading chooses formatting only. It makes no offer, changes none of the
words, and gives no permission to write. No automatic decision or consent
reads level storage.

This has been so since #2002 (2026-11-19). The record changes because the
alternative is to write such a description without its paragraphs and lists.
ADR-0107, accepted on 2026-12-07, covers writing the copy; no owner decision
on reading the retained answers was found on record before 2026-12-24.

## Amendment: the chosen level fills empty descriptions and genres (2026-12-27, #2899)

- Status: accepted (accepted by the owner on 2026-12-27)

At a wider level, Automatic fills an empty description or genre list from a
record only that level admits. This changes "Shadow first" for those two
fields. Everything else a wider level admits is still only offered until
#1418.

- **When.** The field is set to Automatic, is empty, and is not filled at
  `identifier`. An audiobook's genre list that holds only format words counts
  as empty. The value is chosen by the rules that apply at `identifier`. When
  the list chosen holds a format word, the genres are left to the owner, and
  an audiobook with no accepted recording gets no description this way. A
  current value is never replaced.
- **Never a catalogue note.** A description under 200 characters that opens
  with "Originally published" or "Includes an excerpt" describes the edition,
  not the book. It is never chosen or recommended automatically, on either
  media and at every level. The owner can still choose it.
- **Where it lives.** The filled result is in the live ProposalSet, which
  names the level and the fields it filled (`level_fills`). The live set at
  `identifier` does not change, and no automatic decision reads level storage.
- **When the level changes.** Every work with a review case is checked at the
  new level, and its automatic description and genre writes wait for that
  check. A work whose fills differ is proposed again from its stored report,
  with nothing read from its file, Audiobookshelf or a source. If the product
  has written to the work since that report, the work is read again first. A
  value already written stays. A finished work with no case, because nothing on
  it was left to decide, is proposed again from its stored report too, when one
  of its fields the level may fill is empty and Automatic may write it (#2927).
  The save only queues such works. A library that is not configured when the
  level changes is checked at its next scan.
- **What stands in place of the sample.** The owner's decision of 2026-12-27.
  On one full library every description and genre list this fills at
  `title_and_creator` was checked against public sources, not by the owner.
  All fit their book except one description that could not be judged, and none
  came from another book. The library's fills were all on ebooks, so nothing
  was checked for audiobooks. The known risk is a different book with the same
  title and a shared author, whose description or genres would then be
  written.
- **Versions.** The decision policy moves to
  `deterministic-shadow-decision-policy-v41`, and stored review cases are
  regenerated when the container starts.

## Amendment: a "Sequel to" line is a catalogue note (#2992)

Status: accepted (accepted by the owner on 2026-12-29) (#2992)

A description under 100 characters that opens with "Sequel to" or "The sequel
to" joins the notes of the #2899 amendment. It is never chosen or recommended
automatically, on either media and at every level. The owner can still choose
it.
