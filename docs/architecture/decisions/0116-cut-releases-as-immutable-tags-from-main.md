# ADR-0116: Cut releases as immutable tags from main, through a short-lived release branch

- Status: proposed
- Date: 2026-12-24
- Owners: project maintainers
- Issues: #1349 (release model), #1352 (release automation, decided here),
  #94 (first release artifacts)
- Relates to: ADR-0005 (AGPL-3.0-or-later), ADR-0013 (clean schemas until
  the first production release), ADR-0108 (upgrade on start and its restore
  point)
- Supersedes: none
- Superseded by: none

## Context

Nothing has been released. The package version is `0.0.0`
(`src/mechanical_librarian/_version.py:3`, read by `pyproject.toml:133`),
milestones are internal checkpoints that are never tagged, and versioned
changelog sections start at 1.0.0 (`CHANGELOG.md:3-6`;
`docs/development/work-management.md:27-38`). There is no published image:
`compose.yaml:3-5` builds `mechanical-librarian:local` from source, and
Support, Compatibility and Upgrades all say so (`SUPPORT.md:3-7`,
`docs/reference/compatibility.md:87`, `docs/operations/upgrades.md:29`).
The only workflows are `public-gate.yml`, which runs on pull requests and
pushes to `main` with `contents: read` (`.github/workflows/public-gate.yml:3-10`),
and the weekly `scheduled-audit.yml`; neither pushes, signs or attests
anything.

Release engineering already states what a release must carry: a build in CI
from a tagged, reviewed commit; only tested architectures; embedded version,
commit, build time, schema compatibility and licence metadata; an SBOM,
provenance and a scan; immutable semantic-version tags and digests, with
`latest` only a pointer; signatures, checksums, changelog, migration notes and
known issues; the licence and notices; and a qualification list that ends with
the candidate running report-only before writes are recommended
(`docs/development/release-engineering.md:11-24`, `:36-40`). It does not say
how a release is cut. #1349 asks for that record before any release command
authority exists, with permanent develop or stable branches excluded, and
#1352 defers its own choice (release-please, and whether the changelog is
generated) to it.

The Route to 1.0 plan made these calls, and the owner did not object: one
record for #1349 and #1352; a hand-written changelog; release-please after
1.0; a small tag-triggered workflow; images on GitHub's container registry,
signed from Actions without a stored key, with an SBOM and provenance; a
release bundle; linux/amd64 only for 1.0 (decision 5, 15 Nov); and no
development pause, with a short-lived 1.0 branch cut at the release
candidate that takes only candidate fixes, where a fix that changes stored
shape restarts the settle.

