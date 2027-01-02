# Contributing

Thank you for helping build Mechanical Librarian. Correctness, safety and
clarity come before feature count or speed.

Read [PRODUCT.md](PRODUCT.md) for the product boundary and the
[architecture overview](docs/architecture/overview.md) for the layering rule.
Open a discussion or design issue before you implement a new library-service
or AI adapter, a persisted-schema or public API change, a new write path,
embedded media-file updates, an authentication change, a new background
execution model, or a dependency that changes the container or threat model.

## Principles

- Prefer small, complete changes with clear contracts.
- Keep domain behaviour independent of frameworks and vendors.
- Make failure states explicit and testable, and keep work idempotent and safe
  to retry.
- Never treat a network or provider failure as negative metadata evidence.
- Never let AI confidence alone justify a production write.
- Record provenance for every derived value and decision.

## Repository layout

```text
src/mechanical_librarian/
├── domain/          # values and rules; no I/O
├── application/     # orchestration and the ports adapters implement
├── adapters/        # Audiobookshelf, providers, evidence extractors, reviewers, SQLite
├── infrastructure/  # configuration, first boot, security
├── interfaces/      # CLI and the authenticated web workspace
└── bootstrap/       # composition and entry points
frontend/            # the React owner workspace
workbench/           # source-only contributor scenarios, never installed
tests/               # unit, integration, architecture, installed, browser and slow tiers
```

## Your first pull request

