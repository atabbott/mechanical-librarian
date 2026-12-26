# ADR-0014: Atomically admit immutable review cases from current ProposalSets

- Status: accepted
- Date: 2026-07-26
- Amended by: [ADR-0105](0105-going-back-after-a-write.md) (accepted 2026-12-07: a work
  written in the last 30 days keeps its case with the transition reason
  `recent_write` when nothing is actionable);
  [ADR-0108](0108-ledger-and-derived-state.md) (accepted 2026-11-26: case
  identity binds the derived epoch through the proposal set)

## Decision

Production review admission stores immutable `review-case-v1` documents in the
same SQLite database as reports and ProposalSets. Report publication maintains
one current pointer for the stable configured target lineage `(connection,
library, item)`. Admission uses `BEGIN IMMEDIATE` and rechecks the exact
ProposalSet, report, and lineage pointer before it creates a case, replaces a
current case with a successor, or retires applicability without an empty case.
The transaction also requires byte-exact agreement with the deterministic
fixed-policy evaluator output for the bound report, so structurally valid
synthetic ProposalSets cannot enter the review lineage.

Only `propose_change` and `unresolved_choice` results are actionable. The case
retains all sixteen results as context and remains undecided; no reviewer
decision, target write, provider call, queue, or background work is introduced.

## Consequences

Exact replay converges. Exact retrieval derives current or historical status
without changing a case. ADR-0013 still permits only absent or exact-current
state: no migration, import, conversion, or alias is supported.

Each target-lineage checkpoint records a deterministic transition identity,
fixed `review-admission-v1` actor, source report and ProposalSet, and its
admission outcome. `admitted` and `no_case` have no active predecessor;
`superseded` and `retired` require one. Case data and proposal projections are
detached from the immutable content-addressed case. Cases remain `undecided`;
this decision grants no F11 decision, reviewer, queue, or target-write
authority.
