# Compatibility

This page lists what this release supports and the exact versions it
accepts. Support terms are in [SUPPORT.md](../../SUPPORT.md).

## The clean-state rule

Every database, report, configuration and internal document accepts only two
states: absent, or its exact current version. The exceptions are the ledger,
which `regenerate-derived` converts from an earlier format, and derived state
and the plain indexes on derived tables, which it rebuilds or updates in
place; the container runs it when it starts. This build has no other
migration, import, conversion, adoption or downgrade.

The application database has two parts. The **ledger** holds the owner's
answers, settings, consents, cover choices, write plans and their history.
**Derived state** is everything preparation rebuilds from the library, its
providers and the ledger. A build that changes only derived state is marked
**Derived regeneration required**: the container runs `regenerate-derived`
when it starts, before the server, which keeps the ledger and drops derived
state for preparation to rebuild. A build that changes only plain indexes on
derived tables (not unique, keyed by stored columns, with at most a simple
condition) is marked **Index update**: the container updates them in place
when it starts and keeps every row, as the command does. A build that
changes the ledger is marked
**Ledger migration**, and the container converts it when it starts, in the
same run. A
ledger migration that cannot keep some records names what it resets, and the
container resets them only after the owner password is entered on its waiting
page; settings, write permissions, API keys, the owner password and write
history are always kept. A ledger change that cannot keep those is marked
**Clean rebuild required**.
Startup refuses a ledger this build cannot convert. It also refuses one a
newer build upgraded, and its waiting page says to go back to that build or
its restore point.
The other stores and documents keep the rule above, except that the
container moves any other database of another schema to `/data/set-aside/`
when it starts and creates a fresh one.
[Upgrades](../operations/upgrades.md) says how to do each.
[ADR-0108](../architecture/decisions/0108-ledger-and-derived-state.md) records
the two parts and the command, and
[ADR-0013](../architecture/decisions/0013-pre-release-clean-schema.md) the
rule for everything else.

