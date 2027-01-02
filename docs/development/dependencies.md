# Dependencies

This document says what each direct dependency may do, what any dependency
must satisfy, and how updates are proposed and merged. It records no version
numbers except for vendored and image artifacts that no lockfile covers.

Authorities:

- `pyproject.toml` and `frontend/package.json` define the direct dependencies.
- `uv.lock` and `frontend/package-lock.json` pin every installed version and
  integrity hash.
- `.github/renovate.json` bounds what update automation may propose.
- [What merging proves](../../CONTRIBUTING.md#what-merging-proves) lists the
  gate's checks.

`scripts/verify_dependency_authority.py` runs in `fast-source`. It fails when
`pyproject.toml` declares a dependency (runtime, any group, or the build
backend) with no grant below, or when a grant names a dependency the manifest
no longer declares. It checks that a grant exists, not that it is true, so
keep each grant in step with the code it describes.

## Reproducibility

- Manifests pin direct dependencies exactly; lockfiles pin everything else.
  Exact direct pins also stop lockfile maintenance from moving a direct
  dependency under a different update class. Change a manifest and regenerate
  its lockfile together.
- Build backends, toolchains, container image digests, GitHub Action SHAs and
  Playwright are exact pins too, because the lockfiles do not govern them.
- CI runs `uv lock --check`, locked or frozen uv operations, and `npm ci`.
- `project.requires-python` is a supported interpreter range, not a pin, and
  automation does not manage it.
- `.python-version` names the image's Python minor version, so `uv run` in a
  checkout has the image's Unicode data and the owner scripts can read a copy
  of the install's database. Automation does not manage it either; a parity
  test fails until it moves with the `Dockerfile`'s Python.
- Frontend manifest and lockfile bytes are build provenance, not semantic
  qualification identity ([ADR-0076](../architecture/decisions/0076-dependency-build-provenance.md)).

## Review criteria

Review every change against the resolved lockfile graph and installed
licence files.

- **Least authority.** No dependency gets a network client, filesystem handle,
  credential, database connection, media handle or mutation port beyond its
  grant. A package that needs more is a design decision, not an update.
- **Licence compatibility.** Every licence must be compatible with
  `AGPL-3.0-or-later`, and bundled licence texts must stay in installed
  distributions.
- **Closed closure.** No optional extra is installed. A multipart parser,
  template engine, CLI framework, settings loader, cache, session service,
  identity provider, second HTTP client or second server needs its own
  decision.
- **Development-only stays development-only.** A development dependency lives
  in a dependency group and is absent from `[project.dependencies]`, the wheel
  and sdist, the container image and production imports.

## Granted runtime authority

- **Pydantic** validates hostile input: the configuration document, owner
  settings, the setup and review APIs' request and response bodies, and
  reviewer responses and model output. It is reachable from
  unauthenticated HTTP, so review an update as a parser update. Pydantic
  Settings is not installed and no environment-variable loading is enabled.
- **HTTPX and HTTPcore** carry all application HTTP traffic except remote cover
  downloads: Audiobookshelf requests (`adapters/library_services/`), including
  the production writes (a metadata `PATCH` and a cover `POST`); metadata
  provider requests (`adapters/providers/`); and the reviewers
  (`adapters/reviewers/`).

  `infrastructure/security/credentials.py` builds the target and provider
  clients with `follow_redirects=False`, `trust_env=False`, `verify=True`, an
  explicit timeout, and one connection without keep-alive. Responses stream
  into a hard byte cap. The target client's `httpx.Auth` attaches the bearer
  token only to same-origin requests that are a `GET` on one of five read
  paths, a `PATCH` on `/api/items/{id}/media`, or a `POST` on
  `/api/items/{id}/cover`. The Hardcover token goes only to the fixed GraphQL
  URL. An optional Google Books API key, from the provider's secret file or a
  stored owner credential, goes only to the fixed Google Books URL in the
  `X-Goog-Api-Key` header, never in the URL. Every other provider client, and
  the raw-cover read, is credential-free. Each reviewer engine builds its own
  client (`adapters/reviewers/transport.py`), pinned to
  `https://openrouter.ai`, `https://api.anthropic.com` or
  `https://api.openai.com` with redirects refused and `trust_env=False`; it
  alone carries that service's key.

  HTTPX performs a write; it does not authorise one. Consent, backup
  readiness, exact-current plan validation, read-back verification and audit
  sit above it. HTTPX gets no persistence or database authority. The provider
  retry policy imports HTTPcore only to recognise the exact remote-disconnect
  cause HTTPX wraps.

  Remote cover downloads (`adapters/providers/remote_cover.py`) use their own
  `socket` and `ssl` transport, which pins each resolved address and
  revalidates every redirect hop. An HTTPX update does not reach them.
- **FastAPI and Starlette** provide `/api/v1` routing, deterministic OpenAPI,
  and ASGI request, response, cookie and middleware primitives. They receive
  only composed services and bounded DTOs. The web interface imports Starlette
  directly, so it is pinned beside FastAPI.
- **Uvicorn** runs one HTTP process with proxy headers and access logging off.
  It gets no target or provider credential. `infrastructure/security/review_protocol.py`
  subclasses Uvicorn's `h11_impl` protocol to enforce a connection-state
  invariant, so review a Uvicorn update as transport code.
- **Argon2-cffi** verifies the owner's Argon2id hash. It receives one submitted
  password and one PHC string; neither is logged, returned or stored in the
  application database.
- **Pillow** (MIT-CMU) is the only dependency that parses hostile media bytes.
  `bootstrap/cover_child.py` decodes a downloaded or target-supplied cover and
  encodes its bounded PNG preview in a one-shot child that first sets
  `RLIMIT_AS` 256 MiB, `RLIMIT_CPU` 30 seconds, `RLIMIT_NOFILE` 64,
  `RLIMIT_NPROC` 1 and `RLIMIT_CORE` 0, replaces the `socket` entry points, and
  on Linux applies the shared parser confinement
  ([parsers](../architecture/parser-confinement.md)); byte and pixel
  caps bound the input first. An image whose decoded pixels do not fit the
  address space answers `oversized`: JPEG and PNG fit at the 16,777,216-pixel
  cap, and so does a WebP of up to about 14 million pixels (3800 by 3800).
  Between that and the cap a WebP may not fit, and is then not read: it
  answers `oversized`, or `decode_failed` when libwebp itself runs out.
  `application/cover_packet_semantics.py` only decodes one digest-verified,
  report-bound preview and treats
  decompression-bomb and unidentified-image errors as rejection. Pillow gets no
  path, network, credential, database or write authority.

## Granted development-only authority

No development dependency is imported by the runtime package or receives a
credential, production path, private corpus or publication authority. Tests
use synthetic credentials, disposable databases and loopback HTTPS.

- `ruff`, `mypy`, `pytest` and `setuptools` read this repository's source and
  build its wheel, with no network from any gate command. `setuptools` is the
  build backend and produces the shipped artifact, so review its updates as
  build changes.
- **Playwright** drives the two browser tiers. `tests/browser/` launches the
  pinned release's own headless Chromium, the only third-party binary a
  required browser check starts; `tests/engines/` launches its Firefox and
  WebKit builds in a check that is not required.
  `scripts/verify_playwright_browser.py` records Chromium's tree digest and,
  before launch, refuses an unsupported platform or an unreadable, absent,
  empty or symlinked payload. Every page a test opens is served over loopback
  from synthetic fixtures, never from a real library.
- **Coverage** (Apache-2.0) measures line and branch execution for the
  test-value audit in [testing strategy](testing-strategy.md). Only a
  maintainer runs it, by hand. Its `.pth` hook traces subprocesses only when
  `COVERAGE_PROCESS_START` is set, and no documented command sets it. Do not
  enable subprocess tracing: it imports modules into children whose tests
  assert what they do not import.
- **mutmut** (BSD-3-Clause) is the mutation engine for the same audit and has
  the widest development grant: it rewrites this repository's source into the
  git-ignored `mutants/` and runs the suite against it. Only a maintainer runs
  it, through `scripts/generate_mutants.py` and the audit scripts in
  [testing strategy](testing-strategy.md). Mutated code loads only when
  `PYTHONPATH` names `mutants/src`.

  Neither coverage nor mutmut is a gate or ships, and neither has a threshold
  or score. The container installs with `uv sync --frozen --no-dev` and
  compiles what it installed, and the standard library, to bytecode in the
  image, because the running container cannot write any.
- **HTTPX2** is the in-process ASGI transport for `TestClient`; without it,
  `starlette.testclient` warns and `scripts/qualify_exact_artifact.py` fails.
  It is a separate distribution and import name from the runtime `httpx`, and
  its `httpx2-jsfetch` dependency installs only on `emscripten`.
- **Hypothesis** generates bounded in-memory parser and configuration test
  cases.

## Vendored typeface

The review workspace ships Inter's variable latin and latin-ext faces under
`frontend/src/fonts/`, copied unmodified from `@fontsource-variable/inter`
5.3.0 (integrity
`sha512-OupL48va4JNofb97w6NYeF9S7W/kHNKM0Er8Dem5nqi4jeOLrVJDoE8tZEpnMJmtkvNbB1EIPPwHcdkF6b1oUA==`).
No lockfile, licence allowlist or Renovate rule covers them.

| File | SHA-256 |
| --- | --- |
| `inter-latin-wght-normal.woff2` | `3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62` |
| `inter-latin-ext-wght-normal.woff2` | `34b9c504cab7a73e37b746343a449132e56cf7b5481af2cb81dc74dcff25c956` |

Inter is OFL-1.1. The package's licence text (SHA-256
`3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345`) is kept
unchanged under a provenance header in `LICENSES/Inter-OFL-1.1.txt`. That file
ships in the sdist and as a wheel `license-files` entry, so the package
declares `AGPL-3.0-or-later AND OFL-1.1`. A `license-files` entry keeps its
path under `.dist-info/licenses/`, and the artifact qualifiers refuse any
installed path naming `frontend`, so the file must stay outside `frontend/`.
The faces are served same-origin and get no authority. Update this table and
the licence header together.

