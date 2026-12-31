# ADR-0104: Owner identity links

- Status: accepted (accepted by the owner on 2026-12-07)
- Date: 2026-11-16
- Owners: project maintainers
- Issues: #1477, #1937, #1478, #2220, #2893
- Amends: ADR-0088 (a standing link supersedes the carried ASIN), ADR-0013
  (one more clean rebuild)
- Relates to: ADR-0092, ADR-0096, ADR-0101, ADR-0102
- Supersedes: none
- Superseded by: none
- Amended by: [a change decided under an old link
  waits](#amendment-a-change-decided-under-an-old-link-waits-2246) (#2246,
  accepted); [a linked record counts like any other
  match](#amendment-a-linked-record-counts-like-any-other-match-2893) (#2893,
  accepted; replaces decision 7)

## Context

Some works never reach their book. Junk titles, missing authors or a
title shared by many books leave every search empty or ambiguous, so the work
stays Not matched, or the record a source returns is refused. The owner often
knows which record is the book. Nothing could record that knowledge, so each
preparation searched again from the same weak local values.

A witness id stored by preparation is not this. Preparation found it, so it
proves only that preparation found it. A record the owner chose is a statement
about the work, and it should steer what preparation reads.

## Decision

1. **Authority and scopes.** An owner action links an item (connection,
   library, item ID) to one source record as *this book* (a work link), *this
   edition* or *this recording*. Each item has at most one current link. Rows
   in `owner_links` are append-only (link, replace, withdraw): update and
   delete abort, a trigger enforces the sequence, and the row is its own audit
   record. `source` is a closed set: `search`, or `file` for a link from an
   [identifiers file](../../reference/identifiers-file.md) (#1478). A file
   link is this edition by its ISBN-13 or this recording by its ASIN, names
   no source record or snapshot, and carries the `import_id` of the import
   that made it; only that import's Withdraw this import writes a withdrawal
   with the same `import_id`. `record_owner_link` writes a row inside the
   caller's write transaction and marks the work fresh in the same
   transaction, so the next scan prepares it again. An import records its
   links, its row in `identifier_imports` and its `identifier_import_events`
   entry in one transaction; the link rows stay their own audit records, and
   the import has one Activity row. A link grants no write authority. It never fills an
   identifier field and never withdraws an owner decision.
2. **Owner search.** The owner finds the record from Library's
   [Find this book](../../product/find-this-book.md) by searching one source
   the work's library enables, by title and authors, ISBN or, on Audible,
   ASIN at a configured marketplace. The search uses that source's existing
   request shape; only the existing limit parameter's value becomes 11, for
   at most ten cards and a "more" sentinel. It runs with one attempt and no
   retry, after one wait of at most 10 seconds on the shared pacer. One
   search runs per session and 30 per source per sliding hour, and a current
   recovery deferral refuses it. It writes no recovery state, no provider
   answer and no report
   ([provider egress](../provider-egress.md#owner-search)). Results are
   never evidence. They are held in the session's memory for 15 minutes and
   discarded by a new search, logout or restart. Each card carries the
   scopes it offers and its contradictions with the work's current report.
   Choose records from the server's retained card under an idempotency key,
   and refuses when the work's catalogue identity or its current link
   changed since the search. Withdraw names the current row. After the
   commit the scan is requested with trigger `book_linked`. While a case's
   report binds another link than the current one, every owner decision on
   the case is refused `link_changed` until preparation records a new report
   ([security](../security.md#find-this-book)).
3. **Direct lookups.** Preparation reads the linked record by its key before
   any search, on a `link` lane, under the provider session's usual limits:
   - Hardcover: the constant `BookById` document.
   - Open Library: the work or edition key, with at most four author reads for
     creator names.
   - Inventaire: one entity read by URI.
   - An edition link is asked as its ISBN, and a recording link as its ASIN,
     on each edition or recording source's identifier lane.

   A record that is absent is `missing`. A redirect or a `canonical_id` naming
   another record is `merged`. The pointer is never followed
   ([provider egress](../provider-egress.md#owner-links)). A provider's link
   and main phases join into one observation under one candidate bound.
   When together they pass it, or conflict, the main phase's lanes take the
   overflow and the link lane keeps its record, so the link's outcome and
   anchor stand as settled.
4. **Admission `owner_link`.** A record the link lane returns is admitted on
   the link: it names the identity at every Book matching level. An edition
   link is re-checked at every preparation against the format the record
   states. A recording link is re-checked with ADR-0088's variant, runtime band
   and narrator gates, without exact work admission. The band depends on who
   compared the running times:
   - A link from a search is kept up to `RUNTIME_BAND_LOOSE_SECONDS` (600 s)
     from the file, because the confirmation showed the owner both times
     (`owner_link.runtime_confirmed`). That time was Audible's, so another
     source's copy of the ASIN past the tight band is kept only beside an
     Audible product itself kept past it, and refused otherwise. Until Audible
     answers, a refused copy is no contradiction: the link reads
     `unavailable` and waits. A recovery successor reads a retried copy beside
     what Audible already answered.
   - A link from an identifiers file stays on the tight band, because nobody
     compared the times, as does every match the product makes itself.

   The flag is not in the link digest, which names the record alone, so a
   report has read the current link only when its flag agrees too. The runtime
   must be stated on both sides: a product or a file that states none
   does not confirm the link, and it reads `contradicted` with reason
   `runtime`. That keeps the closed outcome set; "not confirmed" and
   "disagrees" both leave the owner to look again. A record that fails is
   dropped and the link reads `contradicted` with its reason (`format`,
   `variant`, `runtime` or `narrators`). The report's `owner_link` facts record
   medium, scope, provider, identity, outcome, reason and anchor, bound by the
   link's digest. Outcomes are `admitted`, `contradicted`, `unavailable`,
   `merged`, `missing` and `source_disabled`, in that precedence, and
   `medium_changed` for a link made for the other medium, which reads nothing.
   Whether a record was kept through the link is derived from the report's
   lanes (`owner_link_admission`), never stored.
5. **Anchor `owner_link_anchor`.** With an admitted link, the linked record's
   work title and creators, as read in the same preparation, are the anchor.
   The other sources get one anchored WORK lane in place of the asserted and
   alternative WORK lanes. Every title and creator comparison reads the anchor
   instead of the local values, so a record that matches only the local values
   is not admitted. While a link stands but no anchor was read (`unavailable`,
   `missing`, `merged`, `contradicted`, `source_disabled`, or an admitted
   record that states no complete creator set), no WORK lane is planned and
   no lane admits against any title or creators: the local values never
   admit a record while the owner's link stands. That includes an
   identifier lane's alternative routes, the item's discovery titles and its
   companion EPUB's title and work, whether or not an anchor was read. A
   wider Book matching level (ADR-0096) compares a record with the anchor
   too, and admits nothing by title and creator while no anchor was read, so
   a record the anchored search refused never returns through a wider level. The report replays each
   admission against the same context, the anchor while the link stands. An
   item whose own title surfaces are all empty gets no anchored WORK lane,
   because the lane's inputs are the target's own title claims; a link
   claim carries no work title to stand it on. This is a known limit of
   increment 1. **Every link steers: work, edition and recording links all anchor.
   This is the owner's choice** (#1477, answering the planning question).
   Otherwise local-only matches would compete with an edition or recording the
   owner confirmed. One predicate, `owner_link_anchors`, holds the choice.
6. **ADR-0088 amendment.** Any standing audiobook link supersedes the carried
   ASIN, a work or edition link as well as a recording link. Under a work
   link a carried product would be re-admitted on the local values, which
   never admit while the link stands (maintainer ruling on #1937). Clause 1
   carries nothing while one stands, and clause 3's carried lane is not
   planned. Clause 4's variant, band and narrator gates are reused for the
   recording link without exact work admission, with the band clause 4 of this
   ADR gives it. A recording only the loose band keeps is not carried after the
   link is withdrawn. An ASIN the item's own
   surfaces assert is still asked.
7. **Shadow-first, until #1479.** *Replaced on 2026-12-27 by [a linked record
   counts like any other
   match](#amendment-a-linked-record-counts-like-any-other-match-2893). The
   text below is the earlier rule.* Link and anchor evidence reaches proposals in
   the live set, so it works at `identifier` too. It decides nothing
   automatically:
   - In the shadow decision, a candidate whose every cited record was kept
     only through the link or its anchor is ineligible. The decision is
     manual with the closed reason `owner_link_unqualified`. It carries
     ADR-0092's would-admit note, the alternative the ungated engine selects,
     and the shadow outcome records the note under the rule `owner_link`.
   - The rich fields' Automatic outcome (series, genres, tags, description
     fill, subtitle fill, ISBN and ASIN) abstains the same way when the value
     it would write cites only such records: reason `owner_link_unqualified`,
     the note naming the projected value. No `automatic_decisions` row is
     minted, so the scheduler writes nothing, and the field reads "Only the
     book you linked supports this value, so it is left to you." The
     installed qualifier's link phase found anchor-admitted Hardcover genres
     decided and written before this gate (#1477).
   - A cover all of whose records were kept only through the link or its
     anchor reads `owner_link_match` when one of them is the link lane's own,
     and `owner_link_anchor_match` otherwise, with reason
     `owner_link_unqualified`. Neither is eligible for automatic selection, so
     no ADR-0093 switch and no ADR-0095 automatic mode can bind it. The owner
     may choose either; an anchor match needs the unverified-match
     confirmation.
   - Automatic description admission (ADR-0099, superseded by ADR-0115, which
     keeps this rule) abstains for a report that holds such a record.
   - ISBN and ASIN proposals never cite such a record. Identifier fields keep
     their own rules.
   - A recording past the tight band (`owner_band_recordings`) counts as kept
     through the link even when the item's own ASIN also found it. While one is
     linked, its values are offered where a recording's are, and nothing in
     the report is automatic: no decision, rich field, cover or description,
     whichever record or local value supports it
     (`recording_identity_decides`). A value only the link supports asks the
     owner with `owner_link_unqualified`, as inside the tight band; one
     Automatic would otherwise have settled keeps its own reason, and the page
     names the running time where the field offers a choice. Covers are
     compared, ranked and suggested for the owner as usual; only Automatic's
     use of them is refused, a taste switch and its preview included. The
     policy preview shows no write. Everything
     that replays a report's admission reads the same function, so the report
     alone settles it.

   A record counts as kept through the link or its anchor
   (`owner_link_reached`) when every lane holding it is the link lane, the
   anchored WORK lane, or an ASIN lane fed only by ASINs those lanes
   promoted. It also counts when the anchor is all that admits it: its ASIN
   lane admission replays against the anchor but not against the target's
   own values, or it represents the work only against the anchor. The audio
   editions the linked Hardcover book lists are leads like a search's: they
   feed the per-ASIN sources, and what those return is kept through the
   link. A lead with no main-phase input to stand on, as for a title-less
   item with no identifier lane, is not asked.
8. **Preparation and recovery.** The report binds the link digest, so a link
   change gives a new report and case on the next preparation. A failed link
   lane enrolls in provider recovery like any lane. The successor rebuilds it
   from the source report's own `owner_link` facts and retries it alone and
   first. A main lane is retried under the anchored plan. A successor of an
   admitted source keeps the anchor that source read, or its lack of one,
   because the carried main-phase lanes were admitted against it. When a
   successor newly admits the link, or a fresh settlement would read another
   anchor or the first one (`owner_link_anchor_moved`), its publication
   marks the work fresh and requests a scan, so the next ordinary
   preparation runs the anchor it reads then. No cross-provider
   fan-out runs inside the successor. Stored answers are reused as usual
   (ADR-0101). A timed re-search (ADR-0102) of a linked work uses the anchor.
9. **Privacy and logging.** Operational events gain the closed phase and
   lane kind `link`, and two events with their own allow-lists:
   `owner_search` (source, search kind, outcome, card, dropped and more
   counts) and `owner_link` (source, scope, action, outcome). No identity,
   title, creator, query, item ID or URL reaches a log, event or diagnostic.
   Search text, results and previews stay in server memory for the session
   that searched; a preview is never written to disk or the artifact store.
   Live updates publish only the existing topics
   ([data privacy](../data-privacy.md#what-is-never-retained)).
10. **Versions; clean rebuild.** `metadata-report-v82` adds `owner_link`.
    `fixed-conservative-v48` covers the identifier rule.
    `deterministic-shadow-decision-policy-v29` (v28 gated the decision
    engine, v29 the rich fields' Automatic outcome too), `shadow-review-packet-v10`
    (the candidate summary's `owner_link_only`) and `shadow-outcome-set-v12`
    cover the gate and its note. `cover-identity-report-v4`,
    `cover-policy-report-v6` and `cover-consideration-v11` carry the two
    cover outcomes. `review-library-v9` (the row's link state, whether it offers
    Find this book, and the `link` lane kind), `review-report-detail-v7` and `review-case-evidence-v6`
    (`anchored` lanes) and `review-case-history-v6` (link events) carry them
    to the owner; `owner-search-v1`, `owner-link-view-v1` and
    `owner-link-history-event-v1` are new. The application database gains
    `owner_links` and `current_owner_links`, and the preparation trigger
    check admits `book_linked`. The file source (#1478) moves
    `review-library-v10` (the link's source), `review-case-history-v7` with
    `owner-link-history-event-v2`, `owner-link-view-v2` and `catalogue-v3`
    (each item's folder path), and adds the import tables; the
    `audiobookshelf-field-effect-v6` receipt records the import phase. The link digest
    leaves out the source, so no report or proposal version moves for it.
    Every earlier application database is rejected
    before mutation and needs a clean rebuild
    ([ADR-0013](0013-pre-release-clean-schema.md)).
    The `preparation_failed` link state (#1941) is read, not stored: it moves
    `review-library-v11` and `owner-link-view-v3` and needs no rebuild.
    `metadata-report-v88` adds `owner_link.runtime_confirmed` (#2220). It is a
    derived document, so the container regenerates it on start; the ledger
    and the link digest do not change.

## Consequences

- A linked work is read from the owner's record first, and every other source
  is asked about that book rather than about the file's local values.
- What a link admits can decide a field, and so be written, under the owner's
  Policy (since the #2893 amendment; before it, the owner decided each one).
- The owner sees each link in Library, History and Activity, and the review
  wire names the `link` lane and marks the anchored WORK lane.
- Until preparation reads a changed link, the case it changed cannot be
  decided. While preparation is paused, that lasts until it resumes.

## Alternatives considered

- **A level-set carrier like ADR-0096's.** Rejected: it is invisible at
  `identifier`, where most owners stay.
- **Following merge pointers.** Rejected: a merged record is another record
  the owner did not choose.
- **Storing owner search answers.** Rejected: they are not evidence, and
  keeping them would retain the owner's queries.
- **Anchoring work links only.** Rejected by the owner (decision 5).

## Amendment: a change decided under an old link waits (#2246)

Decision 2 refuses an owner decision while a case's report binds another link
than the current one. What was already decided on that report is held back too:

1. **Not yet claimed, it waits.** A change not yet sent, Automatic's or the
   owner's, is not claimed, and its row in Activity says so. It goes on if the
   link returns.
2. **Already claimed.** One the owner chose finishes. One Automatic decided
   closes unsent, and the next reading decides it again.
3. **The wait ends with the case.** Once a new case replaces it, its changes
   close by the ordinary guards, and the owner's answers meet the question
   check ([ADR-0108](0108-ledger-and-derived-state.md#the-question-check)).

## Amendment note: decisions 4, 6, 7 and 10 edited in place (2026-12-16)

This note records history and changes nothing. #2243 (issue #2220) edited four
decisions. Decision 4 said a recording link's "runtime must agree positively"
under ADR-0088's band; it now keeps a link from a search up to 600 seconds from
the file and leaves a link from an identifiers file on the tight band.
Decisions 6, 7 and 10 gained the matching text: such a recording is not carried
once the link is withdrawn, nothing in its report is automatic, and
`metadata-report-v88` adds `owner_link.runtime_confirmed`. The same pull
request edited ADR-0088's "an owner's link" amendment to match. Issue #2220
asked for the change. The owner accepted these edits on 2026-12-24.

The day before, #2236 changed "(ADR-0099)" in decision 7 to "(ADR-0099,
superseded by ADR-0115, which keeps this rule)".

## Amendment: a stored link to a number that is not an ISBN (#2429, #2452)

Status: accepted (accepted by the owner on 2026-12-25, #2429)

- Now: "Outcomes are `admitted`, `contradicted`, `unavailable`, `merged`,
  `missing` and `source_disabled`, in that precedence, and `medium_changed`
  for a link made for the other medium, which reads nothing."
- Becomes: "Outcomes are `admitted`, `contradicted`, `unavailable`, `merged`,
  `missing`, `not_an_isbn` and `source_disabled`, in that precedence, and
  `medium_changed` for a link made for the other medium, which reads nothing."

`not_an_isbn` is the outcome of a link stored before #2452 whose ISBN is
thirteen digits outside the 978 and 979 prefixes, whether it is an edition
link or a Google Books work link. The link still loads, read by its check
digit, and asks no source. The owner reads "Link needs replacing. The number
{n} is not an ISBN. Change the link." A new link to such a number is refused.

## Amendment: a linked record counts like any other match (#2893)

Status: accepted (accepted by the owner on 2026-12-27)

A record kept through the owner's link supports a field exactly as a record
that an ordinary search matched. This holds for every field: title, subtitle,
authors, narrators, series, genres, tags, description, publisher, language,
dates, ISBN, ASIN and cover.

Each field keeps its own evidence rules. The owner's Policy, answers, pins and
holds stand. A link grants no write authority.

This replaces decision 7 and, in decision 1, "It never fills an identifier
field". The rest of decision 1 stands: a link never withdraws an owner
decision. What follows from it:

- **Records the anchor found count too.** Another source's record found by the
  linked record's title and creators is one an ordinary search with those
  values would have matched. The link's own lookup and that search therefore
  show that a record describes the work, as a lookup by the file's own title
  and authors does. A linked ebook edition whose lookup states no authors
  shows it too, as decision 5's exception: its title must be the anchor's or,
  with no anchor read, the only title the linked ISBN's records state.
- **Counting sources never outvotes the link.** Where the linked record states
  another title, another volume of the series included, or other authors than
  the ones ADR-0067's written-form rules would keep or write, the field asks
  and the linked value stays a choice. Every title and author rule and an
  audiobook's exact recording are limited this way (see the
  [#2936 amendment](#amendment-a-record-of-another-book-decides-nothing-2936)).
- **An edition link names the book's own ISBN; the file's ISBN does not.** So
  a rule that relies on a record the book's own ISBN reached reads the linked
  record there: a name turned round (ADR-0067) and a language the sources
  contradict (ADR-0065).
- **The file alone never confirms its own ISBN while a link stands.** An empty
  ISBN takes the one the file states (ADR-0080) only when a record of the
  linked book states it too. The edition linked by that ISBN is such a record,
  with or without authors.
- **An empty series, description or genre list is filled from a linked record**
  under ADR-0070's amendment 1, which reads the linked work's title and authors
  while the link stands. A record that only the file's own title and ISBN tie to
  the book neither proves nor excuses anything there. The series the evidence
  agrees on (ADR-0097) is read the same way: a number in the file's title counts
  for it and never against it.
- **What the file says never contradicts the linked record itself.** Its cover
  is compared with the anchor, and an ISBN in the file that names another book
  does not refuse it. Every other record is held to both as before.
- **A recording up to 600 seconds from the file counts** where decision 4 keeps
  it. The confirmation showed the owner both running times, and that word is
  read from the report (`owner_link.runtime_confirmed`), so a report without it
  admits no such recording. The product's own matches keep the tight band.
- **The checks that contradict a link are unchanged** (format, variant, running
  time and narrators), and so is every check at the write: consent, backup
  readiness, plan validation, optimistic concurrency, read-back and the audit
  record.
- **An ebook's title and authors can still be left to the owner**, because a
  link does not supply the further evidence an ebook needs to change them.
- **A cover is classified as any other source's.** `owner_link_match` and
  `owner_link_anchor_match` are gone, and so are the reason
  `owner_link_unqualified` and the would-admit note under the rule
  `owner_link`. ADR-0092's note stays for its other rules.
- **Advice on a linked work's description** can be admitted under ADR-0115.
- **The separate qualification in #1479 is not a condition of this.** The owner
  chose to rely on the record they linked.

Works linked before the upgrade are decided again from their links, because the
start regenerates every document that held the old outcome. The ledger does not
change. The versions are `fixed-conservative-v69`,
`deterministic-shadow-decision-policy-v42`, `shadow-review-packet-v11`,
`shadow-outcome-set-v13`, `cover-identity-report-v5`,
`cover-policy-report-v7`, `cover-consideration-v13` and
`review-case-detail-v23`.

## Amendment: a record of another book decides nothing (#2936)

- Status: accepted (2026-12-31, by the owner)

While a link stands, a record names another book when its title or authors
contradict the linked record's. Another volume of the same series is another
book. When either record names no authors, their titles alone are compared.

A title or a name that is only written differently does not make another book:
a missing "The", a series label beside the title, as in "The Glass Harbour
(Harbour Saga, Book 1)", initials for a name, a middle name one record leaves
out, or "Dr." and "Jr.". Nor does an author list that holds only some of the
other's names. A volume number on its own does, as in "The Glass Harbour (Book
1)" and "Volume 1: The Glass Harbour", and so do two different numbers in the
same series. Where a recording has to be proven, the stricter comparison stays.
A record of the edition the owner linked, found by that edition's ISBN, never
names another book.

- **It supports no field.** Automatic writes no value that only such records
  give, and they do not count as sources for a value the linked book also has.
  This holds for a language, a publisher, a date, genres and every other field.
  The value stays a choice.
- **An ASIN that only the file and such a record state asks.** The file's number
  is what found the other book.
- **Titles and authors ask.** A title or authors that a rule would keep or write
  against the linked record are left to the owner, with the linked value
  offered. A volume number the linked title adds ("The Glass Harbour: Book 2")
  is a difference, not decoration.
- **Authors the linked record names without a role are offered.** They are never
  written automatically, because the source does not say that they are authors.