- **Absent or exact.** Each store opens only when it is absent or at its exact
  current schema. A kept-answer store and the session database also treat an
  empty `0600` file, which a crash before the first commit leaves, as absent.
  An absent store is created
  fresh; in store mode the application database is created only by first-run
  setup, on an empty `/data` volume or one that holds only kept answers. The
  application database is made under a scratch name and moved into place once
  complete, so a start stopped meanwhile leaves only a scratch file, which the
  next start removes. An earlier
  or later schema, an extra object, altered SQL, an unknown vocabulary member
  or a failed integrity check is refused without touching the file;
  [Upgrades](../operations/upgrades.md#rebuilding-one-store) says which
  refusals stop startup. How open-time admission works is in [Schema
  admission](../architecture/security.md#schema-admission); the stores
  themselves are in [SQLite topology](../architecture/sqlite-topology.md).
- **Documents are checked too.** Guarded-write documents (operations, plans,
  consents, actions, cleanup and events) and their matching columns are
  validated canonically before the database opens. Other stored documents are
  validated when they are read. Scalars keep their exact JSON types: a boolean
  is never accepted as a count, sequence or timestamp.
- **Nothing is silently deleted.** A refused file is left as it was. Keep it
  offline if it has value. A store moved to `/data/set-aside/` is deleted at
  a later start once 30 days old, with a log line.
- **Restart and recovery are supported within the current schema.** Restart,
  replay and crash recovery work on exact-current state only. They never
  upgrade an older store.
- **The application database and artifact store are a pair.** Cover originals
  and previews in `/data/artifacts` are named by digest from
  `/data/application.sqlite3`. Never pair a current database with an older or
  unrelated artifact directory: recovery may remove artifacts the database does
  not reference. Back up and restore them together; see
  [Backups and recovery](../operations/backups-and-recovery.md).
- **Unicode is part of the schema.** Browse facts record the Unicode version
  they were folded under. They are derived state, so a database opened by a
  Python with different Unicode data is a derived regeneration. An owner
  script reading a copy names both Unicode versions and the Python to run it
  with instead.
- **Looks wrong flags are part of the schema.** Each report's flags are stored
  with the rule list that derived them (`value-flag-rules-v1`). They are
  derived state, so a build with a different rule list is a derived
  regeneration.
- **Write permission is carried across upgrades.** A build that changes the
  fields consent covers takes a ledger migration, which carries each library's
  consent and adds the new fields; see [Upgrades](../operations/upgrades.md).

## Supported platforms

| Component | Supported |
| --- | --- |
| Runtime | The single non-root container, as described in [Deployment](../operations/deployment.md): the published image `ghcr.io/atabbott/mechanical-librarian`, for linux/amd64 only, run with the release bundle's `compose.yaml`, or the container built from this repository's `Dockerfile` and `compose.yaml`. |
| Container engine | Docker Engine 25 or newer with Compose v2.24.4 or newer. |
| Python | 3.13, 3.14 or 3.15. The image ships Python 3.15, and a checkout's `.python-version` pins `uv run` to it. |
| Audiobookshelf | 2.26.0 or later, with no upper-version promise. Writes are qualified against pinned 2.26.0, 2.36.0, 2.37.1, 2.37.2 and 2.39.0 images. Each write destination is checked for capability on the running server; a version number alone is not proof. |
| Libraries | Explicitly configured Audiobookshelf book libraries holding ebooks (EPUB, AZW3 or MOBI) or audiobooks. Media is read through read-only mounts and never written. |
| Metadata providers | The built-in adapters listed in [Configuration](configuration.md): Hardcover, Inventaire, Open Library, Google Books and iTunes Search for ebooks; Audible, Audnexus, AudioSilo, Hardcover and Open Library for audiobooks, with iTunes Search for audiobook covers. |
| Browser | The bundled React workspace served by the container. |

Cover reviewers and description advice are optional. Their requirements are
in [Deployment](../operations/deployment.md).

## Current versions

<!-- The identifiers on this page come from the code. After a version move, run
`uv run python scripts/compatibility_versions.py --write`; the documentation
integrity check fails until then. Descriptions name no version number. -->

These are the exact versions this build reads and writes. Any other value is
refused.

### Configuration and setup

| Identifier | What it is |
| --- | --- |
| `config-v14` | The file-mode configuration document at `/data/config.json` ([schema](config.schema.json)) |
| `review-bootstrap-v2` | The store-mode bootstrap document at `/run/secrets/review-bootstrap.json` |
| `owner-settings-v7` | Store-mode owner settings in the application database, including Book matching (`matching.work_identity`) and Current covers |
| `setup-state-v5` | Incomplete first-run setup, with libraries and their folders recorded before sources, including the setup claim token digest ([ADR-0086](../architecture/decisions/0086-deployment-held-setup-claim-token.md)). A setup left unfinished by an earlier build is refused at startup |
| `reviewer-access-v7` | Optional reviewer access for cover review, description advice, the taste profile and its suggestion model |

### Reports, proposals and policy

| Identifier | What it is |
| --- | --- |
| `metadata-report-v96` | The evidence report for one item ([Metadata report](../operations/metadata-report.md)) |
| `proposal-set-v9` | Proposed values for one report ([Proposal sets](../operations/proposal-set.md)) |
| `fixed-conservative-v73` | The proposal policy |
| `closed-title-creator-publication-work-identity-v8` | The work-identity comparison |
| `metadata-policy-profile-v3` | A library's metadata policy profile |
| `review-case-v3` | A review case built from a proposal set ([Review cases](../operations/review-case.md)) |
| `level-proposal-set-v2` | The proposal set a wider Book matching level derives beside the live one, with its lineage ([Book matching levels](../operations/metadata-report.md#book-matching-levels-for-other-fields)) |
| `review-case-level-offer-v2` | The manual fields of one case a wider Book matching level substitutes, with their alternatives and lineage |
| `bibliographic-relationships-v1` | The allowed title, subtitle and series combinations inside a proposal set and review case |
| `google-books-html-visible-text-v1` | The inert visible-text projection of Google Books descriptions |
| `shadow-review-packet-v11` | The deterministic decision packet |
| `shadow-decision-set-v1` | Decisions under `deterministic-shadow-decision-policy-v51` |
| `deterministic-shadow-decision-policy-v51` | The shadow decision policy |
| `shadow-review-action-policy-v5` | Which actions a decision may take |
| `shadow-outcome-set-v13` | Automatic outcomes; action identities embed the qualification digest ([ADR-0087](../architecture/decisions/0087-operation-bound-qualification-authority.md)) |
| `value-flag-rules-v1` | The Looks wrong rules: which titles, authors and narrators the Library flags as probably wrong, stored beside each report |

### Decisions, covers and field effects

| Identifier | What it is |
| --- | --- |
| `human-decision-v9` | An owner decision, including `owner_entered`, `withdraw`, `pin` and `unpin` outcomes; it binds the digest of the field offer it was made in (`offered_alternatives_digest`), may name a closed `cause` (`matching_changed`) for the valueless row Book matching writes, and names the decision of the write it follows in its episode (`follows`), which a keep goes back on, records that episode (`episode`), and names the root original an answer the question check carried copies (`carried_from`), whose `settled` application plans nothing |
| `decision-question-v1` | The two halves of the question an owner answer was given against: the values and lineage rules offered for the field (before #2986, for title, subtitle and series together), without proposal ids, and the Audiobookshelf state and value of the answered field |
| `human-decision-event-v2`, `human-decision-ack-v2` | The decision event, an owner's or one the question check carried, and its acknowledgement |
| `cover-consideration-v13` | A cover consideration, bound to its report by identity and digest and to the Book matching level it was made under, naming the reviewer attempt its answer came from; each candidate names its kind, so the original an automatic switch replaced can be put back, even one the decoder refused, which has no size or preview, and a larger copy of the current cover's own picture can replace it; it stores the would-admit note, which nothing shows, and how many distinct pictures the stage kept |
| `cover-identity-report-v5` | Cover identity classification under one Book matching level, with the title-and-author outcome and level reasons |
| `cover-policy-v2` | The cover policy, including when a current cover may be replaced and whether an edition's cover is preferred |
| `cover-policy-report-v7` | Cover policy evaluation, embedding the cover identity report; owner readiness and automatic recommendation are independent, and the measured cover rules' outcome and reason are recorded |
| `cover-automatic-decision-v6` | An automatic cover decision, with the measured rule's reason for a replacement and which shadow identity admitted it: one for a confirmed current cover, one for a cover that is not confirmed, or the taste identity, which also names the taste verdict and profile version behind the switch |
| `cover-selection-authority-v1`, `cover-selection-authority-v3` | Cover selections: v1 wraps an automatic choice, v3 an owner choice and the switch a Put back undoes |
| `cover-taste-build-packet-v2` | The closed facts and image transports one taste profile build sends to its model, with the owner's kept rules, the rules the owner removed and the budget left |
| `cover-taste-profile-v2` | A taste profile version, built or edited: up to 40 numbered rules in four sections, each written by the model, edited by the owner or the owner's own, with the texts the owner removed and the inputs it was built from. The taste judge reads it |
| `cover-taste-verdict-v1` | One admitted taste judge verdict: the comparison's own chosen cover reference or none, the decision, a confidence and rule numbers, bound to the profile version, packet and model. When a current verdict chooses another cover, Covers suggests it while the work's cover has no answer |
| `field-effect-consent-state-v2` | A library consent and its basis: the owner's grant, or the policy activation or upgrade that carried or added it |
| `field-effect-consent-envelope-v1` | The consent envelope whose identity digests the destination set |
| `field-effect-plan-v2`, `field-effect-operation-v1`, `field-effect-event-v1` | Guarded write plans, operations and their append-only audit events |

### Other stores and tools

| Identifier | What it is |
| --- | --- |
| `catalogue-v8` | The catalogue database at `/data/catalogue.sqlite3` ([Catalogue](../operations/catalogue.md)) |
| `mount-census-v2` | The files on each media mount, and the SHA-256 of those whose size another shares, at `/data/private/mount-census.sqlite` ([Files on disk](../operations/catalogue.md#files-on-disk)) |
| `audio-inspection-v6` | The isolated audio inspection protocol |
| `epub-inspection-v3` | The isolated EPUB inspection protocol |
| `kindle-inspection-v1` | The isolated AZW3 and MOBI header inspection protocol |
| `batch-manifest-v5` | Source-only foreground evidence batches ([Ebook evidence batches](../operations/ebook-evidence-batches.md)) |
| `cold-start-report-v11` | The read-only [cold-start report](../operations/cold-start-report.md) |
| `settled-library-report-v1` | The read-only [settled-library report](../operations/settled-library-report.md) |
| `owner-latency-report-v1` | The [page speed probe](../operations/settled-library-report.md#how-fast-the-pages-answer)'s report |
| `work-route-measurement-v1` | The read-only [work-route measurement](../operations/work-route-measurement.md) |
| `match-dropout-measurement-v1` | The read-only [match-dropout measurement](../operations/match-dropout-measurement.md) |
| `decision-impact-replay-v1` | The read-only [decision-impact replay](../operations/decision-impact-replay.md) |
| `review-react-assets-v1` | The browser bundle identity manifest |

The session database (`/data/private/review-sessions.sqlite`), the provider
recovery database (`/data/private/provider-recovery.sqlite`), the
provider-response database (`/data/private/provider-responses.sqlite`), the
reviewer-answer database (`/data/private/reviewer-answers.sqlite`), the
cover-download database (`/data/private/cover-downloads.sqlite`) and the
Activity-facts file (`/data/private/activity-facts.sqlite`) have exact schemas
of their own and no separate version string. The Activity-facts file also
records the build that wrote it; a file of another format or build is
discarded and written again, so it never needs a clean rebuild.

### HTTP API

The owner API is served under `/api/v1`, and each response names its version
in `schema_version`. The main ones are `review-session-v1`,
`review-library-v14`, `review-preparation-v3`, `review-case-detail-v23`,
`review-case-evidence-v6`, `review-report-detail-v10`, `review-case-history-v11`,
`review-attention-v2`, `review-file-census-v1` and
`continuous-field-activity-v9`. The generated
[OpenAPI document](review-openapi-v1.json) pins each of them except
`review-session-v1`, which the server sets.

## Browser bundle identity

The container serves one React bundle. Its content-derived build identity must
match the identity packaged with the application. A missing, extra, stale,
corrupt or source-map-bearing bundle is not served; the page shows only an
owner rebuild message. An open page must send the exact identity in the
`x-ml-build-identity` header on every unsafe `/api/v1` request except sign-in. A missing or
different identity is refused before any change, so a page left open across an
upgrade must be reloaded.

## Installed surface

The installed command is `mechanical-librarian`; its subcommands are listed in
[Deployment](../operations/deployment.md#commands-in-the-image). An automatic
outcome grants no write on its own; every write passes the same consent-gated,
guarded field-effect path as an owner decision
([Automation policy](../product/automation-policy.md)).

## Not supported

These are refused rather than interpreted:

- any earlier database, report, proposal, review, decision, outcome, consent,
  settings, setup or session state, except as
  [the clean-state rule](#the-clean-state-rule) describes;
- configuration documents other than `config-v14` and `review-bootstrap-v2`;
- batch manifests other than `batch-manifest-v5`, subcommands not listed in
  Deployment, and any browser bundle whose identity does not match the build;
- a database paired with an artifact store it did not create.

The runtime does not offer generic model advice, model-selected writes,
reviewer queues, bulk or reversal effects, destructive operations, media
writes, arbitrary target requests, or a plugin or generic provider interface.

Some things exist only in the source tree and are not installed: catalogue,
foreground batch, report, cover-preview, proposal, review-case and
deterministic preview workbench scenarios
([Contributor workbench](../development/contributor-workbench.md)). They run
against disposable or explicitly approved private test state. Generated
OpenAPI DTOs and frontend source are build inputs. Private qualification
records are evidence formats and cannot be loaded as application state.

## Versions and upgrades

Semantic versioning covers what you depend on: the container's behaviour,
its stored state, its configuration and the supported platforms.

| Release | What it can change |
| --- | --- |
| Patch (1.0.1) | Fixes defects. It can rebuild derived state when it starts. It changes no ledger format and adds no setting. The one exception is a security fix that cannot be made without converting the ledger. |
| Minor (1.1.0) | Can add behaviour and settings, and convert the ledger when it starts. |
| Major (2.0.0) | Anything an upgrade cannot do unattended: a clean rebuild, a reset you must confirm, dropping a supported platform or Audiobookshelf version, or removing a setting or command. |

An upgrade from any earlier 1.x release to a later one never needs a clean
rebuild. Each release is tested as an upgrade from the previous release and
from the newest release of each earlier 1.x minor.

An upgrade that converts or rebuilds the database takes a
[restore point](../operations/upgrades.md#the-restore-point) first. It is
kept for 30 days, or until the next such upgrade replaces it. An index update
deletes its own copy once it is saved.

To go back, start the previous release's image. If the upgrade converted or
rebuilt the database, first put back the restore point that upgrade took,
following [its steps](../operations/upgrades.md#the-restore-point). Once that
restore point is gone, use your own backup. A backup restores into the release
that made it or a later 1.x release. Going back to an older release without a
restore point or a backup is not supported.

The HTTP API under `/api/v1` and the internal document versions on this page
are not part of this promise. They serve the bundled workspace and can change
in any release.
[ADR-0116](../architecture/decisions/0116-cut-releases-from-main-on-a-temporary-release-branch.md)
and
[ADR-0108](../architecture/decisions/0108-ledger-and-derived-state.md) record
the decisions, and [Upgrades](../operations/upgrades.md) says what you do.
