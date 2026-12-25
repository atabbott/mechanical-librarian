# Release Engineering

No release has been published. The gates on this page apply from 1.0.0, the
first public release. Checkpoint numbering before then is in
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

## Release bundle

Each release carries a bundle beside its image, written by
`scripts/assemble_release_bundle.py` for the published image digest:
`mechanical-librarian-X.Y.Z-bundle.tar.gz` and its `SHA256SUMS` line. The
tarball holds this repository's `compose.yaml` with only its build replaced by
that digest, the install notes from `release/INSTALL.md` and the licences. It
also holds the image's third-party notices, under `LICENSES/`, from the folder
given with `--licences-from`. An owner installs by editing that `compose.yaml`
alone. The same inputs and `SOURCE_DATE_EPOCH` give the same bytes with the
same Python and zlib.

`scripts/check_fresh_install.py --image <local image>` copies the notices out
of the image to build the bundle and installs it on the Docker host it runs
on, making the install notes' edits to `compose.yaml` and running their
commands in an empty folder, against a throwaway Audiobookshelf at the oldest
supported version. It completes setup with no metadata source or reviewer, so
nothing is sent to a source or an AI service, and prints a JSON verdict: the
book was prepared and nothing was written, health answers, the container runs
with Compose's hardening, the install notes' `ports` line for another machine
leaves that one binding, and the running image's licence files, notices
included, equal the bundle's. It needs a free `127.0.0.1:8080` and Docker's
containerd image store, and removes what it created, also when stopped with
SIGTERM, except the pulled Audiobookshelf
image.

## Upgrades

Once a release supports upgrades, an upgrade validates the current schema and
free space, makes or verifies a backup, takes an upgrade lock, migrates
transactionally where possible, validates the result, records it, and starts
background work only after readiness passes. A failed migration leaves writes
disabled and reports how to recover.

## Release qualification

All CI gates pass; upgrades from every supported prior release pass
(`scripts/upgrade_rehearsal.py`, once per release, with that release as
`--previous-source-sha`); a backup
and restore drill passes (`scripts/backup_restore_drill.py`, with the previous
release as `--previous-source-sha`; when that release has the candidate's
`DERIVED_VERSION` and `LEDGER_FORMAT_VERSION` its rollback case reports not
applicable, so run it again with the newest earlier release where either
differs, to roll back through a restore point); container security and secret-isolation tests pass;
synthetic end-to-end curation passes; documentation matches the artifacts; and
the release candidate has run in report-only mode before production writes are
recommended.
