# ADR-0088: Carry an admitted audiobook edition into the next preparation

- Status: accepted (precedence confirmed by the owner on 2026-10-28)
- Date: 2026-10-28
- Owners: project maintainers
- Issues: #1316
- Amends: ADR-0061 (a new ASIN origin that only obtains evidence), ADR-0064
  (tight-band reuse and the narrator gate)
- Supersedes: none
- Superseded by: none
- Amended by: [ADR-0104](0104-owner-identity-links.md) (accepted 2026-12-07: a
  standing link supersedes the carried ASIN)

## Context

An audiobook item with no ASIN of its own reaches its edition through the
Audible title-and-author search, and the tight runtime band then admits one
product. Between #1086 and #1294, 14 items lost an admitted edition. #1316's
owner-approved probes settled why:

- The 25-product search page is a superset of the 6-product page on 9 of 9
  query pairs, so page size is not the cause.
- On 8 of 8 lost items the #1086 ASIN is no longer listed by search, which now
  returns a sibling edition, usually the only English one.
- A direct product lookup still resolves 13 of 14: runtime unchanged and inside
  the 90-second band on 13 of 13, narrator agreeing on 10, unknown on 3,
  disagreeing on 0. The 14th is an ASIN-only stub with no title or runtime.

The edition is still live; search no longer shows it. Separately, AudioSilo
states several regional or relisted ASINs for one recording, which made 25
items show the owner a spurious ASIN choice.

A written Audiobookshelf ASIN alone does not feed identifier evidence
(ADR-0061), so the admission has to be retained on this product's side.

## Decision

1. **What is carried.** `admitted_recording_asin` reads the current report for
   the item's exact track-set identity. A changed track set reads no report and
   carries nothing. It carries one ASIN only from an audiobook report with no
   ASIN on any of the item's own surfaces, and only when every product an
   audiobook authority admitted on a stated runtime inside the tight band, with
   edition marketplace evidence and a narrator cast not disjoint from the
   recording's own credits, names the same edition. A multi-ASIN statement
   counts as the ASIN its lane looked up. A chapter-only admission is not
   carried. An item whose surfaces now name an ASIN carries nothing. When the
   target already records an ASIN that the report admitted as a separate
   product, no other edition is carried, so a carried edition never contests
   the owner's value across preparations. A product that states both ASINs is
   one recording's siblings and does not count as a separate product.
2. **A new origin that only obtains evidence (amends ADR-0061).** The carried
   ASIN is recorded as a local claim of basis `prior_admission` (kind ASIN,
   edition scope), reported under its own owner-facing source,
   `prior_admission`. Like `target_metadata`, it is an asserted basis, not an
   identifier surface: `ASSERTED_ASIN_BASES` names both, and every site that
   decides what counts as the item's own ASIN, or what may be offered as a
   local value, reads that one constant. The claim never settles identity and
   is never offered to the owner as a value.
3. **Dispatch.** The Audible catalogue gets one carried product lane in phase
   one, beside its search, dispatched before every WORK lane so a request
   budget or deadline can only starve the search. Two three-rung ladders and
   the lookup are 7 requests, inside `MAX_PROVIDER_DISCOVERY_QUERIES` (9).
   Audnexus and AudioSilo get the carried ASIN as the first non-local origin of
   the phase-two feed: local, carried, promoted, asserted, hints, inside the
   four-lane cap. A provider retry rebuilds the carried lane from the source
   report's own claim.
