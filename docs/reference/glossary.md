# Glossary

**Canonical report**
The exact compact, key-sorted UTF-8 JSON document validated by the closed
model of the current [metadata report](../operations/metadata-report.md)
schema ([current versions](compatibility.md#current-versions)). It carries
the report's scope and evidence, the ordered local-field results, source
capabilities, bounded claim occurrences and, when present, rear-spine
provenance.

**Current pointer**
The mutable reference from one connection, library, item and file identity
to its latest immutable report. Moving it never changes or deletes earlier
reports. Reopening the current scope follows the pointer; reopening by exact
report ID returns that named report.

**Exact current schema**
The only database shape the application accepts. Earlier schemas are refused
before any change. Same-schema report replay works. Only `regenerate-derived`,
which the container's start runs first, migrates the ledger, regenerates
derived state and updates plain derived indexes in place; there is no import
or compatibility parser. A start also moves a database of another schema,
other than the application database, to `/data/set-aside/` and creates a fresh
one.
See the [clean-state rule](compatibility.md#the-clean-state-rule).

**Local claim**
A source-attributed field fact about the item: EPUB package metadata or
opening matter, Audiobookshelf target metadata, audio tags, sidecars and
paths, or an ASIN carried forward from an earlier admission of the same track
set. It has a stable content-derived reference and a bounded occurrence
ordinal, so duplicate occurrences survive replay. Its field state is one of
`valid`, `absent`, `malformed`, `oversized`, `unsupported`, `untyped` or
`inapplicable`. Audiobookshelf's own `metadata.json` is its record, not a
sidecar. Review names each by where it was read, such as "EPUB metadata" or
"Audio file tags"; a value Audiobookshelf holds reads "Audiobookshelf record".

**Neutral provider observation**
One provider's own status and complete bounded candidate set. It has no
winner, score, merge or decision meaning.

**Opaque file identity**
A digest of stable Audiobookshelf file facts, scoped to the named target. It
lets currentness be checked after the file list is reordered without storing
a private host path.

**Policy option**
How a policy field's value is chosen or written, such as Full date when the source gives one for a date.
The Policy page says what each option does and when it makes no change.
Automatic is offered only for some options, and choosing one it is not offered
for while the field is Automatic changes the field to Ask me. For example,
Google Books text fills an empty Description only from Google Books, and
never uses Hardcover instead.

**Report-only**
Authority to observe and store evidence, never to review, approve, apply or
write target or media metadata.

**Work dispatch lineage**
The base rung and ordered query-only transformations used for one work
request, and whether its single candidate-limit narrowing retry ran. It
records no query text and grants no evidence or write authority.

**Work identity level**
How strictly title and creator agreement establishes that a provider record
is the item's work, set by Book matching (`review.work_identity`, or
`matching.work_identity` in store mode): `identifier` (Confirmed matches
only, the default), `title_and_creator_exact` (Same title and every author) or
`title_and_creator` (Same title and any author). A record admitted only by a
wider level is offered to the owner and decides automatically only an empty
description, genre list or agreed series until #1418 ([ADR-0096](../architecture/decisions/0096-owner-chosen-work-identity-strictness.md)).

**Work transformation lineage**
The nullable replay field naming the production that admitted a provider
work identity, and every field it changed: family, local or provider side,
title or authors field, and author ordinal. Only an admission-enabled
production is valid:

- `local_audiobook_unabridged`
- `provider_audiobook_unabridged` (an audiobook's iTunes listing only)
- `provider_associated_series_suffix`
- `author_prefix_then_underscores`
- `latin_combining_marks`
- `script_spelling`
- the four `band_` productions, which admit only inside the tight runtime
  band of an audiobook's asserted work lane
  ([work search ladder](../operations/metadata-report.md#work-search-ladder))

Every other transformation is query-only.