The browser tests carry one test-only face,
`tests/browser/fonts/DejaVuSans-Bold-subset.ttf` (SHA-256
`d61157a5b9caa6c2f73aba7a5ff9d13ae4ca1b19d50a5a85745518f012a23e57`), so one
wrapping test does not depend on host fonts. Its provenance and licence are in
`tests/browser/fonts/LICENSE`. `tests/` never ships.

## Third-party notices

The `notices` stage of the `Dockerfile`, on the final stage's base image, runs
`scripts/write_third_party_notices.py` (standard library only) and writes two
files to `/opt/mechanical-librarian/licenses/`, as ADR-0116 decision 7
requires. `THIRD-PARTY-NOTICES.txt` holds every component's licence text,
each distinct text once, except a Debian package's, whose entry names the
package's `/usr/share/doc/<package>/copyright` file in the image. `third-party-inventory.json` lists each component
with its licence, text source and whether it is in the image. The same inputs
give the same bytes. The sections, in order:

- **FFmpeg.** The `ffprobe` build, with the URL and SHA-256 of its source
  release, which every release attaches, its `COPYING.LGPLv2.1` and `LICENSE.md`, and the Independent JPEG
  Group notice and acknowledgement its libjpeg-derived DCT code needs. The
  stage runs `ffprobe -L` and `-buildconf`, requires LGPL version 2.1 and
  refuses `--enable-gpl`, `--enable-nonfree` or `--enable-version3`.