You need [uv](https://docs.astral.sh/uv/) 0.13.0 or later, which runs the checkout
on the image's Python, 3.15, from `.python-version`; 3.13 and 3.14 also work. On a
machine without Python 3.15, an older uv installs a pre-release. You also need the
exact Node and npm versions pinned in `frontend/package.json` (`engines`), for
frontend work and for the fast tests: the fast tier builds the wheel, and the
wheel build refuses any other version. Run the formatting, lint, type and fast
test commands below, open a pull request that closes an issue, and CI does the
rest. The slice and tracker rules in the process documents govern maintainer
delivery; for an outside contribution, a clear issue and a focused pull request
are enough.

Some issues quote a "retained snapshot": a private measurement run over the
maintainer's own library. Issues and pull requests quote such runs only as
aggregates, and the snapshots themselves never enter the repository.

## Backend setup

Do not install project tools globally.

```text
uv lock --check
uv run python scripts/run_test_tier.py fast
uv run ruff format --check src tests scripts
uv run ruff check src tests scripts
uv run mypy src tests scripts
```

`uv run ruff format src tests scripts` and
`uv run ruff check --fix src tests scripts` apply fixes. ruff and mypy (strict)
are configured only in `pyproject.toml`, which records the reason beside every
relaxation; do not add a silent one. Suppress a finding only where the code is
right and the tool is wrong, inline and with a reason:

```text
result = handler()  # type: ignore[arg-type]  # reason: <why this is sound>
```

The fast tier compares three committed references with the code and fails when
any of them drifts. After a review API change, regenerate the OpenAPI document
from the repository root, then rerun the frontend checks, whose API types come
from it. When what the server sends to the browser changes, regenerate the
browser wire fixtures under `frontend/tests` with
`ML_WRITE_WIRE_FIXTURES=1 uv run pytest tests/unit/test_browser_wire_fixtures.py`.
After a configuration model change, regenerate the configuration schema:

```text
uv run python scripts/generate_review_openapi.py
uv run python scripts/generate_configuration_schema.py
```

They rewrite `docs/reference/review-openapi-v1.json` and
`docs/reference/config.schema.json`; commit the result with the change. After
any version move, `uv run python scripts/compatibility_versions.py --write`
rewrites the version identifiers on the compatibility page.

When the dependency graph changes, update `pyproject.toml` and `uv.lock`
together, and add the dependency's grant to
[dependencies](docs/development/dependencies.md). The
[testing strategy](docs/development/testing-strategy.md) covers the installed,
browser, slow and complete qualification tiers.

## Frontend setup

The workspace in `frontend/` uses the exact Node and npm versions in
`frontend/package.json`:

```text
cd frontend
npm install --global --ignore-scripts "npm@$(node -p 'require("./package.json").engines.npm')"
npm ci --ignore-scripts
npm run typecheck
npm run lint
npm test
npm run build
```

Each of those commands regenerates the API types from
`docs/reference/review-openapi-v1.json` first. `npm run lint` also checks
Prettier formatting and `npm run format` fixes it. Keep formatting-only changes
in their own commit, for Python and TypeScript alike.

## Pull requests

- Link the issue the pull request closes (`Closes #N`).
  [Work management](docs/development/work-management.md) covers issues and the
  narrow `tracking-exempt` exception.
- New functionality crossing several layers is delivered as a functional
  slice; everything else is one focused pull request. See
  [delivery and merging](docs/development/slice-delivery.md).
- Explain the problem and the resulting behaviour, and its user, data,
  security and operational impact.
- Test success, failure, retry and idempotency where they apply.
- Update the documentation the change makes stale, in the same pull request,
  and edit it in place rather than appending history. Add a changelog entry for
  user-visible behaviour and an ADR for a durable architectural decision. See
  [documentation standards](docs/development/documentation-standards.md).
- A persisted-schema change declares **Derived regeneration
  required** when it changes only derived state, with a new `DERIVED_VERSION`;
  **Index update** when it changes only plain indexes on derived tables, with
  a new index pin;
  **Ledger migration** when it changes the ledger, with a new
  `LEDGER_FORMAT_VERSION`, one migration step from the previous version and
  that version's frozen fixture. When a ledger change cannot keep the meaning
  of some ledger tables, that step is a reset step, which names the tables it
  empties and runs only once the owner confirms it with the owner password;
  **Clean rebuild required** is left for a change that cannot keep a table no
  reset may empty, with its own decision record
  ([ADR-0108](docs/architecture/decisions/0108-ledger-and-derived-state.md#amendment-the-reset-step-is-built-before-its-first-use-2156)).
  Decision 2 of
  [ADR-0116](docs/architecture/decisions/0116-cut-releases-from-main-on-a-temporary-release-branch.md)
  says which release may carry each: a derived regeneration in any release,
  a ledger migration in a minor, and a reset step or a clean rebuild only in
  a major. A security patch that cannot avoid a ledger migration may carry
  one. An index update may go in any release.
- Keep unrelated refactoring out, and never weaken a test, type, linter or
  safety gate to make a change pass.
- Pass every check below.

Use the defect form for a failure to meet an accepted contract in a build
that was not released, and the bug form for something that worked in, or
shipped in, a supported release. Report
suspected vulnerabilities privately, as [SECURITY.md](SECURITY.md) describes.

## What merging proves

`.github/workflows/public-gate.yml` is the only gate workflow. It runs every
`gate` check below on each pull-request head and again on each merged commit
of `main` and of a `release/X.Y` branch, except `dependency-review`, which
compares a pull request with its base and so runs on pull requests only. The
`main` branch ruleset also requires three CodeQL checks, `Analyze (actions)`,
`Analyze (javascript-typescript)` and `Analyze (python)`, which GitHub's
default code-scanning setup runs with no workflow file in the repository.
`.github/workflows/scheduled-audit.yml` reruns its dependency audit on `main`
each week and gates nothing, and `.github/workflows/release.yml` builds a
release from a tag and gates nothing
([release engineering](docs/development/release-engineering.md#release-workflow)).
`maintainer-manual` checks are run by hand or in review. The third column is
exact text from the workflow for a gate check, and text deliberately absent
from it for a manual one, so the table can be checked against the workflow.

| Check | Enforced by | Command or job |
| --- | --- | --- |
| Lockfile currency | gate | `uv lock --check`, in all five qualification jobs |
| Python formatting | gate | `uv run ruff format --check src tests scripts` in `fast-source` |
| Python lint | gate | `uv run ruff check src tests scripts` in `fast-source` |
| Python typing | gate | `uv run mypy src tests scripts` in `fast-source` |
| Documentation reachability, relative links, the ADR index, issue-free headings, the word budget, whole changelog entries and current version identifiers on the compatibility page | gate | `scripts/verify_documentation_integrity.py` in `fast-source` |
| Every direct Python dependency in `pyproject.toml` carries an authority grant, and no grant outlives its dependency | gate | `scripts/verify_dependency_authority.py` in `fast-source` |
| Frontend typing, lint, formatting and Vitest suite | gate | `npm run typecheck`, `npm run lint`, `npm test`; `npm run lint` is what fails on unformatted source |
| Frontend licence inventory and dependency advisories | gate | `npm run licenses`, `scripts/verify_npm_advisories.py` (npm audit through the advisory acceptance register) |
| The exact Node and npm toolchain, checked in `fast-source`, each browser shard and `other-engines`; wheel builds in other jobs refuse other versions through `scripts/build_frontend.py` | gate | `test "$(node --version)"` and `test "$(npm --version)"` in `fast-source`, each browser shard and `other-engines` |
| DTO generation is deterministic | gate | `cmp "$RUNNER_TEMP/a/review-api.d.ts"` in `fast-source` |
| Decoder generation is deterministic | gate | `cmp "$RUNNER_TEMP/a/review-api-response.d.ts"` and `cmp "$RUNNER_TEMP/a/review-decoders.ts"` in `fast-source` |
| The asset build is reproducible | gate | `diff -r "$RUNNER_TEMP/frontend-build-a"` in `fast-source` |
| Generating everything leaves the tree clean | gate | `git diff --exit-code` in `fast-source` |
| Unit, integration and architecture tests | gate | `scripts/run_test_tier.py fast` in `fast-source` and its three shard jobs |
| Committed OpenAPI and configuration schemas still match the code | gate | the fast tier |
| Workflow permissions and the advisory acceptance register | gate | the fast tier |
| Wheel identity, archive and installed record integrity, payload equality, installed console | gate | `scripts/qualify_exact_artifact.py` in `exact-installed` |
| Required installed test tier, run by the isolated wheel's interpreter | gate | `--test-tier required` in `exact-installed` |
| The Chromium payload is well formed, its digest is recorded, and it starts on the runner's own libraries | gate | `scripts/verify_playwright_browser.py` in each browser shard |
| Browser tier against that recorded payload, split across three shard jobs | gate | `scripts/run_test_tier.py browser --shard` in each browser shard |
| The required `protected-browser` check passes only when every browser shard passed | gate | `test "$SHARDS" = success` |
| Setup, the main journeys and the faults fixed so far, in Playwright's Firefox and WebKit. The ruleset does not require it, so a failure is reported and does not block a merge | gate | `scripts/run_test_tier.py other-engines` in `other-engines` |
| The shipped container image builds from the exact revision, restoring unchanged layers from the Actions cache, which only a push to `main` or a release branch writes | gate | `docker/build-push-action` with `tags: mechanical-librarian:gate`, `cache-from: type=gha`, and `cache-to` set to `type=gha,mode=max` only when `github.event_name == 'push'`, in `container-image` |
| The probe tier runs the image's own pinned binary, never the runner's | gate | `docker create mechanical-librarian:gate`, `docker cp`, `docker rm`, `sudo install -m 0755 "$RUNNER_TEMP/ffprobe" /usr/local/bin/ffprobe`, the `FFMPEG_VERSION` readback with `ffprobe -version`, and the removal of `/usr/bin/ffprobe`, in `container-image` |
| Real-probe execution over generated media | gate | `scripts/run_test_tier.py probe` in `container-image` |
| Plan and VM-step read-budget assertions run on the SQLite the image ships, never the runner's | gate | `mkdir "$RUNNER_TEMP/shipped-sqlite"`, `docker cp -L`, the `LD_LIBRARY_PATH` prefix, the `libsqlite3-0` version readback with `sqlite3.sqlite_version`, and `scripts/run_test_tier.py shipped-sqlite`, in `container-image` |
| Advisories against the locked dependency closure | gate | `--lockfile=uv.lock` in `dependency-audit` |
| Licences of the npm and Python dependencies a pull request adds or changes, against the frontend's accepted licences plus `MIT-CMU`, `PSF-2.0`, `Python-2.0.1` and `BSD-2-Clause-Views`; advisories stay with the two audits | gate | `actions/dependency-review-action` with `license-check: true` and `vulnerability-check: false` in `dependency-review`, on pull requests only |
| Explicit slow tier: scale, endurance, resource ceilings | maintainer-manual | `qualify_exact_artifact.py --test-tier slow` |
| One-command complete exact-head qualification | maintainer-manual | `run_test_tier.py complete` |
| The built container image's lifecycle: an image built from an archive of the exact revision starts, restarts, recovers and completes first-run setup | gate | `scripts/qualify_container_lifecycle.py` in `container-lifecycle` |
| Audiobookshelf field-effect qualification | maintainer-manual | `scripts/qualify_audiobookshelf_field_effect.py` |
| Recoverability envelope | maintainer-manual | `scripts/recoverability_evaluator.py` |
| Backup and restore drill: a backup taken and restored as the backups page says keeps every ledger row, and, given `--previous-source-sha`, an upgrade rolls back through its restore point | maintainer-manual | `scripts/backup_restore_drill.py` |
| Upgrade rehearsal: an earlier build's volume starts on the candidate, keeps the owner's answers, and sends Audiobookshelf each waiting answer once and nothing else of the owner's | maintainer-manual | `scripts/upgrade_rehearsal.py` |
| The release bundle installs on a clean Docker host | maintainer-manual | `scripts/check_fresh_install.py` |
| Closing reference to an open issue, and the `tracking-exempt` exception | maintainer-manual | the trusted delivery controller, at preflight and again immediately before merge |
| Documentation, changelog, ADR and security-review requirements | maintainer-manual | review |

There is no coverage threshold. The container-image job builds the image only
to extract the `ffprobe` and SQLite it ships; it never runs or pushes it. The
container-lifecycle job builds and runs its own image of the same revision and
pushes nothing.

The remaining maintainer-manual checks stay out of the gate for these reasons:

- The slow tier takes about 30 minutes on a four-core machine, against about
  10 to 14 for the longest gate job, and its timing budgets measure the host. A
  smaller gate test covers each functional path it exercises
  ([testing strategy](docs/development/testing-strategy.md#slow-tier)).
- Complete exact-head qualification runs, in one command, gate tiers plus the
  slow tier; the gate already runs each of those tiers.
- Audiobookshelf field-effect qualification asks GitHub for the latest
  Audiobookshelf release and fails when that release is not one it pins, so an
  upstream release would fail every pull request until it is qualified. Its
  continuous run uses a private batch of rights-verified EPUBs only when given
  `--corpus`; without it, it uses generated EPUBs.
- The backup and restore drill builds the candidate and runs it through
  first run, writes, a backup and a restore against a disposable
  Audiobookshelf; given `--previous-source-sha` it also builds that revision
  and rolls an upgrade back. That takes longer than any gate job. Its census, comparison and backup check run in the fast tier.
- The upgrade rehearsal needs an image of an earlier build as well as the
  candidate's, and two first runs against a disposable Audiobookshelf. Its
  checks run in the fast tier.
- The recoverability envelope is measured on a private 50-book corpus. The
  evaluator and its public synthetic input are tested in the fast tier.
- The fresh-install check qualifies a release candidate's image and bundle,
  so it runs once per candidate, not per pull request; the `container-lifecycle`
  job already starts and sets up each revision's image. It needs a free
  `127.0.0.1:8080`, Docker's containerd image store and a pull of the pinned
  Audiobookshelf image. The bundle and the check's own logic are tested in the
  fast tier.

## Fixtures and privacy

Use synthetic fixtures. Never commit real library databases, copyrighted book
text or cover images, captured provider responses, personal paths or domains,
tokens, or unredacted reports. A sanitised production-derived fixture is
acceptable only when its owner agrees, every identifying value is replaced,
its media is newly generated or redistributable, and a reviewer confirms it
cannot reasonably be re-identified.

## Licence

Mechanical Librarian is licensed under `AGPL-3.0-or-later`. By contributing,
you license your contribution under the same terms and confirm you have the
right to. There is no contributor licence agreement. Preserve third-party
notices, and say in the pull request when material is generated, adapted or
copied.
