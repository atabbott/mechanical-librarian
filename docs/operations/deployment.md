# Deployment

Mechanical Librarian runs as one non-root container built from this
repository's `Dockerfile` and `compose.yaml`. It has one named `/data` volume,
one web port, a read-only root filesystem and no other services. Besides the
library's own state, the volume holds up to 8 GiB of downloaded covers kept for
reuse. The file keeps its largest size when covers are removed, so it can
stay near that bound; a test of repeated downloads measured it about 2% over
the covers it held. There is no published image: you build it from source.

This guide takes you from a clone to a running, claimed install. Settings
fields are defined in the [configuration reference](../reference/configuration.md);
the threat model is in [security](../architecture/security.md).

## Requirements

- Docker Engine 25 or newer and Docker Compose v2.24.4 or newer. The health
  checks use `start_interval`, which needs Docker Engine 25. Changing the
  published port uses `ports: !override` in `compose.override.yaml`, which
  needs Compose v2.24.4.
- An Audiobookshelf server and an API key for it.
- Your ebook and audiobook folders, readable on the Docker host.

## Install

From a clone of the repository:

1. Copy the [bootstrap example](../examples/review-bootstrap.json) beside
   `compose.yaml` and make it owner-only for the container user (UID 65532):

   ```text
   cp docs/examples/review-bootstrap.json review-bootstrap.json
   sudo chown 65532:65532 review-bootstrap.json
   sudo chmod 600 review-bootstrap.json
   ```

   Compose mounts it read-only at `/run/secrets/review-bootstrap.json`. Compose
   without this file is not supported.

