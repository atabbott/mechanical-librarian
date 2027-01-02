# Release Engineering

The gates on this page apply to every release from 1.0.0. Decisions 8 and 12
of
[ADR-0116](../architecture/decisions/0116-cut-releases-from-main-on-a-temporary-release-branch.md)
say which gates a patch may skip. Milestones and their numbering are in
[Work management](work-management.md#milestones-and-checkpoint-versioning),
and the rules for persisted state are in
[Compatibility](../reference/compatibility.md).

## Build

- Build in CI from a tagged, reviewed commit, with a minimal runtime stage.
- Pin the base image and direct dependencies.
- Publish only architectures that were tested.
- Embed version, commit, build time, schema compatibility and licence metadata.
- Generate an SBOM and build provenance, and scan the final image.

## Publication

- Publish immutable semantic-version tags and digests; `latest` is only a
  convenience pointer.
- Sign images and artifacts, and publish checksums, SBOM, provenance,
  changelog, migration notes and known issues.
- Ship the `AGPL-3.0-or-later` licence and required third-party notices with
  every distribution.

## Release workflow

`.github/workflows/release.yml` builds releases the way
[ADR-0116](../architecture/decisions/0116-cut-releases-from-main-on-a-temporary-release-branch.md) decides. It runs in three ways:

- **A pushed `v*` tag.** A read-only job checks the tag against ADR-0116's
  refusals (`scripts/release_checks.py`), one of which needs every job of the
  public gate green on that commit, `other-engines` included, so a failed one
  is re-run first. It then builds linux/amd64 once from the
  tagged commit with no Actions cache (Buildx itself is downloaded fresh and
  its signature checked, never restored from a cache), labels it (version, commit, build time,
  licence, source, the checkout's own version, ledger format, derived
  version and every document version
  on the [compatibility page](../reference/compatibility.md)), generates an SPDX
  SBOM and the build's provenance, scans the image with the public gate's OSV
  scanner and register (and checks that OSV answered, since the scanner
  reports nothing when it cannot reach it), builds the release bundle, adds
  the FFmpeg source archive the `Dockerfile` pins, checked against its hash,
  and writes `SHA256SUMS`. It
  then rehearses the push and the signatures against a registry on the runner
  with a throwaway key, and keeps every file as a run artifact. Only when the
  repository variable `RELEASE_PUBLISH` is `true` and nothing was refused does
  a second job, in the `release` environment, push the image by digest with
  no tag, sign it and `SHA256SUMS` keylessly, attest the image's provenance
  and SBOM, and open a draft Release whose notes are the version's
  `CHANGELOG.md` section. A final promotes a candidate only if that candidate
  is itself an annotated tag on the release branch whose `__version__` is its
  own, and nothing is signed or drafted without the install bundle and the
  FFmpeg source. Scan
  findings do not stop it; the report is attached to the draft for the
  maintainer to judge before publishing. The scan reads only the image's
  Debian and Python packages. It does not see the FFmpeg build, the Python
  interpreter with the Expat it bundles, or the libraries compiled into
  Python wheels such as Pillow's, so compare those versions with their
  projects' latest releases too.
- **Publishing the draft.** The image the Release's `image.txt` names is
  checked against this workflow's signature for that tag, then tagged
  `X.Y.Z` (or `X.Y.Z-rc.N`). A final then moves `latest` only if it is the
  newest published final, so a patch to the previous line leaves it alone.
  Every job that moves `latest`, rollbacks included, waits its turn in one
  concurrency group and checks again inside it. GitHub keeps only one waiting
  job there, so a job shown as cancelled moved nothing: run it again.
- **By hand.** `dry-run` does what a tag does without publishing, for the
  checkout's own version (a development version `X.Y.Z.devN` rehearses as
  `X.Y.Z-rc.1`). It stays green when a tag would be refused, so read the
  refusals in its log or `release-checks.json` before tagging. `move-latest` points `latest` at an earlier
  published final after checking its signature. Every job that writes runs
  in the `release` environment.

