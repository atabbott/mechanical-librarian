# Metadata report

A metadata report is the immutable, single-item record of what is known about
one book before anyone proposes a change: the current Audiobookshelf metadata,
the evidence read from the book's own files, and what each provider said.
Review preparation builds one per item through the `GenerateMetadataReport`
operation. The report decides nothing; the
[ProposalSet](proposal-set.md) evaluates it. Its schema version is under
[current versions](../reference/compatibility.md#current-versions).

## Running and reopening a report

Contributors run the operation only through the `report-observe`,
`report-inspect` and
`cover-inspect` scenarios of the
[contributor workbench](../development/contributor-workbench.md), against
disposable state. Its `ReportRequest` actions are `observe` (build a report
for a named connection, library and item), `inspect` (reopen one report by
ID), `inspect-current` (reopen the current report for a known scope) and
`cover` (a report-bound cover preview).

The last three need no configuration, credentials, target access, provider or
network. Success returns the exact persisted canonical JSON; failure returns
one fixed, bounded diagnostic with no paths, credentials, target values,
provider bodies or EPUB text. A report's cover evidence is a source outcome
and a private artifact reference. The cover preview is a private
digest-addressed artifact that contacts nothing and cannot fetch originals.
Each decoded artifact records `measures`: perceptual, difference, colour
and layout measures computed inside the constrained decoder from the oriented
320×480 preview, never from stated sizes or embedded metadata (#1363).

## Preconditions

- The database is absent on first use, or holds the exact current schema.
  Anything else is refused before any write; start a clean database and
  prepare again
  ([clean-state rule](../reference/compatibility.md#the-clean-state-rule)).
- On Linux, the database parent directory is owned by the process user with no
  group or other permissions, and there is no `-journal`, `-wal` or `-shm`
  sidecar. How the database is bound to one file is in
  [SQLite topology](../architecture/sqlite-topology.md#opening-and-file-binding).
- The artifact-store directory already exists, owned by the process user with
  no group or other permissions. The operation does not create it.
- Every absolute parent-path component is a real directory, not a symbolic
  link, protected by root or process ownership and non-writable permissions, or
  by sticky-directory ownership.
- The container runs as a dedicated Unix identity with no untrusted processes
  under it. Privileged or hostile same-identity changes are out of scope.
- The configuration is the current file-mode version
  ([configuration and setup](../reference/compatibility.md#configuration-and-setup))
  and names the connection and library.
- The target secret and each enabled, referenced provider secret are
  owner-only regular files.
- Ebook libraries map to a read-only media mount. An audiobook library is
  prepared only when it does too.
- The item is an ebook whose selected file is EPUB, or an audiobook with 1 to
  512 audio files, all `m4b`, `m4a` or `mp3`, counted after Audiobookshelf's
  own exclusions.

Any other target fails before inspection, credential access, network traffic
or publication. An item over 512 audio files is listed for attention, so the
owner can see what to split, but is never prepared.

## What the report records

### Target metadata

The item is read directly from Audiobookshelf; no inventory is kept. The
projection holds title, subtitle, authors, narrators, series, genres,
publishedYear, publishedDate, publisher, description, isbn, asin, language,
explicit, tags and cover. Each keeps one state (`value`, `missing`, `null`,
`empty`, `unloaded`, `malformed` or `oversized`) with list order intact, and
all feed the target fingerprint and the final currentness check.

- A safe value over its bound is `oversized`; unsafe, private-path,
  credential-shaped or invalid input is `malformed`. Text whose only defect is
  C1 control characters is refused with its own reason but shown as
  `malformed`.
- An unsafe title rejects the whole response before a report exists. Any other
  unusable title keeps its state and the report continues.
- A description is admitted as Audiobookshelf shows it. Markup is rendered,
  with paragraphs and lines joined by ` • `; plain text keeps its exact text,
  with character references decoded. Text that is markup only once decoded, or
  would decode again, is kept as stored. Rendered markup, here and in
  provider claims, keeps `formatted`: Mechanical Librarian's own copy from a
  closed set of tags, or `null`
  ([ADR-0107](../architecture/decisions/0107-write-description-formatting.md)).
  `restorable` records whether writing its text, or that copy, back would
  lose nothing.
- Tags come from `media.tags`, falling back to metadata tags only when that
  field is absent.
- The selected file resolves to an opaque identity, so reordering the file
  list does not change the target.
- An audiobook report records `library_languages`, the languages its library
  declared at preparation.

### Ebook evidence

An isolated child parses one digest-verified snapshot of the read-only EPUB in
three passes: package metadata, opening matter and rear indicia. What each pass
admits, the role and ISBN rules, the shared limits and the full-work
completeness limit are in
[opening ebook evidence](../product/opening-ebook-evidence.md). A package
creator with no stated role keeps no role. Front and rear values stay distinct
claims with their excerpt and position, and conflicts stay in source order.

Every report lists each supported local field in fixed order with one state
(`valid`, `absent`, `malformed`, `oversized`, `unsupported`, `untyped` or
`inapplicable`) plus per-source states. These are summaries, not a ranking.

### Audiobook evidence

Local audiobook evidence covers ASIN, narrators, series and sequence, running
time, performance type, language, description, embedded chapters, and whether
embedded cover art exists. Each claim names its surface: embedded tag, sidecar,
or file and folder names. Chapters are a structured section, not claims.
Embedded cover art is a presence fact with no cover authority.
Audiobookshelf's own `metadata.json` and `metadata.abs` are recorded as present
and yield no claim. A sidecar that starts with a byte-order mark is read as it
is, which supplies its claims, and again without the mark. Values only the
second reading finds are recorded in the document's manifest entry and never
become claims.

- A description over 512 characters keeps its first 512 as `oversized`, with
  no canonical value, and is never proposed.
- `und`, `mul`, `mis`, `zxx` and `xxx` are not language claims; undetermined
  language never supports recording identity.
- The MP4 `prID` atom is not an ASIN.
- A digitless value such as `[UNABRIDGED]` is not an ASIN.
- A producer suffix on an author (` - Graphic Audio`), or a drama genre, is a
  `dramatized` performance claim.

A multi-file item is one unit
([ADR-0066](../architecture/decisions/0066-multi-file-audiobook-composition.md)).
Each file is read by its own isolated child
([ADR-0063](../architecture/decisions/0063-isolated-audiobook-inspector.md)),
and the results compose into one running time, one chapter list
(`embedded_concatenated` or `per_track`), and one claim per distinct
observation carrying the ordinals of the tracks that stated it. Disagreeing
tracks keep both values; disagreeing ASINs each get a discovery lane.

- The item is bounded by file count, summed bytes (`audio_source_bytes`) and a
  600-second reading wall. Exceeding one is `multi_file_budget_exceeded`.
  Revalidation has the same wall, where an overrun leaves the report stale.
- One unreadable or hostile track ends the item, recorded as `track_<ordinal>`
  in the owner's reason. A zero-byte file ends it as `unreadable_media`.
  The owner sees missing, empty and unreadable files alike.
- File names are safe projections: refused characters become U+FFFD, names are
  cut at 255 characters, and an empty result becomes `track-<ordinal>`. Nothing
  is decided from a name.
- A sidecar named for a track belongs to that track. Other sidecars and folder
  names belong to the whole item, and only when no other item's audio or ebook
  file shares the folder. An item spanning directories gets none.
- Adding, removing, reordering, editing or renumbering a track makes the report
  stale. Playing an audiobook does not.

An audiobook holding one EPUB (a supplementary ebook) records it in
`companion`: identity, digest, and the title, creator, ISBN and publisher the
EPUB inspector read. These corroborate the work but are never the recording's
own claims. An unreadable EPUB keeps only its identity, and changing the EPUB
makes the report stale. Other reports have a null `companion`.

The companion helps find the book, never states a value (#1468). When its ISBN
claims name exactly one ISBN family, the report plans one ISBN lane from them,
asked of Hardcover only, which keeps the book at work shape and reads that
book's audio editions against the file
([ADR-0061](../architecture/decisions/0061-audiobook-provider-posture.md),
[ADR-0090](../architecture/decisions/0090-hardcover-audio-edition-witness.md)).
An Audible product listed as one of those counted editions is that book's work
even when its title differs. It is kept only as the recording when its
running time corroborates the file, and a narrator list that conflicts with
the file's refuses it. The companion's title is the first
alternative search title, with basis `companion_title`, unless it folds to the
target's own title. When the target has no complete title and author set, the
companion's title and author creators are the search, basis `companion_work`.
Both are alternative lanes, asked of the Audible catalogue only.
Validation replays each of these lanes from the stored companion, and refuses
a Hardcover observation that lacks the ISBN lane the plan had room for.

### Media health

Media health is a set of typed observations, separate from claims. None names
a field or can become a proposal.

| Observation | Expectation it checks |
| --- | --- |
| `runtime_short_of_provider` | a complete recording runs within 1 min 30 s of the edition's stated running time |
| `chapter_structure_mismatch` | the embedded chapter lengths match the edition's, allowing one skipped chapter at each end |
| `track_sequence_gap` | the track numbers run without a gap |
| `track_sequence_disorder` | the track numbers rise in file order |
| `track_duration_unavailable` | every track states a usable running time |
| `chapter_atoms_partial` | every track carries embedded chapters, or none does |
| `tag_disagrees_across_tracks` | all files of a book give the same value for each tag |
| `asin_disagrees_across_tracks` | all files of a book give the same ASIN |
| `container_unexpected` | each file's container matches its file extension |
| `codec_unexpected` | each audio stream is aac or mp3 |
| `duration_unstated` | each container states its running time |
| `stream_encrypted` | no file is protected by DRM (Apple-protected sample entries) |
| `media_unreadable` | every file opens and reads within Mechanical Librarian's limits |

The last four come from headers only; no sample is decoded
([ADR-0074](../architecture/decisions/0074-headers-only-media-health-facts.md)).
ISO common encryption is invisible to the probe, so nothing is said about it.
A chapter mismatch is stated only
where identity was settled by chapters. A shortfall is stated once per
edition, and not at all if another provider compared the same edition and
found none. No observation refuses an item. Where the evidence needed is
absent nothing is stated and Library shows no Media health section, which is
not an all-clear.

## Provider discovery

Only enabled, referenced providers are contacted. A disabled reference records
one `disabled` observation with no client, credential access or traffic.
Results are neutral: zero rows is `no_match`, any valid bounded set is
`candidates`, and every candidate is kept. There is no winner, score, merge or
fuzzy search. An answer already held for the same request is reused instead of
asking again ([held provider answers](#held-provider-answers)). Lanes
converging on one provider work count as one source.

### Ebook lanes

Each distinct checksum-valid ISBN family becomes one lane; ISBN-10 and ISBN-13
forms share it, and print and invalid ISBNs are never sent as ebook inputs. A
target with one complete title and author set adds one work lane. More than
eight ISBN families is `query_limit_exceeded` and sends nothing.

A work candidate is admitted only with one exact normalized title, the complete
ordered authors, one provider work identity, and no translation, adaptation or
uncertain abridgement marker. An ISBN lane skips the work fallback only when
every candidate proves the same target work. Failed lanes are unavailable, not
dissent. A creator list differing only by an omitted middle initial closes a
contradiction but never admits.

### Audiobook lanes

Audiobooks go to the Audible catalog, Audnexus, AudioSilo, Hardcover, iTunes
Search and Open Library, never to Google Books or Inventaire
([ADR-0061](../architecture/decisions/0061-audiobook-provider-posture.md)).
iTunes Search is asked only for a cover, while its `cover_enabled` is on. Its
answer never matches an audiobook and its failure never limits one, so an
audiobook only iTunes found stays Not matched.
Discovery has two phases:

1. **The item's own plan.** One lane per ASIN in the tags, associated sidecars
   or path, or a title-and-author search when there is none. An item with no
   ASIN whose previous report for the same tracks admitted an edition carries
   that ASIN as a `prior_admission` claim, which Audible looks up first
   ([ADR-0088](../architecture/decisions/0088-carried-recording-admission.md)).
   Audible alone also asks the title-and-author search, when no own-ASIN
   lookup kept a recording and the budget has room.
2. **The ASIN feed.** Only for an item with no ASIN of its own: providers
   that answered no lane are fed unnamed ASINs in order — carried, promoted
   from search by the runtime band, asserted by Audiobookshelf, Hardcover
   edition leads, the ASINs of products the search returned, then
   recording-lookup hints. A Hardcover edition lead is the ASIN of a counted
   audio edition, fed only when the editions challenge the match or no
   recording was put forward
   ([ADR-0090](../architecture/decisions/0090-hardcover-audio-edition-witness.md)).
   The fed observation replaces the first, so each provider states one.

At most four ASIN lanes run per item. Hardcover and Open Library have no ASIN
lookup and record `insufficient_input` for an ASIN-only plan.

AudioSilo runs last in each phase. When the plan has an ASIN lane and the
Audible catalog or Audnexus already admitted a recording by stated runtime
(in the feed, phase one's Audible answer counts too), AudioSilo records
`not_needed`, with its lanes `not_dispatched` and no request; a title-only
plan records `insufficient_input`. Open Library asks an audiobook
title-and-author lane one search and no narrowing retry (#1309).

An ASIN from the item's own tags, associated sidecar or path is this
recording's identifier, so its answers keep edition scope as returned. Every
fed ASIN (carried, promoted, asserted, Hardcover lead or hint) obtains evidence
but never settles identity by itself: it admits only through the runtime gate
below, and an answer naming another work keeps only its ASIN and leaves no
proposal.

A carried edition is dropped only once a lookup answered, none verified it and
none failed. A verified carried ASIN is the one proposed. The owner's current ASIN is never
withheld. Regional ASINs for one recording count once.

The audio section records up to two `discovery_titles` (folder leaf, then a
single-file title tag), dropping any equal to the title, an author, a series
name or each other. With no local ASIN, or in Audible's fallback search, the
first can drive one alternative work lane, which Audible alone asks after the
asserted lane ends `no_match`. It gives recording authority only.

### Owner links

An owner-linked work is read through the link first, on its own `link` lane ([ADR-0104](../architecture/decisions/0104-owner-identity-links.md)):
a work link by its key, an edition link as its ISBN and a recording link as
its ASIN. Edition links are re-checked against the stated format and
recording links against the variant, the narrators and a stated runtime, in
the loose band where ADR-0104 allows it, else the tight; a record that
fails is dropped. The report's `owner_link` outcome is `admitted`, `contradicted` with its reason, `unavailable`, `merged`,
`missing`, `source_disabled` or `medium_changed`.

An admitted link's record supplies the anchor, its work title and creators.
The other sources get one anchored work lane instead of the local title and
author lanes, and every title and creator comparison reads the anchor, so a
record matching only the local values is not admitted. While the link
stands with no anchor read, no work lane runs and nothing is admitted on the
local values, and any standing audiobook link replaces the carried ASIN.
Provider recovery retries a failed link lane alone and first. Evidence only
the link or its anchor admitted decides nothing automatically.

### Work search ladder

A work lane asks at most three rungs — normalized, subtitle-stripped,
punctuation-folded — and stops on `candidates`. `candidate_limit_exceeded`
triggers one narrowing retry and ends the ladder; Hardcover skips that retry
when it would send the author list it just sent. On an audiobook plan a fully
refused rung moves on, and an exhausted lane records each rung as
`exhausted_dispatch`; Open Library and iTunes ask an audiobook only the first
rung, with no narrowing retry. An ebook plan stops at the first rung with products; when
nothing is admitted, Open Library, Google Books, Inventaire and iTunes record
the rungs sent as `exhausted_dispatch`, the refused rung last. Query text is
never stored.

Every shaping family is query-only:

| Family | Rung |
| --- | --- |
| filename underscores; complete first-author filename prefix; bracketed source or retailer tag; labelled ISBN or ASIN; edition label; parenthesized series name, bare number or year; trailing series marker; order-inverted series prefix | normalized |
| `leading_sequence_token`, `right_hand_segment` (audiobook only) | normalized |
| colon or spaced-dash subtitle segment | subtitle-stripped |
| punctuation and ampersand folding | punctuation-folded |
| dotted initials folded to spaced letters (audiobook only) | none |
| `leading_number_stripped`, e.g. `12 Example Title` (Audible asserted audiobook lane only) | last |

Admission comes only from a named compound production
([ADR-0067](../architecture/decisions/0067-decoration-equivalence-and-compound-admission.md)),
never from its families alone:

| Production | Families | Admission |
| --- | --- | --- |
| `author_prefix_then_underscores` | first-author filename prefix, then underscores | admission-enabled |
| `band_parenthesized_series_name` | parenthesized series name, alone | tight band only; on an ebook, the exact series-stripped title by the same authors |
| `band_order_inverted_series_prefix` | order-inverted series prefix, alone | tight band only |
| `band_initials_fold` | dotted initials folded | tight band only |
| `band_corroborated_title_relation` | corroborated title relation, alone | tight band, plus narrator or series agreement |

An admitted production records its `production` and its `applications`
(family, field, ordinal and side) beside the dispatch lineage. Replay
recomputes admission and refuses lineage that is not a production.

### Refused work answers

A work answer that set admission refuses keeps its products whole in the
provider's `identity_refused_candidates`, for the Book matching levels alone
([ADR-0096](../architecture/decisions/0096-owner-chosen-work-identity-strictness.md)):
the union over the rungs and lanes that refused, de-duplicated in rung order,
at most five per provider. `identity_refused_truncated` counts the records
dropped, and each work lane's `identity_refused_new` names the identities it
added that no earlier lane had. Any lane that admits anything leaves both
empty; an overflowing, malformed or failed answer keeps nothing. They are
answers already received: no request is added and no cover fetched.

The records add at most 524,288 bytes to a report and never take it past its
2,097,152-byte limit. Report construction drops them first, last provider and
record first, and only then the byte-order-mark readings an audio section
keeps. One-file audiobooks shed last-read facts, sidecars' first, unrecorded,
before and after providers.
A set the closed title-and-author comparison would admit is kept only
as a count. No live reader uses them: the provider stays `no_match`, and
identifier evidence and proposals ignore them. Only the level seam and the
[level derivation](#book-matching-levels-for-other-fields) read them, and a provider whose set lost any record admits none of it. They live and are
removed with their report, superseded reports included, and never reach a
support bundle or a diagnostic. Readback refuses a record set admission would
admit and any count the lanes do not account for.

### Recording admission

The runtime corroboration gate is a tight band of 90 seconds; the loose band
is 600 seconds
([ADR-0064](../architecture/decisions/0064-audiobook-provider-evidence-vocabularies.md)).
Whole-minute provider runtimes are read as `[60m, 60m + 59]` seconds, used only
where the exact band found nothing.

- A promoted, asserted or carried candidate keeps edition-scope claims only
  when the recording's running time corroborates it; otherwise it is demoted to
  work scope. On the carried lane, a product whose narrators share nobody with
  the recording's own credits is refused. A recording or product with no
  narrator credits is never disjoint.
- Band productions admit only on an audiobook plan's asserted work lane, inside
  the tight band of a single runtime, with no language or format conflict. The
  band-first and corroborated rules below apply on Audible's asserted lane
  only. A title production needs the product's own series to state what the
  rung stripped. A local title with a variant or format term (abridged,
  dramatised, full cast and similar) never admits.
- A dramatised recording conflicts with an `unabridged` or `abridged`
  product, and the reverse.
- **Band-first:** if several products admit, one is in the tight band and the
  rest are outside the loose band, the tight one is kept unless it conflicts.
- **Corroborated:** if nothing admits on any lane, one product may admit when
  it is in the tight band, its title is related to the lane title, its narrator
  or series number agrees, and nothing contradicts it. Related means equal
  after folding, equal with the subtitle joined, one a contiguous run of the
  other, or sharing at least half their words. Among several, each must state a
  narrator and none may disagree; the closest runtime wins.
- **Chapter fallback:** when runtime is missing because a track has a
  `duration_unstated` observation, a complete local chapter table starting at
  zero can corroborate an ASIN lane. Both tables need at least five non-uniform
  chapters, each within two seconds and the total within 90 seconds.
  Conflicting runtime statements veto it.

Further audiobook records grant nothing by themselves:

- **`recording_lookup_hints`**: on Audible's asserted lane only, up to two
  title-refused products in the tight band with an ASIN no candidate holds;
  fed last. Every other lane records `[]`.
- **`recording_lookup_candidates`**: bounded candidates kept on a failed set
  for one ASIN pass. Library and Detail show them under Recording source.
- **`refused_products`**: the product a provider returned for each ASIN-only
  stub. Only the carried lane may admit one, through the corroborated rule.
- **`audio_editions`**: on Hardcover only, up to 16 audio editions of an
  admitted book that credit a narrator and state a runtime within 90 seconds
  of the file's. Each keeps only its ASIN, runtime and narrators. They are
  compared with the file, never with Audible. `hardcover_edition_witness`
  reads them as `no_edition`, `editions_disagree`, `unmatched`, `agrees` or
  `challenged`. A match is `challenged` only when every accepted recording
  states a runtime outside the tight band, after minute floors, and credits
  only other narrators. While no recording is admitted and the editions agree,
  `unconfirmed_audio_editions` names those Audible cannot confirm: an edition
  with no ASIN, or one whose every ASIN was asked of the Audible catalog,
  Audnexus or AudioSilo and found nothing, crediting no cast the file's own
  narrator tags rule out. Only their narrators may be offered, for an empty
  narrator field
  ([ADR-0090](../architecture/decisions/0090-hardcover-audio-edition-witness.md)).
  The audio-edition read states each edition's image and language. They
  feed only the square covers Hardcover offers for the audiobook, never a
  kept edition or a witness outcome.
- **`dispatch`**: each lane's `outcome` (`admitted`, `empty`, `refused`,
  `overflow`, `unavailable`, `starved`, `not_dispatched` or
  `empty_or_refused`), `rungs` walked, and on Audible's asserted lane
  `near_miss_seconds`. Ebook lanes record `null`.

Report validation re-derives all of these from the report's own claims.

### Provider limits

Each provider's lanes share one client and byte envelope, and retries, ladder
rungs and narrowing count inside its ceilings. The per-item
deadline is in [time limits](provider-recovery.md#time-limits); request pacing
and rate-limit holds are in
[the retry schedule](provider-recovery.md#retry-schedule).

| Provider | Limits |
| --- | --- |
| Audible catalog | 6 results per search; 25 when the item states one composed runtime, under a 262,144-byte bound, keeping products in the loose band or stating no runtime (more than five is `candidate_limit_exceeded`); 1 MiB aggregate |
| Google Books | requests 6 rows, keeps 5; 5 transport retries per query; 54 attempts |
| Hardcover | 27 attempts; three relationship levels; a work lane asks for 11 books, keeps at most 5 after folding, sends at most 4 title and 16 author spellings and no body over 16 KiB; on an audiobook, 2 books and 2 pages of 100 audio editions per book; on an ebook ISBN or work lane, only when the library lists languages, 2 books and 2 pages of 100 editions per book for covers |
| Inventaire | 3-row search, 2 candidates; 3 attempts per request, 27 per observation; at most 2 MiB |
| Open Library | 1 transport retry per request, 4 per observation; 49 attempts |
| iTunes Search | work lanes; on an audiobook, the asserted lane's first rung only; 5 rows; 6 distinct candidates overflow |

- **Hardcover.** An HTTP 200 with a GraphQL `errors` envelope is `unavailable`
  (`provider_declared_error`). `Genre` maps to genre; `Mood` and
  `ContentWarning` to tag. An unlabelled creator is never author evidence
  alone.
- **Hardcover work lanes.** On both media a work lane asks for books, not
  editions, by exact title and author, so a widely published book is not
  over the limit for its editions. Each rung sends the title, its capitalised,
  title-case and lower-case forms, and the stored authors followed by up to two
  inverted or initials forms of each. These spellings are query-only and never
  admit a book. A book whose `canonical_id` names another admitted book in the
  same answer is folded into it, one hop only. An ebook with no target author
  asks with one to four distinct EPUB package creators that have no role or an
  author role, and the lane records that basis. A WORK lane keeps no overflow
  witness ([ADR-0056](../architecture/decisions/0056-edition-overflow-work-witness.md)).
- **Google Books.** The work relation is `unresolved`.
  Descriptions use the inert Google Books visible-text projection. The
  optional API key appears in no report, log or artifact.
- **Open Library.** A closed allowlist of rich evidence is kept; subjects stay
  neutral, not genres.
- **AudioSilo.** A 404 is `empty_no_match`.
- **Audnexus.** A product missing from one region is diagnosed
  `region_unavailable`, not `unknown`, while the walk tries the next region.

A bad optional member is dropped and counted while valid siblings stay; bad
record shape or identity fails the whole record. One provider restating a
candidate differently is `malformed`. Diagnostics hold only category, stage,
retryability and a saturating count — never values, bodies or credentials.
Failed, throttled or deadline-stopped dispatches write value-free `provider_*`
stderr lines ([observability](observability.md)).

### Held provider answers

Every provider asks the
[provider-response store](../architecture/sqlite-topology.md#provider-response-database)
before it sends a request
([ADR-0101](../architecture/decisions/0101-reuse-stored-provider-answers.md)).
An answer held for the same request is read exactly as a live one: it counts
against the same attempt, retry and byte ceilings and passes the same decoder
and parser. Only the pacing wait and the request are skipped. The provider's
`accessed_at` is set by its first request: the fetch time of the held answer
that served it, or now when that request goes live.

- An answer is kept only when the provider's observation and every lane of it
  ended `candidates`, `no_match` or `insufficient_input`, and only a 200 body
  the session read and the adapter did not refuse. A failed, incomplete,
  malformed, oversized or limit-exceeded lane keeps nothing from that
  observation, and a request that succeeded only on a retry is not kept.
- A held answer is reused until its book is
  [searched again](#after-the-report); that search and every
  [provider recovery](provider-recovery.md) retry ask live and replace what
  is held.
- A held answer the decoder or the adapter refuses when it is reused is
  removed, and that request next goes live.
- Losing or refusing the store costs only requests: every request goes live.

### Dates, titles and creators

- Dates keep their exact lexical, precision, event and scope; precision is
  never filled in. Only `Z` or `±HH:MM` offsets become typed claims.
- A Hardcover January 1 is its year alone, kept beside the supplied date:
  Hardcover uses it for an unknown month and day. No other source's is.
- On an audiobook title-and-author lane, Hardcover's release date is the
  work's first publication (`work_first_publication`, work scope), last among
  the book's claims and offered only while no recording is admitted
  ([ADR-0061](../architecture/decisions/0061-audiobook-provider-posture.md)).
- A provider date counts for this edition only when a checksum-valid local and
  provider ISBN family match exactly. Other dates stay visible as incompatible.
- Title and creator links record one comparison method: exact; normalized
  (NFC, case, whitespace); typographic punctuation (non-breaking spaces, curly
  quotes, en and em dashes); or single-author `Family, Given` inversion.
  Diacritics are never stripped.
- A provider title or subtitle with a control or format character (such as
  U+200B) is a value-free `malformed` claim; over-long text is `oversized`.
  Safe Unicode is kept exactly and never stripped into agreement.
- Creator agreement needs the complete ordered same-role set; a producer
  suffix is ignored. Fuzzy matching, token subsets, rank and repeated queries
  never create agreement.

### Covers

The current Audiobookshelf cover is fetched first, within the item's 60-second
window. Besides it and one declared EPUB cover, cover-enabled providers add at
most eight sources, four per provider. A provider cover is admitted only for a
work or edition that provider observed; anything else is refused before
fetching. Identical bytes share storage. Raw cover URLs and private paths are
never stored. For audiobooks, each provider's cover is fetched behind its own
`cover_enabled` switch. Audible's cover is compared for an admitted recording.
With no admitted recording, a portrait or square cover bound to the witnessed
work is offered as an owner choice when the current cover is empty or under
300 pixels on its shorter edge; every other cover stays evidence. The cover
packet, and so the gallery and the owner's decision, then holds only the
current cover and those offered covers. While no recording is admitted no
cover is ranked, recommended or `selectable`, whatever its identity, so none
is automatic: cover admission and its validation both refuse such an
audiobook. The owner may still choose an offered cover; an unverified one
confirms the match. The review
API marks an offered cover from the matched book with `match_reason`
`matched_book`, computed when the consideration is read and never stored; it
changes only the wording. A work cover still pending keeps the gallery
incomplete.

An Open Library cover request follows only the fixed two-redirect route to
the Internet Archive, which serves its older covers (the boundary is in
[security](../architecture/provider-egress.md#provider-cover-admission)); an
off-route redirect is `unsafe_remote`. Every cover source carries
`final_host`: for a retrieved Open Library cover, the closed host family that
served it (`covers.openlibrary.org`, `archive.org` or `us.archive.org`),
otherwise null. An Open Library cover list ignores `-1` "no cover" markers and
takes the first id, the cover Open Library shows (#1757); any other non-id
entry, or a repeated id, makes it `rejected`.

An Audiobookshelf cover source whose bytes the decoder refused carries
`original_digest`, the SHA-256 of those bytes, and so does a `retained` source
whose kept original the decoder refused, which has no artifact (#1362); every
other source's is null. A
cover write binds the current cover's bytes: the retrieved artifact's digest,
or this one. A declared cover Audiobookshelf answers 404 for is written as
empty, and any other unread cover is not written over.

An EPUB whose cover declaration is malformed keeps an `absent` cover source.
When it declares a cover another way, `local.cover_recovery` records the
attempt as shadow evidence: `authority` is `shadow`, `fallbacks` names the
fallbacks that resolved, in the order `epub2_meta_cover_item`,
`guide_cover_reference`, `cover_image_wrapper`, and `refusal` is null when
they agree on one local image or else one closed code (for example
`cover_recovery_unresolved`, `cover_wrapper_multiple_images` or
`contradictory_cover_declaration`). It holds no reference, member name or
image, and no cover comparison, packet or decision reads it. It is null on
every other EPUB report and on audiobooks; the boundary is in
[security](../architecture/security.md#parsers-and-hostile-input).

## Book matching levels for other fields

At a wider Book matching level a review case keeps its live proposals, its
live decision set and every automatic decision exactly as at `identifier`.
Beside them, from the same stored report and with no request, a level set is
derived in which the level's admissions count as describing the work for the
title, subtitle, authors, description, genres, tags, series and cover.
Narrators, dates, publisher, identifiers, language and the explicit flag
never read the level.

Where a field is left to the owner and the level would offer other
alternatives, review shows the level's alternatives under the
live proposal, each naming the rule that admitted it
(`work_identity:<level>`). Title, subtitle and series are offered together or
not at all. A field decided automatically keeps its live proposal. Where the
level would have decided a field the live set leaves to the owner, a
would-admit note records the rule and the alternative beside the live
decision set, with the decision engine and proposal policy that wrote it; a
note from another engine is refused on readback.

A case is written with its level set, notes, offer and the level it was
reconciled at, in one transaction. Level storage is read by no automatic
decision, consent, planning or write path.

A saved level change re-derives every current case from its stored report,
with no request. Until a case is reconciled at the saved level,
owner choices on it are refused and its owner work-scope effects wait. A
choice whose field offer changed gets a valueless `matching_changed` decision,
so the field asks again. A case whose check fails stays unreconciled and is
counted on Policy; saving again, or in file mode a restart, retries it
([configuration](../reference/configuration.md#book-matching)).

## After the report

An ebook, or an audiobook whose report admitted a recording, goes on to a
[ProposalSet](proposal-set.md) and a [review case](review-case.md).

An audiobook with no admitted recording completes as `evidence_only`. It stays
browsable, and its library row links to a read-only evidence view. It is not
a failure and fails no scan. Its work is searched again seven days
after publication, or sooner when its 90-day time below comes first
([ADR-0089](../architecture/decisions/0089-unmatched-audiobook-research.md)).
If that weekly search still admits nothing, an open case is unchanged; if it
admits a recording, the case is replaced. Once its 90-day time has
passed, its search follows the rules for every other book.

Every other finished book is searched again every 90 days, at a time fixed
per book so about a ninetieth of the library comes due daily, never within
seven days of being prepared
([ADR-0102](../architecture/decisions/0102-search-every-finished-book-again.md)).
A search whose proposals equal the current ones keeps the case, its answers
and its report; one whose proposals differ is prepared again.
A search in which a provider that answered in the current report could not
answer, as [provider recovery](provider-recovery.md) counts it, replaces
neither that report nor its case, and is tried again within the week. So does
one in which a lane of such a provider could not answer and had not failed
there. A lane that had already failed there, or a provider that answered
nothing in the current report or is not in it, holds nothing back.
A search that now identifies nothing never takes a case away.
Hardcover, Open Library and Inventaire read a matched record their search
dropped on a `record` lane, kept only if it still matches exactly
([ADR-0111](../architecture/decisions/0111-look-a-matched-record-up-before-letting-it-go.md)).
A changed file or book link, a requested refresh, a library-settings reset or any other
fresh start prepares the book again and sets its next time anew. Each search's report is kept as
history, about four per book a year.

For an evidence-only item, a work match or an unavailable provider does not
mean no recording exists. Check the provider statuses and the title, author and
ASIN. If runtime disagrees, check the edition, track grouping and completeness.
Retry only when an input or provider condition has changed.

If settlement cannot commit, preparation stops; see
[Preparation stopped](observability.md#preparation-stopped).

## Replay and identity

The report ID is derived from the complete canonical document, including each
provider's `accessed_at`, captured at its first request (`null` if none was
sent), or the fetch time of a [held answer](#held-provider-answers) that
served it. Reopening returns the same bytes and contacts nothing. A new
observation creates a new immutable report even when the facts are unchanged,
unless every provider's first answer and the rest it used were held, which
yields the same report again; only the current pointer moves. Replay rechecks every invariant above from the
stored report. Reports from earlier schemas cannot be replayed; do not relabel
or rewrite them.

Policy preview replays exact-current reports without changing them; see
[automation policy](../product/automation-policy.md#policy-preview).

## Authority

The operation can read target metadata and the selected mounted media,
contact enabled referenced providers, and append neutral reports. Its
repository may create an absent database or open an exact current one after
schema, foreign-key, integrity and metadata-policy checks. It validates report
content only for an exact read or a publication.

It cannot browse inventory, review or decide claims, apply changes, write a
service or media file, run background work, retry, prune, repair, import,
downgrade or migrate state.