2. Add your media folders as read-only mounts. See
   [media mounts](#media-mounts) below.

3. If you will reach the service from another machine or through HTTPS, set
   the origin first. See [network access](#network-access).

4. Build and start:

   ```text
   docker compose up --build -d
   ```

5. Read the setup claim token from the log and open `http://localhost:8080`.
   See [first-run setup](#first-run-setup).

Stop with `docker compose down`. Do not add `-v` unless you mean to delete all
application state.

## The bootstrap document

In store mode (the default) the deployment supplies only
`review-bootstrap.json`, a closed `review-bootstrap-v2` document. It holds the
canonical origin, optional TLS file paths, trusted proxy addresses, read-only
mount mappings, and may still carry a reviewer profile path from an earlier
build, which [has no effect](../reference/configuration.md#retired-reviewer-profile).
It never holds an owner
credential: you create the password in the browser. The fields are listed in
[configuration: store mode](../reference/configuration.md#store-mode).

The bootstrap is read at start. Changing it, or any port, volume or mount,
needs a restart.

## Media mounts

The container reads media through read-only bind mounts and never writes to
them. Each mount needs two things:

1. A read-only volume in a Compose override, for example
   `compose.override.yaml` beside `compose.yaml`:

   ```yaml
   services:
     mechanical-librarian:
       volumes:
         - /srv/media/books:/media/books:ro
   ```

2. A matching entry in the bootstrap's `mounts` list that maps the path
   Audiobookshelf reports to the path inside the container:

   ```json
   "mounts": [
     {
       "name": "books",
       "container_path": "/media/books",
       "service_path": "/library/books",
       "read_only": true
     }
   ]
   ```

Add both before setup: the setup wizard compares each library's folders with
these mappings. A book in a library without a mount is not prepared; see
[mounts and media](../reference/configuration.md#mounts-and-media).

Never mount media writable and never mount the Docker socket. All library
changes go through Audiobookshelf's API.

## A data folder on the host

The supplied `compose.yaml` keeps `/data` in a named volume. A new one needs
no ownership setup. If you keep `/data` in a folder on the host instead, as is
usual on Unraid and CasaOS, run Mechanical Librarian as the user that owns that
folder. It does not change a folder's owner, and it does not start while
`/data` belongs to another user.

1. Create the folder before the first start and give it to a user other than
   root. If it already holds Mechanical Librarian's data, stop the container
   and give that user everything in it. For Unraid's usual owner, `99:100`:

   ```text
   sudo mkdir -p /mnt/user/appdata/mechanical-librarian
   sudo chown -R 99:100 /mnt/user/appdata/mechanical-librarian
   ```

2. In `compose.yaml`, change these lines to that user and folder. Keep the
   other entries under `volumes:`.

   ```yaml
   user: "99:100"
   volumes:
     - /mnt/user/appdata/mechanical-librarian:/data
   tmpfs:
     - /tmp:rw,noexec,nosuid,nodev,size=64m,mode=0700,uid=99,gid=100
   ```

3. Give the same user any bootstrap, TLS, secret and password-hash files you
   mount, and make sure it can read your media folders.

Mechanical Librarian makes the data folder owner-only (mode 700) when it
starts. Wherever these guides name user or group 65532, use the folder's owner
and group instead.

## Network access

The supplied Compose file publishes `127.0.0.1:8080:8443`, so the service is
reachable only from the Docker host at `http://localhost:8080`. The listener
inside the container is always port 8443. Choose one of three modes; the rules
behind them are in
[origin, TLS and proxies](../reference/configuration.md#origin-tls-and-proxies).

### Plain HTTP on a trusted network

HTTP sends passwords, session cookies and metadata unencrypted. Use it only on
a network you control, or over a VPN. Never expose it to the internet.

To reach it from your LAN, replace the port binding in `compose.override.yaml`
and set the matching `canonical_origin`. For a host at `192.0.2.10` (replace
with your address), the origin is `http://192.0.2.10:8080` and the override is:

```yaml
services:
  mechanical-librarian:
    ports: !override
      - "192.0.2.10:8080:8443"
```

`!override` needs Docker Compose 2.24.4 or later. Without it, Compose adds the
entry as a second binding and keeps the supplied one.

The browser's "not secure" indicator is accurate for HTTP; there is nothing to
bypass.

### Direct HTTPS

Set an `https://` canonical origin and both `tls_certificate_file` and
`tls_private_key_file`. Mount those files read-only at the paths you name, and
publish the host port you want. Use a certificate the browser already trusts.
The key must be an unencrypted PEM; passphrases are not supported.

### HTTPS through a reverse proxy

Set an `https://` canonical origin, leave both TLS paths `null`, and list the
proxy's exact address as seen by the container in `trusted_proxy_ips`. The
proxy must:

- terminate browser-trusted TLS;
- send exactly one `X-Forwarded-Host` and one `X-Forwarded-Proto`, matching the
  canonical origin;
- set or append the client address in one `X-Forwarded-For` line, so sign-in
  throttling is per client;
- stream responses without buffering (see [live updates](#live-updates)).

Allow only the proxy to reach the container's port. Nothing discovers proxies,
issues certificates or sets up trust for you.

If a browser reaches first-run setup through any other address, or through a
proxy whose forwarding headers are incomplete, setup is refused with a page
that says to open the published address and which forwarding headers the proxy
must send.

Allow the container outbound access only to your Audiobookshelf server, the
metadata providers you enable and, if used, the reviewer services whose keys
you saved: Anthropic, OpenAI or OpenRouter.
Open Library covers also need `archive.org` and `*.us.archive.org`, which
serve its older covers. What each client contacts is in
[security](../architecture/security.md#credentials-and-egress).

### Host name and sign-in limits

Give the service a host name of its own rather than a port on a host name
another web app uses. Browsers send a cookie to every port on a host name, so
if the service ran at `nas.local:8080` beside Audiobookshelf at
`nas.local:13378`, Audiobookshelf could receive the service's session cookie.

Sign-in allows five attempts per client address in any five minutes. The
address is the one the container sees. If Docker's port publishing hands every
connection the same gateway address, as its userland proxy and rootless Docker
can, all browsers share one allowance, and someone guessing passwords locks you
out for up to five minutes at a time. A reverse proxy listed in
`trusted_proxy_ips` keeps clients apart through `X-Forwarded-For`.

## First-run setup

An empty `/data` volume starts guided setup, as does one that holds only
[answers and covers kept across a clean rebuild](upgrades.md#keeping-earlier-answers).
Until setup finishes, the service serves only health checks and the setup
pages.

**Claim token.** Every start that finds setup unclaimed creates a new setup
claim token and revokes the previous one. It is printed once in the container
log and written to the owner-only `/data/private/setup-claim-token`:

```text
docker compose logs mechanical-librarian
docker compose exec mechanical-librarian cat /data/private/setup-claim-token
```

Someone who reaches the port before you cannot claim the install without it.
If you lose it, restart the container and use the new one. While setup is
unclaimed, protect the container log as you would the volume. The design is in
[ADR-0086](../architecture/decisions/0086-deployment-held-setup-claim-token.md).

**Steps.** The wizard has six steps, and a seventh only when it needs it:

1. **Create your password.** Enter the claim token and choose a password of at
   least 12 characters. Claiming deletes the token file; resuming setup later
   needs only the password.
2. **Connect Audiobookshelf.** The server URL and API key are stored only after
   a test request succeeds. Over plain `http://`, setup warns when the address
   is outside your private network, because the key would be sent unencrypted.
3. **Choose libraries.** Every book library starts ticked under its
   Audiobookshelf name. On Continue, setup checks each library's folders,
   using the paths Audiobookshelf reports, against the read-only
   [media mounts](#media-mounts).
4. **Find library folders.** Shown only when a folder is not found. It lists
   only those libraries, says why, and checks again after you add the mount.
5. **Choose metadata sources.** The sources that suit your libraries start
   ticked. Hardcover and Google Books each need an API key while they are on;
   untick any source you do not want.
6. **AI advice (optional).** Paste one key from Anthropic, OpenAI or
   OpenRouter. Setup tells the service by the key's prefix (`sk-ant-`,
   `sk-or-`, then any other `sk-` for OpenAI), checks the key and points cover
   review, description advice, the taste profile and suggestions at that
   service: Claude Sonnet, GPT Luna, or on OpenRouter GPT-6 Luna with Claude
   Sonnet 5.5 for the taste profile. Advice preparation then starts for all
   four tasks after Start. Skip for now leaves all four off. See
   [optional reviewers](#optional-reviewers).
7. **Start.** Saves the complete settings, closes the setup pages, switches to
   the normal workspace on the same address, starts preparing the library and
   opens Library, signed in.

Interrupted setup resumes at the next start. After kickoff, change settings on
the Settings page.

Nothing is written to Audiobookshelf until you grant consent for a library in
Activity. Until then the product only reads and proposes. See
[review experience](../product/review-experience.md).

## File mode

If `/data/config.json` exists, it is the complete settings authority and the
bootstrap and settings store are not read. This is the case even if the file is
invalid. The file is the `config-v14` document described in the
[configuration reference](../reference/configuration.md#file-mode). Every
secret, password-hash and TLS file it names must be an owner-only regular file,
mounted read-only into the container at the path the configuration uses.

In file mode the browser shows settings read-only. Edit the file and restart
to change them.

## Starting, stopping and restarting

**Startup refuses rather than repairs.** The container starts only from an
empty volume (kept answers and covers aside), an interrupted first start, a
resumable setup, or exact-current stores with complete settings. It stops without changing anything if it finds a
schema mismatch, missing or incomplete settings, a volume owned by another
user, an invalid configuration or bootstrap file, or a permission failure. It
never falls back, imports or repairs. The exceptions are an upgrade that
needs an index update, a regeneration or a ledger migration, which the
container runs before the server starts, and a database other than the
application database in another schema, which it moves to `/data/set-aside/`
and replaces with a fresh one. When an
upgrade cannot go ahead, it stays up and shows the
[waiting page](upgrades.md#the-waiting-page) instead of exiting; a database
that needs a clean rebuild, or whose ledger was altered, still stops it with
one line of guidance. What to do after a refusal is in
[upgrades](upgrades.md).

**Crash recovery.** After a crash the container can recover one interrupted
database transaction on its own. It checks a private copy first and needs free
space about the size of the database. Unknown or malformed recovery files stop
startup. Do not delete journal or alias files by hand. The procedure is in
[SQLite topology](../architecture/sqlite-topology.md#crash-recovery).

**Readiness.** The service reports ready only after the stores open.
Activity's facts file is checked against the database, or written again after
an upgrade, in the background; until then Activity answers from the slower
canonical path. Each start first checks the database's integrity, which adds
time on a large library. A regeneration or a migration on start answers
nothing at the address until it finishes. While the waiting page shows, `/health/ready`
answers `503 upgrade_waiting`. Restart
resumes in-flight work from its last durable checkpoint.

**Graceful stop.** `review.graceful_shutdown_seconds` (default 30, maximum
300) bounds both phases of shutdown: first HTTP requests drain, then
preparation and write workers stop. The Compose stop budget is 610 seconds,
two maximum phases plus ten seconds for signal delivery and exit. If you write
your own Compose file or orchestrator configuration, keep at least that stop
timeout.
A worker still running at the deadline resumes from its checkpoint on restart.

**Health.** The image's `HEALTHCHECK` and the Compose `healthcheck` both run
`mechanical-librarian-container-health`, which reads `/health/ready` over the
container's loopback without a credential. With direct TLS it verifies the
configured certificate against the canonical host name. Docker shows the
container as `starting` until `/health/ready` first answers `200`, for up to
10 minutes, so a long start on a large library is not reported unhealthy. A
start that has not answered by then, such as one showing the waiting page, is
reported unhealthy about a minute later, or a minute and a half if the checks
time out. If you write your own
health check, keep that start period. The check stays on
`/health/ready`, so Docker never restarts a container that only waits for
you. To hear when work waits on you, point a monitor such as Uptime Kuma at
`/health/owner`: it answers `503 needs_owner` until you act. Setup mode
does not serve it. The endpoints are described in
[observability](observability.md#health-endpoints).

## Owner sessions

A sign-in creates a persistent session cookie with a fixed absolute lifetime of
up to 30 days, the default. Set a shorter `review.session_lifetime_seconds` if
you need one. Sessions survive restarts until you sign out, they expire, the
owner password changes or another browser signs them out, and are kept in
`/data/private/review-sessions.sqlite`. A remembered session is a bearer
credential: do not use it on an untrusted device or network.

Settings → Access and diagnostics → Sign out other browsers ends every session
except the browser you use, in store mode and file mode. It does not change
the password: after a password was exposed, change it instead
([changing the owner password](#changing-the-owner-password)).

## Changing the owner password

In store mode, open Settings → Access and diagnostics and use Owner password.
It needs the current password. The browser you change it from stays signed
in, and every other browser is signed out. In file mode, write a new verifier
to the hash file as under [Forgotten owner password](#forgotten-owner-password),
then restart the container; the restart signs every browser out.

## Forgotten owner password

Mechanical Librarian keeps only an Argon2id verifier of the owner password, so
it cannot show the password, and there is no in-app or offline reset
([ADR-0030](../architecture/decisions/0030-authenticated-review-web-boundary.md)).
The sign-in page links here.

- **File mode** (`review.owner_password_hash_file`): write a new Argon2id PHC
  string to that file, keeping it a regular owner-only file, then restart the
  container. Any Argon2id tool will do; with the `argon2-cffi` library, for
  example:

  ```text
  python3 -c "import getpass; from argon2 import PasswordHasher; print(PasswordHasher().hash(getpass.getpass()))"
  ```

  The restart signs every browser out.
- **Store mode** (password created in guided setup): the verifier is in
  `/data/application.sqlite3`, and Settings changes it only with the current
  password. Restore a [backup](backups-and-recovery.md) of the volume taken
  while you knew the password, or start again from an empty volume and repeat
  setup. Starting again discards the review history, decisions and settings
  on that volume.

## Live updates

Each visible browser tab holds one long-lived `text/event-stream` response on
the same listener; a tab in the background holds none. The server accepts at
most 100 concurrent connections in all, and at most 32 live-update streams.
Each stream:

- sends `X-Accel-Buffering: no` and a heartbeat comment every 15 seconds;
- ends after at most 10 minutes, after which the browser reconnects;
- is refused with `503` (`capacity`) when 32 streams are already open.

A page names the stream position it was served at, so its first connect
replays only what changed since, or asks for a full re-read when that position
is gone. The browser's own reconnect resumes from the last frame it saw. A tab
shown again, or a stream reopened after a refusal, presents the last position
it saw.

A proxy that buffers or times out idle responses turns live pages into polling
ones; the pages say so. Freshness suffers but correctness does not. Shutdown
ends every open stream inside the graceful-shutdown deadline.

## Resource limits

`compose.yaml` sets `mem_limit` and `memswap_limit` to 2 GiB and `pids_limit`
to 128. These are ceilings, not reservations; the reasoning is recorded beside
each setting in `compose.yaml`. Compose leaves Docker's default seccomp and
AppArmor profiles in place.

## Optional reviewers

Reviewers are advisory. They never select or write anything themselves, and
never receive library credentials
([AI trust boundary](../architecture/ai-boundary.md)).

**Keys and tasks.** Settings → Reviewer lists Services, one write-only key
each for Anthropic, OpenAI and OpenRouter, checked before it is saved;
removing one first names the tasks it turns off. Under Tasks, each task takes
one model: off, a Claude or GPT family with its pinned model and prices, or an
OpenRouter model.

**Cover review.** Choose a model in setup or Settings → Reviewer, or none.
OpenRouter recommends GPT-6 Luna (`openai/gpt-6-luna`) and accepts any other
model ID. OpenRouter
cover requests deny provider data collection but allow retention; read the
provider's data policy before enabling it. A failed observation stays visible
and needs an explicit retry. Changing the reviewer invalidates current advice
but keeps its history.

**Upgrading from a build with Codex.** Earlier builds could also run a
contained Codex reviewer. A task you had given to Codex is off until you choose
a model for it in Settings → Reviewer; advice and history Codex
wrote stay readable. The image no longer creates or uses `/data/reviewer`, so
you may delete it, and a bootstrap's `cover_reviewer_profile_file` is accepted
but has no effect.

**Description advice.** Configure this after setup:

1. Open Policy → Curation → Description advice. Review the three cleanup
   choices (all on by default) and press **Save description preferences**.
   Automatic application is off by default and has its own switch. On, it
   writes the adviser's text without asking and can replace a description you
   have. Read some of your adviser's descriptions in Library before turning it
   on, and turn it off before you change adviser. The work's page can put a
   replaced description back only until a later scan opens a new case for the
   work, and never one with a link or formatting the app cannot write. Saving a
   policy draft does not save these preferences. In file mode, set the
   `review.description_*` fields instead.
2. In Settings → Reviewer, choose the Description adviser's model: a Claude or
   GPT family, or an OpenRouter model whose prices you test before selecting
   it. One saved key serves every task on its service. Selecting a model starts
   advice preparation; it does not turn on automatic application.
3. In Library, a work's description offers the current value, each source's
   description and the **Description adviser**'s text. History records advice,
   selection and application. Stale advice stays visible but cannot be
   selected. Failed work needs an explicit retry and never spends again on its
   own.

Field limits and request contents are in
[description advice](../reference/configuration.md#description-advice).

**Book matching.** Book matching is in Policy, under Curation. It saves on its
own, apart from the policy draft. In file mode, set `review.work_identity`
instead. The values are in
[book matching](../reference/configuration.md#book-matching).

## Writes to Audiobookshelf

The container composes the Audiobookshelf write path but stays report-only
until you grant consent for a library in Activity. Every write then passes
the checks listed in
[security](../architecture/security.md#consent-and-guarded-effects), is read
back afterwards, and uses Audiobookshelf's API with your API key. Pause and revoking consent stop new
writes. An upgrade keeps consent and extends it to fields the new build
writes; see [upgrades](upgrades.md).
Recovery of interrupted writes is in
[backups and recovery](backups-and-recovery.md#guarded-field-effect-recovery).

## Commands in the image

The container's entrypoint, `mechanical-librarian-container`, prepares `/data`,
runs the index update, regeneration or ledger migration an upgrade needs, and
starts the review server, or the [waiting page](upgrades.md#the-waiting-page)
when an upgrade cannot go ahead. Given `regenerate-derived`, with or without
`--retire-pending`, it runs that offline command on the stopped volume
instead ([upgrades](upgrades.md#reading-the-report-first)); any other
argument exits 2 with a usage line before anything is opened. The image also installs the
`mechanical-librarian` command, at
`/opt/mechanical-librarian/bin/mechanical-librarian`, with these subcommands.
Each needs `--config` with the path of a configuration file, and the data
paths it works on as options:

| Command | Purpose |
| --- | --- |
| `review-serve` | Serve the owner workspace and API ([review case](review-case.md)) |
| `policy-preview` | Read-only preview of a metadata policy |
| `cover-review` | Show or record one current cover consideration |
| `review-activity` | Read-only guarded-write and recovery history |
| `provider-recovery` | Run one provider recovery claim ([provider recovery](provider-recovery.md)) |

They use the same application services as the browser and bypass no consent or
write check. An install set up in the browser has no configuration file, so
`policy-preview`, `cover-review`, `review-activity` and `provider-recovery`
are for file mode. Catalogue, report and batch tools are not installed; they are
contributor tools described in the
[contributor workbench](../development/contributor-workbench.md).

The image carries the licence notices of every third-party component in it, in
`/opt/mechanical-librarian/licenses/THIRD-PARTY-NOTICES.txt`. That file holds
each licence text, except for a Debian package of the base image, whose entry
names the package's own copyright file, `/usr/share/doc/<package>/copyright`,
which is in the image too. Beside it,
`third-party-inventory.json` lists each component's name, version and
licence, and where its text came from. Both are written when the image is
built. To read the notices:

```text
docker run --rm --entrypoint cat mechanical-librarian:local /opt/mechanical-librarian/licenses/THIRD-PARTY-NOTICES.txt
```

## Backups

Back up the stopped `/data` volume and keep your deploy-side files (the
bootstrap or `config.json`, and every secret and TLS file they name) under your
encrypted secret-backup policy. The procedure is in
[backups and recovery](backups-and-recovery.md).
