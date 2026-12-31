# Configuration reference

Settings come from one of two places, never both:

- **File mode.** When `/data/config.json` exists, it is the complete authority.
  It is one strict UTF-8 JSON document with schema version `config-v14`,
  described below.
- **Store mode.** When that file is absent, settings live in
  `/data/application.sqlite3` and the owner edits them on the Settings page.
  The deployment supplies a few [startup settings](#startup-variables), as
  environment variables in `compose.yaml` or as a bootstrap file.

The rules for choosing between them, first boot and secrets are in
[ADR-0058](../architecture/decisions/0058-settings-authority-and-first-boot.md).
How to deploy either mode is in [deployment](../operations/deployment.md).
Which document versions are accepted, and when a clean rebuild is needed, is
in [compatibility](compatibility.md).

## Store mode

`review-serve` needs its [startup settings](#startup-variables) and one
exact-current owner-settings document and owner verifier in
`/data/application.sqlite3`. An empty `/data` volume, or one holding only
[kept answers and covers](../operations/upgrades.md#keeping-earlier-answers),
starts guided setup instead, and an incomplete setup store resumes it. Any
other missing, malformed, mixed or orphaned state stops startup without
fallback, import, migration or repair.

Creating the owner password needs the one-time setup claim token, which is
runtime state, not configuration
([ADR-0086](../architecture/decisions/0086-deployment-held-setup-claim-token.md)).

Owners edit settings on `/settings` (`GET` and `PATCH /api/v1/settings`). A
stale revision is refused. A secret can be set, replaced or cleared, never read
back; reads show only an indicator such as `Configured · ····1a2b`. A saved
change applies to the next operation. If the new runtime cannot be prepared,
the saved revision and the running runtime both stay as they were.

Ports, volumes, owner-password recovery, TLS, the canonical origin, trusted
proxies and mounts are deployment settings. Settings does not change them.
After changing one in `compose.yaml`, run `docker compose up -d`, which
creates the container again; `docker compose restart` does not apply a
`compose.yaml` change. An edit to a mounted bootstrap file needs a restart.

### Startup variables

The startup settings are the address, its TLS files and trusted proxies, and
the media mounts. They come from one of two sources, never both:

- the environment variables below, set in `compose.yaml`, when no file is
  mounted at `/run/secrets/review-bootstrap.json`;
- that [bootstrap file](#bootstrap-file), when it is mounted.

| Variable | Bootstrap field | Value |
| --- | --- | --- |
| `ML_ORIGIN` | `canonical_origin` | Required. The exact address the browser uses, as [`review.canonical_origin`](#origin-tls-and-proxies) |
| `ML_TRUSTED_PROXIES` | `trusted_proxy_ips` | Up to 16 exact IP addresses, separated by commas. Blank means none |
| `ML_TLS_CERTIFICATE_FILE`, `ML_TLS_PRIVATE_KEY_FILE` | `tls_certificate_file`, `tls_private_key_file` | Optional pair of paths in the container, as in [origin, TLS and proxies](#origin-tls-and-proxies) |
| `ML_MOUNT_<NAME>` | One entry of `mounts` | One for each media folder, up to 32 |

A mount variable's value is the path Audiobookshelf reports for the folder, a
colon, then the folder's path in this container, such as
`/library/books:/media/books`. When the two are the same, write the path once.
The value is split at its last colon, and both paths start with `/`. `<NAME>`
starts with a capital letter and holds up to 64 capital letters, digits and
underscores. The mount's name is `<NAME>` in lower case: `ML_MOUNT_BOOKS` is
the mount `books`. Every mount is read-only, as in [`mounts`](#mounts).

- Names are case-exact. A name that starts with `ML_` and is not in the table
  stops startup, and so does a value that breaks its rule. The message names
  the variable and never its value. The repository's own
  [build and test names](../development/testing-strategy.md#running-the-tiers)
  are the exception, and are not read.
- An `ML_` name holds only the letters A to Z, the digits 0 to 9 and
  underscores. Any other character stops startup, and the message does not
  repeat the name.
- A name that does not start with exactly `ML_`, such as one in lower case, is
  not read.
- When the bootstrap file is mounted, any `ML_` variable beside it stops
  startup, an empty one included. So does a variable set while Mechanical
  Librarian cannot tell whether the file is mounted, such as when
  `/run/secrets` is itself a file.
- No variable holds a secret or an owner credential.
- [File mode](#file-mode) reads none of them.

### Bootstrap file

A deployment can mount `/run/secrets/review-bootstrap.json` in place of the
variables. A mount name with a hyphen, such as `audio-books`, cannot be
written as a variable, so an install that has one keeps the file. Keeping the
file under the supplied `compose.yaml` needs
[an override](../operations/deployment.md#the-bootstrap-file).

The file is a closed `review-bootstrap-v2` document
([example](../examples/review-bootstrap.json)). It holds only:

| Field | Rule |
| --- | --- |
| `schema_version` | `review-bootstrap-v2` |
| `canonical_origin` | As [`review.canonical_origin`](#review) |
| `tls_certificate_file`, `tls_private_key_file` | Optional pair, as in [`review`](#review) |
| `trusted_proxy_ips` | Up to 16, as in [`review`](#review) |
| `mounts` | Up to 32 read-only mount mappings, as in [`mounts`](#mounts) |
| `cover_reviewer_profile_file` | Optional; accepted with no effect, see [retired reviewer profile](#retired-reviewer-profile) |

It holds no owner credential.

## File mode

While `/data/config.json` exists, every covered Settings write returns
`409 settings_managed_by_file`, and the browser shows those settings
read-only. The file alone supplies the TLS identity, canonical origin and
trusted proxy IPs; neither the bootstrap file nor any `ML_` variable is read.
The file is read once at start: restart after an edit.

The document:

- must be a regular file of at most 262,144 bytes, read without following
  symlinks;
- rejects unknown fields, duplicate keys and the JSON constants `NaN` and
  `Infinity`;
- is described by the generated
  [`config.schema.json`](config.schema.json).

Regenerate the schema after changing the model:

```text
uv run --frozen python scripts/generate_configuration_schema.py
```

Names (of connections, libraries, mounts and providers) match
`^[a-z][a-z0-9_-]{0,63}$` and are unique within their list. List order carries
no priority; lists are sorted by name when loaded.

Secret and file paths are absolute (start with `/`) and at most 1,024
characters. Relative paths are refused by both the schema and the loader.

There are no provider defaults, inheritance, weights, priorities, configurable
fallback rules, environment overrides or other configuration sources.
Discovery lanes and proposal evaluation are fixed, not configurable. Proposal
creation reads only the selected connection, library and mount, never provider
settings.

## Example

A minimal valid file is [`synthetic-config.json`](../examples/synthetic-config.json).
The fuller example below has all four ebook providers, with Hardcover disabled,
and the `review` section:

```json
{
  "schema_version": "config-v14",
  "provider_recovery_generation": 1,
  "connections": [
    {
      "name": "primary",
      "adapter": "audiobookshelf",
      "endpoint": "https://library.example.invalid",
      "secret_file": "/run/secrets/audiobookshelf-token"
    }
  ],
  "libraries": [
    {
      "name": "ebooks",
      "connection": "primary",
      "library_id": "01234567-89ab-4def-8123-456789abcdef",
      "mount": "books",
      "provider_connections": ["inventaire-main", "google-books-main", "hardcover-main", "open-library-main"]
    }
  ],
  "mounts": [
    {
      "name": "books",
      "container_path": "/media/books",
      "service_path": "/library/books",
      "read_only": true
    }
  ],
  "providers": [
    {
      "name": "inventaire-main",
      "adapter": "inventaire",
      "enabled": true,
      "cover_enabled": true,
      "secret_file": null,
      "contact_email": null
    },
    {
      "name": "google-books-main",
      "adapter": "google_books",
      "enabled": true,
      "cover_enabled": false,
      "secret_file": null
    },
    {
      "name": "hardcover-main",
      "adapter": "hardcover",
      "enabled": false,
      "cover_enabled": false,
      "secret_file": null
    },
    {
      "name": "open-library-main",
      "adapter": "open_library",
      "enabled": true,
      "cover_enabled": true,
      "secret_file": null,
      "contact_email": "operator@example.invalid"
    }
  ],
  "review": {
    "canonical_origin": "https://review.example.invalid",
    "owner_password_hash_file": "/run/secrets/review-owner.argon2",
    "tls_certificate_file": "/run/secrets/review-tls.crt",
    "tls_private_key_file": "/run/secrets/review-tls.key"
  }
}
```

## Top-level fields

| Field | Required | Rule |
| --- | --- | --- |
| `schema_version` | Yes | Exactly `config-v14` |
| `provider_recovery_generation` | Yes | Integer, at least 1 |
| `connections` | Yes | 1–32 Audiobookshelf connections |
| `libraries` | Yes | 1–128 libraries |
| `mounts` | Yes | 0–32 read-only mounts |
| `providers` | Yes | 0–32 metadata providers |
| `limits` | No | Resource limits; every field has a default |
| `review` | No | Required by `review-serve`; ignored by report-only commands |

### Provider recovery generation

`provider_recovery_generation` wakes provider recovery by hand.
After fixing a provider credential, authorisation or configuration problem:

- in store mode, press **Retry now** in the popover of the status icon in the
  workspace header, or, when a source needs you, in the notice on Library or
  Settings. It is there only while source lookups wait, and raises the
  generation by exactly one (Settings shows no number to edit);
- in file mode, raise it by one in the file and restart.

The service does not watch files, derive hashes or accept environment
overrides for it. See [provider recovery](../operations/provider-recovery.md).

## connections

Each entry is one Audiobookshelf server.

| Field | Rule |
| --- | --- |
| `name` | Name |
| `adapter` | Exactly `audiobookshelf` |
| `endpoint` | 1–2,048 characters, with an explicit `http://` or `https://` scheme |
| `secret_file` | Absolute path to the API token |
| `browser_address` | Optional. Where your browser opens this server: like `endpoint`, with no user name, password, `?` or `#` |

With `browser_address` set, each work links to its own page there. The service
never calls that address.

`endpoint` may be a service name or LAN address. HTTPS always verifies the
certificate and host name. The token is sent only to the configured origin
and supported routes. Redirects and ambient proxies are disabled. Provider and
reviewer traffic keep their own HTTPS requirement.

Loading the file checks only the length of `endpoint`. An `endpoint` that is
not an HTTP or HTTPS origin, or that carries a user name, password, path other
than `/`, query or fragment, is refused when the connection is first used.

## mounts

Each entry maps a path Audiobookshelf reports to the path the container sees.

| Field | Rule |
| --- | --- |
| `name` | Name |
| `container_path` | Absolute path inside this container |
| `service_path` | Absolute path as Audiobookshelf reports it |
| `read_only` | Exactly `true` |

## libraries

| Field | Required | Rule |
| --- | --- | --- |
| `name` | Yes | Name |
| `connection` | Yes | Name of one entry in `connections` |
| `library_id` | Yes | Audiobookshelf library ID, 1–128 characters |
| `mount` | Yes | Name of one entry in `mounts`, or `null` |
| `provider_connections` | Yes | Up to 32 provider names, no duplicates |
| `languages` | No | Up to 8 language tags; default `[]` |
| `policy_override` | No | Sparse policy changes; default `null` |

A library lists its providers explicitly. Adding or enabling a provider does
nothing until a library references it. Several libraries may reference the
same provider.

### Mounts and media

An ebook needs the library to name a read-only mount.

An audiobook is prepared only when its library names a mount too, and only
with 1 to 512 audio files, not counting those Audiobookshelf excludes. Reading
audio evidence needs `ffprobe`, which the shipped image includes. The full
admission rules are in [metadata report](../operations/metadata-report.md).

### languages

An ordered list of the languages the library holds, the first preferred, for
example `["de", "en"]`. Each entry is a lowercase ISO 639 tag with an optional
script and region, such as `en`, `deu` or `zh-Hant`. No two entries may name the
same language and script. `und`, `mul`, `mis` and `zxx` are refused.

A store-managed library declares its languages on Settings, under Libraries;
there the picker offers ISO 639 languages without a script or region. It is a
matching prior, never written into an item. Audiobook matching
([ADR-0064](../architecture/decisions/0064-audiobook-provider-evidence-vocabularies.md))
and Hardcover edition covers read it:

- Audible marketplaces are reordered by language, first language first. None
  is added or removed. English keeps the default order.
- A recording that states no language must be in one of the listed
  languages: an edition in any other language is not matched as its
  recording. A language the recording states itself always wins.
- Hardcover offers an edition's cover only when the edition states one of the
  listed languages. A library with no languages gets no edition covers, and
  neither does a Hardcover connection whose covers are off.

Changing the list prepares the library's items again.

### policy_override

The built-in metadata policy needs no configuration. A library may declare a
sparse, read-only override with only the `options` and `destinations` it
changes, each a map keyed by policy category.

| Category | Options (default first) |
| --- | --- |
| `title_layout` | `title_and_subtitle`, `preserve` |
| `date_precision` | `year`, `full_date` |
| `language_rendering` | `display_name` |
| `contributor_names` | `canonical`, `preserve` |
| `publisher_preference` | `publisher`, `imprint` |
| `subtitle` | `fill_empty`, `corroborated_split`, `replace_descriptive` |
| `series` | `primary_narrative`, `source_order`, `all_qualified`, `add_qualified`, `replace_qualified` |
| `genres` | `fill_empty`, `add`, `replace` |
| `tags` | `off`, `fill_empty`, `add`, `replace` |
| `description_fill` | `safe_plain_text`, `google_visible_text`, `replace_safe_plain_text` |
| `isbn_form` | `preserve_exact`, `prefer_isbn13` |
| `cover_order` | `fixed_source_order` |
| `asin` | `preserve_exact`, `ebook_manifestation` |
| `explicit` | `unsupported`, `adult_product` |

All three `genres` options read genres through the library's
[genre list](../product/genres.md). `fill_empty` (Fill only) fills empty
genres. `add` (Tidy and add) renames genres through the list, removes the names
it leaves out and adds the sources' genres when a source gives any. `replace`
(Replace) puts the sources' genres in place
([Genres and tags](../product/automation-policy.md#genres-and-tags)).

A destination is one of `ask`, `ignore`, `automatic` or `unsupported`. The
built-in destination of `explicit` is `unsupported`.

- An unknown category, option or destination fails loading.
- `automatic` grants decision-only authority after the owner confirms an exact
  Preview. Activation, not loading, checks that each category and option pair
  on `automatic` is qualified: while any library has an unqualified pair on
  `automatic`, the whole activation is refused.
- Activation stores each library's resolved override with the new generation.
  Later edits to the file need another activation.

What each option does, and which are qualified for Automatic, is in
[automation policy](../product/automation-policy.md). Two contracts matter when
choosing an option:

- `add` and `add_qualified` keep the current values in their order and append
  supported values that are absent.
- `corroborated_split` acts only when the current title is exactly an admitted
  title and subtitle joined by `: `, ` — `, ` – ` or ` - `. It never splits on
  other punctuation.

To see the effect of a policy without changing anything:

```text
mechanical-librarian policy-preview --config CONFIG --database DATABASE --profile PROFILE
```

It reads an existing database and prints the same preview as the API,
changing nothing. Its output contains private metadata values; protect it like
the database.

## providers

Every provider has a `name`, an `adapter`, an explicit `enabled`, a
`cover_enabled`, a `secret_file` and, where allowed, a `contact_email`.

A disabled provider must set `cover_enabled` to `false` and both
`secret_file` and `contact_email` to `null`.

### Ebook providers

| Adapter | `secret_file` when enabled | `contact_email` when enabled | `cover_enabled` |
| --- | --- | --- | --- |
| `inventaire` | `null` | `null` | Optional, default `true` |
| `google_books` | `null` or absolute path to an API key | `null` | Must be `false` |
| `hardcover` | Absolute path, required | `null` | Required |
| `open_library` | `null` | Required email address, 3–254 characters | Required |

- Guided setup ticks the sources that suit the chosen libraries: the
  audiobook sources for an audiobooks-only library, and every source for any
  other book library.
- Guided setup and Settings ask for a Google Books API key while Google Books
  is on, as they do for Hardcover. In file mode, `google_books` with
  `secret_file: null` still works and uses credential-free access.
- A Hardcover secret file holds the bare token, without a `Bearer` scheme.
- `contact_email` only identifies Open Library HTTP requests. It never
  appears in reports, logs or stored artifacts, and changing it does not
  supersede reports.

### Audiobook-catalogue providers

All four are keyless
([ADR-0061](../architecture/decisions/0061-audiobook-provider-posture.md)):
`secret_file` and `contact_email` are always `null`, and no optional key
exists. What each one contacts is in
[security](../architecture/security.md).

| Adapter | Role | `cover_enabled` |
| --- | --- | --- |
| `audible_catalog` | Primary discovery and enrichment | Optional, default `true` |
| `audnexus` | Per-ASIN enrichment, including chapters | Must be `false` |
| `audiosilo` | Community corroboration and degraded mode | Must be `false` |
| `itunes_search` | Searches audiobook listings to corroborate ebooks, and supplies audiobook covers | Optional, default `true` |

An enabled `audible_catalog` also takes `marketplaces`: the ordered,
non-empty, duplicate-free list of Audible marketplaces an ASIN is resolved
in, drawn from `us`, `uk`, `de`, `fr`, `au`, `in`, `ca`, `jp`, `it` and `es`.
It defaults to all ten in that order. No other adapter, and no disabled
Audible provider, accepts it. Settings shows the order and cannot change it.

### Dispatch

An ebook is sent only to referenced providers in the ebook set:
`google_books`, `hardcover`, `inventaire`, `itunes_search` and
`open_library`. Audible, Audnexus and AudioSilo receive no ebook requests.

An audiobook is sent only to referenced providers in the audiobook set:
`audible_catalog`, `audnexus`, `audiosilo`, `hardcover`, `itunes_search` and
`open_library`. A library's references narrow that set and never widen it.
iTunes gets one title-and-author search per audiobook and supplies only its
cover. That search is sent only while its `cover_enabled` is on. Google Books
and Inventaire receive no audiobook requests.

### Covers

`cover_enabled` makes a provider a cover source. A report admits at most four
provider cover sources per named connection, eight for Hardcover, and twelve in
all. Extra sources are recorded as truncated. Hardcover covers come only from
`assets.hardcover.app`. A Hardcover edition's cover is fetched only when the
edition states one of the library's languages and at least 300 px on its short
side. An ebook takes a portrait edition cover and an audiobook a square one.

Settings shows a **Cover evidence** switch for every source that can supply a
cover: `audible_catalog` (its art becomes an audiobook cover source),
`itunes_search` (a matching audiobook listing's art is offered as a cover for
ebooks and audiobooks), `hardcover`, `open_library` and `inventaire`. Guided
setup saves it on for each of these sources it turns on, and adding one or
switching one on in Settings turns its switch on. You can turn it off. While the
source is off, the switch is off and cannot be changed. Saved values are shown
as they are: covers saved off stay off until you switch them on, or turn the
source off and on again.

The screens show one fixed display name per adapter. Under Metadata sources,
Settings also shows the instance `name` beside it.

## limits

Fixed resource limits, not behaviour or ranking policy.

| Field | Range | Default | Meaning |
| --- | --- | --- | --- |
| `target_response_bytes` | 1,024–4,194,304 | 1,048,576 | One Audiobookshelf response |
| `provider_response_bytes` | 1,024–262,144 | 65,536 | One provider response |
| `source_archive_bytes` | 1,024–268,435,456 | 268,435,456 | One EPUB archive |
| `audio_source_bytes` | 1,024–17,179,869,184 | 8,589,934,592 | Each audio file of an item |
| `timeout_seconds` | 1–60 | 30 | One request |

- An Audible audiobook search with a known runtime reads its single
  25-result page under a fixed 262,144-byte limit. Audible's aggregate limit
  is a fixed 1 MiB.
- `audio_source_bytes` applies to each file, so a multi-file item may total
  this limit times its file count.
- During preparation each provider gets a 20-second share of the item's
  60-second window, so `timeout_seconds` above 20 binds provider requests
  only in recovery. Audiobookshelf requests use the full value.

## review

`review-serve` requires this section and explicit `--catalogue` and
`--artifacts` paths. Neither path comes from configuration or the
environment.

| Field | Range | Default |
| --- | --- | --- |
| `canonical_origin` | 8–512 characters | Required |
| `owner_password_hash_file` | Absolute path | Required |
| `tls_certificate_file` | Absolute path or `null` | `null` |
| `tls_private_key_file` | Absolute path or `null` | `null` |
| `trusted_proxy_ips` | 0–16 IP addresses | `[]` |
| `session_lifetime_seconds` | 300–2,592,000 | 2,592,000 (30 days) |
| `library_polling_interval_seconds` | 60–86,400 | 300 |
| `graceful_shutdown_seconds` | 1–300 | 30 |
| `diagnostic_timings_enabled` | Boolean | `false` |
| `cover_reviewer_profile_file` | Absolute path or `null` | `null` |
| `cover_avoid_promotional_text` | Boolean | `false` |
| `cover_avoid_tie_in_branding` | Boolean | `false` |
| `cover_prefer_minimal_composition` | Boolean | `false` |
| `cover_current_protection` | `protected`, `unprotected` or `proposals_only` | `protected` |
| `cover_prefer_edition` | Boolean | `false` |
| `cover_taste_switching` | `suggest_only` or `automatic` | `suggest_only` |
| `description_remove_marketing` | Boolean | `true` |
| `description_remove_sales_boasts` | Boolean | `true` |
| `description_remove_praise` | Boolean | `true` |
| `description_automatic_application` | Boolean | `false` |
| `cover_taste_build_daily_requests` | 1–100 | 8 |
| `cover_taste_judge_daily_requests` | 1–50,000 | 5,000 |
| `cover_observation_daily_requests` | 1–50,000 | 5,000 |
| `description_rewrite_daily_requests` | 1–50,000 | 5,000 |
| `work_identity` | `identifier`, `title_and_creator_exact` or `title_and_creator` | `title_and_creator` |

No password, private-key contents, raw session token or CSRF token is stored
in configuration or the application database.

### Origin, TLS and proxies

`canonical_origin` is one exact `http://` or `https://` browser origin. Its
scheme is authoritative; there is no transport override.

| Origin | TLS paths | Listener |
| --- | --- | --- |
| HTTP | Both `null` | HTTP |
| HTTPS | Both set | Direct TLS |
| HTTPS | Both `null`, at least one trusted proxy IP | HTTP behind the trusted TLS proxy |

- The TLS certificate and key are a pair of owner-controlled regular files,
  opened without following symlinks and checked before the database opens.
  The key must be owner-only and an unencrypted PKCS#8, RSA or EC PEM;
  encrypted keys are refused.
- `owner_password_hash_file` is an owner-only regular file, opened without
  following symlinks, holding one Argon2id PHC string.

Forwarded headers are honoured only when the direct peer is one of
`trusted_proxy_ips`. That peer must send exactly one `X-Forwarded-Host` and one
`X-Forwarded-Proto`, and together they must equal the canonical origin.
Duplicate or partial headers, chains, `Forwarded`, and forwarding headers
from any other peer are refused. What the proxy must do with `X-Forwarded-For`
for per-client sign-in throttling is in
[deployment](../operations/deployment.md) and
[security](../architecture/security.md).

The session cookie is HttpOnly and SameSite Lax, so a workspace link opened
from another site arrives signed in. The `Secure` flag and HSTS follow the
canonical scheme, including on setup and error responses.

### Sessions, polling and shutdown

- `session_lifetime_seconds` is an absolute limit on an owner session.
  Activity does not extend it.
- `library_polling_interval_seconds` sets only how often configured libraries
  are reconciled. Concurrency, provider pacing and retry bounds are not
  configurable.
- On shutdown the server stops admitting work, then waits up to
  `graceful_shutdown_seconds` for review preparation and field-effect
  workers. A worker still running at the deadline causes a typed shutdown
  failure before the repository closes. Its last durable checkpoint is
  recovered on restart.

### Diagnostic timings

When `diagnostic_timings_enabled` is `true`, the container keeps the newest
256 stage-duration and wait-class records in its private data area. They hold
no work values and are advisory, not an audit record. The stages are listed in
[observability](../operations/observability.md#diagnostic-timings).

### Retired reviewer profile

`cover_reviewer_profile_file` named the profile of the contained Codex
reviewer that earlier builds ran. Codex is gone, so the field is still
accepted, in the bootstrap file and in `review`, but has no effect: nothing
reads the path. No variable sets it. You may delete the field and the file it names, and the
`/data/reviewer` directory those builds used; no reviewer uses it now.

### Reviewer access

Which reviewer serves each task is application state (`reviewer-access-v7`),
not configuration. Cover review, description advice, the taste profile
and its suggestion model each select one engine or none: an OpenRouter model,
or an Anthropic or OpenAI model family. Each engine has one write-only key,
shared by its tasks and never returned; saving a lab task checks its key by
looking up the family's model, and clearing a key turns off every task on that
engine. A task an earlier build gave to Codex reads as none until another
engine is chosen for it.

A lab family is Claude Haiku, Sonnet or Opus, or GPT Luna, Terra or Sol. Each
release pins every family's exact model ID, prices and effort; the request
names that model, and provenance records it. An OpenRouter model is accepted
only if it supports structured outputs, returns text and takes the task's
input: images for cover review, the taste profile and its suggestion model,
text for description advice.
A description model on OpenRouter also needs prompt and completion prices.
Pricing is described in
[ADR-0062](../architecture/decisions/0062-owner-managed-reviewer-access.md).

The monthly limit is application state too, in whole US dollars from 1 to
10,000 or none, set only in Settings → Reviewer and never in the bootstrap
file or `review`. It survives restarts and upgrades. The estimate beside a model
comes from what its settled questions cost, or from the release's measured
figure until 20 have settled
([ADR-0120](../architecture/decisions/0120-limit-what-the-reviewer-spends.md)).

### Cover advice

The two `cover_avoid_*` booleans and `cover_prefer_minimal_composition` are the
advisory cover policy. During preparation the selected reviewer makes one
bounded comparison before the case is shown; if none is ready or it fails, the
case shows the manual comparison. Advice never selects or writes a cover.

`cover_observation_daily_requests` is how many cover comparisons Mechanical
Librarian sends in one UTC day, whatever the engine. Every request counts: a
first question, a retry, Retry cover review, Scan now and a paused service's
check. A comparison sends only the pictures the reviewer has not described
before, and counts once however many it holds. One whose pictures were all
described before sends nothing and is not counted. At the limit nothing more is sent until the next UTC midnight: each
case left out shows the manual comparison, and its comparison is asked once
more after midnight. Settings → Reviewer shows the limit read-only; in store
mode it is 5,000.

Changing one of these booleans stales any planned cover change before it
writes, and a store-mode save requests a scan, unless preparation is paused,
that compares each prepared cover again. A cover the owner chose that is not
yet written is kept only where the new comparison offers the same picture and
Audiobookshelf still has the cover it was chosen over; otherwise the cover is
asked again. An automatic cover change whose write has not started is
withdrawn, and the new comparison decides again.

### Taste profile

`cover_taste_build_daily_requests` is how many taste profile requests
Mechanical Librarian sends in one UTC day to the selected engine. Every
request counts: scheduled builds, failed builds and the owner's Try again.
When the limit is reached, or the engine does not confirm what
a request cost, no build starts until the next UTC day. At most 4 builds are scheduled a day whatever the
limit. Settings → Reviewer shows the limit read-only; in store mode it is 8.

A first build needs a taste profile model and 25 recorded cover choices;
later builds need 10 more. One build sends up to 50 choices and 100 cover
images, within 24 MB. What is sent is in
[AI boundary](../architecture/ai-boundary.md#where-models-are-used).

`cover_taste_judge_daily_requests` is how many requests the suggestion model
may be sent in one UTC day, one per work it compares with the profile, with
the same counting and stops; its answers are suggestions in To decide (#1372).
A new taste profile's check takes up to 12 of them; below 8 no profile can be
checked, so none is asked for (#1418).
Settings → Reviewer shows the limit read-only; in store mode it is 5,000.
A suggestion kept from before an upgrade is used without a request and is
not counted.

### Current covers

`cover_current_protection` says when the measured cover rules may replace a
current cover
([ADR-0093](../architecture/decisions/0093-measured-cover-rules-and-current-cover-protection.md)):
`protected` replaces only a cover with a fault, `unprotected` also replaces a
cover when another is preferred, and `proposals_only` replaces nothing and
suggests instead. `cover_prefer_edition` prefers a cover from the book's own
edition over a cover of the work. In store mode both live in
the owner settings' `cover_preferences`, and Policy → Curation saves them with
their own button; in file mode they are read-only there. Changing either stales
any planned automatic cover change before it writes, and a store-mode save
requests a scan that compares each prepared cover again under the new policy.
Under `protected` and `unprotected`, a replacement over an audiobook's
confirmed cover is only suggested (#1418).

`cover_taste_switching` says whether the taste profile may switch covers
automatically: `suggest_only` keeps every switch it suggests a suggestion, and
`automatic` lets it switch a cover, except the two kinds
[Automatic switching](../product/cover-taste-profile.md#automatic-switching)
names. Under `automatic`, `protected` lets it cure only a fault the measured
rules found, and `unprotected` also lets it switch a cover with no fault. In store mode it
is the owner settings' `cover_preferences.taste_switching`. It is not part of
the cover policy, so changing it prepares nothing again; going back to
`suggest_only` withdraws every taste switch not yet written.

An automatic replacement keeps the replaced original so it can be put back.
A replacement needs room in the store: fewer than 2,000 originals and under
2 GiB, counting originals that can still be put back, writes in progress and
removals that ran out of attempts. Without room it is suggested instead. See
[data privacy](../architecture/data-privacy.md) for how long an original is
kept.

### Description advice

`description_remove_marketing`, `description_remove_sales_boasts` and
`description_remove_praise` remove marketing material, sales figures and
bestseller boasts, and pull quotes and author praise. In store mode these and
`automatic_application` live in the owner settings' `description_advice` without
the `description_` prefix, and Policy → Curation saves them separately from the
policy draft.

A request carries 1–256 provider-backed alternatives of at most 16,384
characters each, within the 1 MiB request limit. A larger request is refused,
not truncated. What is and is not sent is in
[AI boundary](../architecture/ai-boundary.md). Every result is recorded as
`authored_content` and `advised`.

`description_rewrite_daily_requests` limits description requests the same way
as cover comparisons, with the same counting. At the limit each book is
prepared without a suggestion, and each description left out is asked for
again after the next UTC midnight. Settings → Reviewer shows the limit
read-only; in store mode it is 5,000.

The adviser is asked for plain text, in paragraphs with a blank line between
them when the text is long, and those breaks are shown and written.

With `description_automatic_application` off, ordinary description fill
still applies, and a book's description choices say, beside a ready result,
that Automatic can apply it and link to the setting. Hide takes that line away
in that browser. With it on, and Description set to Automatic in the policy
for the book's library, a current `ready` result that passes the
description floor is admitted through the normal policy and write rules on a
field that offers the owner a choice, and may replace a populated description.
The floor is valid plain text with at least one visible character and no
markup or visible cut-off. It is not a placeholder and not mostly quoted
praise. Every web address, email address, Markdown link and invisible
character in it, such as `example.com` or a zero-width space, also appears in
one of the source descriptions the adviser was given. The owner can still
choose a result below it. A field whose sources all repeat
the current description offers the result and Keep current while the result
is shown, as an optional choice that is not in Attention. Automatic may write
the result there too, under the same rules as any other field (#1905).

Any description adviser the owner chose may write
([ADR-0115](../architecture/decisions/0115-let-automatic-write-the-chosen-advisers-descriptions.md)).
Nothing else checks a result against its sources, so an owner who finds the
descriptions wrong or poor chooses another model. The work's page can put a
replaced description back only until a later scan opens a new case for the work.

- An owner's final choice wins, and in-flight effects are not raced.
- Identical text records no change and sends no PATCH or Attention item.
- Free replacement text is not accepted. Keep current reverses a choice.
  Once the result is written, Before your change writes back the description
  it replaced.
- A request made while preparation is paused starts when preparation
  resumes. Work accepted before the pause completes normally.

A result the owner chose and that is not yet written stays chosen through a
reviewer save that leaves the description adviser as it was, and through a
change of `automatic_application`. Changing a cleanup option or the adviser
asks the choice again in Attention, and the work's page still shows it as the
earlier choice.

### Book matching

`work_identity` sets which source records count as the same book when you
review ([ADR-0096](../architecture/decisions/0096-owner-chosen-work-identity-strictness.md)).
Edition details, such as ISBN, publisher and narrators, always need a
confirmed match.

| Value | Policy label | A record counts when |
| --- | --- | --- |
| `identifier` | Confirmed matches only | An identifier or a retained recording admission confirms it, as before |
| `title_and_creator_exact` | Same title and every author | Its title and its whole author set agree with the book's |
| `title_and_creator` | Same title and any author | Its title agrees and one author list includes the other |

A record that lists only some of the book's authors counts. So does one that
lists all of them and others. One that leaves out one of the book's authors and
names another does not.

At either wider value a cover from such a record is labelled "Same title and
author". A title, subtitle, authors, description, genres, tags or series field
that needs you also offers values from such records, including records a title
and author search found but did not match, with the source line "same title
and author". A field decided automatically keeps its live offer. The owner may
choose in one tap. Automatic chooses from such records only to fill an empty
description, genre list or [agreed series](../product/automation-policy.md#series),
and nothing else, because the rest did not pass #1418's check. An author
whose dotted initials are written differently ("R.F." for "R. F.") is not a
contradiction at a wider value. The default is `title_and_creator`.

In store mode the value lives in the owner settings' `matching.work_identity`,
and Policy → Curation saves it on its own, apart from the policy draft. A
save writes no Activity row. It re-checks every work with a review case under the
new value: its cover comparison, what each field offers and which empty
descriptions, genres and series are filled. A finished work with no review case
is proposed again when such a field is empty and Automatic may fill it. Until a work is checked, its review says it is
being checked, new choices on it are refused, a change you chose shows "Waiting
for check" in Activity, and its automatic description, genre and series changes wait. A
choice whose field now offers something else no longer counts: the field asks
again, and its pending change, like a pending cover change chosen under the old value,
closes stale. A choice sent after its field's offer changed is not recorded;
the field asks you to choose again. Policy says how many works could not be
checked; saving again retries.
In file mode `review.work_identity` is read only in the browser, the check
runs when the service starts, and a restart retries.
