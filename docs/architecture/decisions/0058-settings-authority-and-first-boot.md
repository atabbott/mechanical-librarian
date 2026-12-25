# ADR-0058: Make settings-store authority explicit after first boot

Transport provisions are superseded by [ADR-0072](0072-explicit-local-transport.md).
The provision that the first visitor receives a nonce and creates the owner
password is superseded by [ADR-0086](0086-deployment-held-setup-claim-token.md):
the first owner must also present the deployment-held claim token. All other
provisions remain in force.


- Status: accepted
- Date: 2026-08-22
- Owners: project maintainers
- Superseded by: ADR-0062 for deployment-owned reviewer enablement

## Context

`config-v6` is currently a strict, boot-only file and its private files supply
target, provider, reviewer, TLS, and owner-password material. The product now
needs an authenticated settings surface and a guided first run. Letting either
surface quietly shadow the other would make a visible edit disappear on restart.
An empty `/data` volume is also the one legitimate unconfigured state; an
existing malformed volume must remain a startup failure, not become a repair
or import path.

## Decision

`/data/config.json` remains fully supported. When it exists, it is the sole
authority for every setting it covers. The settings API rejects every covered
write with `409`; the UI renders those fields read-only and identifies
`/data/config.json` as their authority.
It never combines file and store values, and no UI copy instructs an owner to
delete the file manually.

When that file is absent, the settings store in `/data/application.sqlite3` is
the authority. Its secret fields are write-only: an authenticated owner may set,
replace, or clear them, but reads return only presence and a short non-secret
indicator. Application-database and complete `/data` backups therefore contain
secrets and must receive the same protected backup handling as the current
secret files. The project will not claim encryption at rest from an
application-held key: a single-container key stored with `/data` would not
protect a stolen volume.

Disabling a provider is separate from clearing its credential or contact value.
Disable retains the write-only value, removes every library association in the
same save, and causes no provider egress. Re-enabling does not restore those
associations; the owner chooses them again explicitly.

The owner credential is an exception to generic secret clearing. An established
owner password is changed only by an authenticated, CSRF-protected atomic
replacement that records the new verifier and invalidates affected sessions; it
cannot be cleared through the settings API. Lost-owner recovery is a separately
designed, explicit recovery flow with its own durable proof and is not an
alternate settings write.

Compose remains authoritative forever for the published port mapping, `/data`
volume, and read-only media mounts. File-managed mode reads the TLS certificate
and key, canonical origin, and trusted proxy IPs solely from `config-v6`; it
does not read a bootstrap document. Only setup and store mode require Compose
to mount the strict, owner-only `/run/secrets/review-bootstrap.json` document,
which supplies those values. It supplies no owner credential: the first visitor
creates the owner password in the ordinary application.
Bootstrap material and referenced TLS files are deploy-side material, never
settings-store fields; missing, invalid, or unsafe bootstrap material stops
setup/store startup before setup. An empty volume means an empty `/data` volume
only: it does not create, replace, or relax the required bootstrap material. The
wizard verifies media mounts but cannot author bind mounts. The settings API
does not accept Compose or bootstrap fields and never returns an apply effect
for them; the UI directs the owner to deployment configuration. Deploy-side
changes take effect only after an operator restart.

On an empty `/data` volume, the ordinary application initially exposes only its
first-run journey on the ordinary HTTPS listener. The first visitor
receives one bounded synchronizer nonce and creates the owner password; one
SQLite transaction records its Argon2id verifier and an ordinary owner session,
so a race has exactly one winner and no partial owner state. Resume uses the ordinary
password and session boundary. If interruption lands between exact schema
creation and the first setup-state commit, startup accepts only that exact
seeded-schema predecessor with no settings, secrets, session, throttle, or
operational rows. Older incompatible incomplete setup state requires a clean
rebuild under ADR-0013; arbitrary nonempty, malformed, or store-mode state still
fails closed.

Kickoff first validates and prepares an independent dormant runtime generation.
Every store runtime repository borrows the database binding owned by a dedicated
process-lifetime control repository, so closing the predecessor cannot revoke the
successor's validated database authority. The control owner closes only after the
dispatcher and all runtime generations have closed.
Under one cutover lock it closes predecessor admission, commits complete owner
settings, publishes the successor on the same listener, and opens successor
admission. It then drains requests and claims already admitted to the setup
generation. Setup routes close permanently at authority commit and
preparation begins immediately; no container restart, second listener, or
partially authoritative runtime exists.

Existing deployments stay file-managed. No current in-app action imports or
retires that authority, and the interface does not advertise a future action.

Every store-managed field declares `applied_live`. A settings write validates
and prepares an independent candidate generation through that same control-owned
database authority before taking the persistence lock; candidate failure leaves
the current revision and runtime untouched.
Under one cutover lock the process closes predecessor admission, performs the
revision-CAS commit, publishes the candidate, and opens candidate admission;
it then drains the predecessor per admitted request and claim. The saved value therefore
governs the next admitted operation. Compose/bootstrap fields remain
`deploy_managed` and require an operator restart because they own the process
listener, TLS identity, and mounts.

