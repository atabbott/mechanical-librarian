# ADR-0110: Qualify reviewer model families on a frozen private case pack

- Status: accepted (2026-11-30, the owner's own answer)
- Date: 2026-11-29
- Owners: project maintainers
- Issues: #2092, #2094; #2100 (acceptance)
- Relates to: ADR-0109 Decision 3 (qualification and recommendation),
  ADR-0062 (the recommended cover reviewer), ADR-0095 (taste profile and
  judge), ADR-0099 (the in-app bar for automatic description writes)
- Supersedes: none
- Superseded by: none

## Context

ADR-0109 lets the owner choose a model family per lab and says a family is
"Recommended" for a task only with measured evidence from a separate model
qualifier. Until now, qualifying a model meant running the whole application
over a library and reading the results by hand, which the owner judged
unsustainable for every candidate (2026-11-29). The owner asked for a small
separate tool over fixed data instead.

Each AI task already has a product-owned request builder, instruction, output
schema and admission function, and the OpenRouter adapter runs all four tasks
(cover review, description advice, taste profiles and suggestions). What was
missing was a fixed set of cases with the owner's answers and a scorer that
compares two models on it.

## Decision

1. **A frozen private pack.** The owner builds one case pack on their own
   machine: about 60 cover cases, about 50 description cases and one taste set
   (25 calibration picks and the held-out picks). Each case carries the
   owner's answer. Sealing binds every file to one digest, and every run and
   rescoring refuses a pack that changed after sealing. The pack, the
   per-request files and every image or provider text stay on the owner's
   machine. The repository holds only the tools, their documentation and
   synthetic test fixtures.
2. **The product's own path.** A run builds each request with the product's
   own builder and instruction, sends it through the product's adapter, and
   scores only replies the product's own admission accepts. Scores never come
   from raw text.
3. **One score per task, against a frozen key.**
   - Cover review: errors over the fields the owner answered, where a model's
     "unknown" against an answered field is an error. Lower is better.
   - Description advice: cases where the reply is admitted, its disposition
     matches the owner's, no "must go" term remains, every "must stay" term is
     present, and a ready reply meets the automatic-write floor. Higher is
     better.
   - Taste profiles and suggestions are qualified separately: a candidate
     builder's profiles are judged by the reference judge, and a candidate
     judge works from the reference builder's profiles. The score is pick
     accuracy at the level of the owner's chosen art. Higher is better.
4. **The reference is today's recommended model, on the same pack.** Each task
   compares the candidate with the model the product recommends for that task
   today, measured in the same run by default. A task passes when every
   candidate reply was valid and the candidate's score is at least the
   reference's. Ties pass. A task in a run that stopped early is incomplete,
   not failed, unless a candidate reply was already refused. A reference reply
   the product refuses counts as wrong for the reference.
5. **Noise is reported, not used.** Each task reports the paired difference
   with a 95% bootstrap interval clustered by case. Any margin,
   non-inferiority bound or interval threshold is a pass mark, and pass marks
   are the owner's (#1418, ADR-0092, #1886 included). The qualifier sets none.
6. **Owner-run and capped.** Runs use the owner's own key from an owner-only
   file. A preflight sends no task request and prints the request count, the
   most the run can cost and a confirmation code; the run needs that code and
   stops before any request that could pass the spending cap. Cloud sessions
   never run paid experiments. Only the counts-only result file is meant to be
   shared, and it is the evidence a "Recommended" label cites (ADR-0109
   Decision 3).
7. **Families inherit.** A passing family stays qualified for later releases
   in that family (ADR-0109 Decision 2). A different tier is a different
   family and is qualified on its own.

## Consequences

### Positive

- A candidate family is qualified in one owner-run command of one to two
  hours and about $3 at today's prices, instead of a full library run and
  manual review.
- Candidate and reference see byte-identical requests, so the comparison
  measures the model, not the inputs.
- Direct Anthropic and OpenAI adapters plug in as one engine record each.

### Negative

- The owner labels once: about 1.5 to 2 hours for cover answers and 2 to 2.5
  hours for description answers. Taste reuses the owner's earlier picks.
- At these sizes an equal model passes somewhat more than half the time, and
  a gap of a few points in pick accuracy is inside the noise. The literal rule
  accepts that until the owner sets a margin.
- The reference builder and the taste design were chosen on the same picks,
  which can favour the reference builder.

### Neutral or deferred

- The pack does not replace ADR-0099's in-app bar, which alone governs
  automatic description writes. (ADR-0115 replaces that bar; the pack still
  gates no write.)
- Whether the cover answers also serve as the fresh labels ADR-0098 asks for
  is the owner's call.

## Alternatives considered

### Requalify through the whole application

Rejected by the owner: it needs a library run and manual review for every
candidate.

### Owner re-judges each model's output

Rejected: it repeats the owner's work for every candidate, which is the cost
this decision removes.

### Score the earlier cover flags as they stand

Rejected: the flags mark positives only and changed conventions mid-session,
so an unflagged image is not a negative.

### A fixed margin in the pass rule

Not chosen here: a margin is a pass mark and belongs to the owner.

## Validation

- `tests/unit/test_qualifier_pack.py`, `tests/unit/test_qualifier_score.py` and
  `tests/unit/test_model_qualifier.py` prove sealing, scoring, the pass rule,
  the bootstrap, the preflight, the stopping rules and that the result file
  holds counts only, with synthetic fixtures and no network.
- The owner's first run qualifies the first candidate family against
  today's recommended models.

## Amendment 1 (2026-12-24): a local engine

Status: accepted (accepted by the owner on 2026-12-24) (#2365)

The qualifier can score a candidate served by llama.cpp's server on the
owner's own machine (#2365). Two decisions change for that candidate only.

- **Decision 2.** The product has no local adapter, so the candidate runs
  through the qualifier's own adapter, built on the product's lab adapter
  boundary. The request builders, instructions, reply schemas and admission
  stay the product's own.
- **Decision 6.** The local side uses no key and costs nothing. The spending
  cap counts only OpenRouter requests, and a run that sends nothing to
  OpenRouter needs no key.

The candidate's server is reached only over `http` on a loopback address, so
the pack stays on the machine. The plan, the result and the confirmation code
record the server build, the model file and projector file (name, size and
SHA-256, no path), the quantisation, the context size and the slot count.
Before every request the run checks the server and both files again, and any
change stops it.

A pass is evidence for a future backend under
[future reviewer backends](../../product/future-reviewer-backends.md). It
gives the product no local reviewer.

## Amendment note: a deferred item edited in place (2026-12-15)

This note records history and changes nothing. #2236 edited one item under
"Neutral or deferred". The item says the pack does not replace ADR-0099's bar
for automatic description writes; #2236 added "(ADR-0115 replaces that bar; the
pack still gates no write.)". The owner accepted ADR-0115 on 2026-12-15. No
decision was edited.
