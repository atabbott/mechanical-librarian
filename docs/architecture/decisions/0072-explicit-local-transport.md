# ADR-0072: Explicit local transport

- Status: accepted
- Date: 2026-09-09
- Issue: #844
- Supersedes: the HTTPS-only browser, cookie and HSTS provisions of ADR-0030,
  the TLS-only listener and readiness provisions of ADR-0038, and the required
  bootstrap TLS fields of ADR-0058

## Context

A container beside a self-hosted Audiobookshelf service commonly reaches an
explicit HTTP service origin. Requiring certificate infrastructure for both
that connection and the owner workspace prevents a simple local deployment.
Browser trust, listener TLS termination, and target transport are separate
boundaries.

## Decision

The configured Audiobookshelf endpoint scheme alone selects HTTP or HTTPS.
HTTPS verifies its certificate and hostname. Credentials remain confined to
that exact origin's supported routes and methods; redirects and ambient
proxies remain disabled. Provider, cover and reviewer transport is unchanged.

The canonical browser origin selects one of three closed modes: HTTP without
TLS paths; direct HTTPS with a paired identity; or HTTPS without a local
identity and with at least one exact trusted proxy peer. The latter listener is
HTTP. The trusted edge must send exactly one complete canonical
X-Forwarded-Host/Proto pair. Duplicate Host or forwarding fields, partial pairs,
chains, Forwarded, and untrusted forwarding fail closed. Setup shares the same
boundary. Uvicorn proxy interpretation remains disabled.

Secure cookie creation/deletion and HSTS follow the canonical browser scheme,
including setup and early/error responses. Session HttpOnly, SameSite Strict,
CSRF, exact-origin checks, throttling, body and connection limits, build identity,
and shutdown remain. Direct TLS identity validation precedes database and
listener creation and retains its descriptor-bound lifetime. Readiness selects
HTTP or pinned TLS from the actual listener identity.

Fresh Compose publishes `127.0.0.1:8080:8443` and explicitly mounts a prepared
owner-only bootstrap. HTTP is for an owner-controlled local network or VPN;
passwords, cookies, metadata and guarded-effect traffic are plaintext. Direct
or proxied HTTPS needs a certificate the browser already trusts. No trust
installation, interstitial bypass, automatic TLS fallback, verification
exception, certificate service or new write authority is introduced.

Configuration is exact-current `config-v9` and `review-bootstrap-v2`. Clean
rebuild required for these configuration documents means explicit replacement,
not conversion or adoption. Database, owner-settings, setup, session, report
and API schemas are unchanged by this decision.

## Consequences

A local owner can use the complete workspace without certificate infrastructure.
The browser's passive HTTP indicator remains truthful. Operators own network
exposure, proxy topology, certificate trust and renewal. HTTP does not claim
internet-safe transport, and proxied HTTPS protects only the browser-to-edge hop.

This decision supersedes the HTTPS-only browser/cookie/HSTS provisions of
[ADR-0030](0030-authenticated-review-web-boundary.md), the TLS-only listener and
readiness provisions of [ADR-0038](0038-bounded-single-container-operations.md),
and the required bootstrap TLS fields of
[ADR-0058](0058-settings-authority-and-first-boot.md). Their remaining authority,
security and first-boot provisions continue to apply.

## Amendment: the session cookie is SameSite Lax (#2109)

Accepted 2026-12-14, the owner's decision to deliver #2109.

**Context.** A browser withholds a SameSite Strict cookie on every top-level
navigation another site starts, including a link in a chat, a note or a local
file. Each such link opened sign-in instead of the page, although the browser
held a valid session.

**Decision.** `ml_session` is issued, replaced and deleted with SameSite Lax:
at sign-in, at setup's first session, at a password change and at logout. Lax
sends it on a cross-site top-level `GET` and still withholds it from
cross-site frames, subresources and unsafe requests. The setup claim nonce and
the cookies that hold no credential stay Strict. No forgery defence relies on
SameSite: exact Host is checked on every request and exact Origin on every
unsafe one, every signed-in unsafe request needs the session's CSRF token, and
every unsafe `/api/v1` request but sign-in needs the build identity. No `GET`
or `HEAD` changes owner state; serving a page rotates only the session's CSRF
digest.

**Consequences.** A workspace link opened from another site, a local file or
a chat opens signed in. Another site can make the browser open a workspace
page with the session only at the top level: framing stays denied and the
opener is severed. Such a navigation rotates the session's CSRF digest as a
reload does, so another open tab's in-flight write fails once with
`403 csrf`: a side-effect-free or idempotency-keyed one is renewed and resent,
any other is not resent. That is bounded and is not a forgery path. The
write-plan export, which streams an attachment, refuses a request another site
starts.
Configuration and stored schemas are unchanged; the write-plan export's API
now declares its `403 origin`.

## Amendment: the health routes are outside the Host check (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "exact Host is checked on every request" and "exact Origin on every
unsafe one" in the amendment for #2109, and the Decision's rule that bad Host
and forwarding fields fail closed.

Requests to `/health/live`, `/health/ready` and `/health/owner` skip the Host
check, including its scheme and forwarding-field rules, and the Origin check;
no unsafe method is served there. The first two were already outside both when
this record was written; `/health/owner` joined them with
[ADR-0114](0114-tell-a-monitor-when-work-waits-on-the-owner.md). Each answers
one of a few fixed words and needs no session, so the container's own probe and
a monitor carry no credential. The exemption is decided on the path the router
dispatches on, never on a path rebuilt from the `Host` header. The upgrade
waiting page exempts the same three paths. First-run setup exempts only
`/health/ready`, the one health route it serves. Requests to every other path
are checked as stated.

## Amendment: fresh Compose states the origin as a variable (#2370)

- Status: accepted (accepted by the owner on 2026-12-25)

**Decision.** The canonical origin, the TLS identity paths and the trusted
proxy peers come from the mounted `review-bootstrap-v2` file or, when none is
mounted, from the `ML_` environment variables, never both, as the amendment to
[ADR-0058](0058-settings-authority-and-first-boot.md) decides. Either source
passes the same validation, so the three closed modes and every transport rule
above are unchanged, and readiness reads the source the listener read.
File-managed mode is unchanged.

Fresh Compose still publishes `127.0.0.1:8080:8443`. It sets `ML_ORIGIN` to
`http://localhost:8080` and mounts no bootstrap file, which replaces the
statement above that it mounts a prepared owner-only bootstrap. The variables
carry no secret, and whoever can set them already controls the deployment.

**Consequences.** A local HTTP install starts from `compose.yaml` alone.
Configuration documents and stored schemas are unchanged.

## Amendment: the page of a start that checks the database (#2852)

- Status: accepted (2026-12-27, the owner's own answer), as drafted.

This adds to the amendment of 2026-12-24 on the health routes, for the page of
[ADR-0108](0108-ledger-and-derived-state.md)'s amendment for #2852: the three
health paths are exempt on this page too, as on the upgrade waiting page.
