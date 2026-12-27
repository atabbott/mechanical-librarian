# ADR-0115: Let Automatic write the chosen adviser's descriptions

- Status: accepted (2026-12-15, the owner's own answer)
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
     floor: valid plain text with no markup or visible cut-off, not one of the
     listed placeholders, such as "no description available", and not mostly
     quoted praise. A filler phrase outside that list passes;
   - the field offers the owner a choice;
   - no owner answer on this case and no pin on the book's description stands.
     An answer given on an earlier case does not stop the advice being
     admitted, but it does stop the write until the owner resumes the field;
   - the case, library description, book link, policy, cleanup choices,
     reviewer access revision and model are the ones the advice was made for.
   Advice prepared beside a source that only the owner's book link kept is
   still never admitted (ADR-0104).
   The write also needs the stored decision's manifest to match this version's
   instruction, output schema and cleanup choices. The book link condition is
   new for Automatic: until now only the owner's own choice was refused after
   the link changed.
3. **The write path is unchanged.** Consent, backup readiness, plan
   validation, optimistic concurrency, read-back and the audit record apply as
   to any automatic write. The adviser has no credentials or write authority,
   and source descriptions stay untrusted text.
4. **No check of what the text says.** The product does not compare the
   rewrite with its sources, and asks no second model about it.
5. **What the owner is told.** Policy → Curation says that the switch writes
   the adviser's text without asking, that it can replace a description the
   library has, and to turn it off before choosing another adviser.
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
  weaker model makes this more likely.
- The way back is often short. The work's page can put the replaced
  description back only while the work keeps the case that wrote it. A later
  scan opens a new case whenever a source still offers a different
  description, which is usual after a rewrite; the case lasts up to 30 days
  only when nothing is left to decide
  ([ADR-0105](0105-going-back-after-a-write.md)). A description that held a
  link or formatting the app cannot write has no way back there
  ([ADR-0107](0107-write-description-formatting.md)). After that the
  owner can choose a source's description or the adviser's. Activity still
  shows the replaced text, but the app cannot put it back.
- Many descriptions can change at once. A book is prepared again when
  it changes or when a scheduled search changes what the sources offer. Some
  changes prepare every book with something to review, for example an upgrade
  that regenerates the library, or saving the description adviser or a
  description setting. With the switch on, each ready result that meets the
  conditions above is then written. The changelog says so.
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
floor. `tests/unit/test_automatic_safety_sites.py` proves the posture, pause,
suspension, switch, floor and manifest conditions, and
`tests/unit/test_owner_link_decision_refusal.py` the book link.
`tests/unit/test_description_advice_activation.py`,
`tests/unit/test_description_advice_persistence.py` and
`tests/unit/test_repeated_description_choice.py` cover owner answers, pins,
the offered choice and stale advice.

## Amendment: Ask me and Ignore hold (#2354)

- Status: accepted (2026-12-24, the owner's own answer), as drafted.

It amends Decisions 2 and 5 and adds to the validation.

Until now the switch wrote the adviser's text on a library whose policy set
Description to Ask me. Only Ignore stopped it. `PRODUCT.md`
([Decision quality and human attention](../../../PRODUCT.md#decision-quality-and-human-attention))
and the [automation policy](../../product/automation-policy.md) say that an
explicit Ask me or Ignore setting always applies.

1. **A new condition.** Decision 2 gains one condition: the policy for the
   book's library sets Description to Automatic, which is the default. With
   Description set to Ask me or Ignore, the adviser's text is neither admitted
   nor written. Under Ask me the owner can still choose it in Library.
2. **Checked twice.** The condition is checked at admission and again at the
   write, as Decision 2's other conditions are.
3. **Resume.** A description offers Resume automatic handling only while the
   switch is on and Description is set to Automatic. Until now the switch
   alone was enough.
4. **What the owner is told.** Policy → Curation says that the adviser's text
   is written where Description is set to Automatic.

Two consequences follow. A library with Description set to Ask me no longer
has the adviser's text written automatically; the owner chooses it in
Library, or sets Description to Automatic. Advice admitted while Description
was Automatic is not written once the setting moves to Ask me or Ignore.

`tests/unit/test_automatic_description_adviser.py` proves, with a real
policy, that ready advice is neither admitted nor given write authority with
Description set to Ask me or Ignore, and that the owner can still choose it
under Ask me.
`tests/unit/test_automatic_safety_sites.py` proves the condition at admission,
at the write and on the Resume offer.
`tests/integration/test_authored_description_carry.py`
(`test_an_automatic_description_saved_under_ask_me_is_retired_by_the_upgrade`)
proves that a decision the earlier build saved under Ask me is retired by the
upgrade, through the command and through the container's start: nothing waits
to be written, Attention asks, Automatic still refuses the text, and the
owner can choose it. Without the regeneration the decision stays waiting.

The derived version moves to 57. It is a manual revision: the derived schema
digest is unchanged, as it was for version 16 (#2239). The earlier build
could leave an automatic description decision, admitted under Ask me,
waiting to be written, and that kept the field out of Attention. The
upgrade's regeneration retires such a decision where it is not yet written:
nothing waits to be written for it, and the field asks again. Its "recorded"
row leaves Activity with it, because an automatic decision is derived state
(ADR-0108). Owner answers are kept, and a description already written to
Audiobookshelf is not touched. The ledger format does not change, and no
clean rebuild is needed.
