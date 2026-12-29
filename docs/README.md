# Documentation

Start with the [README](../README.md) for what Mechanical Librarian does and
where it stands, and [PRODUCT.md](../PRODUCT.md) for the boundaries it keeps.
Every live document is listed here or linked from a page listed here.

## Running it

- [Deployment](operations/deployment.md): the container, first run, HTTPS and
  reviewers
- [Backups and recovery](operations/backups-and-recovery.md)
- [Upgrades](operations/upgrades.md)
- [Observability](operations/observability.md)
- [Provider recovery](operations/provider-recovery.md)

How the pipeline prepares each work, stage by stage:
[catalogue](operations/catalogue.md),
[metadata report](operations/metadata-report.md),
[ProposalSet](operations/proposal-set.md) and
[review cases](operations/review-case.md).

## Reference

- [Configuration](reference/configuration.md), its
  [schema](reference/config.schema.json) and an
  [example](examples/synthetic-config.json)
- [Review HTTP API](reference/review-openapi-v1.json) (generated)
- [Compatibility and clean-state rules](reference/compatibility.md)
- [Identifiers file](reference/identifiers-file.md): the format Import
  identifiers reads
- [Glossary](reference/glossary.md)

## Product

- [Scope and non-goals](product/scope.md)
- [Roadmap](product/roadmap.md)
- [Review experience](product/review-experience.md) and its pages:
  - [Duplicates](product/duplicates.md)
  - [Names](product/names.md)
  - [Genres](product/genres.md)
  - [File health](product/file-health.md)
  - [Find this book](product/find-this-book.md)
  - [First review](product/first-review.md) guide
  - [Library progress](product/library-progress.md)
  - [Looks wrong](product/looks-wrong.md)
  - [Review keys](product/review-keys.md)
  - [Taste profile](product/cover-taste-profile.md)
  - [Write plan](product/write-plan.md)
- [Automation policy](product/automation-policy.md) and
  [qualification records](product/rich-metadata-qualification.md)
- [Admission-rule ledger](product/admission-rule-ledger.md): every early
  admission and exclusion gate, its origin, cost and precision if loosened
- [Automatic-decision abstention](product/automatic-decision-abstention.md):
  the ledger's A6 row measured on its own populations, and why it is kept
- [Bibliographic combination gate](product/bibliographic-combination-gate.md):
  the ledger's A3 row split by what held each field first, and why it is kept
- [Opening-ebook evidence](product/opening-ebook-evidence.md) and
  [opening-audio evidence](product/opening-audio-evidence.md)
- [Future reviewer backends](product/future-reviewer-backends.md)
- [Design system](../DESIGN.md)

## Architecture

- [Overview](architecture/overview.md)
- [Domain model](architecture/domain-model.md)
- [Application service contracts](architecture/service-port-contracts.md)
- [SQLite topology](architecture/sqlite-topology.md)
- [Security and threat model](architecture/security.md), with
  [provider egress](architecture/provider-egress.md) as part of it
- [Parser confinement](architecture/parser-confinement.md)
- [Data privacy](architecture/data-privacy.md)
- [AI trust boundary](architecture/ai-boundary.md)
- [Architecture decisions (ADRs)](architecture/decisions/README.md)

## Development

- [CONTRIBUTING.md](../CONTRIBUTING.md) and [AGENTS.md](../AGENTS.md)
- [Testing strategy](development/testing-strategy.md)
- [Dependencies](development/dependencies.md)
- [Documentation standards](development/documentation-standards.md)
- [Work management](development/work-management.md)
- [Delivery and merging](development/slice-delivery.md)
- [Release engineering](development/release-engineering.md)
- [Soak: simulated weeks of unattended running](development/soak.md)
- [Contributor workbench](development/contributor-workbench.md) and the
  maintainer runbooks:
  - [Cold-start report](operations/cold-start-report.md)
  - [Cover observation smoke](operations/cover-observation-smoke.md)
  - [Decision-impact replay](operations/decision-impact-replay.md)
  - [Ebook evidence batches](operations/ebook-evidence-batches.md)
  - [Hardcover series sample](operations/hardcover-series-sample.md)
  - [LibraForge benchmark](operations/libraforge-benchmark.md)
  - [Match-dropout measurement](operations/match-dropout-measurement.md)
  - [Model qualifier](operations/model-qualifier.md)
  - [Owner labels](operations/owner-labels.md)
  - [Provider evidence replay](development/provider-evidence-replay.md)
  - [Rebuild checks](operations/rebuild-checks.md)
  - [Recoverability qualification](development/recoverability-qualification.md)
  - [Reviewer cost measurement](development/reviewer-cost-measurement.md)
  - [Settled-library report](operations/settled-library-report.md)
  - [Work-route measurement](operations/work-route-measurement.md)

## Research

- [Metadata-provider retry policy](research/metadata-provider-retry-assessment.md)
- [Audiobook recording-source comparison](research/audiobook-recording-source-comparison.md)

## Project

[CHANGELOG.md](../CHANGELOG.md), [SECURITY.md](../SECURITY.md),
[SUPPORT.md](../SUPPORT.md) and [GOVERNANCE.md](../GOVERNANCE.md).