Before the first tag the maintainer turns on immutable releases, adds a tag
ruleset that limits `v*` to the maintainer and forbids updates and deletion,
requires the public gate on `release/**`, creates the `release` environment
with the maintainer as its required reviewer, and only then sets
`RELEASE_PUBLISH`: GitHub makes a missing environment the first time a job names
it, with no reviewer, so nothing would wait for approval. The maintainer makes
the package public as soon as it exists, before publishing the first draft:
until then nobody else can pull the image. Anyone can check an image with:

```sh
cosign verify ghcr.io/atabbott/mechanical-librarian@sha256:<digest> \
  --certificate-identity https://github.com/atabbott/mechanical-librarian/.github/workflows/release.yml@refs/tags/vX.Y.Z \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-github-workflow-repository atabbott/mechanical-librarian \
  --certificate-github-workflow-trigger push
gh attestation verify oci://ghcr.io/atabbott/mechanical-librarian@sha256:<digest> \
  --repo atabbott/mechanical-librarian
```

and the release files with:

```sh
cosign verify-blob --bundle SHA256SUMS.sigstore.json \
  --certificate-identity https://github.com/atabbott/mechanical-librarian/.github/workflows/release.yml@refs/tags/vX.Y.Z \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  SHA256SUMS
sha256sum --check SHA256SUMS
```

## Release bundle

Each release carries a bundle beside its image, written by
`scripts/assemble_release_bundle.py` for the published image digest:
`mechanical-librarian-X.Y.Z-bundle.tar.gz` and its `SHA256SUMS` line. The
tarball holds the install notes from `release/INSTALL.md`, the licences, the
image's third-party notices, under `LICENSES/`, from the folder given with
`--licences-from`, and this repository's `compose.yaml` with its build replaced
by that digest. Its one other setting is a fixed project name,
`mechanical-librarian`: Compose otherwise names a project after its folder, and
the next release's folder would start on an empty data volume. An owner
installs by editing that `compose.yaml` alone. The same inputs and
`SOURCE_DATE_EPOCH` give the same bytes with the same Python and zlib.

`scripts/check_fresh_install.py --image <local image>` copies the notices out
of the image to build the bundle and installs it on the Docker host it runs
on, making the install notes' edits to `compose.yaml` and running their
commands in an empty folder, against a throwaway Audiobookshelf at the oldest
supported version. It completes setup with no metadata source or reviewer, so
nothing is sent to a source or an AI service, and prints a JSON verdict: the
book was prepared and nothing was written, health answers, the container runs
with Compose's hardening, the install notes' `ports` line for another machine
leaves that one binding, the project and its data volume keep their fixed
names, and the running image's licence files, notices included, equal the
bundle's. It needs a free `127.0.0.1:8080` and Docker's containerd image store,
and removes what it created, also when stopped with SIGTERM, except the pulled
Audiobookshelf image.

## Upgrades

An upgrade validates the current schema and free space, makes or verifies a
backup, takes an upgrade lock, migrates transactionally where possible,
validates the result, records it, and starts background work only after
readiness passes. A failed migration leaves writes disabled and reports how
to recover.

## Release qualification

All CI gates pass; upgrades from every supported prior release pass
(`scripts/upgrade_rehearsal.py`, once per release, with that release as
`--previous-source-sha`); a backup and restore drill passes
(`scripts/backup_restore_drill.py`, with the previous release as
`--previous-source-sha`; when that release has the candidate's
`DERIVED_VERSION` and `LEDGER_FORMAT_VERSION` its rollback case reports
`"restore_point": false`, so run it again with the newest earlier release where
either differs, to roll back through a restore point); container security and
secret-isolation tests pass; synthetic end-to-end curation passes;
documentation matches the artifacts; and the release candidate has run in
report-only mode before production writes are recommended.
