# Deployment

Mechanical Librarian runs as one non-root container: the published image
`ghcr.io/atabbott/mechanical-librarian`, or one you build from this
repository's `Dockerfile` and `compose.yaml`. It has one named `/data` volume,
one web port, a read-only root filesystem and no other services. Besides the
library's own state, the volume holds up to 8 GiB of downloaded covers kept for
reuse. The file keeps its largest size when covers are removed, so it can
stay near that bound; a test of repeated downloads measured it about 2% over
the covers it held.

This guide takes you to a running, claimed install. Settings
fields are defined in the [configuration reference](../reference/configuration.md);
the threat model is in [security](../architecture/security.md).

## Requirements

- Docker Engine 25 or newer and Docker Compose v2.24.4 or newer. The health
  checks use `start_interval`, which needs Docker Engine 25. Running from
  [the bootstrap file](#the-bootstrap-file) uses `environment: !reset` in
  `compose.override.yaml`, which needs Compose v2.24.4.
- For the published image, a Docker host that is Linux amd64.
- An Audiobookshelf server, 2.26.0 or later, and an API key for it.
- Your ebook and audiobook folders, readable on the Docker host.

## Install

From a release, download the bundle and `SHA256SUMS` from the
[latest release](https://github.com/atabbott/mechanical-librarian/releases/latest),
check the download and unpack it. The bundle's `INSTALL.md` has these steps
and the check ([`release/INSTALL.md`](../../release/INSTALL.md) in this
repository). From source, start from a clone of the repository. Then, in
that folder:

1. In `compose.yaml`, set `ML_ORIGIN` to the exact address your browser will
   use. The supplied value, `http://localhost:8080`, is right for a browser on
   the Docker host. For another machine or HTTPS, see
   [network access](#network-access).

2. Add your media folders: a read-only volume and an `ML_MOUNT_` variable for
   each. See [media mounts](#media-mounts).

3. Start it. From source, add `--build` to build the image first:

   ```text
   docker compose up -d
   ```

4. Read the setup claim token from the log and open the address you set in
   step 1. See [first-run setup](#first-run-setup).

Stop with `docker compose down`. Do not add `-v` unless you mean to delete all
application state.

The variables are listed in
[configuration: startup variables](../reference/configuration.md#startup-variables).
None holds an owner credential: you create the password in the browser. After
changing a variable, a port or a volume, run `docker compose up -d` again. It
creates the container again with the new values; `docker compose restart`
keeps the old ones. If a variable is misspelt or its value cannot be used, the
container does not start, and `docker compose logs mechanical-librarian` names
the variable.

## Media mounts

The container reads media through read-only bind mounts and never writes to
them. Each mount needs two things in `compose.yaml`:

1. A read-only volume:

   ```yaml
   volumes:
     - mechanical-librarian-data:/data
     - /srv/media/books:/media/books:ro
   ```

2. A variable that maps the path Audiobookshelf reports to the path inside
   the container:

   ```yaml
   environment:
     ML_ORIGIN: http://localhost:8080
     ML_MOUNT_BOOKS: /library/books:/media/books
   ```

   When Audiobookshelf runs in Docker, the path it reports is the one inside
   its own container, not the folder's path on the host.

   The mount is named after the end of the variable's name, in lower case:
   here, `books`. On a new install the name is yours to choose. When you move
   from the bootstrap file, use the name the mount has in the file. When both
   paths are the same, write the path once.

With the [bootstrap file](#the-bootstrap-file), the mapping is an entry in its
`mounts` list in place of the variable:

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
these mappings. To add a mount later, add both and run `docker compose up -d`.
A book in a library without a mount is not prepared; see
[mounts and media](../reference/configuration.md#mounts-and-media).

Never mount media writable and never mount the Docker socket. All library
changes go through Audiobookshelf's API.

## The bootstrap file

The same startup settings can come from a file in place of the variables. A
mount name with a hyphen cannot be written as a variable, so an install that
has one keeps its file. The fields are listed in
[configuration: bootstrap file](../reference/configuration.md#bootstrap-file).

1. Copy the [bootstrap example](../examples/review-bootstrap.json) beside
   `compose.yaml` and make it owner-only for the container user (UID 65532):

   ```text
   cp docs/examples/review-bootstrap.json review-bootstrap.json
   sudo chown 65532:65532 review-bootstrap.json
   sudo chmod 600 review-bootstrap.json
   ```

2. In `compose.override.yaml` beside `compose.yaml`, mount the file and clear
   the variables:

   ```yaml
   services:
     mechanical-librarian:
       environment: !reset {}
       volumes:
         - ./review-bootstrap.json:/run/secrets/review-bootstrap.json:ro
   ```

Mechanical Librarian does not start while the file is mounted and an `ML_`
variable is set, which is why the override clears them. `!reset` needs Docker
Compose 2.24.4 or later. The file is read at start: restart after an edit. It
may still carry a reviewer profile path from an earlier build, which
[has no effect](../reference/configuration.md#retired-reviewer-profile).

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
The modes are set here with variables in `compose.yaml`. The bootstrap file
and `config.json` have a field for each, named in
[startup variables](../reference/configuration.md#startup-variables).

### Plain HTTP on a trusted network

HTTP sends passwords, session cookies and metadata unencrypted. Use it only on
a network you control, or over a VPN. Never expose it to the internet.

To reach it from your LAN, change the `ports` line and `ML_ORIGIN` in
`compose.yaml` together. For a host at `192.0.2.10` (replace with your
address):

```yaml
ports:
  - "192.0.2.10:8080:8443"
environment:
  ML_ORIGIN: http://192.0.2.10:8080
```

The browser's "not secure" indicator is accurate for HTTP; there is nothing to
bypass.

### Direct HTTPS

Set `ML_ORIGIN` to an `https://` address, and set both
`ML_TLS_CERTIFICATE_FILE` and `ML_TLS_PRIVATE_KEY_FILE`. Mount those files
read-only at the paths you name, and publish the host port you want in the
`ports` line of `compose.yaml`. Use a certificate the browser already trusts.
The key must be an unencrypted PEM; passphrases are not supported.

### HTTPS through a reverse proxy

Set `ML_ORIGIN` to an `https://` address, leave both TLS variables out, and
list the proxy's exact address as seen by the container in
`ML_TRUSTED_PROXIES`. The proxy must:

- terminate browser-trusted TLS;
- send exactly one `X-Forwarded-Host` and one `X-Forwarded-Proto`, matching
  `ML_ORIGIN`;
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
can, all browsers share one allowance, and someone guessing passwords locks
you out for up to five minutes at a time. A reverse proxy listed in
`ML_TRUSTED_PROXIES` keeps clients apart through `X-Forwarded-For`.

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
   only those libraries and says why. Add the mount, run
   `docker compose up -d`, sign in with your password and check again.
5. **Choose metadata sources.** The sources that suit your libraries start
   ticked. Hardcover and Google Books each need an API key while they are on;
   untick any source you do not want.
6. **AI advice (optional).** Paste one key from Anthropic, OpenAI or
   OpenRouter. Setup tells the service by the key's prefix (`sk-ant-`,
   `sk-or-`, or for OpenAI an `sk-` key carrying OpenAI's own marker; any
   other key is refused before it is sent anywhere), checks the key and
   points cover review, description advice, the taste profile and
   suggestions at that service: Claude Sonnet, GPT Luna, or on OpenRouter GPT-6 Luna with Claude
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

If `/data/config.json` exists, it is the complete settings authority. The
startup variables, the bootstrap file and the settings store are not read. This is the case even if the file is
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
user, an invalid configuration file, startup variable or bootstrap file, or a
permission failure. It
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
canonical path. Each start first checks the whole database, which takes minutes
on a large library. While it does, the address shows a page that says so and
opens Mechanical Librarian when the check is done; the health endpoints answer
`503 checking` and every API request `503` with the code `checking`. If the
start refuses the database, the page stops with it. Requests to the page can
use only a small share of a processor, so they can't hold the check up for
long. A regeneration or a migration on start answers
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
`/health/owner`: it answers `503 needs_owner` until you act. While a start
checks the database it answers `503 checking`, so have the monitor allow for
that time, or match the word `needs_owner`. Setup mode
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

Mechanical Librarian needs at least 1 GiB of memory and half a processor core.
2 GiB, the `compose.yaml` default, and one core are recommended. With 768 MiB
it can fail to read an audiobook of 36 to 39 hours. With 512 MiB it fails to
read more long audiobooks and does not finish the upgrade of a 10,000-work
library. On half a core the first scan of a library takes about twice as long
as on one. An audiobook in more than one file must be readable from its
storage within ten minutes, so 1 GB of audio needs about 1.7 MB/s.

The server gives memory it no longer uses back to the system once a minute, so
its memory use falls again after busy periods. There is nothing to set.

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
and is compared again by itself, after a reviewer change, or at Scan now
([covers](review-case.md#covers)). Changing the reviewer invalidates current
advice but keeps its history.

**Out of credit.** A service that refuses for lack of credit, or at a spending
limit set on its account, is paused for every task: apart from a retry now and
then nothing more is sent to it, and books are prepared without its advice.
Activity and Settings →
Reviewer say so. While a cover comparison is waiting for that service, they
also give the time of the next automatic retry. Add credit or raise the limit,
then press **Check again** on its row in Settings → Reviewer. Once the service
answers, what it left unanswered is asked again
([covers](review-case.md#covers)).

**Daily limits.** Mechanical Librarian sends at most 5,000 cover comparisons
and 5,000 description requests a day, counted per UTC day across every
service, retries included. At a limit nothing more is sent for that task until
UTC midnight, and books are prepared without its advice; Activity and
Settings → Reviewer say when the limit was reached and when questions resume.
After midnight each question left out is asked once more by itself. In file
mode, `review.cover_observation_daily_requests` and
`review.description_rewrite_daily_requests` set the limits
([configuration](../reference/configuration.md#cover-advice)).

**Monthly limit.** Settings → Reviewer takes one amount in whole US dollars for
a UTC calendar month, across every task and service. It is off until you set
it. Each question is counted before it is sent, and then at the cost the
service reports or at the app’s own stated prices. If the service confirms
nothing, the question counts at the most it can cost. When the next question
does not fit what is left, books are prepared without new questions until the
month ends or you raise the limit. Tax, fees, a price changed since your
release and other use of the key are outside the figure. A limit set on the
service’s own account is the stronger one.

New questions found while Mechanical Librarian reads a library wait until the
read ends, and are then asked if their estimate fits what is left. Otherwise
Activity gives their estimate, and **Ask until the limit** asks them until the
limit is reached. The limit is kept in the database in file mode too
([ADR-0120](../architecture/decisions/0120-limit-what-the-reviewer-spends.md)).

**Upgrading from a build with Codex.** Earlier builds could also run a
contained Codex reviewer. A task you had given to Codex is off until you choose
a model for it in Settings → Reviewer; advice and history Codex
wrote stay readable. The image no longer creates or uses `/data/reviewer`, so
you may delete it, and a bootstrap file's `cover_reviewer_profile_file` is
accepted but has no effect.

**Description advice.** Configure this after setup:

1. Open Policy → Curation → Description advice. Review the three cleanup
   choices (all on by default) and press **Save description preferences**.
   Automatic application is off by default and has its own switch. With it on
   and Description set to Automatic in the policy, the adviser's text is
   written without asking. It can replace a description you have. Read some of your
   adviser's descriptions in Library before turning it on, and turn it off
   before you change adviser. The work's page can put a replaced description
   back only until a later scan opens a new case for the work, and never one
   with a link or formatting the app cannot write. Saving a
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
   own; only a description left out while its service was paused or at a
   daily or monthly limit is asked again by itself.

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
built. To read the notices from a running container:

```text
docker compose exec mechanical-librarian cat /opt/mechanical-librarian/licenses/THIRD-PARTY-NOTICES.txt
```

## Backups

Back up the stopped `/data` volume and keep your deploy-side files (your
`compose.yaml`, the bootstrap file or `config.json`, and every secret and TLS
file they name) under your encrypted secret-backup policy. The procedure is in
[backups and recovery](backups-and-recovery.md).