- **Inter.** The OFL-1.1 text described above.
- **Browser interface packages.** A Vite plugin,
  `frontend/scripts/third-party-notices.mjs`, records every module in the
  built bundle and the licence file at each package's root. It fails the
  frontend build on a module it cannot attribute or a package without a
  licence file. It writes `frontend/build-notices/browser-packages.json`,
  outside `dist/`, which the asset bundle check keeps to the manifest and
  assets. Vite inlines a stylesheet's `@import` where the plugin cannot see
  it, so a frontend test fails if own CSS imports a package.
- **Python packages.** Every distribution in the virtual environment
  (`/opt/mechanical-librarian`), and the base image's own `pip`. Texts come
  from `.dist-info/licenses/` (PEP 639), else the legacy licence-named files.
  A file there or in the base image's site-packages that no RECORD lists must
  match a short reviewed list: virtualenv's activation scripts, which uv
  writes and which get virtualenv's MIT licence, or files without code such as `pyvenv.cfg` and
  the `python` links.
- **Code built into Python packages.** A distribution with compiled code (any
  ELF file it installs) needs a row in the script's reviewed table. Each
  library in its `<package>.libs/`, as in `pillow.libs/`, must map to a
  heading of the package's licence. pydantic-core's crates come from the
  CycloneDX SBOM in its wheel (PEP 770); each is downloaded from
  static.crates.io and checked against the SBOM's SHA-256. Build-only crates,
  compile-time macros and two crates built only for UEFI or WebAssembly
  targets are listed as not in the image, with the reason; any other crate
  counts as in the image, so the list errs towards too many. Its binary also
  contains the Rust standard library. The rustc commit it names must be in a
  reviewed table giving the Rust release and its `rust-src` archive's SHA-256;
  the archive, from static.rust-lang.org, is checked against both. The library
  gets the Rust project's `COPYRIGHT`, `LICENSE-MIT` and `LICENSE-APACHE`,
  and compiler_builtins also libm's musl-derived notices;
  each crate `std` depends on in its `Cargo.lock` gets its own licence files
  from `library/vendor/`, unless a reviewed table says why x86_64 Linux does
  not link it. Every crate path the binary names must belong to a crate listed
  as in the image. libffi (static in `cffi`) and libargon2 (in
  `argon2-cffi-bindings`) have no notice in their wheels; their texts, and
  virtualenv's, are kept under `scripts/third_party_notice_texts/` with a
  provenance header.
