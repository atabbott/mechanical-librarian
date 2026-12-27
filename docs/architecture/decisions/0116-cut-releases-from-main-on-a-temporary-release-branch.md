# ADR-0116: Cut releases from main and tag them on a temporary release branch

- Status: accepted (2026-12-24, the owner's own answer), as drafted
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
pushes to `main` with `contents: read`
(`.github/workflows/public-gate.yml:3-10`), and the weekly
`scheduled-audit.yml`; neither pushes, signs or attests anything.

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
(ADR-0108, amendment #2187; `docs/operations/upgrades.md:186-277`).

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
     (decision 8 of ADR-0108's upgrade-on-start amendment), dropping a
     supported platform or Audiobookshelf version, or removing a setting or
     command.

   An upgrade from any earlier release of the same major never needs a clean
   rebuild; decision 8 says which upgrades are tested. The one patch allowed
   to migrate the ledger on start is a security fix that cannot be made
   without it (decision 12).

3. **Tags and versions.** A release is an annotated Git tag `vX.Y.Z`; a
   release candidate is `vX.Y.Z-rc.N`, numbered from 1. Tags are never moved
   or deleted. A tag whose commit the workflow refuses, or whose image fails
   the scan or qualification, is followed by the next number, not reused: a
   failed `vX.Y.0` becomes `vX.Y.1`, qualified as that minor's first release
   (decisions 5 and 8). Only a run that failed for a reason outside the
   commit, such as a registry outage, is run again on the same tag. Only the
   maintainer creates `v*` tags; no agent or workflow does. The tagged
   commit's `__version__` is the tag's version in its Python form
   (`v1.0.0-rc.1` is `1.0.0rc1`, `v1.0.0` is `1.0.0`).
   `main` carries the next minor's development version (`1.1.0.dev0` once
   `release/1.0` is cut), so no build from `main` reports a released number.

4. **The release branch.** When a minor or major is ready for its candidate,
   `release/X.Y` is cut from `main`; its first commit sets the version for
   `rc.1`, and a pull request to `main` sets `main`'s development version.
   From then on the branch takes only fixes for the candidate, each made on
   `main` first and cherry-picked, unless `main` has changed that code; then
   the fix is made on the branch and a matching change goes to `main` the
   same day. The release's changelog section is written on `main` and
   cherry-picked the same way, so `main`'s changelog holds every release.
   Every change reaches the branch by pull request, through the same
   required checks as `main`, and the public gate also runs on each push to
   `release/**`. `main` carries on with the next minor. Candidates and
   patches are tagged on the branch. Each new candidate is a new commit and
   tag; a fix that changes a stored shape (any ledger, derived, report or
   document version) restarts the candidate's settle. The branch is
   temporary: it takes patches until 30 days after the next minor is tagged
   (decision 10), and nothing after that.

5. **Promotion.** A minor's first published final, `vX.Y.0` or a patch that
   replaces an unpublished one, is refused unless a candidate of that minor
   exists, and it may differ from the minor's newest candidate only in
   `_version.py` and `CHANGELOG.md`; a real fix after a failed `vX.Y.0`
   therefore takes its own `vX.Y.1-rc.1`. A later patch that has candidates
   may differ from its newest only in those two files. So the source that
   settled is the source that ships. Known issues and migration notes found
   during the settle go in the changelog section. The image is rebuilt from
   that commit. Base images are pinned by digest (`Dockerfile:14`, `:47`,
   `:63-64`, `:75`) and dependencies by lockfile, but the ffprobe build stage
   installs its compilers from Debian's current packages (`Dockerfile:17-20`),
   so the rebuild is not byte-identical; decision 8 checks the final image
   itself.

6. **The release workflow** runs on a pushed `v*` tag, on a published
   release, and by hand. It changes nothing outside the run unless the tag
   is real and a repository variable set by the maintainer says publish.
   Before building it refuses a tag that is not `vX.Y.Z` or `vX.Y.Z-rc.N`, a
   commit not on `release/X.Y`, a `__version__` that does not match, a final
   that breaks decision 5, a version tag the registry already holds, and a
   commit whose public-gate run is not green. It then:
   - builds linux/amd64 only (arm64 joins once it qualifies there) from the
     tagged commit, with OCI labels for the version, commit, build time,
     licence (`AGPL-3.0-or-later`), source repository and the schema
     versions the build accepts;
   - scans the image with the pinned OSV scanner the public gate uses;
   - pushes it to `ghcr.io/atabbott/mechanical-librarian` by digest only,
     with no tag;
   - signs that digest with keyless Sigstore signing from the workflow's own
     OIDC identity, and attaches an SPDX SBOM and SLSA build provenance as
     GitHub artifact attestations;
   - builds the release bundle (decision 7) with a `SHA256SUMS` file, signed
     the same way;
   - opens a draft GitHub Release, marked prerelease for a candidate, holding
     the bundle, the FFmpeg source archive (decision 7), checksums and
     signatures, with the version's changelog section as its notes.

   The maintainer publishing that draft is the release. Publishing starts the
   workflow's second mode, which builds and signs nothing: it tags the
   digest the release's compose file pins `X.Y.Z` (or `X.Y.Z-rc.N`) and,
   for a final release, moves `latest`. A run that fails before publication
   has put no image tag on anything. Run by hand, the workflow either is a
   dry run, which builds, scans and bundles but does not push, sign or
   attest, and keeps everything as run artifacts; or, given a published
   version, points `latest` at it (decision 11). The repository turns on
   GitHub's immutable releases, so a published release's Git tag and assets
   cannot change; the registry has no such setting, so image tags are held
   by the refusal above and owners pin digests. A verifier checks the image
   against the identity
   `https://github.com/atabbott/mechanical-librarian/.github/workflows/release.yml@refs/tags/vX.Y.Z`
   and the issuer `https://token.actions.githubusercontent.com`; the install
   docs give the commands.

7. **The release bundle** is what an owner downloads to install without the
   source: a compose file that runs the published image by digest with the
   same hardening as `compose.yaml`, every file that compose file names, the
   bootstrap example `docs/examples/review-bootstrap.json`, short install
   notes from `docs/operations/deployment.md`, and the licences and notices.
   The image and the bundle carry the licence and notice of every
   third-party component they contain: the Python dependencies, the packages
   compiled into the browser bundle, the bundled font (`LICENSES/`), and
   FFmpeg's `ffprobe` (built without GPL parts, so LGPL), with the FFmpeg
   source release the Dockerfile pins (`Dockerfile:15-16`). Corresponding
   source is the tagged source plus that FFmpeg release, whose archive every
   release attaches (#2909).

8. **Qualification.**
   - A minor or major, and a patch that replaces a minor's unpublished
     `vX.Y.0` (decision 5), passes everything
     `docs/development/release-engineering.md:36-40` lists, a fresh install
     from the bundle on a clean Docker host, and a report-only settle of its
     candidate on the always-on machine until the queue is quiet. For 1.0.0
     the settle must also meet the #1238 pass bar the owner sets.
   - "Upgrades from every supported prior release" means from the previous
     release and from the newest release of each earlier minor of the same
     major.
   - Any other patch passes the CI gates, the same upgrades and the
     backup and restore drill. It takes a candidate and a settle only when it
     changes a stored shape, except under decision 12.
   - Every final image, rebuilt under decision 5, passes the fresh install
     and an upgrade from the previous release on its own digest before the
     maintainer publishes its draft.

9. **Changelog.** `CHANGELOG.md` stays hand-written and is the authority for
   release notes. Each release has its own `## X.Y.Z — Outcome` section,
   heading in today's form (`CHANGELOG.md:22`); the release date is the
   GitHub Release's. Release-please is not used for 1.0. It is reconsidered
   in its own record after 1.0, once merge titles follow a form it can read;
   this decides #1352 for now.

10. **Support window.** The newest release of the newest 1.x line gets
    fixes, as `SECURITY.md:33-34` states. For 30 days after a new minor is
    tagged, the previous line still takes security fixes and fixes for
    defects the maintainer judges serious, so an owner who rolls back within
    those 30 days (with the restore point, decision 11) still gets fixes.
    After that the previous line gets none.

11. **Rollback.** A release is rolled back by starting the previous
    release's image by its tag or digest and, when the upgrade converted the
    database, putting back the restore point the upgrade took, as
    `docs/operations/upgrades.md:186-277` says, within its 30 days (ADR-0108,
    amendment #2187); after that, the owner's own backup. A release found bad
    after publication is never retagged: its notes say what is wrong, the
    maintainer points `latest` back to the last good release by a manual run
    of the release workflow, and a patch follows.

12. **Emergency patch.** A fix for a vulnerability reported under
    `SECURITY.md` is prepared privately, in a repository security advisory's
    temporary private fork. CI cannot run there, so its merge into the
    supported release branch is the one exception to decision 4: the
    maintainer merges it, and the full public gate runs on that push before
    the tag. It is tagged as a patch without a candidate or settle, even when
    it changes a stored shape or the ledger format (decision 2); then the
    upgrades and the backup and restore drill in decision 8 run on its final
    image, and its notes say the settle was skipped. The same fix goes to
    `main` before the advisory is published.

## Consequences

### Positive

- Development never pauses: only the release branch is held while a
  candidate settles, and `main` keeps taking work.
- The source that settled is the source that ships, the workflow refuses
  anything else before it builds, and no image tag moves until the
  maintainer publishes.
- An owner can verify any image or bundle without trusting a stored key, and
  roll back to the previous release with steps the product already has.
- Lanes keep titling merges as plain sentences; no commit-message form is
  imposed to suit a tool.

### Negative

- Candidate fixes and changelog sections are made twice, on `main` and the
  branch, and a stored-shape fix restarts a settle that takes days.
- Release notes are hand-written for every release.
- For 30 days after each minor, two lines take fixes.
- An emergency patch that changes a stored shape ships without a settle.
- Upgrade qualification grows with every minor.
- The maintainer has GitHub settings to make before the first tag: a tag
  ruleset limiting `v*` creation to the maintainer and forbidding update and
  deletion, the required checks on `release/**`, immutable releases on, the
  publish variable, and the package's public visibility.

### Neutral or deferred

- The compatibility, migration and restore promise for 1.x is published with
  1.0 (#57); this record says only that a clean rebuild needs a major.
  ADR-0013 still governs the stores ADR-0108 did not take over until then.
- arm64 images, release-please and a version shown inside the app are later
  decisions.
- Living docs, `SECURITY.md`'s support line and the public gate's triggers
  change when this is built, not while it is proposed.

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
  pinned actions, the refusals in decision 6, that nothing publishes without
  both the tag and the variable, that no image tag or `latest` moves before
  the release is published, and that the published mode builds and signs
  nothing.
- A dry run on a throwaway tag in a scratch repository produces the image,
  SBOM, scan, bundle and checksums as run artifacts only; signing and
  attestation are first exercised by `1.0.0-rc.1`.
- `1.0.0-rc.1` is cut by these steps, and the fresh-install check and the
  backup and restore drill run against its published image before 1.0.0.
- Before 1.0.0, a rollback from the candidate to the previous candidate with
  its restore point is run on a synthetic library.
