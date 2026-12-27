# ADR-0111: Look a matched record up before a search lets it go

- Status: accepted (2026-12-08, the owner's own answer)
- Date: 2026-12-08
- Owners: project maintainers
- Issues: #1353
- Amends: ADR-0102 (decision 6 no longer leaves #1353 out of scope; decision 5
  gains a record kept through a lookup)
- Relates to: ADR-0088, ADR-0101, ADR-0104, ADR-0108
- Supersedes: none
- Superseded by: none

## Context

ADR-0102 searches every finished book again every 90 days. A source's search
can stop listing a record it once matched: #1316 found the Audible search
drifting to a sibling edition while the matched one was still live, and
ADR-0088 answered that for recordings. For works nothing does. When
Hardcover, Open Library or Inventaire no longer lists the record a book
matched, the new report loses that source's match, the proposals change, and
the owner is asked again about a book whose record has not changed.

The owner kept #1353 in 1.0 (7 Dec) and accepted building before the
measurement is in, starting with the sources that already have a direct
lookup (8 Dec). Direct reads by key exist since ADR-0104 for owner links: a
Hardcover book id, an Open Library work or edition key, an Inventaire URI.
Google Books has no read by volume id.

An offline proof on main (8 Dec, real report generator and keep rule,
synthetic answers) settled the main risk, whether a record that comes back
through a lookup addresses the same proposals as when the search found it:

- Proposals never cite lanes, so the lane a record arrived on does not change
  them.
- Hardcover and Inventaire ebooks compare equal as read today.
- Open Library compares equal only when the looked-up record is admitted and
  shaped exactly as a search match (`_admitted_candidate_shape`), and only
  when the lookup reads the matched edition; a work key can return another
  edition, which changes every reference.
- Audiobooks compare equal only when the evaluator accepts the lookup lane as
  target-backed, by repeating the exact admission
  (`_target_backed_lookup_contains`).
- With those changes, existing reports address the same proposal ids as
  before.

The search-only Open Library fields (publisher, date, language) are not lost:
a search match is already shaped without them.

## Decision

1. **When.** Only a scheduled search of a finished book (ADR-0102: its mark
   had passed when the work was claimed). An ordinary preparation, a changed
   file, ADR-0089's weekly search of an unmatched audiobook and work the owner
   started afresh (a verified write or an owner-link change, which clears the
   research mark) look nothing up. No separate owner-requested refresh exists
   to add.
2. **What is carried.** For each source in `RECORD_LOOKUP_SOURCES`, one
   closed constant, the current report of the same file (the same item and
   file identity, or the exact track set) names the record that source
   matched, as `_supported_work_source` reads it: a Hardcover book id, an Open
   Library *edition* key, an Inventaire work URI. A Hardcover edition stands
   for its book. A source whose match is ambiguous (more than one record)
   carries nothing, unless one of them is the record that report carried,
   which it carries again (owner, 9 Dec). A standing owner link
   supersedes every carry for its item (as ADR-0104 does for ADR-0088). The
   carried identity is recorded in the new report as a fact of its own, so a
   provider-retry successor and replay rebuild the lookup from the report.
3. **Default source set.** Hardcover, Open Library and Inventaire. The
   measurement (`scripts/match_dropout_measurement.py`) and the approved
   live probe may remove a source before merge; adding Google Books needs a
   new read and a later decision.
4. **Only when the search let it go.** The lookup runs after that source's
   search, and only when the search answered and its admitted records do not
   include the carried one; an edition of a carried Hardcover book includes
   it. A search that still lists the record, a search
   that failed, and a disabled source ask nothing more. The lookup counts as
   one request toward `MAX_PROVIDER_DISCOVERY_QUERIES`; the reads it needs
   for creator names (Open Library: the work and up to four authors) fall
   under the provider session's usual limits, as ADR-0104's read does (owner,
   9 Dec). With no budget left it is not asked and the search's answer stands. Pacing and quotas are unchanged.
5. **A lane of its own.** The lookup is a new `ProviderQueryKind` (working
   name `record`), not `link`: a link lane carries owner-link semantics
   (anchors, identifier suppression, validation that needs owner-link facts)
   that a carried match must not have. One lookup per source per search.
6. **Admission.** The looked-up record is admitted only when its identity is
   the carried one (a redirect or merge to another record is not followed),
   and it then passes the same exact title-and-author admission a search
   match passes (owner, 8 Dec), and is shaped as a search match is. The
   evaluator accepts this lane as target-backed by repeating that admission.
   Existing proposal ids do not change, so no proposal policy version moves
   unless the build shows otherwise.
7. **Outcomes.** The lane records one of:
   - **kept:** admitted, so the source's match stands as before;
   - **changed:** found but refused by identity or admission;
   - **gone:** not found;
   - **failed:** a status provider recovery retries.
   Only *kept* admits anything. On *changed* or *gone* the search's answer
   stands. *Failed* enrols the report in provider recovery as any lane does,
   and ADR-0102's failed-search rule keeps the case meanwhile.
8. **ADR-0102 decision 5.** A record kept through a lookup takes part in the
   same-proposals comparison like any other admission. Nothing else in
   decision 5 changes in 1.0: a search that identifies nothing still never
   takes a case away.
9. **Report and upgrade.** The carried identity and the lane are persisted
   report shape: the report schema version and `DERIVED_VERSION` move, and
   the upgrade needs one `regenerate-derived` (ADR-0108), not a clean
   rebuild.
10. **What the owner sees.** Evidence from the lane is labelled as coming
    from the earlier matched record: "Earlier matched record", which the owner
    approved. Nothing else on screen changes.
11. **Out of scope.** Lookups on an ordinary preparation, the Audible carry
    (ADR-0088, unchanged), owner links (ADR-0104, unchanged), reuse of held
    answers (ADR-0101: a scheduled search asks live), and per-field freshness
    (the rest of #747).

## Consequences

### Positive

- A book whose record a source merely stopped listing keeps its match, so the
  owner is not asked again about an unchanged book.
- No request is spent unless a search actually let a match go.
- The carry lives in the report, so retries and replay need no other state.

### Negative

- One more lane kind, report fact and evaluator path to keep correct.
- The upgrade that brings it needs a derived regeneration.
- A source that changes a record in place (a corrected title) now reads as
  *changed*, and the search's answer stands, as today.

### Neutral or deferred

- Whether a search that identifies nothing may take a case away once lookups
  exist is left for after 1.0, with the measurement's evidence.
- Google Books joins only with a new read and a measured need.

## Alternatives considered

### Look up on every scheduled search, beside the search

ADR-0088's shape. Simpler sequencing, but it spends a request per source per
book every 90 days, mostly to confirm what the search already listed.

### Reuse the owner-link lane

The proof used it, and it compared equal in the equal cases, but its
owner-link semantics and validation would have to be special-cased.

### Leave Open Library out

Not needed: carrying the edition key and shaping the record as a search match
makes it compare equal.

### Keep the match without asking

Holding a match the source no longer confirms would keep a record that may
really be gone or merged.

## Validation

- Unit: carried and not carried (changed file, owner link, ambiguous match,
  no match); the lookup asked only when the search let the record go, never
  on an ordinary preparation; budget; each outcome; successor rebuild;
  malformed facts refused.
- The same-proposals proof as tests: a book found by search, then kept through
  the lookup, addresses the same proposal set for Hardcover, Open Library and
  Inventaire, ebook and audiobook; a changed title does not.
- Existing reports evaluate to the same proposal ids.
- Integration: a scheduled search that drops the record keeps the case and its
  waiting writes.
- After the owner's upgrade, the measurement run on a copy shows matches kept
  through lookups.

## Amendment note: decisions 2 and 4 edited in place (2026-12-09)

This note records history and changes nothing. #2144 edited decision 4. It said
the lookup counts "with the reads it needs for creator names"; it now says the
lookup "counts as one request" and those reads fall under the provider
session's usual limits. #2148 then added to decision 2 that a Hardcover edition
"stands for its book" and that an ambiguous source carries again a record it
already carried; before, an ambiguous source "carries nothing". It added to
decision 4 that an edition of a carried Hardcover book includes that book. The
owner decided both changes on 2026-12-09, as the text above and both pull
requests say.