4. **Verification (amends ADR-0064).** The carried lane is judged exactly as
   any ASIN the item's surfaces did not name: exact work admission, the
   variant conflict and the existing tight band, with no new constant. Only
   for a lane whose requested ASIN is the carried one, a product whose
   narrator cast is disjoint from the recording's own credits is refused;
   unknown on either side passes. A refused product is another recording, so
   it keeps only its identifier, exactly as an unadmitted one does. Its
   runtime cannot admit this recording and its cast is never offered. An edition first matched on the item's
   alternative discovery title (#1255, a path leaf or title tag) states that
   title, not the target's. So the carried lookup's product is also admitted
   against the title the alternative WORK lane asks: the first discovery title
   that survives the target's own title, authors, series names and earlier
   entries. The plan keeps only those surviving titles, so the lane and the
   carried lookup read one list. A path leaf that repeats the target title, or
   names a series or an author, is never admitted against. As on that lane,
   such a product
   is kept only as the recording the tight band corroborates, and otherwise
   keeps only its identifier. An ASIN-only stub has no title to admit, so it
   is refused.
5. **Carrying again.** A carried ASIN that any audiobook authority's lookup
   verified is carried again. A lookup answers only when it completes with
   products or with no match. Any other ending is a failure, whether a retry
   could recover it or not: a malformed or oversized response, a candidate
   limit, or an identity conflict. A failure is not an answer. When no lookup
   verified the ASIN, it is carried again unverified if any carried lookup
   failed, or if none answered (none was made, or every one was to a disabled
   provider). A disabled provider is not asked, so it neither keeps nor
   refutes a carry. Only when at least one carried lookup answered, none
   verified it and none failed is it refuted: it is dropped, that report
   cannot admit it again, and the search may admit a different edition.
6. **Precedence (owner decision, 2026-10-28: carried ASIN wins).** At the
   ASIN destination a verified carried edition is the ASIN proposed. A tight
   product naming another ASIN whose narrator cast is not disjoint from the
   carried product's is withheld as the same recording relisted; a
   narrator-disjoint one is still offered. Search still runs and still feeds every other field. The owner's
   value is never outranked: a product naming the target's own ASIN is never
   withheld. When the report admitted that ASIN as a separate product whose
   narrator cast is not disjoint from the carried product's, the owner's
   edition stands and the carried products are withheld instead. Whatever the
   casts, clause 1 then stops carrying the other edition. The owner chose this
   precedence on #1316 on 2026-10-28. The rule lives in one function,
   `carried_asin_precedence`.
7. **Sibling ASINs.** At the proposal layer only, with no admission change and
   no adapter change, a candidate stating more than one valid edition ASIN
   contributes one value at the ASIN destination: the target's current ASIN if
   it is one of them, otherwise the ASIN its lane looked up. When lanes
   looked it up by several of its ASINs and one of them is the verified carry,
   it stands for the carried ASIN (clause 6), so a verified carry always offers
   a value even when precedence withholds its siblings. When one provider
   resolves the same recording through two regional ASINs, the two copies
   differ only in their marketplace evidence. The observation keeps the
   recording once, under the first lane's marketplace, instead of treating
   the copies as an identity conflict. Any other difference is still a
   conflict.
8. **Versions.** The report advances to `metadata-report-v60` and the proposal
   policy to `fixed-conservative-v37`. **Clean rebuild required** under
   ADR-0013.

## Consequences

### Positive

- The projected 13 items whose editions search no longer lists keep them, at
  one more catalogue request per carried item and one feed lane at each
  per-ASIN provider.
- One recording's regional ASINs no longer appear to the owner as a choice.

### Negative

- A carried edition the catalogue delists is only refuted once every carried
  lookup answers; until then a recoverable failure at any of them keeps
  carrying it unverified.
- An owner who prefers a newer sibling edition must choose it explicitly,
  because the carried one is what is proposed.

### Neutral or deferred

- The owner confirmed the precedence clause on #1316 on 2026-10-28: the
  carried ASIN wins.
- No runtime band changes, and nothing writes the Audiobookshelf ASIN outside
  the normal proposal path.

## Alternatives considered

### Comparing both search page sizes

The probe showed the larger page is a superset of the smaller, so this would
not recover any loss.

### Treating the written Audiobookshelf ASIN as the carried value

ADR-0061 keeps an assertion from feeding identity, and the owner may never
have applied the admitted edition. The carried value is what this product
admitted, under its own basis.

### Search precedence

Letting a tight search sibling compete with a verified carried edition re-opens
the choice every preparation, which is the regression #1316 records.

## Validation

`tests/unit/test_carried_recording_admission.py` proves what is carried and
what is not, the carried lane's plan, order, query bound and starvation, the
stub and narrator refusals, re-verification on the alternative discovery
title, carrying again after a recoverable failure at any authority, the
precedence, the owner's value outranking a carried edition, and the sibling
rule. `tests/unit/test_metadata_report_application.py` proves the carry across
two preparations of one track set and its absence after a track change or with
a local ASIN. `tests/unit/test_provider_retry_successor.py` proves the retry
rebuilds the carried lane, and `tests/unit/test_audiosilo_provider.py` proves
one recording reached through two regional ASINs is kept once.

## Amendment: an owner's link (#1477, ADR-0104)

While an audiobook has a standing owner link of any scope
([ADR-0104](0104-owner-identity-links.md)), clause 1 carries nothing and
clause 3 plans no carried lane. Under a work or edition link a carried
product would be re-admitted on the local values, which never admit while
the link stands. Under a recording link the item is asked with the product
the owner chose, on the ASIN lane of each recording source. An ASIN the item's own
surfaces assert is still asked. Clause 4's variant conflict, runtime
band and narrator gate are reused for the linked product without exact work
admission, because the owner has named the work. The band is the loose one for
a recording the owner chose from a search and the tight one for a recording an
identifiers file named (ADR-0104 clause 4, #2220). A product that fails them is
dropped, and the link reads contradicted with the failing gate as its reason.
A recording only the loose band keeps is never carried.