The contained-reviewer credential remains an owner-only file-path setting in
v1. Pasting, uploading, or using a device flow for that credential is staged
until after the core settings surface; it must preserve the contained reviewer's
current credential and artifact boundary.

## Consequences

- The settings API, UI, startup composition, backup guidance, and tests have
  one authority rule and an observable `409` failure rather than a precedence
  convention.
- Store-mode secret backup is an intentional operational responsibility; no
  false encryption guarantee is introduced.
- First-run implementation must prove its atomic first-owner transaction, same-listener handoff,
  immediate preparation, terminal endpoint closure, and distinction between
  the sole empty-volume setup state and corrupt or partial state.
- This decision does not introduce a generic migration, compatibility layer,
  remote secret backend, RBAC system, consent change, or new write authority.

## Alternatives considered

### Merge file and store fields

Rejected: partial precedence makes the same settings page misleading and leaves
an edit vulnerable to silent replacement at restart.

### Encrypt store secrets with a colocated application key

Rejected: it adds key handling without protecting the `/data` theft case the
claim would imply.

## Validation

- File-mode API/UI tests prove read-only fields and `409`; restart proves no
  store value overrides a present file.
- Store-mode tests prove secret values never appear in reads, logs, errors,
  exports, or backups' public manifests, while presence and generic
  clear/replace work; owner-password replacement is separately atomic and
  generic clear is refused.
- Startup and integration tests prove the empty-volume setup boundary, owner
  authentication, atomic first-owner transaction and same-listener generation handoff, permanent
  setup-route closure, bootstrap rejection, fail-closed cutover ordering, and
  the stated live/deploy-managed response for every
  store setting category.
- Security review verifies secret permissions, backup guidance, CSRF/origin
  protection, and preserved contained-reviewer isolation.

## Amendment: a stopped first start begins again (#2552, #2565)

- Status: accepted (accepted by the owner on 2026-12-25).

**The application database is made aside.** It is made under a scratch name
beside its own, `.metadata-report-creation-<32 hex digits>.sqlite`, and
moved to `application.sqlite3` once its schema is committed and its
connection closed, all under the exclusive lock on its folder. The move never
replaces a file: one that someone puts at that name meanwhile stays, and the
start fails. A start stopped before the move leaves no application database,
only scratch files. One stopped during it leaves the complete database, perhaps
still under its scratch name as well.

The next start removes them under that lock before it classifies the volume,
so such a volume counts as empty. It removes only a file with exactly that
name, or that name with `-journal`, that is the runtime user's own regular
`0600` file, and only when it has no other link or is a second name of
`application.sqlite3` itself. Anything else stays, and a volume that is not
empty still fails closed.

**Start preparation can be pressed again.** It makes the runtime's stores and
folders before the transaction that saves setup as complete. So beside a setup
that is not complete, first boot also accepts what it makes:

- `private/provider-recovery.sqlite`, and a `-journal` only beside it, each
  the runtime user's own regular file that no one else can write;
- `artifacts/`, `private/cover-recovery/` and `private/retained-covers/`, each
  the runtime user's own empty `0700` folder.

Setup then resumes with every answer kept. Anything else still fails closed.
As with kept stores, first boot does not open the recovery store: its own
opener finishes a half-made one and refuses a damaged one.

An `application.sqlite3` that an earlier build left half made is refused as
before and needs a clean rebuild.

## Amendment: store-mode startup settings can come from Compose variables (#2370)

- Status: accepted (accepted by the owner on 2026-12-25)

**Context.** Setup and store mode required a prepared `review-bootstrap.json`
before the first start. It was the one part of a store-mode install that
`compose.yaml` could not carry.

**Decision.** In setup and store mode the canonical origin, trusted proxy IPs,
TLS file paths and media mount mappings come from exactly one source. When a
file is mounted at `/run/secrets/review-bootstrap.json`, it is the source and
every rule above applies to it. When no file is there, the same values are
read from the container's `ML_` environment variables, which `compose.yaml`
sets. They pass the same validation and become the same `review-bootstrap-v2`
document. The two sources are never combined: a mounted file beside any such
variable stops startup, and so does a variable under that prefix that the
application does not read. File-managed mode is unchanged and reads neither.

The variables carry no secret and no owner credential. They are deploy-side
material, as the file is: the settings API neither accepts nor returns them,
their fields stay `deploy_managed`, and whoever can set them already controls
the deployment. A change takes effect when the operator creates the container
again. A refusal names the variable and never its value.

This replaces the provision above that setup and store mode require Compose to
mount the bootstrap document. Missing or invalid startup settings still stop
setup and store startup before setup, and an empty `/data` volume still neither
creates nor relaxes them.

**Consequences.** A store-mode install needs one `compose.yaml`. A mount name
with a hyphen cannot be a variable name, so a deployment that has one keeps
the file. Nothing persisted records which source stated the values, so no
schema or version changes, and moving between the sources with the same values
changes no stored state.
