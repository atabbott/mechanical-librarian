# Data privacy

Mechanical Librarian keeps the owner's library metadata and the evidence needed
to explain and recover every change. All of it is private application state
under `/data`. Reports, ProposalSets, cases, decisions and Activity events are
append-only, with no retention period, pruning, purge or selective export. A
[regeneration](../operations/upgrades.md#upgrading) keeps the owner's
decisions, every write, every "no change required" row and every value noticed
as changed in Audiobookshelf, and drops everything
else in the application database that preparation and Automatic made. Recovery
or deletion works on whole databases. Anyone who can read the volume or a
backup can read everything, including secrets in store mode. Store `/data` and
its backups as private, owner-only state with encryption at rest ([backups and
recovery](../operations/backups-and-recovery.md)).

These are removed by age, count or size:

- kept provider answers, reviewer answers and cover downloads, past each
  store's [size ceiling](#what-is-retained);
- the original an automatic cover switch replaced, once newer switches push it
  past the most recent 1,000 or past 1.5 GiB ([prior cover
  bytes](#prior-cover-bytes));
- the [restore point](../operations/upgrades.md#the-restore-point), 30 days
  after its newest copy was taken or reached the volume, whichever is later,
  or after a forward jump of the clock the container saw;
- a store moved to `/data/set-aside/`, at a start 30 days or more after the
  move or after it reached the volume, whichever is later, or after a forward
  jump of the clock the container saw;
- expired sign-in sessions, and failed sign-in attempts older than five
  minutes.

The security invariants behind these rules are in [security](security.md).
Where each store lives is in [SQLite topology](sqlite-topology.md).

## What is retained

**Reports.** Each metadata report keeps:

- the configured connection and library names and the target item ID;
- the 16 target destinations, each bounded and with its state;
- an opaque file identity and content digest, never a host path;
- bounded local claims with their provenance, including opening-matter
  excerpts of at most 280 characters;
- per provider: bounded candidate fields, opaque provider work and edition
  identities, the closed set of rich evidence kinds, lane identities and
  normalized ISBN families, and aggregate diagnostics;
- cover outcomes with opaque identities, an allow-listed edition context,
  digests, dimensions and media type;
- for an EPUB with a malformed cover declaration, the closed fallback and
  refusal codes of its shadow cover recovery, never a reference or member
  name;
- for an audiobook, each recognised sidecar's bare file name, digest and
  closed codes, and the values recorded but not believed: Libation shadow
  values and, for a sidecar that starts with a byte-order mark, what a reading
  without the mark adds. Never a path, excerpt or association text.
- for a work its owner linked to a provider record, the link facts the
  preparation used: medium, scope, provider, the stored record identity, the
  closed outcome and reason, and the anchor title and creators read from that
  record, bound by the link's digest.

Cover originals and previews are stored once per digest in the artifact store.

**Owner links.** Each link, replacement and withdrawal is an append-only row
keyed by connection, library and item ID: the scope, source and record
identity, the record's title and at most ten creators as the owner chose it,
the acting account, the time, a request digest and the link digest. A
withdrawal keeps no record value. Rows are never updated or deleted; a clean
rebuild removes them with the rest of the store
([ADR-0104](decisions/0104-owner-identity-links.md)).

**Provider answers.** `/data/private/provider-responses.sqlite` keeps each
success body a provider returned for an observation that ended clean or found
too many results, so a later preparation reuses it instead of asking again
([ADR-0101](decisions/0101-reuse-stored-provider-answers.md)). A body is kept
with a digest of its request and when it was fetched, never the request text,
a header or a credential. The bodies name the owner's books, and a request
digest can be confirmed by guessing the title it asked for, so the file is
private evidence like the reports. No report, diagnostic or support bundle
reads it, and the answers fetched longest ago are removed past 2 GiB.

**Reviewer answers.** `/data/private/reviewer-answers.sqlite` keeps each
answer the reviewer gave that passed admission, so a later preparation reuses
it instead of asking again ([ADR-0112](decisions/0112-keep-the-reviewers-answers.md)).
An answer is kept under a digest of its question, never the request text, a
header or a credential; a cover observation is kept for each picture, under
a digest of that picture and the reviewer. Description answers are rewritten descriptions of the
owner's books, so the file is private evidence like the reports. No report,
diagnostic or support bundle reads it, and the answers kept longest ago are
removed past 512 MiB.

**Cover downloads.** `/data/private/cover-downloads.sqlite` keeps the covers
sources offered for the owner's books, and those previewed in Find this book,
so a later read uses them instead of downloading again
([ADR-0113](decisions/0113-keep-downloaded-covers.md)). A cover is kept under a
digest of its address, never the address, a header or the contact email. No
report, diagnostic or support bundle reads it, and the covers kept longest ago
are removed past 8 GiB.

**Activity facts.** `/data/private/activity-facts.sqlite` keeps each event
Activity shows, rendered, with its search text, and digests of the rows it was
rendered from ([ADR-0117](decisions/0117-keep-activity-facts-in-their-own-file.md)).
It holds titles, values and descriptions from the owner's library that the
application database already holds, so it is private like the reports. It is
created owner-only, no report, diagnostic or support bundle reads it, and it
needs no backup: a restored copy is checked like any other, or discarded and
built again from the application database.

**Mount census.** `/data/private/mount-census.sqlite` keeps, for each book file
on a media mount, its path, size and modification time, the device and inode
numbers that let it know the file again, and when a walk first saw it; for each
file listed to check, the title of the item that holds it
([ADR-0121](decisions/0121-count-the-files-on-a-mount.md)). For a file whose
size another shares, it also keeps the SHA-256 of its first and last MiB, of
its whole bytes, or why it was not read; never the bytes. The digests are
compared to show copies in Duplicates and are never shown, logged or exported.
Paths name the owner's books, so the file is private like the reports. A path
leaves it only in the answer to a signed-in request: no log line, error,
diagnostic or support bundle holds one. A new walk replaces the last, and a
copy a schema change set aside is deleted at a later start once 30 days old.
The catalogue keeps the same kind of paths, as Audiobookshelf lists them.

**Derived records.** ProposalSets, review cases, policy-preview outcome sets
and preparation work rows hold only bounded values, opaque identities,
evidence references, hashed correlation groups and fixed codes already
derived from a report. They do not copy excerpts, provider evidence or cover
provenance. The `review_attention_facts` table and other derived browse facts
are recomputed from those rows and add no new personal data.

**Decisions and effects.** Owner and automatic decisions, cover
considerations and field-effect plans retain the values needed for
attribution and recovery: pre-values, desired values, owner-entered text,
consent, state, attempts and failure codes. Owner-entered names and series are
kept like owner-entered text; a clear stores no value. A work written in the last 30
days keeps its current case when nothing is left to decide, holding no more
than any case
([ADR-0105](decisions/0105-going-back-after-a-write.md)). Activity events are
append-only.

**The Library visit.** One row keeps how far Library's listing had got at the
owner's last visit and when Library was last used, as integers
([ADR-0103](decisions/0103-keep-the-library-visit-on-the-server.md)). The
time is overwritten on each use; no history is kept, logged or exported.

**Reviewer work.** A cover consideration keeps its packet, the request and
profile identities, and one locally admitted closed observation or a typed,
value-free failure. Description advice keeps each attempt and the one bounded
description the reviewer authored. The taste profile keeps each build's
state and closed failure code, the daily request count, and each admitted
profile version with its model, the counts and one digest of the inputs it
was built from, whether each rule is the model's, edited or the owner's, and
the texts the owner removed or replaced. Each taste judgement keeps its state
and closed failure code, and an admitted verdict keeps only the comparison's
own cover reference, the decision, a confidence, rule numbers and digests of
what was sent: no rule text or image.
None keeps prompts, raw model streams, reasoning or unadmitted output. A
regeneration keeps the profile, its builds and the daily request count, and
discards the judgements and verdicts with all derived state; a clean rebuild
discards everything.

**Settings and access.** In store mode the application database holds owner
settings and their secrets: the Audiobookshelf token and provider API keys.
In file mode those secrets stay in the files `config.json` names. In either
mode each reviewer key (OpenRouter, Anthropic, OpenAI) is kept write-only in
the application database, and goes only to its own engine. The
owner password is held as a verifier. The session database holds only digests
of session tokens and clients. Earlier builds kept a Codex sign-in in
`/data/reviewer`; no reviewer uses that directory now, and the owner may
delete it.

## What is never retained

No store, log, diagnostic, support bundle or API response contains:

- raw Audiobookshelf or model responses, provider responses outside the
  provider-answer store above, request URLs or bodies;
- provider cover URLs, endpoint paths or arbitrary upstream properties;
- private filesystem paths, except [as below](#paths), audio content, or EPUB
  text beyond the bounded excerpt a value was read from, which the signed-in
  evidence reads show beside that value, and the word or phrase, such as
  "Copyright", that marked a page at the back of the book as worth reading;
- an identifiers file, its paths or its rows (its preview, held in memory for
  15 minutes, keeps each row's number and reason and the work it would link;
  an import keeps its counts and the links it made);
- an inventory beyond the bounded current catalogue and the mount census;
- prior cover bytes, except in the recovery and retained directories below;
- secrets outside the settings stores above;
- the Open Library contact email anywhere except the settings and that
  provider's requests (it is also kept out of every report identity and
  fingerprint);
- reviewer job files, raw streams, reasoning or auth state, except what an
  earlier build left in `/data/reviewer`;
- a [Find this book](../product/find-this-book.md) search's text, results or
  cover previews. They are held only in server memory, for the session that
  searched, for 15 minutes, and a new search, logout or restart discards
  them. A preview is never written to disk or the artifact store; its
  download is kept in the cover-download store.

Fixed stderr lines contain no rejected value
([observability](../operations/observability.md)). Diagnostic timings are off
by default and keep only stage codes and durations.

### Paths

Two stores hold paths in the owner's library, and two signed-in responses show
them, so that the owner can move a file; no report, log, support bundle or
other response does.

- The catalogue keeps each supported item's service and mount path, its folder
  path in the library, the path and size of each book file Audiobookshelf lists
  under it, and the folders of Audiobookshelf's libraries. Duplicates names
  each copy's folder as Audiobookshelf sees it.
- The mount census keeps the path of each book file on a mount. File health
  names the folder and file of each one to check.

### Prior cover bytes

Before a cover write, the previous cover is kept in an owner-only private
recovery directory named by the plan digest. A persisted, retryable cleanup
obligation removes it on every terminal path: verified, stale, superseded or
abandoned. A cover upload reads only the digest-verified original and keeps
no copy. Those bytes and their path never appear in documents, APIs, logs,
diagnostics, fixtures, exports, support bundles or reviewer input.

When an automatic switch replaces a cover that was already there, that
original is also kept so it can be put back (#1363). The plan's recovery copy
must hash to the plan's own pre-value; it is bound to the plan in an
append-only record and then kept under its SHA-256 in an owner-only
`retained-covers` directory beside the recovery directory. A switch needs
room in the directory: fewer than 2,000 originals and under 2 GiB, counting
originals that can still be put back, writes in progress and removals that ran
out of attempts. Without room, nothing older is dropped: the switch is
suggested instead. The directory itself refuses a write past 4,000 originals
or 4 GiB, and that write stops and writes nothing. The list of automatic
switches keeps the originals of the most recent 1,000, within 1.5 GiB, newest
first. If the write ends any way other than verified, or a newer switch pushes
it past either limit, a persisted obligation removes the copy, queued in the
same transaction as that change. A removal that fails three times in a row is
tried again once a day. While a restore point is kept, it holds back only the
originals its copy can still put back, and a released original it holds takes
no room. A retained original is never
exported, logged, offered as a download or sent to a reviewer, and its path
appears nowhere. While a copy is retained, the owner sees the replaced cover's
stored preview in Covers and on the book page and can put it back, which
uploads the retained original through the guarded write; the preview is never
cached, and the retained original is never served. Report assembly stores
only the original's preview in the artifact store, so its bytes stay in the
retained directory alone and a release leaves no copy of them. A Put back that
verifies releases the copy in the same transaction.

An original the decoder refuses is kept and put back byte for byte all the
same, because retention never decodes it (#1362). It has no preview: report
assembly offers it by the digest the retained store has just verified and
stages nothing, the book page and Covers show "Image unavailable" in its
place, and Put back uploads the exact retained bytes.

## What leaves the host

The product sends no telemetry. It contacts only:

- **Audiobookshelf**, to read items and to make guarded metadata and cover
  writes;
- **metadata providers** the owner enabled, with ISBNs, ASINs, titles and
  authors as query text, plus the configured API key or Open Library contact
  email. When Audiobookshelf names no author for an ebook, its EPUB's own
  creators are sent instead. An AZW3 or MOBI file's header title and authors
  are sent too when they differ from Audiobookshelf's or it names no author.
  Hardcover also receives case forms of the title
  and inverted or initials forms of an author's name, derived only from values
  already sent. For a book it found, Hardcover also receives that book's own
  id, to list its editions' covers, and its asset host receives the cover
  image requests. Neither carries an item value. iTunes Search receives an
  audiobook's title and author once, to find its cover, and only while its
  cover switch is on. Find this book sends the title and authors, ISBN or
  ASIN the owner typed to the one source the owner picked
  ([provider egress](provider-egress.md#owner-search)). When Audible finds no
  match for an audiobook's title, or the title is only its series' name,
  Audible is sent one other title for it: its ebook's, its folder's name or its
  single audio file's own. If Audiobookshelf has no title or author for it,
  Audible is sent its ebook's. An ASIN written in a folder name is sent to
  Audible, Audnexus and AudioSilo. While a source's Cover evidence is on, its
  covers are downloaded from that source's image service: Hardcover's, Open
  Library's and the Internet Archive's, Inventaire's, Amazon's for Audible, or
  Apple's for iTunes. These requests carry no title or author. Open Library's
  carry your contact email;
- **an AI reviewer**, only if the owner selected one
  ([AI trust boundary](ai-boundary.md)). Cover review sends opaque candidate
  references, re-encoded previews, incumbent state and bounded public provider
  provenance; never a target, library, path, URL, credential, raw provider
  response or private bibliographic value. For each cover, the AI service also
  receives the ISBN, publisher, publication date, place and country, language
  and format its source gave, so it can tell which book it is. It receives a
  small copy of your current cover too. The names you give your sources in
  `config.json` are sent with cover review requests. Description advice sends
  only provider-backed description texts and the three cleanup choices. The
  taste profile sends up to 100 previews of covers the owner chose and passed over,
  as JPEGs, with each cover's size, shape, same-art group and role and the
  book's format, and the rules the owner wrote or edited and the texts the
  owner removed; never a title, author, identifier, path or provider text.
  The suggestion model receives one work's current and alternative covers as
  previews with their sizes and the book's format, and the profile version's
  rules, the owner's own included; never a title or file.
  OpenRouter cover, taste profile and
  suggestion requests ask providers to deny data collection; description requests do not. OpenAI requests ask not to be
  stored; Anthropic requests carry no retention setting. Read the engine's or
  model provider's data policy before enabling any of them.

## What surfaces show

All owner surfaces need a session and are `private, no-store`, except cover
previews in Library and in a cover comparison, other than a retained
original's. Those are `private, max-age=31536000, immutable`, so the browser
can show a viewed cover for up to a year, also after logout.

- **Library, Attention and review** show the owner's own metadata and evidence.
- **Library progress** returns counts only: works per lens in total and per
  library, with each library's name, and works needing the owner per field.
  Never a title, item, path, digest or run identifier.
- **Covers → Taste profile** shows the profile's rules, versions and build
  state, the suggestion model's state as counts and a time, and how many
  suggestions the owner confirmed. Rule text is model output or the owner's,
  shown as text only, and never reaches a log, status, diagnostic or support
  bundle.
- **Covers → To decide** shows a suggested work's strength and, in its open
  work, the texts of the rules the suggestion cites, read from the profile
  version it was made under. The verdict itself still holds no rule text.
- **Covers → Switched** shows the texts of the rules a taste switch cited, read
  from the version it was made under, and its preview shows the same for the
  switches it found. An automatic taste decision keeps only the verdict's
  identifier and the version number. Activity shows that number and no rule
  text.
- **Preparation status** shows only connection and library names, an opaque
  scan identifier, a closed state, counts and whether a request was
  coalesced: never titles, file names, queries, failure text or values.
- **Activity** returns one bounded page of ledger facts: opaque identities,
  library and destination names, state, time, a report title where one is
  retained, and the before and after values the event's own document holds.
  Opaque identities such as a cover token are described, not printed. It is
  not an export or a write surface. A corrupt stored row fails closed with a
  redacted diagnostic.
- **Write plan** (Activity's permission review) shows prepared changes before
  writes are allowed: library names, work titles and authors, field names, the
  current and new values, the reason and source names. The inline plan holds
  at most 60 rows; its file at most 20,000 rows in 16 MiB, made on request
  and never stored, logged or sent anywhere. Neither carries a work,
  item or decision identity, a path, an artifact key or a cover token: a cover
  is described in words (#1336).
- **Policy preview** samples at most 50 records, truncated at 1 MiB. Draft
  impact shows current and resulting values for at most 20 works across all
  libraries and is not persisted. A cover is described in words, with no
  reference, artifact key, digest or token. The `policy-preview` command
  prints the same private projection to stdout; keep it out of public logs
  and support artifacts.
- **Support preview and export** are capped, allow-listed and re-redacted;
  databases, environment, secrets, paths, metadata, excerpts, media, covers,
  recovery bytes and retained originals are excluded.

The process also keeps validated documents in memory to serve these reads:
report text bounded at 48 Mi characters, case, proposal and outcome text and
evaluations bounded at 8 Mi characters, browse documents and up to 16,384
cover currentness documents. They are never persisted and disappear with the
process ([ADR-0083](decisions/0083-validated-browse-document-reuse.md)).
Activity's facts are kept in their own file instead
([What is retained](#what-is-retained)).

## Contributor workbench

The repository-only [workbench](../development/contributor-workbench.md)
accepts synthetic fixtures, explicitly supplied test workspaces or an
explicitly approved private corpus, and refuses production workspaces and
targets. State is disposable by default; persistent `.workbench/` state is
ignored by version control and never ships. Results expose only status,
artifact identifiers, byte counts and digests. Public qualification evidence
is aggregate only: it names no work, value, identifier, path or per-case
result.
