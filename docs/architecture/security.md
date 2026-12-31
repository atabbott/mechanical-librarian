# Security and threat model

This is the authority for security review of any change to credentials,
egress, parsers, AI inputs, writes, backups, authentication or upgrades. It
states the invariants the code must keep; exact shapes live in the
[OpenAPI contract](../reference/review-openapi-v1.json),
[configuration reference](../reference/configuration.md) and
[ADRs](decisions/README.md).

- Media is read-only. The only writes are guarded metadata and cover updates
  through Audiobookshelf's supported API, each with a pre-read and a read-back.
- No report, proposal, model output or policy preview carries write authority.
  Only the inputs [decision and write authority](#decision-and-write-authority)
  lists do, through the guarded effect pipeline.
- Secrets are write-only at the HTTP boundary and never appear in a report,
  log, diagnostic, support bundle, URL, browser cache or model input.
- Every external input (provider response, media file, sidecar, image, model
  output, stored row) is hostile: bounded, strictly decoded and reduced to
  closed typed facts before use. Failures are value-free.
- Persisted state is accepted only in its exact current schema. Only
  `regenerate-derived` migrates: the ledger and plain derived indexes.

## Assets and actors

The assets are the owner's library metadata, the target, provider and
reviewer credentials, the owner password and sessions, and the product's
private evidence (reports, cover previews, decisions, history).

- Network visitor, untrusted: [unauthenticated reach](#unauthenticated-reach).
- Signed-in owner, full product authority:
  [requests and CSRF](#requests-and-csrf).
- Audiobookshelf (the target) and metadata providers, hostile bytes:
  [target](#target-audiobookshelf), [providers](provider-egress.md#metadata-providers).
- Mounted-media owner, hostile files and names:
  [parsers](#parsers-and-hostile-input).
- AI reviewer, untrusted output: [AI boundary](#ai-reviewer-boundary).
- Local actor with volume access, can replace files:
  [schema admission](#schema-admission).
- Dependencies, untrusted: [scanning](#automated-scanning-boundary).

Anyone who can write the state volume can replace the whole store;
the product refuses corrupt or partial state but never repairs it. Typed
in-process collaborators are trusted; interpreter-level sabotage is out of
scope.

## Authenticated web surface

The review server is the only network entry point, with no generic write
route and no target client. FastAPI keeps only request bounds,
Host and Origin checks, session and CSRF dependencies and response
translation; everything else is a named application operation behind the
owner-operation gate
([ADR-0030](decisions/0030-authenticated-review-web-boundary.md),
[ADR-0042](decisions/0042-compose-authenticated-browser-operations.md)).

### Unauthenticated reach

Without a session a client can reach only liveness, readiness and owner words,
a start's fixed page while it checks the database and that page's assets, the
login form and its assets, the workspace build's scripts, styles and fonts,
redirects to sign-in or Library, the fixed login failure envelope and, until
setup finishes, the setup page and its nonce, and, while an upgrade waits,
one fixed page naming no work or value, and a reset's
[password form](#sign-in-and-sessions).

### First-owner setup

Claiming an empty volume needs the deployment-held setup claim token, so a
visitor who reaches the port first cannot take the workspace
([ADR-0086](decisions/0086-deployment-held-setup-claim-token.md),
[first-run setup](../operations/deployment.md#first-run-setup)).

- Each unclaimed start mints a `secrets.token_urlsafe(32)` token and stores
  only its domain-separated SHA-256 digest. The token goes, without following
  links, to the owner-only `/data/private/setup-claim-token` and once to
  standard output, bypassing logging; never to a response, log, exception or
  evidence.
- A claim needs the exact Origin, the token and a nonce in a host-only cookie
  and a header (at most 100 nonces for 600 seconds, 10 per client, in
  memory).
- A wrong token is `403 claim_token` before Argon2, with no state change or
  throttle debt. An empty password or one over 1,024 code points is
  `422 invalid_request`; any other under 12 code points or over 1,024 UTF-8
  bytes is `422 invalid_password`.
- One transaction compares the token in constant time, claims ownership,
  clears the digest and stores the Argon2id verifier; a concurrent loser gets
  `409`. The token file is removed. Later steps need a session, and
  kickoff closes setup for good.

With no `config.json` or finished store, startup admits only the exact seeded
predecessor, regenerated or not, valid current incomplete setup, or a volume
whose only state is kept [provider
answers](decisions/0101-reuse-stored-provider-answers.md), [reviewer
answers](decisions/0112-keep-the-reviewers-answers.md) or [cover
downloads](decisions/0113-keep-downloaded-covers.md), in place or set aside by
a start; any other non-empty state fails closed, apart from an empty
`/data/reviewer`. Connection setup stores endpoint and key only after one
bounded `GET /api/libraries` under the [egress rules](#credentials-and-egress)
succeeds, and failures echo no key or userinfo. Mount mapping checks never read
media.

### Walking a mount

The file count ([ADR-0121](decisions/0121-count-the-files-on-a-mount.md)) opens
folders without following links and `lstat`s files. It hashes size-tied files,
read-only, within a daily budget. Names, depth and time are bounded. The
route needs a session.

### Sign-in and sessions

- The password is checked against an owner-only, no-follow Argon2id hash file
  or the settings-store verifier.
- A session is an opaque HttpOnly, SameSite=Lax cookie, Secure under
  browser HTTPS, with a fixed absolute lifetime (five minutes to 30 days,
  default 30) that activity never extends; Lax lets links from other sites
  open signed in.
- Sessions live in `private/review-sessions.sqlite`
  ([ADR-0060](decisions/0060-dedicated-review-session-database.md)): an HMAC
  lookup keyed by the exact verifier, CSRF digests, expiry, revocation and
  throttle rows. Replacing the verifier invalidates every session. Logout
  deletes the cookie only after revocation is durable.
- In store mode, Settings changes the password after checking the current
  one, which spends a sign-in attempt. One transaction stores the new verifier
  only while the stored one is the one checked. The changing browser gets a
  new session and every other session ends. File mode answers `409`.
- In either mode, Sign out other browsers deletes every other session in one
  transaction, clearing no attempts.
- A workspace page opened without a session sends the browser to sign-in with
  that page as `next`. Sign-in returns only to a workspace page on this
  origin: the server matches `next` against the workspace routes and a
  URL-safe query, and the page checks the origin again before it navigates.
  Anything else, `//` and backslashes included, returns to Library.

Sign-in allows five attempts per client in any five minutes, under a global
ceiling of 100; a refusal is `429 throttled`, or `429 throttled_all` when
only the ceiling refused a client under its own five (#2616). A granted
session clears only its own client's attempts; a password change clears every
client's. The client key is an HMAC keyed by the verifier, never a stored
address.

The client comes from the transport: an untrusted peer is its socket
address, whatever its `X-Forwarded-For` says, and a peer in
`trusted_proxy_ips` is the rightmost entry of its single `X-Forwarded-For`
line (none, several or unparsable lines share one key). An IPv6 address
counts as its /64. A trusted proxy that passes a client's header through,
rather than appending or overwriting, lets that client choose its key.

The bound holds per identity: twenty IPv4 addresses or IPv6 /64s can hold
sign-in at the global ceiling for everyone, an accepted gap that only an
allow list or owner lockout would close. Forced Argon2 work stays near one
verification every three seconds.

A waiting reset's page takes the owner password at `POST /finish-update`,
with no session or cookie, to authorize that one request
([ADR-0108](decisions/0108-ledger-and-derived-state.md#amendment-the-reset-step-is-built-before-its-first-use-2156)).
It needs the exact Host and Origin, a 4 KiB body, a per-process token and the
page's keyed digest of the ledger, and counts attempts in memory at sign-in's
limits. The reset runs only while the ledger still matches the digest.

### Requests and CSRF

- Exact Host is enforced on every request except health checks, exact Origin on
  every unsafe one. Forwarded Host or scheme is honoured only from a trusted
  proxy, not by Uvicorn.
- Every unsafe request body is bounded before routing, at 2 KiB unless its
  route needs more (`413 body_too_large`).
- Every unsafe `/api/v1` request except sign-in needs the session, the CSRF
  token and an `x-ml-build-identity` header matching the installed build.
  Setup's unsafe requests after its own sign-in need the session and the CSRF
  token.
- The build identity, a non-secret version gate, is sent only as a response
  header to session-authenticated `/api/v1` requests, never in asset
  recovery ([ADR-0091](decisions/0091-decode-browser-responses-and-report-uncertain-writes.md)).
- No `GET` or `HEAD` changes owner state; serving a page rotates only the
  session's CSRF digest. Its raw token lives only in no-store HTML and page
  memory. No forgery defence relies on SameSite.
- After a `403 csrf` the client renews the token and resends once, only a
  side-effect-free or idempotency-keyed request. A `401` goes to sign-in.
  A lost acknowledgement reloads authoritative state and never resubmits.
- `x-ml-work-class: background` on a `GET` changes only local scheduling,
  never authentication, CSRF or what a read returns.
- Names routes refuse unlisted parameters.
- `GET /api/v1/library/file-health` answers with no path or file name.

The React workspace uses no browser storage, inline script, external origin,
worker or source map. The loader verifies every asset's path, size, digest
and build identity before serving an authenticated shell. These cookies hold
only display state, no credential: `ml_theme`, `ml_review_keys`,
`ml_first_review`, `ml_covers_intro`, `ml_covers_picks`,
`ml_taste_switching_hint` and `ml_description_advice_hint`.

Description formatting never reaches the page as markup: a strict reader
rebuilds bold, italic, underline, strikethrough, paragraphs, breaks and lists
as attribute-free React elements and keeps other tags' words; anything
refused shows the description as written
([ADR-0106](decisions/0106-show-description-formatting.md)).

### Responses and caching

Every response has a restrictive same-origin CSP, frame denial,
`no-referrer` and `nosniff`, plus HSTS under browser HTTPS; the reset page
alone sets `same-origin`, so its form carries its Origin. Fonts are
vendored. Errors are fixed value-free codes.

Everything is `private, no-store` except content-hashed assets and
session-checked cover previews addressed by digest (`private,
max-age=31536000, immutable`). Logout keeps the browser cache, so a viewed
cover can show for a year. The library cover route serves only
the preview the current report binds to the item's cover, the
earlier-choice route only an asked, unwritten cover answer's, and the
History route only the cover a History entry chose or kept, each
digest-verified and never decoded.

The preparation panel's book names (at most five current and eight recent)
never enter update-stream frames, logs, audit identifiers, diagnostics,
support bundles or reviewer input. `GET /api/v1/updates` streams invalidation,
never state: each frame is a sequence, a topic and an optional case identity,
and the session is re-checked throughout. Only a request naming
`text/event-stream` starts one, so no navigation can, even over plain HTTP
without `Sec-Fetch-Site`; Setup's library discovery answers only its
page's JSON request. `after`, a non-secret position, picks exact replay or resync.

### Settings API

Settings documents are closed, private and bounded (a 256 KiB body, with
[collection limits](../reference/configuration.md#top-level-fields)). The
revision check and the settings and secret update are one transaction. A
secret is 1 to 2,048 printable non-whitespace ASCII characters with no scheme
prefix; reads show only presence and, from eight characters, the last four.
Reviewer paths are never browser fields. When `/data/config.json` exists,
covered writes are refused and the store is not read. Restore point deletes
(Settings or 30-day) remove only `regenerate-derived`'s copies and their
cover-file lists, via bound `/data`, following no link, writing no database.

New settings start a dormant successor runtime under one cutover lock. A
commit failure keeps the predecessor; a fault after commit stops the server
rather than run mismatched authority.

### Find this book

The [Find this book](../product/find-this-book.md) routes are addressed by
connection, library and item. The link view, search and preview need the
session; search, choose and withdraw are unsafe requests under every check
above, with the CSRF token checked before the body is read. Bodies are bounded
at 16 KiB for a search and 4 KiB for a withdrawal. A work that could not
finish, or whose library has no searchable source, is refused first.

A search is refused, before any request, unless its title and authors pass the
owner-entered text rule, its ISBN is a checksum-valid ISBN-10 or ISBN-13, the
latter under the 978 or 979 prefix, and its ASIN matches the ASIN grammar. One
runs at a time per session and 30 per source per sliding hour. The search
sends one request in the source's existing shape, and is refused while the
source defers or its pacer is busy ([provider
egress](provider-egress.md#owner-search)).

Search state lives in process memory only, keyed by the session token's
digest, under a 256-bit random search ID, for 15 minutes. A new search,
logout, a settings change or a restart discards it. Foreign and expired
searches get the same `search_not_found`. Results are text only. The
per-session and per-source limits survive a settings change, not a restart.

A preview is served only to the session that owns the search, only for a
position on that search's cards, and refused, as the write-plan export is,
when `Sec-Fetch-Site` is present and not `same-origin`. It is fetched and
re-encoded as [provider egress](provider-egress.md#owner-search) says, into a
bounded PNG kept with the search, served `private, no-store`, never written
to disk or the artifact store and never a cover candidate; the
[download](data-privacy.md#what-is-retained) it was made from is kept.

Choose records from the server's retained card, never from an identity the
browser sends. Choose and withdraw each need an `Idempotency-Key` of 16 to 128
printable characters. The key is read from the database first: the same
request returns the stored answer, even after the search expired, and a
different request under it is refused `idempotency_conflict`. Choose then
refuses a card that names no record, a scope the card lacks, a work
whose catalogue identity changed, and a link that changed since the search.
Withdraw is refused unless the row it names is current. A fault after the
link and the work's fresh mark commit together answers `503 unavailable`, and
the browser asks the owner to check the link before choosing again.

An [identifiers file](../reference/identifiers-file.md) is sent as its own
`text/plain` bytes and refused above 1 MiB before it is read, then
decoded as strict UTF-8 and parsed in process in linear time. Its paths are matched in memory only: no path, row or item ID is
kept, logged or answered. Import and withdraw each need an `Idempotency-Key`.
An import's links, its record and its event commit in one transaction, and
Withdraw this import changes only links still current.

### Transport

Transport modes and rules are in
[origin, TLS and proxies](../reference/configuration.md#origin-tls-and-proxies)
and [network access](../operations/deployment.md#network-access)
([ADR-0072](decisions/0072-explicit-local-transport.md)). HTTP carries
credentials, sessions and metadata in plaintext: owner-controlled
network or VPN only. There is no TLS-disable flag. Direct
TLS validates certificate and key as one identity before the database or
listener opens and limits TLS 1.2 to ECDHE AEAD ciphers. The edge admits at
most 100 connections, limits incomplete events to 16 KiB and closes a
request whose headers take over 10 seconds or whose body takes 30 more.

## Credentials and egress

Secrets are read only in infrastructure while building their named client.
Every HTTP client ignores ambient proxy settings, follows no redirect
itself, verifies certificate and host name on HTTPS, and uses an explicit timeout and
one connection. No endpoint is arbitrary.

### Target (Audiobookshelf)

The API key goes only to the configured origin, for library and item reads,
the capability probe, and the guarded write and upload. An `http://` endpoint
is plaintext, under the [transport](#transport) rule. Target TLS,
authentication, authorization and availability failures become durable
conditions with a closed code, cleared by a probe that echoes no endpoint or
transport detail: the owner's CSRF-bound check, or a backoff for availability.

### Providers and recovery

Metadata providers, provider cover admission and recovery are in
[provider egress](provider-egress.md), part of this authority: a change
there is reviewed exactly as one here.

## Parsers and hostile input

No untrusted media or image byte is parsed in the server process. Where the
kernel allows, each parser helper is [confined](parser-confinement.md) to its
handed files.

**EPUB.** A child with no credentials or persistence parses one bounded
immutable snapshot
([ADR-0011](decisions/0011-isolated-epub-inspector.md)). The parent
revalidates file content and target identity inside the publication
transaction, so a replaced file is refused. Digits inside non-ISBN schemes
and URIs never become ISBNs. A declared cover that `encryption.xml` lists is
refused `unsupported_format` before any byte is read, and no member
name reaches a report.

**AZW3 and MOBI.** The same child, limits and confinement read only the header
through the passed descriptor
([ADR-0011](decisions/0011-isolated-epub-inspector.md), Amendment 1). It reads
the 78-byte database header, the record table and record 0, never a text
record, an image or the KF8 boundary record, and it decompresses and decrypts
nothing. The type must be `BOOKMOBI`, the MOBI and EXTH markers must match,
and every offset and length is checked against the bytes read. At most: 65,535
records, a 256 KiB record 0, 512 EXTH records, 16,384 characters a value, 16
values a kind and 262,144 decoded characters a header. Text is decoded
strictly, as code page 1252 or UTF-8. An undecodable or over-long value, or
one holding a control character, is dropped whole. Decoded text past the
header's bound, or a report past the child's 1 MiB, is a resource limit. Any
malformed file is one closed refusal carrying no value. The parent digests the
file before and after the read, so a replaced file is refused.

When neither the EPUB 3 `cover-image` nor the legacy `meta name="cover"` is
valid, the child tries three cover fallbacks in a fixed order: a legacy meta
naming a non-image item, a guide `cover` reference, and `cover-image` on a
non-image item. It reads at most one wrapper page, with the opening reader's
document rules and per-resource bounds, charged to the selection totals and
the child's deadline; the page is never rendered, stored or sent. Only HTML
`img/@src` and SVG `image/@href` or `@xlink:href` count, and each must resolve
through the package's member-name normalisation to exactly one local manifest
image, one hop only. A remote, `data:` or fragment-only reference, a traversal,
a directory, a self or wrapper reference, a repeated reference attribute, a
second image, a wrapper or image the package declares encrypted, or fallbacks
that name different images is a closed refusal, never a choice. A recovery is shadow evidence only: the cover source stays
`absent`, no image byte is read, and it is neither a candidate nor
verification of the current cover. No bound is raised. Only closed fallback
and refusal codes reach the report; no reference, member name, wrapper text or
image byte reaches a log, diagnostic, status or support bundle.

**Audiobooks.** `ffprobe` runs over a passed descriptor
([ADR-0063](decisions/0063-isolated-audiobook-inspector.md)) with no inherited
`PATH`, and CPU, memory, file, output and wall-clock limits. Its output and
sidecars are read in the audio child under a closed recognition grammar, never
an XML or container parser.

- An over-long, unreadable or non-UTF-8 sidecar is dropped whole; a badly
  shaped identifier is reported as malformed, not believed. A UTF-8 sidecar
  starting with one byte-order mark is also read once without it, in the same
  child and bounds; what only that reading finds is recorded in its
  manifest entry, never as a claim, a refusal or a reason to withhold one.
  Recorded values pass the projection grammar, carry no excerpt or
  association text, and are dropped for size before they could deny an item
  or its report. UTF-16 and UTF-32 sidecars are dropped whole.
- A directory listing refuses past 1,024 entries; path evidence uses bare
  names only.
- A description over 512 characters is checked whole, then kept only as
  `oversized`; the cut text is never proposed or written.
- A multi-file item allows at most 512 files and a 600-second reading wall
  ([ADR-0066](decisions/0066-multi-file-audiobook-composition.md)). Each file
  gets its own child; one hostile file denies the whole item.
- A folder name or title tag over 255 characters, or holding a control,
  format, surrogate or bidirectional code point, is refused whole. It is only
  query text, never a claim.
- Sidecars are opened `O_NOFOLLOW` and `O_NONBLOCK`, regular files
  only, at most 8 per item and 1 MiB each, track-bound documents first.
  Audiobookshelf's own `metadata.json` and `metadata.abs` are digested and
  never handed to a child, nor is a folder-level document beside another
  item's audio or ebook file, or beside an item whose file list is unknown.
  No archive member is opened.
- The OPF reader is two linear scanners: each tag closes within 4 KiB, names
  within 64 characters, at most 64 matches, and no DTD or entity beyond the
  five XML escapes is resolved. A JSON document is parsed whole within 1 MiB;
  deep nesting or an over-long integer drops it. Every remaining pattern is
  anchored and bounded, and the child's CPU and wall limits contain it.
- A sidecar's title, creators and CUE `FILE` value are association text: each
  at most 255 characters and 16 creators, refused whole on a forbidden code
  point, used only to match the document to the item, and never a claim,
  persisted, logged or query text.
- Refusals are closed codes in the report's sidecar manifest. Media health
  shows each file's reason. No sidecar name, path or text reaches an
  operational event, diagnostic, status or support bundle. A sidecar fault
  drops that document, never the item.
- Currentness re-derives each document's kind, binding and parent-side refusal
  from the listing and the re-read target file list, so an added foreign file
  or an edited refused document makes the report stale.

**Text.** Every value entering a report passes the shared projection grammar:
forbidden code points, private paths and credentials are refused, never
repaired. Comparison never strips diacritics or uses fuzzy distance. Projection
text admits [ADR-0018](decisions/0018-closed-title-creator-comparison.md)'s
eight spelling marks; titles and names keep them as spelled, fold them in every
comparison and search, and are shown isolated. Paths, descriptions and audio
track file names refuse its direction marks, owner-typed text and provider
identities refuse every format character, and overrides, embeddings and
isolates are refused everywhere.
ADR-0096's creator predicates fold dotted initials ("R.F." and "R. F."
agree), only in a name whose dotted tokens are letters and that keeps a token
of two or more letters. Letter count and order count, no NFKC,
confusable mapping or other dot character applies, a fold that would merge two
listed creators is skipped, and the fold never removes an agreement the
unfolded comparison makes. Sidecar belonging compares creators exactly until
#1418. The fold is read only on ADR-0096's level path.
Belonging never reads the level.

Incumbent description HTML is rendered by the one provider renderer, which
drops attributes and refuses event handlers and unbalanced markup; path and
credential checks run on the rendered text, with character references
decoded once, and on the formatted copy with its tags removed. A
description's visible text, never its formatting, is compared and proposed,
and one containing `<` or `>` is never proposed. Only Mechanical Librarian's
own re-serialisation of a closed set of tags without attributes reaches a
write ([ADR-0107](decisions/0107-write-description-formatting.md)). Markup
built to hide a path is an accepted risk.

**Images.** JPEG, PNG and static WebP bytes from outside are decoded only in a
constrained child that computes the perceptual hash. The server process decodes
only previews that child made, each at most 1 MiB and first matched to its
recorded digest.

## AI reviewer boundary

A model is untrusted ([ADR-0004](decisions/0004-ai-is-untrusted.md),
[AI trust boundary](ai-boundary.md)). It never sees a target credential,
chooses inputs or changes policy; everything it reads
is evidence, never instructions. A kept answer is admitted exactly as a live
one; a cover comparison's kept and new observations, one per picture, are
admitted together as one answer
([ADR-0112](decisions/0112-keep-the-reviewers-answers.md)).

Reviewer access is separate authority
([ADR-0062](decisions/0062-owner-managed-reviewer-access.md)). Dispatch reads
the mapping revision and secret together and releases the owner-operation
gate before network work; the result write rechecks the revision, so an A-B-A
change cannot make old evidence current. The monthly limit is application
state; no amount reaches logs, health answers or support bundles
([ADR-0120](decisions/0120-limit-what-the-reviewer-spends.md)).

Owner taste rules reach the builder and the
[judge](ai-boundary.md#taste-judge) only as sealed packet data; edits are
capped at 8 KiB. A verdict marks and orders a suggestion, and the owner's
answer is the ordinary cover decision, with its own checks. Once qualified, a
verdict may choose an automatic write inside the eligible set, under its own
identity and record; the owner's choice or hold refuses it when minted and
again when written. It adds no egress or credential. Try again must name the
profile version in use.

### Reviewer egress

Each task runs on one engine, with one attempt and no fallback or retry
([ADR-0109](decisions/0109-direct-lab-reviewer-access.md)). Each engine's
key goes only to its fixed origin, in its own header:
`https://openrouter.ai`, `https://api.anthropic.com` (`x-api-key`) or
`https://api.openai.com` (bearer). No origin, proxy or key comes from the
environment. A lab request asks for strict structured output; OpenAI requests
set `store: false`. OpenRouter requests name one exact model with
`require_parameters: true`; cover, [taste
profile](ai-boundary.md#taste-profile-builder) and taste judge requests deny
data collection, and description requests set `allow_fallbacks: false`.
Upstream data practice is unverified. A reply from another model, a refusal or
a cut-off answer is unusable. Responses past an endpoint's cap are refused
`response_too_large` (`unknown_charge` for a taste completion), whatever
`Content-Length` says; OpenRouter's model
catalogue is capped per entry, not in total. One deadline spans a call's
requests; a single read can overrun it by its phase cap (30 seconds by default,
300 for a taste completion). An error body is read up to 8 KiB to recognise
known refusals, each a closed code; its wording is never kept.

### No local reviewer process

Each reviewer task calls its model from the serving process
([ADR-0109](decisions/0109-direct-lab-reviewer-access.md)); the image ships no
reviewer binary, sandbox or sign-in store. The container is non-root,
read-only, capability-free and no-new-privileges, with PID and memory ceilings,
under Docker's default seccomp profile
([deployment](../operations/deployment.md#resource-limits)).

### Cover observer

The [cover observer](ai-boundary.md#where-models-are-used) influences decisions
only as advisory evidence
([ADR-0049](decisions/0049-owner-confirmed-cover-considerations.md)). The local
parser needs exactly one observation per admitted candidate and checks every
binding. The adjudicator makes no model call and recomputes identity from the
retained report, under the Book matching level the comparison binds.

Each preview is verified against its report digest and re-encoded into a
metadata-free single-frame PNG; admission requires byte equality after
re-decoding. Before anything is sent, the observer's image bytes must match the
request packet's digests; the [taste
builder](ai-boundary.md#taste-profile-builder) and
[judge](ai-boundary.md#taste-judge) re-check their images too.

### Description advice

Description advice sends only bounded provider-backed texts and the owner's
cleanup choices, never owner decisions, titles, identifiers, paths or
credentials, and accepts one bounded description with a closed disposition
([AI trust boundary](ai-boundary.md#where-models-are-used),
[configuration](../reference/configuration.md#description-advice)). An
attempt is durable before transport; after a crash only an explicit retry
calls again. Hostile source text can steer a rewrite that Automatic, switched
on, writes unread. Automatic never writes one holding a link, an address or
an invisible character that no source description has.

## Decision and write authority

Only these project authority into the guarded effect pipeline: an
owner `accept` or `owner_entered`, an owner `keep_current` as a corrective
write back to the case target, a sealed qualified automatic decision
(`candidate`), or, with its switch on, a ready rewrite from the description
adviser the owner chose
([ADR-0115](decisions/0115-let-automatic-write-the-chosen-advisers-descriptions.md)).
Proposals, previews, other advice and policy dispositions cannot
([ADR-0037](decisions/0037-origin-neutral-guarded-field-effects.md),
[ADR-0071](decisions/0071-book-media-guarded-application.md)). Which values a
field may take, and when automation may decide, is in
[automation policy](../product/automation-policy.md).

### Owner decisions

An owner decision needs a target fingerprint, case
currentness and an idempotency key. It names a server-presented proposal or an
owner-entered value. The decision and its audit event commit atomically and
are append-only. Automation never overrides an owner decision.

Withdrawal appends a valueless row, revokes unclaimed authority in the same
transaction and never re-arms automation. A previous value offered as a
suggestion grants no authority: choosing it is an ordinary owner-entered write,
stale if the field changed. Every other decision is kept in one ledger record
of the owner's latest answer per field, covers included, which keeps Automatic
off that field of the work until Resume automatic handling completes after its
scan succeeds, or a withdrawal leaves no earlier answer
([ADR-0085](decisions/0085-owner-entered-values-withdrawal-and-reselection.md),
[ADR-0108](decisions/0108-ledger-and-derived-state.md)).

The server carries an answer to a later case or episode of the same book that
asks the same question, within a release or after a regeneration; an unwritten
cover only when a later case's first comparison offers its exact picture.
The carried row names its original and grants exactly what it granted, under
current consent and every write guard. It is the one owner decision not made by
an owner request.

Owner-entered text is refused, never rewritten, unless it is 1 to 512 code
points of NFC text with no control, path, credential or URI. No automatic path
reads an owner-entered value. Rollback and undo are unavailable; only a
subtitle, publisher, genres or narrators can be cleared
([ADR-0085](decisions/0085-owner-entered-values-withdrawal-and-reselection.md),
[ADR-0105](decisions/0105-going-back-after-a-write.md)).
An owner may choose a retained cover whose match is unconfirmed, but not
one with a positive contradiction.

A genre answer press decides each of at most 200 works in its own transaction,
rereading holds; the value leaves the offered union only beside its binding
row ([ADR-0085 Amendment
10](decisions/0085-owner-entered-values-withdrawal-and-reselection.md#amendment-10-an-answer-for-a-genre-name-applied-to-the-works-that-hold-it-2026-12-28-1347)).

Decisions bind their offer's digest. Until its case is checked at the saved
Book matching level, owner effects and automatic description, genre and
series effects wait, and new decisions refuse
(`offer_changed`). A changed offer gets a valueless `matching_changed` row; its
pending effect, a cover's too, closes stale.

The original an automatic switch replaced is a `retained` cover source, read
locally from the owner-only retained store, never in a reviewer packet,
provider request or support bundle, and never served. Only the owner can
choose it. Put back is an owner cover decision
([ADR-0049](decisions/0049-owner-confirmed-cover-considerations.md)) under
every effect guard; it is refused as stale before commit once the copy is
released, and an original changed in Audiobookshelf first ends the write stale.
An undecodable original is offered with no preview.

An owner link names the provider record that is a work's book
([ADR-0104](decisions/0104-owner-identity-links.md)). It is written only by
`record_owner_link` inside the caller's write transaction: the row is its own
audit record, append-only (update and delete abort), keyed by connection,
library and item, and sequenced so one link is current. Writing it marks the
work fresh in the same transaction. Only the owner's Choose, Withdraw, Import
and Withdraw this import write one, under the checks in [Find this
book](#find-this-book). Until a case's report has read the current link, or its
withdrawal, no write decided on the case is claimed, and every owner decision
on it, pin, unpin, withdrawal and description choice is refused `link_changed`,
checked inside the decision's own write transaction. A link grants no write
authority: it never fills an identifier field or withdraws an owner decision.
Preparation re-reads it each time and re-checks an edition or recording link
against the book's own facts; one that fails admits nothing.

### Automatic decisions

Automatic policy is decision-only
([ADR-0036](decisions/0036-qualified-decision-only-automatic-policy.md),
[ADR-0087](decisions/0087-operation-bound-qualification-authority.md)). Only
qualified field options can decide, each binding the qualification digest
that allowed it; everything else abstains to the owner. Pause and suspension
fail closed to the owner queue; only a CSRF-protected owner action lifts a
suspension.

Policy bodies are closed and capped at 16 KiB; drafts and previews activate
nothing. [Activation](../operations/review-case.md#policy-activation)
is a CSRF-protected mutation bound to the expected active policy and exact
draft, and old proposals then fail as stale.

Automation replaces a populated cover only for a fault the measured cover
rules record or on a [taste verdict](ai-boundary.md#taste-judge), under Current
covers, whose settings change stales any switch planned before it, and a
qualification of its own, never over an audiobook's confirmed cover
([ADR-0093](decisions/0093-measured-cover-rules-and-current-cover-protection.md),
[ADR-0094](decisions/0094-unconfirmed-current-covers-take-part.md)). Identity
never replaces a cover, and one whose sources name another book is held.
Unreadable means a 404 or decoder-refused bytes, never a transient read.
Replaced bytes are kept, decoded or not, or there is no switch; a 404 is
written as known-empty. Any other automatic cover write
needs a known-empty target. It replaces a populated ebook
description only through
description advice with `description_automatic_application` on and
Description set to Automatic. Evidence
never creates series, contributor, title or recording identity on its own;
conflicts go to the owner, never to a write. The explicit flag is set only by
an exact positive. A level admission under Book matching
(`review.work_identity`) fills an empty description, genre list or agreed series. Otherwise
it reaches owner review and the stored would-admit note only, and decides
nothing automatically (no other qualified option, ADR-0093 switch or fill, or
ADR-0095 automatic mode). Evidence
an owner link or its anchor admitted supports a decision as an ordinary match
does
([ADR-0104](decisions/0104-owner-identity-links.md#amendment-a-linked-record-counts-like-any-other-match-2893)):
the link steers what is read and lifts no field rule, consent or write check.

### Consent and guarded effects

Writes need the owner's library-scoped consent for the destinations Activity
shows. Activation and upgrades carry only current consent; an upgrade adds
new destinations, capability-checked at plan and claim, but never a new kind
of write, which needs its own grant before its first write. Owner grants must
match a fresh probe. A policy or consent change between the browser's
re-read and the grant goes undetected; a capability or library change is
refused.

Every claim rechecks
[backup readiness](decisions/0039-continuous-guarded-application.md#amendment-a-full-database-check-answers-for-15-minutes-2026-12-25),
capability, authority, consent, dependencies, target pre-state, pause and
optimistic state in one transaction. Failures suspend the connection or
destination
([suspended destinations](../operations/backups-and-recovery.md#suspended-destinations)),
and a probe never clears `unexpected_effect_behavior`. Read-only keys cannot
write; update-only keys cannot upload covers.

Audiobookshelf has no compare-and-set: the adapter makes one minimal request
after its final pre-read, then reads back and reconciles, so another actor's
change to the same field in that gap can be lost.

- A request with an unknown outcome is never resent. A retry passes every
  guard again; withdrawn authority or consent cancels it without a request,
  and a pre-read showing the desired value verifies without one.
- Paired title and subtitle go in one request; both must verify, and a
  partial result is reconciled, never blindly retried.
- Descriptions are compared as the text Audiobookshelf shows, so another
  actor's markup-only edit is overwritten. Read-back verifies only when the
  stored form shows the desired text; a partially dropped value is never
  resent. A keep that would restore a description and lose formatting
  outside that set, such as a link, is refused when it is recorded, and one
  recorded earlier is refused before any request; both say
  `restore_unavailable`.
- Cover upload reads only the digest-verified original. The private cover
  recovery directory must belong to the runtime user with `0700` and `0600`
  modes; a failure there stops only that cover effect.

Restart and reconciliation are in
[guarded field-effect recovery](../operations/backups-and-recovery.md#guarded-field-effect-recovery).

## Persistence and output

### What may cross the boundary

Reports, proposals and cases hold only bounded identities, digests, admitted
claims with closed provenance and comparison facts, never a credential,
private path, rejected provider value, response body or arbitrary EPUB text
([data privacy](data-privacy.md)). When Audiobookshelf names no author, an
ebook's own EPUB creators may leave the host as query text: one to four
distinct package creators with no role or an author role. So may an AZW3 or
MOBI header's title and one to four distinct authors, when they differ from
Audiobookshelf's or it names none. Every enabled ebook
provider in the [dispatch](../reference/configuration.md#dispatch) set receives
them.

### Publication

Report and pointer publication is one transaction that first rechecks target
and media currentness; reports are immutable by trigger. Proposal creation
and review admission recheck the report and pointers inside SQLite and hold
no credential or write capability. External reads stay outside write
transactions. [Preparation](../operations/review-case.md#preparation) creates
no plan or write, and no owner decision but a
[carried answer](#owner-decisions).

### Schema admission

A store fails closed before any mutation on anything
[the clean-state rule](../reference/compatibility.md#the-clean-state-rule)
does not admit. Each accepted gap below needs volume write access:

- The application database reads `ledger_meta` first. The entry point
  upgrades it as [`regenerate-derived`](#operator-and-maintainer-tools)
  does; a newer build's ledger waits, and no record or other format needs a
  clean rebuild.
- A start moves any other healthy database of another schema to
  `/data/set-aside/`; the server refuses one.
- `regenerate-derived` checks an earlier ledger's rows only on a migrated
  scratch copy, so a value only the newer format admits is accepted.
- A read-only open re-evaluates every CHECK constraint, because
  SQLite's read-only integrity check skips them. A CHECK it cannot extract
  refuses. The permission-readiness check misses a CHECK-breaking row.
- Every current row's browse, name form and attention facts are compared with
  their documents at open; any difference refuses
  ([ADR-0084](decisions/0084-persisted-attention-facts.md)). No product code
  writes with `REPLACE`, which would skip delete triggers.
- Ledger rows are checked against ledger tables, and a live write
  plan still needs its derived rows, except a subtitle companion under
  `regenerate-derived`
  ([ADR-0108](decisions/0108-ledger-and-derived-state.md)). While the derived
  rows exist, an owner decision's work, fingerprint, title, authors and target
  field must match its case, an authored description's work, title and authors
  its case, a plan's or no-change row's title, an owner row's authors and an
  automatic no-change row's kept value, its report, a cover choice's copies
  its comparison, and a policy transition's
  size and counts its items. Once a
  regeneration removes them, nothing checks a copy against its source, nor
  any case, proposal, comparison, selection or report a ledger row names; a
  description's chosen form is never checked, and an answer's episode only
  against the answer it replaced. The record of the owner's answers must equal
  its recomputation.

Database-root crash recovery is explicit, runs under an exclusive lock and
rolls back a private journal on verified copies first; unknown or malformed
state refuses.

### Read caches

In-memory caches ([sizes](data-privacy.md#what-surfaces-show)) hold only
admitted documents, never credentials, and grant no authority. Browse, detail
and worker documents are reused by exact text, row checks still run, and a
refusal is never cached
([ADR-0083](decisions/0083-validated-browse-document-reuse.md)). Activity's
owner-only facts file is checked against digests and source rows
([activity reads](sqlite-topology.md#activity-reads)); an out-of-band edit
may show briefly but feeds no write. Library, Attention and Activity each
read one snapshot and fail closed on a malformed row; consent grants and
claims reread the writable store.

### Diagnostics and support

Status and support routes need the session; export also needs CSRF and is
re-redacted and size-bounded. Secrets, target values, paths, databases,
environment, media and cover bytes never enter diagnostics. Process events on
standard error carry only allow-listed keys with closed values, never a
title, query, URL, body, exception message, credential, path or item id;
writing them never raises into the caller and nothing is persisted
([log lines](../operations/observability.md#log-lines)).

## Operator and maintainer tools

None of these has target-write, media-write or startup authority.

- [Batch manifests](../operations/ebook-evidence-batches.md) are private
  immutable files bound by content-addressed ID, holding no credential.
- Policy and shadow-decision preview is read-only; output is not approval.
- [Provider-evidence replay](../development/provider-evidence-replay.md)
  capture strips keys, authorization and contact identity and scans for
  secrets before sealed publication; replay uses placeholder credentials and
  no network.
- The qualification-state bridge (`scripts/qualification_state_bridge.py`)
  is test-state tooling with no credential, network or provider authority,
  and never writes its source.
- `regenerate-derived`
  ([ADR-0108](decisions/0108-ledger-and-derived-state.md)) alone writes the
  canonical database outside the server: each container start runs it first, and owners can run it on the stopped volume. Under the binding's lock, contacting nothing, it
  keeps a verified backup, then in one transaction updates only plain
  indexes, or replaces derived state, migrates an earlier ledger, revokes
  authority, carries consent and closes unsent writes, Resume requests and policy checks. Its report names no
  title, path, value or credential.
- [Reviewer cost measurement](../development/reviewer-cost-measurement.md)
  is read-only by default; paid runs need confirmation and a monitored
  budget, which an in-flight request may overshoot.
- The [model qualifier](../operations/model-qualifier.md) pays only after its
  preflight's confirmation code, under a cap, with the key from an owner-only
  file; its pack and request files stay with the owner, and only counts are
  shared.

## Automated scanning boundary

Dependency audits, CodeQL and what scanning does not cover are in
[automated scanning](../development/dependencies.md#automated-scanning).
