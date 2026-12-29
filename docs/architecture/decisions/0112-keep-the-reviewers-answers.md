# ADR-0112: Keep the reviewer's answers and reuse them, checked like live ones

- Status: accepted (2026-12-12, the owner's own answer)
- Date: 2026-12-11
- Owners: project maintainers
- Issues: #2150
- Amends: ADR-0101 (decision 10 and the reviewer observations it left out),
  ADR-0108 (the taste judge after a regeneration)
- Supersedes: none
- Superseded by: none
- Amended by: [ADR-0113](0113-keep-downloaded-covers.md) (accepted 2026-12-13:
  decision 11); [ADR-0108](0108-ledger-and-derived-state.md) (#2244, accepted
  2026-12-16: a file of another schema is set aside); this record's own
  amendments (#2277, accepted 2026-12-27: decisions 2 and 3 for cover
  observations; #2973, accepted 2026-12-29: decision 2, what a release changes)

## Context

The reviewer is the paid part of preparation. Its answers live in derived
tables (ADR-0108): description advice attempts and candidates, each cover
comparison's observation, and taste judgements and verdicts. A regeneration
drops them, so the next read asks again for every description with a source
text, every cover comparison and every due taste judgement, the last within
the daily limit (5,000 by default). Main shipped six regenerations in the 13
days after the cutover. Source lookups do not repeat, because their answers
are kept outside the database (ADR-0101).

An answer cannot be found again by the request it was sent with. A cover
request names each picture by a reference built from the report's id, and
the report's id changes whenever the report format does, which most upgrades
do. A taste request is shuffled under references made from a random value. A
description request carries the reviewer settings' revision, which changes
whenever the owner saves any reviewer setting or presses Refresh.

## Decision

1. **Kept answers.** Preparation asks a store of the reviewer's earlier
   answers before it sends a request, and keeps an answer once it has been
   admitted. An answer found there is used in place of the request.
2. **Keys.** An answer is kept under the question it answered, with nothing
   that changes when the library is read again:
   - description rewrite: the source descriptions, the cleanup choices, the
     instruction and the output schema (the request's own digest), and the
     engine, model and reviewer profile;
   - cover observation: the set of pictures sent, by the digest of the image
     the reviewer saw, the observer's instruction, labels and schema versions,
     and the engine, model and reviewer profile;
   - taste judgement: the profile's rules, the medium, each picture sent by
     digest with whether it is current and its size, the instruction, the
     output and packet schemas, and the engine, model and reviewer profile.
   No case, report, comparison, attempt or epoch id, no reviewer settings
   revision and no random value is in a key. Anything else changed is a new
   question and is asked.
3. **What is kept.** For a description, the reply as received. For a cover
   observation and a taste verdict, the reply with each picture named by its
   digest instead of the request's reference, so it can be put back into a
   later request's terms. No request text, header, key or credential.
4. **Checked like a live answer.** A kept answer goes through the same
   admission as a live one before anything uses it: a description's envelope
   and closed output, an observation's labels and one-per-picture binding, a
   verdict's closed form and the rule numbers of the version in use. A kept
   verdict whose chosen picture is not among the pictures sent, or is the
   current one, is refused. A refused answer is deleted, one value-free event
   is written, and the request is sent.
5. **Only clean answers.** A failure, refusal, timeout, reply of unknown
   charge or unreadable reply keeps nothing.
6. **Retry asks.** A description Retry and a taste Try again ask the reviewer
   and replace the kept answer. Retry visual review asks and keeps nothing.
7. **Not a paid request.** A kept taste answer is stored as a judgement
   without being counted against the day's limit. A day that has reached the
   limit, or stopped, uses no kept answers either until it ends. Cover
   comparisons and descriptions use their kept answers on a day at their own
   limits
   ([ADR-0109, #2773](0109-direct-lab-reviewer-access.md#amendment-a-daily-limit-on-cover-and-description-requests-2773)).
8. **Store.** `/data/private/reviewer-answers.sqlite`, beside ADR-0101's
   store and under the same rules: created owner-only when absent, the exact
   schema accepted and anything else refused unchanged, each row checked
   against its digest and length when read, no network inside a write. A
   regeneration never touches it.
9. **Bound.** A row holds at most 64 KiB. Past 512 MiB stored, the answers
   kept longest ago are removed first.
10. **Failure.** A store that cannot be opened or used never stops startup or
    preparation: requests go out as before and one `reviewer_answer_store`
    event names the fault. Preparation alone uses the store; Retry visual
    review, the contributor tools and the scripts do not.
11. **Kept across a clean rebuild.** The owner may carry this file across a
    clean rebuild like the provider answers. First-run setup starts on a
    volume whose `private/` holds either or both files (each with its
    rollback journal if one is beside it) and nothing else.

## Consequences

### Positive

- A regeneration, a clean rebuild that keeps the file, or a book that leaves
  and comes back sends no reviewer request for a question already answered.
- The daily limit is spent only on new questions.
- Nothing in the application database changes; deleting the file costs only
  requests.

### Negative

- The file holds rewritten descriptions of the owner's books. It is private
  evidence like the provider answers and is read by no report, diagnostic or
  support bundle.
- An answer is reused for as long as it is kept. A provider that changes a
  model behind the same name is not asked again.
- A source that serves different bytes for the same cover makes a new
  question.
- Activity shows a reused description attempt as completed, like a live one.
- A Retry visual review answer is asked again at the next upgrade.

### Neutral or deferred

- Cover downloads are still fetched again (#2151).
- The upgrade notice says how many questions the reviewer was asked since
  the upgrade that it had not answered before, only when there are some
  (#2155). Preparation counts each live request it sends for a description
  rewrite, a cover observation or a taste judgement; a kept answer and the
  owner's Try again are not counted.

## Alternatives considered

### A table in ADR-0101's store

That store accepts only its exact schema, so a new table would make every
existing file unusable and lose its kept source answers.

### Keeping the request digest as the key

Report-bound references and the taste shuffle change it on every upgrade or
every request, so nothing would be found.

### Keeping the reviewer settings' revision in the key

It changes whenever any reviewer setting is saved, and restarts at a clean
rebuild, so one unrelated save would ask everything again.

### Keeping the answers in the ledger

A cache is not owner authority. Every ledger migration would have to carry it.

### Reusing cover observations picture by picture

That would change the shape of the request and reduce first-time requests,
which this decision does not set out to do.

## Validation

- `tests/unit/test_reviewer_answer_store.py`: admission, refusal unchanged,
  per-row integrity, an overlong row refused unread, the ceiling and its
  index, a hit writes nothing, two processes, a write killed mid-commit.
- `tests/unit/test_reviewer_answer_keys.py`: each key is stable across a
  re-read and changes with each of its inputs.
- `tests/integration/test_reviewer_answer_reuse.py`: prepare, regenerate,
  read again sends no request; one changed description sends one description
  request only; a changed model, instruction or profile asks again for its
  task only; a kept answer that fails admission is deleted and asked again
  with one event; a kept verdict naming a picture not sent is refused; the
  daily count does not move for a kept answer; the store survives the
  command.
- `tests/unit/test_first_boot.py`: setup starts and resumes with the file
  kept; anything else in `private/` fails closed.
- `tests/unit/test_cover_observation_reuse.py`,
  `tests/unit/test_cover_packet_subset.py`, the label test in
  `tests/unit/test_cover_packets.py` and
  `scripts/cover_observation_reuse_replay.py`: the #2277 amendment's
  validation below.

## Amendment: downloaded covers (#2151, ADR-0113)

Downloaded covers are kept in a store of their own beside this one
([ADR-0113](0113-keep-downloaded-covers.md)). Decision 11 admits that file
too: first-run setup starts on a `private/` holding any of the three kept
files, each with its rollback journal if one is beside it, and nothing else.

## Amendment: set aside after a schema change (#2244, ADR-0108)

A file of another schema is no longer refused at every start: before the
server opens it, the container moves it to `/data/set-aside/` and the store
starts empty
([ADR-0108](0108-ledger-and-derived-state.md#amendment-kept-answers-set-aside-on-start-2244)).
Decision 10 still holds for a damaged or unsafe file, except that a move that
cannot finish shows the waiting page. Decision 11 also admits a private
`set-aside/` folder beside `private/`, and a `private/` that move left empty.

## Amendment note: a deferred item edited in place (2026-12-14)

This note records history and changes nothing. #2185 edited one item under
"Neutral or deferred". It said the upgrade notice's line about reviewer work
"comes with #2155"; it now says what the notice counts and when it appears. No
decision was edited. #2185 says the owner approved the notice's wording before
it was pushed; no owner decision for this item itself was found on record.

## Amendment: cover observations are kept per picture (#2277)

One re-read of a library, with no change to its files or reviewer, asked 662
cover questions holding 5,449 pictures. The reviewer had already described
3,423 of them: a source had returned one cover more or fewer, and the key was
the whole set. For cover observations only, this replaces decision 2's key and
the alternative "Reusing cover observations picture by picture".

1. **Key.** An observation is kept per picture, by the digest of the image the
   reviewer saw, with the observer's instruction, labels and schema versions,
   and the engine, model and reviewer profile. Which other pictures were in the
   question is not in the key.
2. **What is sent.** A comparison sends one request holding only its pictures
   with no kept observation. If every picture has one, nothing is sent. The
   comparison's report joins kept and new observations, one per picture, and is
   admitted as a whole exactly as before.
3. **Checked like a live answer.** Decision 4 holds for each picture: a refused
   observation is deleted with one event, and that picture is asked again.
4. **A failed request.** Decision 5 holds: it keeps nothing and the comparison
   has no visual review, as today. Observations kept earlier stay.
5. **Answers already kept.** An answer kept for a whole set is used picture by
   picture only when its key, worked out again from the pictures it names and
   the reviewer in use, is the key it was kept under. Where two such answers
   describe one picture, the one kept last is used. Any other is left alone.
6. **Retry and limits.** Retry visual review still asks about every picture and
   keeps nothing. A request counts once against the daily limit and in the
   upgrade notice, however many pictures it holds.

A reviewer might describe a picture differently alone than beside others. That
has not been measured: the owner chose on 2026-12-27 not to pay for the test.
It changes no cover decision, because no admission, exclusion, order or
automatic choice reads an observation; only the notes beside a cover could
differ. Before any rule is allowed to read an observation, the effect of asking
about pictures separately is measured for the labels it reads.

Validation: adding one picture sends that picture; removing one sends nothing;
a changed instruction, schema, engine, model or profile asks again; a kept set
answer is used only under its own key; one refused observation asks again for
one picture; every label set to every value leaves the cover policy's result
unchanged.

## Amendment: a release never asks an answered question again (#2973)

- Status: accepted (owner, 2026-12-29)

A release that reworded an instruction, or ran a model family on a newer model,
asked every question of that kind again, and the owner paid for it. #2958
reworded the description instruction, so every description was asked again.
This replaces "Anything else changed is a new question and is asked" in
decision 2. Every key stays as it is.

1. **What makes a question new.** A kept answer is used while two things are
   unchanged. The first is what was asked about: the source descriptions and
   cleanup choices; the picture; or the taste profile's rules, the medium and
   the pictures. The second is the reviewer the owner chose: a lab's model
   family, or an OpenRouter model.
2. **What a release changes.** An instruction, an output schema, a family's
   exact model and a reviewer profile are the release's, not the owner's. A
   release that changes one asks new questions with the new one, and lists
   what it replaced. A question is looked up as this release asks it, then as
   each listed release asked it, newest first. A test fails when one of them
   changes and the one before it is not listed.
3. **Checked and named as before.** Decision 4 holds for every answer found.
   A description or taste verdict taken from one names the model that wrote
   it, and a description the instruction it was written under. A cover
   comparison names the reviewer in use, as today.
4. **A change that must ask again.** A release whose change would refuse many
   kept answers, such as new cover labels, or change which source texts are
   sent for many books, is shown to the owner first, with how many questions
   it asks again and an estimate of what they cost.
5. **What still asks.** A changed source text or cleanup choice, a new picture,
   changed taste rules, another reviewer chosen by the owner, Retry description
   advice, a taste Try again and Retry visual review ask as before. Lookups at
   free sources are not affected.

A description already written therefore keeps its form when the instruction
improves, until its sources change or the owner presses Retry description
advice. A newer model in a family answers only new questions.

Validation: `tests/unit/test_reviewer_answer_keys.py` holds every input of the
three keys to its listed history;
`tests/integration/test_reviewer_answer_reuse.py` changes the instruction and
moves a family to a newer model, and neither sends a request, nor does a
question the product repeats itself after a limit or a taste answer kept under
the schema before #2861;
`tests/integration/test_authored_description_carry.py` keeps a chosen
description through a reworded instruction.
