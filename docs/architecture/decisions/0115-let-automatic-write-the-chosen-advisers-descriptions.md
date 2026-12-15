# ADR-0115: Let Automatic write the chosen adviser's descriptions

- Status: proposed
- Date: 2026-12-15
- Owners: project maintainers
- Issues: #2229
- Relates to: ADR-0036 (the qualified automatic envelope), ADR-0104 (advice
  beside an owner-linked record is only suggested), ADR-0109 and ADR-0110
  (engines, families and the "Recommended" label)
- Supersedes: ADR-0099
- Superseded by: none

## Context

ADR-0099 let **Automatically apply ready description advice** write only when
a release shipped a record naming the adviser's engine, model, instruction,
output schema and cleanup choices, backed by at least 35 owner labels. No
release has shipped one, so the switch has only suggested.

Labelling each adviser is slow, every change of model or cleanup choice starts
again, and no release can label a model an owner brings through OpenRouter.
The owner labelled 16 descriptions written by Claude Sonnet, chose the
adviser's text each time and judged the writing good enough.

On 2026-12-15 the owner decided that the product approves no adviser model. An
owner who finds the descriptions wrong or poor chooses a better or newer
model.

## Decision

1. **The owner's choice of adviser is enough.** With the switch on, Automatic
   may write a ready rewrite from whichever description adviser the owner has
   chosen: any family, or any OpenRouter model. No release record, label or
   score is read at admission or at the write.
2. **Every other condition stays**, at admission and again at the write:
   - the switch is on (it is off by default) and Automatic is on, with no
     pause or suspension that covers descriptions;
   - the adviser marked its text `ready`, and the text meets the description
     floor: valid plain text with no markup or visible cut-off, not a
     placeholder and not mostly quoted praise;
   - the field offers the owner a choice, and no owner answer or pin stands;
   - the case, library description, policy, cleanup choices, reviewer access
     revision and model are the ones the advice was made for.
   The write also needs the stored decision's manifest to match this version's
   instruction, output schema and cleanup choices.
3. **The write path is unchanged.** Consent, backup readiness, plan
   validation, optimistic concurrency, read-back and the audit record apply as
   to any automatic write. The adviser has no credentials or write authority,
   and source descriptions stay untrusted text.
4. **No check of what the text says.** The product does not compare the
   rewrite with its sources, and asks no second model about it.
5. **What the owner is told.** Policy → Curation says that the switch writes
   the adviser's text without asking, that it can replace a description the
   library has, and where to choose another adviser.
6. **The label tools go.** `scripts/description_advice_labels.py` and its
   guide are removed: nothing reads a label score.

## Consequences

### Positive

- The switch does what its name says, with any model the owner chooses.
- A new model needs no labelling run and no release.
- No extra request or cost per description.

### Negative

- Text that invents, changes or leaves out something can be written without
  anyone reading it first, over a description the library already had. A
  weaker model makes this more likely. For 30 days after the write the work's
  page can put back the description it replaced, unless that one held a link
  or formatting the app cannot write
  ([ADR-0105](0105-going-back-after-a-write.md),
  [ADR-0107](0107-write-description-formatting.md)); the owner can also choose
  a source's description.
- Nothing here can tell that a source was matched to the wrong book. The
  work-matching rules own that.

### Neutral or deferred

- No schema, derived-state or ledger-format change. An automatic decision
  stored while ADR-0099 held it can write again if every condition above
  still holds.
- "Recommended" labels stay with ADR-0109 and ADR-0110 and gate nothing.

## Alternatives considered

### Keep per-model approval, with a lower bar

Rejected by the owner: it is still too slow for each model, and impossible
for a model only one owner uses.

### Code checks on each description

Names and numbers in none of the sources, leftover sales wording, and short
output. On 108 deliberately broken synthetic rewrites a prototype caught 50:
every invented name and number and every severe cut, and no swapped role,
changed ending or invented fact. On 846 stored rewrites from one full library
it would have held back 38, mostly for wording. Not built: the owner judged
that current models rarely make the mistakes it finds.

### A second AI request that judges each description

Not built, and not measured: it would add a request for every description to
look for mistakes the owner expects to be rare.

## Validation

`tests/unit/test_automatic_description_adviser.py` proves that any chosen
model's ready advice is admitted and written, and that advice is only
suggested with the switch off, when it is not ready and when it is below the
floor. `tests/unit/test_automatic_safety_sites.py` proves each remaining
condition at admission and at the write.
