# ADR-0059: Separate deterministic cover election from reviewer advice

- Status: accepted
- Date: 2026-08-28
- Owners: project maintainers
- Supersedes: ADR-0049 reviewer-dependent recommendation and manual-only cover authority
- Superseded by: ADR-0093 in part: which cover replaces a populated current cover;
  ADR-0094 in part: missing or inconsistent incumbent facts no longer abstain
- Amended by: [ADR-0095](0095-learned-cover-taste-profile.md) (accepted
  2026-12-07: one closed reviewer verdict may take part);
  [ADR-0096](0096-owner-chosen-work-identity-strictness.md) (accepted
  2026-11-15: which candidates are identity-confirmed for covers);
  [ADR-0108](0108-ledger-and-derived-state.md) (accepted 2026-11-26: the owner
  cover selections and pointer are ledger state)

## Context

ADR-0049 activated exact report-bound cover considerations, but their useful
recommendation was coupled to optional reviewer observations. Retained evidence
already establishes conservative cover identity without a reviewer. Provider
recovery can also leave a provider waiting for retry without actively fetching.
Neither condition should disable an otherwise safe owner comparison.

## Decision

One pure domain election ranks only identity-confirmed candidates. Verified
manifestation matches rank before verified work matches. Within either tier, a
portrait-sane image (`height >= width` and `height <= 2 * width`) ranks first,
then pixel area, width and height descending, canonical packet ordinal/source
precedence, and finally the opaque candidate reference. Exact duplicate
collapse and every source binding remain upstream inputs; reviewer observations
are validated and retained but cannot admit, exclude, order, delay, or decide.
When a duplicate group contains the Audiobookshelf target, that exact target
artifact supplies the retained reference, source digest and original
dimensions. A larger sibling with identical preview bytes cannot make the
incumbent appear larger; maximum dimensions still describe duplicate groups
that contain no incumbent. The packet producer revision participates in replay
identity so earlier same-schema considerations remain readable history and are
superseded once.

Owner readiness requires at least one manually eligible non-incumbent retained
candidate and no exact persisted provider/report lane actively fetching (#1078).
Readiness makes the choice available, not queued: over a readable current
cover the choice stays on the work's page and does not join Attention for
that reason, even when a replacement is recommended; a shadow abstention or an
automatic-safety suspension still asks (#1310).
The original confirmed-only readiness remains the automatic policy fact. Automatic choice is a
separate result. A known-empty target may use the first ranked candidate; a
confirmed target may use one only when its complete seven-part rank is strictly
better than the confirmed incumbent. Missing or inconsistent incumbent facts
abstain automatically while retaining the owner's ranked choices.
For audiobooks, ADR-0073 and #1055 supersede that rank-only replacement test:
the bound incumbent's shorter edge must be below 300 pixels, and an applicable
portrait/square alternative must reach 500 pixels and twice the incumbent's
shorter edge. The first eligible candidate in the existing order wins, even
when an earlier candidate fails those limits. Adequate or unknown incumbents
are preserved. This measured materiality rule does not change ebook election.
Checking and running are active; queued retry/backoff waiting is quiescent.
Readiness, rank and citations are persisted with the consideration. A changed
fetching state or evidence creates a successor rather than rewriting history.
Library, Attention, Detail and suspension membership re-evaluate that fetching
state at each read. SQL receives the replay reference captured before query
execution and consults only the separate recovery store; it does not call the
reviewer, Settings, or the application repository while SQLite owns its mutex.

Automatic cover authority remains default-off and is admitted only by the
frozen aggregate-safe qualification manifest. It uses the same immutable
decision and guarded effect path as other automatic fields, including current
policy, consent, capability, backup, optimistic-currentness, recovery and
read-back verification. A later strictly better candidate may supersede an
automatic cover decision while automatic authority remains active. The first
automatic decision and every later one use the same media-appropriate replacement
test. Any manual
owner cover decision is final against automation. Under #1078, an explicit
owner confirmation may supersede the exact target selection before effect claim,
including after a newer current case. Claimed, applying, reconciling and verified
cover effects prevent revision.

## Consequences

Reviewer-less deployments retain functional owner choices while reviewer
availability varies independently as advisory evidence. A sole confirmed
choice remains actionable after a typed sibling timeout. An owner may confirm an intact current retained non-incumbent with an
unconfirmed match or lower visual quality. Positive contradictions, including
unknown identity with retained creator disagreement, remain refused. This manual
authority never changes identity, automatic admission or deterministic ranks.
The closed confirmation binds the observed target selection and acknowledges
unconfirmed identity. Selection authority v2 preserves that evidence and its
superseded selection. **Clean rebuild required** under ADR-0013; empty and
populated prior schemas are refused without adoption. The clean pre-release proposal,
consideration, policy-report, and policy contracts advance together; existing
state requires a clean rebuild under ADR-0013.

Qualification may expose only cohort aggregates. Private identities, values,
rows, media, paths and per-case outcomes never enter the repository. All three
frozen cohorts passed the exact candidate, so `cover_order:fixed_source_order`
is available as an explicit Automatic opt-in. The default destination remains
`Ask me`.

## Validation

- Domain tests freeze the total order, citations, confirmed-only admission and
  active-fetch readiness rule.
- Persistence and application tests distinguish active fetching from retry
  waiting and prove successor/current behavior.
- Browser tests cover reviewer-less, fetching, unconfirmed, recommended and
  owner-final states at compact and desktop compositions.
- The frozen qualification harness reports counts only and requires zero false
  admissions, duplicate-collapse failures, readiness disagreements, order
  disagreements and recommendation disagreements in every cohort.

## Amendment: Cover starts as Automatic (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "available as an explicit Automatic opt-in. The default
destination remains `Ask me`" under Consequences, and "Automatic cover
authority remains default-off" under Decision. The built-in policy sets Cover
to Automatic, and has since #1059 (2026-09-14), which changed it as a side
effect of qualifying an audiobook cover option.

Under Automatic, an ebook whose cover is known to be empty is filled with the
confirmed cover the measured rules choose, if they choose one. That waits
until no lookup for the report is running or being checked, and never replaces
a choice the owner has made. It is written only with the owner's write
permission. An audiobook's empty cover is not filled automatically, because
the shipped audiobook record does not qualify it. Replacing a cover that is
already there stays a suggestion on both media, because no replacement has a
qualification record yet (#1418).

The record changes because the product has worked this way for three months,
the automation policy page describes it, and Ask me would ask about ebook
covers that are filled today. No owner decision was found on record before
2026-12-24. The approved scope in #1047 said category defaults would stay as
they were.

## Amendment: an audiobook's empty cover is filled (#2992)

Status: accepted (accepted by the owner on 2026-12-29) (#2992)

The amendment "Cover starts as Automatic" changes:

- Now: "An audiobook's empty cover is not filled automatically, because the
  shipped audiobook record does not qualify it."
- Becomes: "An audiobook's empty cover is filled automatically once its
  recording is accepted, by the election rules that already suggest one. The
  audiobook record names that fill."

Replacing an audiobook's cover keeps its own rules
([ADR-0093](0093-measured-cover-rules-and-current-cover-protection.md)).