- **Python interpreter.** The stage downloads CPython's source release from
  www.python.org and checks it against the base image's `PYTHON_SHA256`. It
  takes `LICENSE`, the incorporated-software section of `Doc/license.rst`, and
  the texts a reviewed table maps the `sbom.spdx.json` packages to.
- **Debian packages.** Every installed package in the dpkg status file must
  have `/usr/share/doc/<package>/copyright`; each entry links to its source on
  snapshot.debian.org.

The image build therefore needs network access to static.crates.io,
static.rust-lang.org and www.python.org. When an update adds a native
distribution, a vendored library, an unmapped SBOM package, a crate without a
licence, a file no package lists or a new Rust toolchain (for example after
a pydantic-core update), the build stops and names it. Review the licence, or
the new standard library's crates, then add the row to the table in
`scripts/write_third_party_notices.py`. An empty or blank licence file also
stops the build, because it gives no notice.

## Frontend build graph

Node and npm are required at the exact `engines` versions in
`frontend/package.json`, and npm is installed explicitly from that manifest.
`scripts/build_frontend.py` refuses to build when the installed `node` or `npm`
version differs. Neither enters the runtime image. Node is MIT with
incorporated third-party notices; npm is Artistic-2.0. The lockfile binds every
integrity hash, `npm ci` runs without lifecycle scripts, and generated DTOs
come only from the committed OpenAPI document. The build gets no credential,
private data or runtime authority.

`npm run licenses` fails if a locked package lacks licence metadata or
declares a licence outside the allowlist in
`frontend/scripts/check-licenses.mjs`.

## Standard-library boundary

The application also relies on components it does not lock:

| Component | Supported boundary | SPDX licence | Authority |
| --- | --- | --- | --- |
| CPython | the `requires-python` range | Python-2.0 | standard runtime, bounded local parsing and processes |
| Expat via `xml.parsers.expat` | `EXPAT_VERSION >= 2.7.2`, checked before input is opened | MIT | event-driven XML tokenisation |
| zlib via `zipfile` | the version shipped with CPython | Zlib | stored and Deflate decoding |

`html.parser.HTMLParser` recovers XHTML and HTML from already selected member
bytes, with no URL resolution, network, extraction or rewrite. None of these
gets network, credential, database, reviewer, persistence, write or shell
authority, and none is a sandbox. Parser, recovery, projection, selection,
normaliser, vocabulary, extractor, limits and report versions are
compatibility identity ([ADR-0009](../architecture/decisions/0009-durable-epub-opening-evidence.md)).

A Python update that changes `unicodedata.unidata_version` requires a clean
rebuild of the report database; see schema admission in
[security architecture](../architecture/security.md).

## Automated updates

The Mend-hosted Renovate GitHub App proposes updates within
`.github/renovate.json`. Do not duplicate its pull requests with Dependabot.

- **Schedule.** New branches start in one weekly window (before 6am Monday,
  Europe/London). Branches behind `main` rebase and requalify any time.
- **Release age.** Ordinary releases wait seven days. Node, Python and uv
  images carry no release dates, so they are proposed at the first window.
  Vulnerability alerts skip the schedule and take the lowest fixed version,
  but follow the same auto-merge policy.
- **Limits.** At most five open branches and pull requests, and two new pull
  requests per hour. Renovate opens each pull request at once so the gate runs;
  opening it never authorises a merge.
- **Groups.** Minor and patch updates share one pull request per manager:
  Python packages, npm packages and GitHub Actions. One pull request per
  package overran the hourly limit in the weekly window. Each of Node, Python,
  uv and npm keeps its own group across all its declarations, and parity tests
  refuse a partial update. Playwright has its own group too (below).
- **Auto-merge.** Every managed update class, including lockfile maintenance,
  requests squash auto-merge, except any major update, a new Python minor, a
  replacement, Playwright or FFmpeg. Those need Dependency Dashboard
  approval and do not auto-merge.
