# ADR-0075: Independently supported ebook title corrections

- Status: accepted
- Date: 2026-09-11
- Issue: #1007
- Amends: ADR-0021 (the universal combination requirement), ADR-0022 (the
  candidate summary contract) and ADR-0025 (an ISBN-linked title exception)
- Amended by: ADR-0067's #2250 section. A title this election leaves as
  `isbn_title_material_conflict` only because sources write it differently,
  or whose current form at least two sources state and outnumber every other,
  is decided by those rules. Its #2999 section (proposed) keeps a title that
  only one source disagrees with, or that has no other to choose.

## Context

A useful work title can be supported by a retained ISBN lookup and positive
creator evidence even when package or target text contains an arbitrary title.
Requiring subtitle and series decisions first prevents that independent repair.

## Decision

For ebooks, an existing provider title may be elected when a successful retained
ISBN lane binds it to a valid local ISBN associated with the book, positive
creator evidence identifies the work, and no material competing work, author,
title or variant claim remains. One independent provider is sufficient. Several
same-work print and ebook ISBNs are permitted; duplicate records do not add
authority. Provider failure and missing evidence are not invented dissent.

This replacement option requires a populated target title; filling an empty
title retains its existing policy. Complete package and provider author lists
use the existing ordered lexical comparison, preserving cardinality and duplicate
rejection. Populated target Authors can veto a conflict but never supply positive
identity authority. Opening-matter author occurrences are separate observations:
each explicit name must match a supported author, while repeated observations
add no authority. Opening observations alone cannot establish a complete list.

The exact elected candidate carries a closed `independent_title` fact in packet
v7. Only that candidate can compile and reach a title-only deterministic action
under action policy v2 and decision policy v12. Other alternatives remain visible;
meaningful source associations remain intact. No preserve-companion combination
is fabricated. This narrowly supersedes ADR-0021's universal combination
requirement and amends ADR-0022's candidate summary contract. All other elections
and coupled actions retain their existing rules.

Current title qualification admits the reason-specific
`title:replace_target:isbn_creator_supported` option. Pre-option historical manifests do
not acquire it. Published v11 remains readable with its original option set, but
only the current v15 qualification grants current authority. Ask, Ignore, owner-final decisions, pause and title-layout
suspension remain authoritative. Consent, backup, currentness, read-back, audit
and recovery remain prerequisites for any guarded effect. Reviewers remain
advisory and receive no write or credential authority.

Explicit language-script disagreement remains material alongside differing
language identities. The closed base-and-script vocabulary supplies explicit
script identity; regional variation and an unspecified script add no dissent.
When providers retain no valid title, this election preserves the earlier title
result instead of comparing local content against an invented empty title.

## Consequences

**Clean rebuild required** under ADR-0013. Proposal policy v24 changes the exact
store DDL; proposal document v7, report v40 and relationship v1 remain unchanged.
Packet-v6 and predecessor stores reject without mutation. No adoption or bridge
refresh is supplied.

Qualification reports candidate reachability separately from durable decisions
and guarded effects, using two independently labelled retained positives and a
finite synthetic matrix. Historical measurements remain historical. Current F20
continuity is narrower: all thirteen options through synthetic persisted effects
and two retained current reports across those options. No population accuracy or
full-library attention-saving claim follows from these measurements.

## Amendment: a volume keeps its number (2026-12-25)

Issue: #2768. Accepted by the owner on 2026-12-25.

A provider title that the current title continues with a volume number is a
material title conflict, however many sources state it, when:

- the library, the file or a source names a series whose name holds that title
  as whole words;
- the current title itself says so, as in "Stone Saga, Book 2 (Stone Saga)",
  "Stone Saga Series, Book 2", "02 - Stone Saga Series" and "Book 2 of the
  Stone Saga"; or
- nothing names a series, and nothing follows the number.

A first volume whose label names the series again keeps its short title,
because a series is often named for its first book: "Stormfall: Book 1 of the
Stormfall Saga" becomes "Stormfall". The number may also stand first, as in
"02 - Stone Saga", when a series is named; otherwise "2. Stormfall" becomes
"Stormfall".

Case, accents, punctuation, underscores, English articles and a closing word
such as "Series", "Trilogy" or "Reihe" do not matter.
Japanese, Chinese and Korean names match without word boundaries. A volume
number is a number in the digits of any script or a Roman numeral, alone or
beside a volume word in the languages the product knows ("Band 2"), an English
number word after such a word ("Part Two"), or a counted volume such as "第2巻".
Number words in other languages ("Band zwei") are not read.

"Stone Saga, Book 2" is then never reduced to "Stone Saga". The title goes to
the owner with every alternative, as `isbn_title_material_conflict`. A title
that keeps the book's own name is still elected: "Stormfall (Stone Saga, Book
2)", "Stone Saga 02 - Stormfall" and "Stormfall: 2 (Stone Saga)" all become
"Stormfall".

Of about 2,000 works in one retained library, 222 had sources agreeing on one
other title. About 70 of those titles lost a number, each kept the book's own
name, and the amendment withholds none of them. The count applies the rule to
the stored titles and series names; it does not replay the whole election.