Two facts constrain the mechanism. Release-please builds versions and notes
from Conventional Commits, and none of the 300 newest commit titles on `main`
follow that form (they are plain sentences such as "Update npm packages
(#2293)"). And ADR-0108 already gives every upgrade a verified restore point,
kept for 30 days, that the previous build can be started on
(ADR-0108, amendment #2187; `docs/operations/upgrades.md:186-270`).

## Decision

1. **`main` is the one integrated line.** Every change lands on `main`
   through the public gate. There is no develop or stable branch. Milestones
   stay delivery checkpoints; finishing one tags nothing, and only the
   maintainer decides which commit becomes a release.

2. **Versions.** After 1.0.0, semantic versioning applies to what an owner
   depends on: the container's behaviour, its stored state, its
   configuration and the supported platforms.
   - A **patch** (`X.Y.Z+1`) fixes defects. It may need a derived
     regeneration, which the container does on start, but it changes no
     ledger format and adds no setting.
   - A **minor** (`X.Y+1.0`) may add behaviour and settings and migrate the
     ledger on start.
   - A **major** is needed for anything an upgrade within the line cannot do
     unattended: a clean rebuild, a reset step the owner must confirm
     (ADR-0108 decision 8), dropping a supported platform or Audiobookshelf
     version, or removing a setting or command.
   An upgrade within one major line never needs a clean rebuild.

3. **Tags.** A release is an annotated Git tag `vX.Y.Z`; a release candidate
   is `vX.Y.Z-rc.N`, numbered from 1. Tags are never moved or deleted, and a
   tag that fails its checks is followed by the next number, not reused.
   Only the maintainer creates `v*` tags; no agent or workflow does. The
   tagged commit's `__version__` is the tag's version in its Python form
   (`v1.0.0-rc.1` is `1.0.0rc1`, `v1.0.0` is `1.0.0`).

4. **The release branch.** When a minor or major is ready for its candidate,
   `release/X.Y` is cut from `main`, and its first commit sets the version
   for `rc.1`. From then on it takes only fixes for the candidate, each made
   on `main` first and cherry-picked, unless `main` has changed that code;
   then the fix is made on the branch and a matching change goes to `main`
   the same day. Every change reaches the branch by pull request, through the
   same required checks as `main`. `main` carries on with the next minor.
   The branch takes patches for its line until the next minor is tagged, and
   nothing after that. Each new candidate is a new commit and tag; a fix that
   changes a stored shape (any ledger, derived, report or document version)
   restarts the candidate's settle.

5. **Promotion.** The final tag `vX.Y.0` is a commit whose only differences
   from the last qualified candidate are `_version.py` and the changelog
   date, so what settled is what ships. The image is rebuilt from that
   commit: every base image is pinned by digest (`Dockerfile:14`, `:47`,
   `:63-64`, `:75`) and every dependency by lockfile, so the rebuild differs
   from the candidate only in its version metadata.

6. **The release workflow** runs on a pushed `v*` tag and by hand, and does
   nothing visible outside the run unless the tag is real and a repository
   variable set by the maintainer says publish. Before building it refuses a
   tag that is not `vX.Y.Z` or `vX.Y.Z-rc.N`, a commit not on `release/X.Y`,
   a `__version__` that does not match, a final tag whose commit differs from
   its last candidate beyond decision 5, a version the registry already
   holds, and a commit whose required checks are not green. It then:
   - builds linux/amd64 only (arm64 joins once it qualifies there) from the
     tagged commit, with OCI labels for the version, commit, build time,
     licence (`AGPL-3.0-or-later`), source repository and the schema
     versions the build accepts;
   - scans the image with the pinned OSV scanner the public gate uses;
   - pushes it by digest to `ghcr.io/atabbott/mechanical-librarian`, tagged
     `X.Y.Z` (or `X.Y.Z-rc.N`), and moves `latest` only for a final release;
   - signs the image digest with keyless Sigstore signing from the workflow's
     own OIDC identity, and attaches an SPDX SBOM and SLSA build provenance as
     GitHub artifact attestations;
   - builds the release bundle (decision 7) with a `SHA256SUMS` file, signed
     the same way;
   - opens a draft GitHub Release, marked prerelease for a candidate, holding
     the bundle, checksums and signatures, with the version's changelog
     section, migration notes and known issues as its notes.
   The maintainer publishing that draft is the release. The repository turns
   on GitHub's immutable releases, so a published release's tag and assets
   cannot change. A verifier checks the image against the identity
   `https://github.com/atabbott/mechanical-librarian/.github/workflows/release.yml@refs/tags/vX.Y.Z`
   and the issuer `https://token.actions.githubusercontent.com`; the
   install docs give the commands.

7. **The release bundle** is what an owner downloads to install without the
   source: a compose file that runs the published image by digest with the
   same hardening as `compose.yaml`, every file that compose file names, the
   bootstrap example `docs/examples/review-bootstrap.json`, short install
   notes from `docs/operations/deployment.md`, and the licence and notices.
   It is qualified like the image: a fresh install from the bundle on a clean
   Docker host is part of release qualification. The build copies the
   project licence and the bundled font's licence into the package
   (`Dockerfile:66-67`); qualification also checks that the image and the
   bundle carry the notices of every third-party package compiled into the
   browser bundle. The tagged source is the corresponding source.

8. **Qualification.** A minor or major passes everything
   `docs/development/release-engineering.md:36-40` lists, the fresh install
   from the bundle, and a report-only settle of its candidate on the
   always-on machine until the queue is quiet. For 1.0.0 the settle must also
   meet the #1238 pass bar the owner sets. A patch passes the CI gates, an
   upgrade from the previous release in its line and from `X.Y.0`, and the
   backup and restore drill; it takes a candidate and a settle only when it
   changes a stored shape.

9. **Changelog.** `CHANGELOG.md` stays hand-written and is the authority for
   release notes. Each release has its own `## X.Y.Z` section, written in the
   pull request that sets its version. Release-please is not used for 1.0.
   It is reconsidered in its own record after 1.0, once merge titles follow a
   form it can read; this decides #1352 for now.

10. **Support window.** The newest release of the newest 1.x line gets
    fixes, as `SECURITY.md:33-34` states. An older line gets none once the
    next minor is tagged; its owners upgrade.

11. **Rollback.** A release is rolled back by starting the previous
    release's image by its tag or digest and, when the upgrade converted the
    database, putting back the restore point the upgrade took, as
    `docs/operations/upgrades.md` says, within its 30 days (ADR-0108,
    amendment #2187); after that, the owner's own backup. A release found bad
    after publication is never retagged: its notes and known issues say what
    is wrong, `latest` goes back to the last good release, and a patch
    follows.

12. **Emergency patch.** A fix for a vulnerability reported under
    `SECURITY.md` is prepared privately (a repository security advisory and
    its temporary private fork), merged to the supported release branch, and
    tagged as a patch without a candidate, after the patch checks in decision
    8. The same fix goes to `main` before the advisory is published.

## Consequences

### Positive

- Development never pauses: only the release branch is held while a
  candidate settles, and `main` keeps taking work.
- What the owner settled is what ships, and the workflow refuses anything
  else before it builds.
- An owner can verify any image or bundle without trusting a stored key, and
  roll back to the previous release with steps the product already has.
- Lanes keep titling merges as plain sentences; no commit-message form is
  imposed to suit a tool.

### Negative

- Candidate fixes are made twice when `main` has moved on, and a stored-shape
  fix restarts a settle that takes days.
- Release notes are hand-written for every release.
- One supported line means an owner who cannot upgrade gets no fixes.
- The maintainer has GitHub settings to make before the first tag: a tag
  ruleset limiting `v*` creation to the maintainer and forbidding update and
  deletion, the required checks on `release/*`, immutable releases on, the
  publish variable, and the package's public visibility.

### Neutral or deferred

- The compatibility, migration and restore promise for 1.x is published with
  1.0 (#57); this record says only that a clean rebuild needs a major.
  ADR-0013 still governs the stores ADR-0108 did not take over until then.
- arm64 images, release-please and a version shown inside the app are later
  decisions.
- Living docs change when this is built, not while it is proposed.

## Alternatives considered

### Tag `main` directly, with no release branch

Tagging a commit on `main` needs no branch, but `main` keeps taking features
and stored-shape changes during a settle of days to weeks, so either
development pauses or the settled commit is not the one that ships. The plan
chose no pause.

### Long-lived develop and stable branches

Excluded by #1349: every change would be merged twice for the whole life of
the project, not only during a candidate.

### Release-please from the start

It needs Conventional Commits, which no recent merge title follows, and it
generates the notes the changelog already holds by hand. Adopting it before
1.0 would change how every lane titles its merges for no release benefit.

### Promote the candidate's image digest unchanged

Re-tagging the last candidate's image would ship bytes identical to what
settled, but the image would report itself as a candidate. Decision 5 keeps
the source identical apart from the version instead.

### A stored signing key

A long-lived key must be kept secret, rotated and revoked. Keyless signing
binds each signature to the tag's workflow run, with nothing to leak.

## Validation

- The release workflow's contract test checks its triggers, permissions,
  pinned actions, the refusals in decision 6 and that nothing publishes
  without both the tag and the variable.
- A dry run on a throwaway tag in a scratch repository produces the image,
  SBOM, provenance, scan, bundle and checksums as run artifacts only.
- `1.0.0-rc.1` is cut by these steps, and the fresh-install check and the
  backup and restore drill run against its published image before 1.0.0.
- Before 1.0.0, a rollback from the candidate to the previous candidate with
  its restore point is run on a synthetic library.
