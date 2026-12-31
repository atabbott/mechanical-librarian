# ADR-0073: Audiobook tranches bind their own qualification manifest

- Status: accepted
- Date: 2026-09-10
- Issues: #967, #1047, #1166, #1616
- Superseded by: ADR-0087 in part (operation-bound authority); ADR-0093 in part (the audiobook cover replacement is retired)
- Supersedes: ADR-0076 for source closure representation only

## Context

ADR-0069 recorded that nothing automatic is ever offered a recording: the
shadow projection abstained before it read policy, so no outcome existed for a
decision to be minted from. That was true of the whole media kind, not of any
measured evidence, and it left the three decision classes F45 found dominant --
series, ASIN and narrators fill-empty -- permanently the owner's however well
they could be shown to be safe.

The ebook envelopes cannot answer for a recording. F19a and F20 measured ebook
proposals from bibliographic providers; an audiobook's evidence, its
corroboration gate and its failure modes are different. An option those
envelopes qualified must not become automatic on a recording because it shares
a category name.

## Decision

An audiobook decision identity is `category:option:audiobook_field_operation`.
The operation describes the actual effect on the report-bound current value:
preserve, fill, normalize, add or replace. Fill evidence never qualifies a
populated replacement. An audiobook genre list naming only the recording's
format, such as "Audiobook" or "Unabridged", is empty-equivalent, as an unknown
language is, so filling it is a fill (#1250). A placeholder synopsis is
empty-equivalent too, and a cut-off one is filled only by a complete synopsis
that extends it, so both are fills; a leading header line is not compared, and
removing it is a replacement (#1317). Valid-ASIN supersession is
distinct from replacing an invalid incumbent. The closed registry names
supported field/option operations; only identities in the published passing set
grant authority.

Existing fill-only description and series options retain their meaning. Explicit
`description_fill:replace_safe_plain_text`, `series:add_qualified` and
`series:replace_qualified` choices express additional owner intent; defaults are
unchanged. The profile vocabulary is therefore an exact v3 successor.

F46a (#1047, including #1046–#1056) extends the measured operations through the
same registry. Work facts may use a complete full-title/full-author canonical
successful ASIN lookup or an independent local ASIN anchor without inheriting
recording authority. Recording identifiers retain their separate association
requirements. Complete plausible narrator-set agreement may supply narrators
without electing an ASIN or ISBN. A narrator or author candidate that only drops the
current members' accents preserves their spelling; any other candidate that
drops one, and any naming a credit line ("Narrated by …"), is never automatic
and is offered unchanged (#1283). One reliable applicable source may suffice;
provider count is not a vote.

A supported title/subtitle split is one paired effect when both policy members
are Automatic. Both current decisions and consents are required, one request
carries both values, and both readbacks must verify. An owner decision, changed
source or target, revoked consent, or either member at Ask/Ignore blocks the
pair. Partial and uncertain responses use the existing reconciliation path.
Preserving useful title/author values instead records one durable no-change
outcome and removes that work from pending application without invoking target
guards. The [automation policy](../../product/automation-policy.md) owns the
field-specific election rules and measured limits.

For audiobook synopsis, the preferred applicable safe source may be selected
while other regional descriptions remain available. Equal authority uses stable
provider/source-record identity order, not wording, length or opaque alternative
hashes. This is a deterministic choice among equally acceptable sources, not an
authority ranking. Conflicting work identity, unsafe relevant text and internally
competing texts within one record remain refusals. Ebook selection is unchanged.

The work-only review route (#1166) does not activate these automatic envelopes.
It permits explicit owner description, genre, series, title and
first-publication date choices while recording admission remains unresolved
(ADR-0069, #1253, #1642). It also offers a cover bound to the witnessed work
when the current cover is empty or under 300 pixels on its shorter edge and
the candidate is portrait or square, and, for an empty narrator field, the
narrators of audio editions Audible cannot confirm
([ADR-0090](0090-hardcover-audio-edition-witness.md)), which stay unsettled.
Every value comes from an exact work source, so a target without authors has
no work route. Automatic is routed to Ask, Ignore remains authoritative, and
persisted automatic reconstruction refuses this scope, except for the genre
fill in the #2898 amendment below. It prepares a cover
consideration, with no image observer, only when it offers a cover, and never
invokes authored-description preparation. Existing recording-admitted and
ebook qualification and guarded manual effect contracts remain unchanged.

Authority comes from an F46 record and nowhere else. No F19a, F20, F38 or cover
digest admits an audiobook identity, and an audiobook record admits none of
theirs. `domain/audiobook_decision_qualification.py` holds the published record
digest and the passing set; a tranche is activated by three tokens -- the
manifest file, the digest, the identity -- and no wiring change.

On a recording, `automatic` is withdrawn from every destination the passing set
does not name. Ignore, Ask and unsupported routing stay exactly as the owner
resolved them. An unqualified identity is therefore always the owner's answer
to give, never an authority failure that suspends automatic work.

Routing follows the record. An owner may route a category to Automatic once any
record qualifies it, which is how `asin` becomes routable at all; what an ebook
does under that routing is still decided by the ebook envelope, which leaves
`asin` at Ask.

## Consequences

### Positive

- A measured audiobook class can earn automatic authority through the same
  route every other option used, without widening any ebook authority.
- Adding or withdrawing qualification changes persisted interpretation. F46a
  requires a clean rebuild under report v44, proposal-set v8, shadow outcome v6,
  metadata policy profile v3 and cover automatic decision v2, with
  proposal policy `fixed-conservative-v27`, review packet v9, action policy v4
  and decision policy v14. Earlier state is
  refused without conversion or mutation, in accordance with ADR-0013.
- The report v43 provider-associated series-suffix production is replayed from
  the same candidate's complete structured association and author identity.
  Packet v9 carries recomputable recording support; it is never an independent
  source of authority.
- Packet provider linkage uses the report/proposal `canonical_asin` grammar,
  including ISBN-10-shaped identifiers. This supersedes ADR-0064's deferred
  `B0`-only linkage restriction; it does not establish recording applicability
  or grant Automatic ASIN authority by itself. Provider identity,
  claim-reference provenance and field-specific guards are still validated.
- Audio cover fill reuses the existing deterministic classifier and election,
  binds its own F46 identity, and never dispatches an image observer. A populated
  cover cannot borrow empty-fill authority. F46a's separately qualified
  replacement requires a bound incumbent shorter edge below 300 pixels and an
  applicable portrait/square alternative at least 500 pixels and twice that
  edge. Existing candidate order chooses the first eligible alternative;
  source rank alone cannot justify replacement.
- Ebook decision semantics remain unchanged; schema- and source-derived identities use exact successors.

### Negative

- Two envelopes now govern the same category names, so every authority read
  has to say which media kind it is answering for.
- The marketplace an ASIN belongs to is recorded on the provider candidate's
  evidence only. It is not surfaced on the decision or the field view, because
  carrying it there needs a `review-case-view` bump outside this unit.
- Qualification remains field/operation-specific. The first bounded record
  named six fields; F46a's measured successor names its additional operations.
  Other available candidates remain owner review.

This supersedes ADR-0069's statement that nothing automatic is ever offered a
recording. Everything else ADR-0069 records -- the case, the terminals, and the
owner's authority over an unqualified field -- is unchanged.

## Series-restating subtitles and the underscore segment (#1616)

An automatic subtitle fill or replacement, on either medium, is withheld as
`subtitle_restates_series` when the whole value reads as a series label by the
closed series grammar, or names one of the case's series once a closed frame
is removed. The case's series are those its populated series field, its
sources' series and its series alternatives state; another subtitle
alternative never names one, so one subtitle cannot withhold another. The
frame is a leading position ("Book 3 of"), a leading article and ordinal
only with a trailing "Novel", "Novella", "Novelette", "Story" or "Book", and a
trailing position. The value is compared with the case's series before each
removal, so a series whose own name ends in a frame word ("Saltmarsh Story")
is never cut short. No other wording is inferred. The guard only withholds:
the value stays a choice, no decision identity changes and the F46 digest does
not rotate. A corroborated split is untouched, because it moves text already in
the title. The title strip guard (#1252), and the announcement check that
shares its parts, split text at an underscore and a space too; the strip guard
alone also counts as a case series the name a subtitle alternative's label
states, read by the same label grammar ("Saga" from "Saga, Book 4" or
"Saga, Book IV").

## Compact current records

Current F19a, F20 and F46 bindings now hash only the canonical authority object,
with shared explicit semantic/provenance source ownership. Evidence references
remain outside authority; frozen historical decoding never grants current rights.
The [qualification contract](../../product/rich-metadata-qualification.md#current-compact-authority)
owns the stable records, inventory and immutable archive. This supersedes the
cumulative full-record binding representation, preserving every operation and pair.
[ADR-0087](0087-operation-bound-qualification-authority.md) supersedes the
semantic/provenance source ownership: authority binds permitted operations only.
Outcome v9 and its exact SQL/API contract require a clean rebuild, with no adoption
or migration, because binding-derived identities and live F46 cover rules cannot
safely reinterpret predecessor stores. Empty predecessor stores also refuse.

## Amendment: invalid ISBN or ASIN (#2429, #2452)

Status: accepted (accepted by the owner on 2026-12-25, #2429)

- Now: "Valid-ASIN supersession is distinct from replacing an invalid
  incumbent."
- Becomes: "Valid-ASIN supersession is distinct from replacing an invalid
  incumbent, and so is replacing an ISBN that is not valid; neither invalid
  replacement is in the passing set (#2429)."

## Amendment: genres on an audiobook with no accepted recording (#2898)

Status: accepted (accepted by the owner on 2026-12-27) (#2898)

An audiobook with no accepted recording may have its genres filled
automatically when its current list holds only format words such as "Audiobook"
and exactly one source list, in the book's language, is offered. The book's
files, its library's one declared language or its current value must name that
language, and the source must not state or imply another. When none of them
names a language, the one the source states is enough. A file or source
language that cannot be read still asks, and so does a list that holds a format
word. Every other field on such an audiobook still asks.

A genre list describes the work and not the recording, so a list from another
recording of the same work still fits. On one full library every such list was
checked against public sources, not by the owner, and each list this rule fills
fits its book. The one that did not held a character's name and the word
"Audiobook", which is why a list with a format word asks. The owner's decision
stands in place of the fresh measurement
[ADR-0087](0087-operation-bound-qualification-authority.md) asks for. The known
risk is that a record refused for its running time describes another book,
whose genres would then be written.

## Amendment: rules shared with ebooks (#2992)

Status: accepted (accepted by the owner on 2026-12-29) (#2992)

The two media earned Automatic separately, so a rule added to one often never
reached the other. Where the format gives no reason for a difference, the same
proof now leads to the same action. The audiobook record also names:

- `language_rendering:display_name:audiobook_language_replace`, under the
  conditions of [ADR-0065](0065-language-equivalence-classes.md);
- `date_precision:year:audiobook_publisheddate_fill`: an empty date is filled
  with the year of the work's first publication, on the evidence the full date
  already needs. A date the audiobook already has stays (#2252);
- `cover_order:fixed_source_order:audiobook_cover_fill`, under
  [ADR-0059](0059-deterministic-cover-election.md).

Two rules now act under operations the record already named. The written-form
title rules of
[ADR-0067](0067-decoration-equivalence-and-compound-admission.md) write under
the audiobook title operation their effect names. And one description source
that is unsafe or cut off is left out, where it used to stop the field.

Two audiobook checks now guard ebooks too. A title replacement that would drop
a series label asks while the series is kept nowhere else, and marketing copy
is never written as a subtitle.

An audiobook's publisher is still only filled. Replacing one would need the
file to name the publisher too, and no publisher is read from an audiobook's
files.

Narrators, which publication date is meant, the ASIN, the explicit flag, what
proves an ISBN, cover shape and the accepted recording that recording facts
need stay different, because the media differ there.

The owner decided this on 2026-12-29. A replay over a full library copy, with
every changed value checked by AI against the source records the copy holds,
stands in place of the fresh measurement
[ADR-0087](0087-operation-bound-qualification-authority.md) asks for.

## Amendment: the ASIN is Automatic by default (#3059)

Status: accepted by the owner on 2026-12-31.

ASIN is Automatic by default for audiobooks and only fills an empty one. It is
not filled when the file's narrators share no name with the record's, or when
the record's title says it is a Booktrack Edition. Those stay optional on the
book's page.

The built-in policy carries the new default, so it reaches a new install. A
store that was set up earlier keeps the policy it saved, and one still in setup
when it is upgraded finishes with the earlier default. The qualified operation
is unchanged (`asin:preserve_exact:audiobook_asin_fill`), and an ebook's ASIN
gains no authority. The narrators check is the one a narrator replacement
already takes (#1252). A Booktrack Edition is the same reading with music and
effects added, so its narrators and running time match the plain recording's,
and only its title tells them apart.
