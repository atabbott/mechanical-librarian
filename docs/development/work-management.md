# Work Management

GitHub issues and milestones track all work, and they are where to follow
progress. The maintainer's GitHub Project is a private planning board that
adds the fields below. Issues link to the product, architecture and reference
documents that govern behaviour rather than copying them. Questions, support
and loose ideas belong in Discussions; accepted, bounded work becomes an issue.
[Delivery and merging](slice-delivery.md) covers branches and pull requests.

## Work kinds

The Project's `Work kind` field classifies every issue; do not use type labels.

- **Epic**: an outcome spanning several independently deliverable issues.
- **Feature**: a user-visible capability or behaviour change.
- **Task**: bounded implementation, testing, operations or documentation work.
- **Defect**: a failure to meet an accepted contract, closed ticket or
  qualification gate in a build that was not released, including audit
  findings.
- **Bug**: a failure of behaviour that worked in, or shipped in, a supported
  release.

Unassessed items are `Unclassified` and cannot become `Ready`. Changing
between Defect and Bug needs a short comment saying why.

## Milestones and checkpoint versioning

Each milestone is one checkpoint titled `X.Y.Z — Outcome`, and its
`Target release` option is exactly `X.Y.Z`. A milestone is a delivery
checkpoint: finishing one tags nothing, and the maintainer decides which
commit becomes a release (decision 1 of
[ADR-0116](../architecture/decisions/0116-cut-releases-from-main-on-a-temporary-release-branch.md)).
A milestone's last pull request makes its
[closing documentation pass](documentation-standards.md#closing-a-milestone),
and the milestone closes only after that pass merges.

Semantic versioning applies to releases as decision 2 of
[ADR-0116](../architecture/decisions/0116-cut-releases-from-main-on-a-temporary-release-branch.md)
says. A milestone that adds behaviour or a setting, or migrates the ledger,
takes the next minor. One with fixes only takes the next patch. One that
needs a clean rebuild, a confirmed reset or a removed setting takes the next
major. The `0.x` milestones are numbered checkpoints that published nothing.

Numbers follow planned delivery order. An unstarted milestone is renumbered
when it is reordered or when a feature joins a patch milestone; a started or
closed one keeps its number. A theme with no scheduled position is an
unnumbered milestone named by its outcome. `Release readiness` holds the
cross-cutting work that gates a release.

## Deferred and planned outcomes

A deferred outcome is a future product outcome with no delivery commitment.
Its Project state is `Work kind: Feature`, `Status: Triaged`,
`Delivery slice: Unassigned backlog` and `Target release: Backlog`. It has no
GitHub milestone and no functional-slice designation. Its issue body needs only
an observable user or operator outcome, its material included and excluded
boundaries, known dependencies or open decisions, and enough context to tell it
apart from duplicates. Do not write implementation design or constituents for
speculative work.

A planned but unpromoted outcome reserves a named delivery checkpoint without
yet becoming a slice. It has `Work kind: Feature`, `Status: Triaged` or
`Blocked`, `Delivery slice: Unassigned backlog`, a named `Target release` other
than `Backlog`, and the matching GitHub milestone. It cannot be started.

When an outcome is selected for delivery, explicitly promote the same issue
into a slice tracker: assign its slice ID, `Delivery slice` value, checkpoint
and milestone, and add the demonstration, acceptance criteria, dependencies,
governing contracts and closure mapping that `Ready` needs. Create constituents
only for independently valuable supported increments that can close on their
own; otherwise the tracker is the only issue.

## Project fields

- **Status:** `Inbox` (not yet assessed), `Triaged` (valid, needs scope or
  scheduling), `Ready` (specified and unblocked), `In progress`, `In review`,
  `Blocked` (waiting on a linked dependency or decision), `Done` (verified and
  closed). Only `Ready` work is started normally.
- **Priority:** `P0 Critical` (active security, data-loss or integrity
  incident), `P1 High` (release blocker or major safety gap), `P2 Normal`,
  `P3 Low`.
- **Risk:** `Low`, `Medium`, `High` (credentials, parsers, AI inputs, public
  API, production writes, backups, authentication, upgrades), `Critical`
  (destructive behaviour, recovery authority, or possible broad silent
  corruption). Risk sets review depth.
- **Size:** `XS` to `XL`. Split an `XL` issue before it becomes `Ready`.
- **Target release:** the checkpoint, or `Backlog`.
- **Delivery slice:** the slice ID for new functionality, `Cross-slice parent`
  for a current parent issue, `Unassigned backlog` for unpromoted outcomes, and
  `Not applicable` for focused changes.

Labels carry only cross-cutting signals: `needs-triage`, `needs-design`,
`needs-adr`, `good-first-issue`, `help-wanted`, `breaking-change`, `security`,
`dependencies` (which Renovate puts on its pull requests), `tracking-exempt`,
and `area:*` ownership labels. Do not create status, priority, risk, size,
milestone or type labels.

## Ready issues

An issue reaching `Ready` states a concrete outcome, its governing document or
ADR, verifiable acceptance criteria, success and failure behaviour, required
test layers, documentation and compatibility impact, dependencies, and privacy
and security considerations proportionate to risk. A Defect or Bug also states
the affected commit or build, the violated contract, a deterministic
reproduction, expected and actual behaviour, impact, and the regression
evidence that will prevent recurrence. A durable decision is recorded in an ADR
before its implementation issue closes.

## Pull requests and tracking

Every ready pull request closes at least one open issue in this repository with
a standalone GitHub closing line (`Closes #N`, or `fixes`/`resolves`). Defects
and bugs use `fix/<issue>-<slug>` and include the reproduction, root cause and
regression evidence. Private security work uses a repository security advisory,
not a public issue.

Apart from Renovate updates, only spelling, formatting, broken-link or
comment-only cleanup may skip the issue: a maintainer applies the exact
`tracking-exempt` label and the pull request explains why under a
`Tracking exemption` heading. Anything else touching behaviour, dependencies,
CI, configuration, security, architecture, governance, the product contract or
the delivery plan needs an issue.

Pull requests authored by `renovate[bot]` need neither a closing issue nor
the `tracking-exempt` label, because `.github/renovate.json` bounds what they
may change. The exemption is bound to that author: a dependency change made by
anyone else is tracked work.
[Dependencies](dependencies.md#automated-updates) says which updates Renovate
proposes, and
[delivery and merging](slice-delivery.md#renovate-platform-auto-merge-exception)
says how they merge.

New issues and pull requests are added to the Project when created.
Automation never changes priority, risk or release scope from AI-generated
issue text.