- **FFmpeg.** The image builds FFmpeg from a source release checked against a
  SHA-256 in the `Dockerfile` that Renovate cannot compute. Renovate watches
  its version so a security release appears on the Dependency Dashboard. An
  approved pull request moves only `FFMPEG_VERSION`, so it fails until the
  checksum is updated by hand.
- **Playwright.** A Playwright update brings a newer Chromium, so it gets its
  own pull request and waits for approval. Approve it when someone can look
  into a browser-test failure: 1.64.1 failed the direct-route document count
  in `test_exact_built_shell_supports_every_direct_route_and_client_navigation`.

[Delivery and merging](slice-delivery.md#renovate-platform-auto-merge-exception)
says what an auto-merge must still pass, and
[work management](work-management.md#pull-requests-and-tracking) says why
Renovate pull requests carry no closing issue.

New or replacement dependencies, compatibility-policy changes, the Python
range, and moving the FFmpeg bundle are manual tracked
work.
Renovate publishes no releases.

To stop updates, set top-level `enabled` to `false` through a tracked pull
request. For urgent containment, a repository administrator may suspend or
uninstall the App and record that action. Close unwanted Renovate pull requests
unmerged; revert a merged one as a defect.

## Automated scanning

`dependency-audit`, a required public-gate job, scans `uv.lock` with a
digest-pinned OSV-Scanner on every pull request and push to `main`, failing
on any known advisory in runtime or development dependencies;
`.github/workflows/public-gate.yml` has the command, and
`.github/workflows/scheduled-audit.yml` reruns it weekly on `main`, together
with the frontend advisory check below. Frontend checks are in
[what merging proves](../../CONTRIBUTING.md#what-merging-proves).

The only way to hold a failure open is an `osv-scanner.toml` entry naming one
advisory, a reason and an expiry at most 90 days out; there is no severity
floor or package exclusion. The frontend's `npm audit` goes through the same
register: `scripts/verify_npm_advisories.py` fails on every reported advisory
the register does not hold open.
`tests/unit/test_security_scanning_contract.py` enforces the register and
checks that every workflow has `contents: read`, pins actions to commits and
sets `persist-credentials: false`.

`dependency-review`, a public-gate job that runs on pull requests only,
reviews the licence of every npm and Python dependency a pull request adds or
changes, in every scope, using GitHub's dependency graph. It fails on a
licence outside the frontend's accepted set in
`frontend/scripts/check-licenses.mjs` plus `MIT-CMU` and `PSF-2.0`. It also
accepts `Python-2.0.1` and `BSD-2-Clause-Views`, for any dependency, because
the dependency graph reports them for typing-extensions and uri-js;
`tests/unit/test_public_gate_contract.py` keeps the two lists in step. A
dependency with no detected licence is reported but does not fail. It does
not look up OpenSSF Scorecard results, and it does not check advisories: those stay with the two audits above and their one
register.

CodeQL's default setup analyses Python, TypeScript and workflows on every
pull request and push. The default-branch ruleset requires `dependency-review`
and CodeQL's `Analyze` checks to pass before a merge.

Not covered: triage and fixes, and extra secret scanning. The gate makes no
SBOM and does not scan the container image; the
[release workflow](release-engineering.md#release-workflow) does both.

## Automation security review

Renovate reads manifests, lockfiles, Dockerfiles, workflows, release metadata
and vulnerability alerts, and may create branches, commits, issues and pull
requests and request auto-merge. It gets no credential, production data or
deployment or registry secret; all dependencies are public.

Beyond the update policy above:

- only the `pep621` (Python, with `uv.lock`), `npm`, `dockerfile` and
  `github-actions` managers are enabled, plus `custom.regex` managers for the
  workflows' OSV scanner image, the release workflow's syft and registry
  images, and the `Dockerfile`'s FFmpeg version;
- Renovate pull requests get no Actions secrets or deployment authority;
- the gate scans `uv.lock` against OSV on every pull request and push to
  `main` (see the scanning boundary in
  [security architecture](../architecture/security.md)).

Repository policy cannot stop a compromised App misusing its repository
permissions. Restrict the installation to this repository, review its
permission changes before accepting them, and suspend it on any unexpected
activity.

Any automation failure (registry outage, lockfile conflict, failing check,
base drift) leaves the update unmerged. Recover by closing or rebasing the pull
request, fixing configuration through tracked work, or suspending the App. No
failure authorises a direct `main` write, a test bypass or production-service
access.
