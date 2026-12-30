# ADR-0108: Keep owner state in a ledger, regenerate derived state offline, and keep one record of the owner's answer per field

- Status: accepted (2026-11-26, the owner's own answer), with its amendments
  to the records under "Amends", ADR-0071's among them.
- Date: 2026-11-24
- Owners: project maintainers
- Issues: #2037 (this record); built by #2036 (C0, merged), #2038 (C2),
  #2039 (C3), #2040 (C4'), #2041 (C6)
- Amends: ADR-0013 (superseded for the application database from the
  cutover; every other store, report, configuration and document schema
  keeps it), ADR-0085 (manual holds
  replaced by the record, including Amendments 1 to 6), ADR-0096 (carried
  answers under Book matching), and ADR-0014, ADR-0034, ADR-0039, ADR-0049,
  ADR-0057, ADR-0059, ADR-0071, ADR-0082, ADR-0084, ADR-0087, ADR-0095 and
  ADR-0105 as
  the table
  in [Effect on other decisions](#effect-on-other-decisions) says; ADR-0101,
  ADR-0112 and ADR-0113 (a file of another schema is set aside on start, #2244)
- Supersedes: none until the cutover
- Superseded by: none
- Amended by: [plain indexes updated in place](#amendment-plain-indexes-updated-in-place-2149)
  (#2149, accepted 2026-12-09); [upgrade on start](#amendment-upgrade-on-start-2155)
  (#2155, accepted 2026-12-11); [the restore point is deleted after 30
  days](#amendment-the-restore-point-is-deleted-after-30-days-2187) (#2187,
  accepted 2026-12-14); [a write of unknown outcome is read back after the run](#amendment-a-write-of-unknown-outcome-is-read-back-after-the-run-2200)
  (#2200, accepted 2026-12-14); [consent kept across upgrades](#amendment-consent-kept-across-upgrades-2184)
  (#2184, accepted 2026-12-14); [three stores set aside on
  start](#amendment-three-stores-set-aside-on-start-2202) (#2202,
  accepted 2026-12-15); [kept answers set aside on
  start](#amendment-kept-answers-set-aside-on-start-2244) (#2244, accepted);
  [a chosen cover is checked on every new
  case](#amendment-a-chosen-cover-is-checked-on-every-new-case-2246-2240)
  (#2246, #2240, accepted); [the reset step is built before its first
  use](#amendment-the-reset-step-is-built-before-its-first-use-2156) (#2156, accepted);
  [a chosen cover on a case that takes no
  comparison](#amendment-a-chosen-cover-on-a-case-that-takes-no-comparison-2268)
  (#2268, accepted 2026-12-24); [a Resume follows its own book's
  work](#amendment-a-resume-follows-its-own-books-work-2198) (#2198, accepted
  2026-12-14); [the notice names its run and keeps every
  list](#amendment-the-notice-names-its-run-and-keeps-every-list-2195-2232)
  (#2195, #2232, accepted 2026-12-16); [the reviewer's answers are
  kept](#amendment-the-reviewers-answers-are-kept-2150-adr-0112) (#2150, by
  ADR-0112, accepted 2026-12-12); [an extra index or trigger on a ledger table
  is dropped on
  start](#amendment-an-extra-index-or-trigger-on-a-ledger-table-is-dropped-on-start-2026-12-24)
  (accepted 2026-12-24); [a log beside the provider-recovery
  database](#amendment-a-log-beside-the-provider-recovery-database-2026-12-24)
  (accepted 2026-12-24); [comparisons a plain index may
  use](#amendment-comparisons-a-plain-index-may-use-2026-12-24) (accepted
  2026-12-24);
  [derived state the open refuses is regenerated on
  start](#amendment-derived-state-the-open-refuses-is-regenerated-on-start-2462)
  (#2462, accepted 2026-12-25); [a start on an altered ledger exits with one
  line](#amendment-a-start-on-an-altered-ledger-exits-with-one-line-2379)
  (#2379, accepted 2026-12-25); [a value changed in Audiobookshelf holds its
  field](#amendment-a-value-changed-in-audiobookshelf-holds-its-field-2367-adr-0085-amendment-7)
  (#2367, accepted 2026-12-24); [restore points and set-aside folders count
  from when they reached the
  volume](#amendment-restore-points-and-set-aside-folders-count-from-when-they-reached-the-volume-2769)
  (#2769, accepted 2026-12-25); [a chosen description is checked on its own
  case](#amendment-a-chosen-description-is-checked-on-its-own-case-2175)
  (#2175, accepted 2026-12-16 and 2026-12-24); [title, subtitle and series are
  asked one by
  one](#amendment-title-subtitle-and-series-are-asked-one-by-one-2986) (#2986,
  accepted 2026-12-29); [an answer still to be written is never
  dropped](#amendment-an-answer-still-to-be-written-is-never-dropped-3013)
  (#3013, accepted 2026-12-30)

## Owner answers this record rests on

The owner chose this design, "C-minus", as the 1.0 upgrade decision on
2026-11-15 ("1.0 waits for C-minus") and answered its open questions on
decision cards on 2026-11-24:

| Question | Answer | Time (UTC) |
| --- | --- | --- |
| Should a kept, unwritten answer still be written after a re-read? | Yes, full effect | 09:11:07 |
| Approve one record of your answers replacing holds in C2? | Yes, covers included | 09:11:21 |
| Build ledger migrations before 1.0? | Yes, before 1.0 | 09:11:31 |
| File the stage issues now and start C0? | Yes, file and start C0 | 09:12:02 |
| Keep Activity's automatic records across a regeneration? | No, keep them (superseded by the next answer) | 09:11:49 |
| When should Activity start keeping automatic records across upgrades? | Later, as its own change | 10:41 |

Earlier, on 2026-11-15, the owner answered that a later reading asks a field
again "only if its choices changed", and wrote that automatic decisions should
stay on across released upgrades, because "asking users to [re-enable]
automatic after every upgrade is asking too much from a project that aims to
be highly automatic", and that migrations are wanted "shortly after 1.0 or
before".

## Context

Every persisted-shape change is a clean rebuild (ADR-0013). The owner loses
decisions, consents, holds, cover choices, suspensions and write history, and
in store mode the settings and secrets, and repeats first-run setup
([Upgrades](../../operations/upgrades.md#clean-rebuild)). `CHANGELOG.md`
marks about 100 entries **Clean rebuild required** in the pre-release period.
Most of them changed only state the product recomputes from the library and
its providers: reports, proposals, cases, automatic decisions and their
indexes and facts. Stored provider answers can survive a clean rebuild in
their own store when the owner keeps it (ADR-0101), so the expensive part of
re-reading a library need not be lost; the owner's own state still is. ADR-0013 deferred an
upgrade promise to the first production release, and 1.0 cannot make one
while every change discards the owner's answers.

The owner's answer on a field is kept today by a manual hold on each case of
the work, carried to the next case by joining the case transition history
(ADR-0085). Each new reading that the hold did not anticipate has needed its
own amendment: every answer holds (Amendment 1), pins live on the hold
(Amendment 2), cover Resume (Amendment 3), the hold kept across leaving and
turning on Automatic (Amendment 4), held fields in Preview (Amendment 5) and
a pin taken back (Amendment 6). An unwritten answer still lapses at a new case
or episode. A hold is per case, and cases are derived, so the owner's answer
cannot survive a regeneration in that form.

## Decision

### Two partitions in one file

The application database is divided into a **ledger** and **derived state**.

- **Ledger:** canonical owner authority or its audit; a safety budget; or a
  paid, capped artefact that cannot be rebuilt offline. It is versioned,
  backed up and kept by every regeneration. Ledger history that never
  authorises anything (such as no-change rows) is still ledger.
- **Derived:** everything the product recomputes from the library, its
  providers and the ledger. `regenerate-derived` drops it and recreates it
  empty, and preparation rebuilds it. A paid artefact keyed to a derived
  identity, such as a judge verdict on one cover comparison, is derived: it
  cannot outlive the comparison it judges, and the cap that bounds its cost
  is ledger. This qualifier is added by this record, beyond the approved
  design's criterion, for the cover taste tables that landed after it.

Both partitions stay in the one file, so every transaction that writes both
today (recording a decision, admitting a case, persisting a preview outcome,
activating a policy, the attention triggers) stays one transaction. Two files
joined by `ATTACH` would need the attention triggers rewritten as application
code, foreign keys across files and a wider binding and crash recovery, for
no gain over a drop and recreate in one transaction.

Rules for every ledger row:

- **No reference into derived state.** A ledger row never has a foreign key to
  a derived row. It keeps the derived ids it was made against (case,
  proposal, report, fingerprint, consideration) as plain provenance, and a
  reader that finds no matching derived row reads "not current", never an
  error. Derived rows may reference ledger rows. A schema test enforces both
  directions.
- **Item key.** A ledger row about a work carries
  `(connection_name, library_name, item_id)`, and `destination` when it is
  about one field. A rename of a configured library or connection detaches
  owner state exactly as it does today.
- **Copy what is read.** A ledger row stores every value its readers need when
  no derived row matches: the decided value, the display title and previous
  value at decision time, the whole chosen description candidate, the chosen
  cover's digests, target and observed identity, and for write plans and
  no-change rows the display title and connection label. The owner's rows
  also keep the work's authors, for Activity's author label; Automatic's
  keep none, though its no-change rows keep the value they kept.
- **Validation by partition.** Open validates terminal ledger history by its
  shape, its own copies and its ledger references; whether its derived
  provenance is current is a read-time question. Live rows (non-terminal
  plans, current authorities) keep every check they have today, because a
  regeneration revokes them all first. A copy that cannot verify itself
  (a display title, a previous value) is an accepted gap recorded in
  [Schema admission](../security.md#schema-admission) when C2 builds it.

**Classification at c68a3d9.** Ledger:

- owner settings and credentials: `owner_settings`, `owner_setting_secrets`,
  `reviewer_access`, `reviewer_access_secrets`;
- policy: `metadata_policy_drafts`, `metadata_policy_resolutions`,
  `metadata_policy_state`, and `metadata_policy_transitions` with two new
  settled counts (`completed`, `failed`) so a settled transition reads without
  its derived items;
- controls and safety: `automatic_safety_state`, `field_effect_control`,
  `field_effect_suspensions`, `reviewer_task_requests` (the daily paid-request
  cap), and the owner part of `review_preparation_control` (`paused`,
  `first_boot_acknowledged`, `work_identity_level`), split from its
  scheduling part;
- decisions and writes: `human_decisions`, `human_decision_events`,
  `field_effects`, `field_effect_events`, `field_effect_actions`,
  `field_effect_cleanups`, `field_effect_authorities`,
  `field_effect_consents`, `field_effect_no_changes`;
- owner choices split from automatic ones: owner cover selections and the
  owner cover pointer (split from `cover_selection_authorities` and
  `current_cover_selection_authorities`) and owner authored descriptions
  (split from `description_decisions`, with the chosen candidate document
  copied verbatim) with the question each answers,
  `owner_authored_description_questions`;
- owner cover taste: `cover_taste_profile_versions`, `cover_taste_builds`;
- retained originals: `retained_cover_bindings`, `retained_cover_listings`,
  `retained_cover_removals`;
- owner links and imports: `owner_links`, `identifier_imports`,
  `identifier_import_events`;
- new with this design: `ledger_meta`, `derived_regenerations`, the record and
  its events (below) and `carry_outcomes`.

`field_effect_manual_holds` is deleted at the cutover; the record replaces it.
Every other table is derived, including `automatic_decisions` and the
automatic halves of the three splits, cases, transitions and episodes,
reports, proposal sets, Book matching level rows, cover considerations and
their events, `cover_automatic_held`, `cover_taste_judgements`,
`cover_taste_verdicts`, description advice attempts and candidates,
preparation state, browse and attention facts, `metadata_report_value_flags`,
`library_visit` (its positions are row ids of derived tables) and
`browse_fact_identity`. Of the two views, `review_attention_refresh` is
derived and `current_owner_links`, over `owner_links` alone, is ledger. Any
trigger whose body writes a derived object, including the
attention triggers on ledger tables. A later table is classified by the same
criterion in the change that adds it.

Automatic decisions are derived because a rotated qualification digest no
longer decodes (ADR-0087): kept in the ledger, every qualification or policy
change would need a migration. What Automatic wrote stays audited by the
self-contained write plans and their events.

The other stores are unchanged: the session database; the provider-recovery
database, whose jobs name a package that no longer exists after a
regeneration and so fail closed; the provider-response store (ADR-0101),
which a regeneration never touches; and the catalogue. The artifact store is
referenced by digest from both partitions. Its sweep also keeps the bytes of
every owner cover pointer's selection (an unwritten one the run keeps among
them, amendment decision 7), of each work's latest written owner
selection, of every cover answer the record holds, and of every non-terminal
cover plan's desired value, and stops keeping other unwritten owner
selections of earlier epochs and automatic history.

### Identity across a regeneration

`ProposalSet` gains a `derived_epoch` field carried in the proposal document.
Every site that evaluates or re-verifies a proposal set reads
`ledger_meta.derived_epoch` in its own transaction and passes it, so after a
regeneration every proposal set id, review proposal id and case id differs
from every id before it in the database's own history. At epoch 0 the key is
omitted and the decoder refuses an explicit 0, so the ids of a fresh file and
of every test fixture do not change. Within one epoch nothing changes: the
same content recomputes the same ids and episode floors apply as today.

Because every reader that decides whether a decision, authority or plan is
live starts from a lineage-current case id, a decision of an earlier epoch is
history to every reader without a per-row epoch check. The command still
revokes every current authority through the existing revocation, writing the
column and the canonical document together, so ledger-only readers and the
next open read the truth.

### One record of the owner's answer

**The owner's latest answer on a field of a book is kept in one ledger record,
and every automatic path reads it.** This replaces manual holds. While the
record holds an answer, Automatic may still record its own decision for the
field, so Resume can act, but plans no write from it. The record is replaced
by the owner's next answer and cleared only when Resume automatic handling
completes, or when a withdrawal leaves no answer from an earlier case to fall
back to. A re-read, a new case, a new episode, the book leaving and returning,
a policy change, a regeneration and `--retire-pending` never clear it.

`owner_field_answers` holds one row per
`(connection_name, library_name, item_id, destination)`:

- the answer: `source` (`human`, a `human_decisions` row, carried rows and
  cover answers included; or `authored_description`, an owner authored
  description) and its id;
- `ordinal`, from one ledger counter taken in the answer's transaction. Every
  `human_decisions` insert, withdrawals, `matching_changed` rows and carried
  rows included, takes its ordinal from this counter, and an owner authored
  description stores its ordinal in its own row;
- copies so no reader needs a derived row: the outcome and value document (for
  a cover, the chosen candidate's transport and preview digests), the display
  title and when it was recorded;
- the question halves the answer was given against: `offer_digest` and
  `seen_target_digest` (see [The question check](#the-question-check));
- `review_case_id` and `episode` where it was given, used for history, the
  withdrawal rule and the question check's trigger, never as a lapse test. The
  episode joins the human decision document (its next version), so it is a
  ledger fact;
- `previous_answer_id`, the answer a withdrawal restores;
- `carry_eligible`, false once a withdrawal restored this row, a
  `matching_changed` row superseded it, an earlier build's `--retire-pending`
  retired its plan, or the question check closed a failed Resume over it;
- `open_resume_id`, the open Resume request or null;
- `pin_fingerprint`, set by `pin` and cleared by `unpin`.

It is written in the answer's own transaction at every owner-answer site:
recording a human decision (a cover answer is the same write, with the owner
selection id copied), the owner's choice of advised description text, and a
carried answer. Book matching's `matching_changed` row is not an owner answer:
it leaves the record in place and clears `carry_eligible` when it supersedes
the record's answer.

`owner_field_events` is the append-only history beside it, with kinds
`resume_requested`, `resume_completed`, `resume_failed`, `resume_superseded`
and `retired`. Each event names the item key, destination, the scan and the
`over_ordinal` (the counter's value when Resume was asked). It replaces the
hold document's pending return and release token, and feeds Resume's states
on the case page and Activity's history of Resume.

**The record is a pure function** of owner answers in ordinal order (carried
rows included), withdrawals, `matching_changed` rows and the events. A test
asserts that the stored record equals the recomputed one after every proof
case. No seed is needed: C2 and C4' land together behind one clean rebuild, so
the record starts empty and no answer predates it.

**Pins** keep their behaviour (ADR-0085 Amendment 2), on the record instead of
the hold: `pin` sets `pin_fingerprint` on the standing answer's row, or makes
the pin row the record's answer where none stands, and `unpin` clears it,
leaving an ordinary answer. A pinned field is asked again only when its value
differs from the fingerprint, with the pin's own reason, and a case is kept
open while a pin reads changed (ADR-0105 Amendment 1).

**Covers** are on the record too ("covers included"). A cover answer writes
the record. The automatic cover mint returns when the record holds a cover
answer for the work, beside today's owner-pointer test, and the cover arm of
the planning query and the apply-time check read the record as well, so
Automatic never replaces an owner's cover while the record holds it. A cover
row also keeps whether its answer took the cover over from Automatic (an
automatic cover decision on its case, or a record answer that had already
done so), which is where a cover hold is set today. Cover Resume (ADR-0085
Amendment 3) is restated over the record: it is offered only on such a row,
where the derived `cover_automatic_held` mark shows the measured stage would
switch but for the owner; its request and completion are `owner_field_events`; and
completion clears the record row and releases the work's owner pointer,
whether it names the record's selection or one an earlier build's
regeneration repointed it to, before admission of the current comparison runs
again. Who is offered cover Resume is therefore unchanged: a cover chosen in
To decide still never shows it and is never switched. A cover answer given
before the latest regeneration and not written is checked on each new case,
at its first complete comparison, and skipped once that case has an outcome
row for it (#2154): when that
comparison offers a candidate with the same transport digest, over the cover
Audiobookshelf held when the owner chose (by the bytes it served for the
reading they chose on, decoded or not, and by its cover file where neither
reading was served any or a regeneration has dropped that reading), the server
records a carried owner decision for it on the new case, with its own
selection, and moves the pointer there; otherwise the cover is asked again,
the pointer stays and settles nothing on that case, and the outcome is a
`carry_outcomes` row as for any field (ledger format 4). A Put back or a
larger copy names no digest and is asked again. The case page shows an asked
cover's earlier choice by its day and its picture: the preview the record
answer's own selection names, which the ledger keeps, served by case alone at
`/api/v1/covers/earlier-choice` only while that case asks the answer again
and it is unwritten.

**Ported rules.** The hold rules that landed before the cutover become rules
over the record in C2, with no behaviour the owner sees dropped: every answer
keeps its field (Amendment 1); a written value held as the owner's answer; a
withdrawal after leaving Automatic; the answer and Resume kept across leaving
and turning on Automatic (Amendment 4); the held line in Preview
(Amendment 5); a pin taken back (Amendment 6); and going back after a write
(ADR-0105). The automatic mint keeps the exemptions Amendments 4 to 6 added,
read over the record instead of a hold on the case: where the record holds the
field's answer, the case's latest answer for the field is not a withdrawal,
and either Automatic decided the field on the case in an earlier generation
or the owner only pinned it and took the pin back, Automatic still records
its decision, so the case shows the held choice, Activity's "Held by you"
note and Resume.

### Resume automatic handling

- **Offered from the record**, not from the case: on the book's page wherever
  the record holds an answer for a text field or the description, the work
  has a current case, the field is set to Automatic and Automatic's shared
  safety conditions pass for that site (`AUTOMATIC_SITE_CONDITIONS`, C0). A
  field answered in Preview, while paused, under Ask me, or carried while
  Automatic was off can therefore always be handed back. Resume is not offered
  while a pin is in force, as ADR-0085 Amendment 2 shipped (r7.2 N16 had
  Resume unpin first; the shipped rule stands). C2 declares the Resume offer
  as a site in that map.
- **Request.** Writes `resume_requested` with `over_ordinal`, sets
  `open_resume_id`, requeues the projection of the work's current case and
  starts a scan.
- **During and after a Resume** the automatic mint's conflict test and
  automatic description admission ignore owner rows for the destination at or
  below the open or latest completed request's `over_ordinal`, and valueless
  cause rows at any ordinal, so the requeued projection records Automatic's
  decision and a later return to an earlier case is not blocked by an answer
  the owner handed back.
- **Completion**, after the requested scan succeeds: if the record's ordinal is
  at or below `over_ordinal`, one transaction revokes the authority of every
  owner answer the request covers (closing a `planned` or `retryable` plan of
  one as superseded), deletes the record row, re-arms the active generation's
  automatic authority for the field on the current case if there is one, and
  writes `resume_completed`. It waits while a covered plan is `claimed`,
  `applying` or `reconciling`. With no automatic decision to re-arm (the field
  abstains, a bundle partner still has a record, the projection was stale),
  the field is asked in Attention and the next case is decided by Automatic.
- **An answer during a pending Resume** has a higher ordinal, so completion
  leaves it, and the request closes `resume_superseded`. A withdrawal that
  restores an earlier answer keeps the request open; one that empties the
  record closes it `resume_superseded`.
- **Failure.** A requested scan that ends with failures writes
  `resume_failed` and leaves the record and the request; a later successful
  run of the same case still completes it. A request whose latest event is
  `resume_failed` does not count as open for Attention, so the field is asked
  rather than hidden while scans keep failing, and the question check's step 0
  closes it at the next case without carrying.
- **The owner's arm after Resume.** The planning query plans an owner's row,
  human or authored description, only while the record names it. A carried
  row also takes the automatic arm's package join, so it plans only once its
  case is published. After
  completion an unwritten owner answer can no longer plan beside re-armed
  Automatic, and a replaced, restored or withdrawn answer never plans.

### The question check

**When.** At the first projection of a book's case whose
`(review_case_id, episode)` differs from the record answer's (a new case, a
return to an earlier case in a new episode, within a release or after a
regeneration), inside the projection's transaction after its automatic block
and on every path out of it, including Preview and the early returns (a cover
is checked instead when its comparison is recorded, and again as the
projection publishes the case's package, which a carried cover needs; see
Covers). The
case is staged there, not yet published, so a carried row is recorded under
the staged-currentness guard the automatic mint uses, in place of the
current-case checks of an owner's request; mint and carry commit together.
A refused or never-run check is retried at startup, dormant start and scan
start, and when a deferring plan reaches a terminal state; a cover's only
when its case's comparison is recorded or its package published again. Each answer, case
and episode gets one `carry_outcomes` row; a requeued projection of the same
case does not repeat it. `resume_pending` and `deferred` are provisional and
replaced by the retry's outcome; every other outcome is final.

**The question.** `decision_question` (`decision-question-v1`) is the offer
digest's document without proposal ids, split in two halves: the **offer
part**, every alternative the field itself offers, by value and lineage rule
(until #2986, those of the whole title, subtitle and series group); and the
**target part**, the
Audiobookshelf state and value of the answered destination only (with the
subtitle where the answer's plan writes it as a companion, or, for an answer
not yet planned, where the planner's bundle rule would write it at the
check). A title, subtitle or series answer is asked again only when that
field's own choices, or its own value in Audiobookshelf, changed. A changed
Book matching level still asks again, as before (the #2986 amendment). A
provider-consensus title election that runs
only while the target holds the book's own EPUB title is an expected non-carry
too: after the owner's own write the offer gains the EPUB's decorated title,
so that answer is asked again once, and the answer given then carries.
An owner's chosen description has halves of its own (step 5).

**Steps**, for each text field and the description with a record row:

0. A Resume is open: no carry; outcome `resume_pending`, run again when the
   request closes without completing. A request whose latest event is
   `resume_failed` is not open: instead, the owner's last instruction for the
   field was to hand it back, so nothing carries and nothing plans. The
   request closes `resume_superseded`, the record loses carry eligibility,
   and the outcome is `asked_again`, so the field is asked in Attention and
   Resume is offered again. This is the design thread's ruling on the record
   (2026-11-24), replacing r7.2's "a carry … in between supersedes it"; the
   owner may overturn it.
1. Not carry-eligible: outcome `asked_again`.
2. The answer's plan is in flight (`planned`, `claimed`, `applying`,
   `reconciling`, `retryable`, or `stale` for its connection, which ADR-0039
   restores when the connection returns): outcome `deferred`, resolved by the
   retry.
3. **Same question?** The new case's offer part must equal `offer_digest`, and
   its target part must equal the expected target: the answer's own value if
   it was written (a verified plan or a no-change row for it or its carry
   chain), otherwise `seen_target_digest`. An owner's chosen description
   written only by a no-change row also matches the target that row found
   holding it, since descriptions compare without spacing or case. A plan
   stopped for the owner (`third_value`, `target_changed`, `readback`,
   `restore_unavailable`) never matches.
4. **Same question: carry.** The server records `HumanDecision.carried` through
   the ordinary recording steps. An unwritten `accept` or `owner_entered` is
   carried with its original's application, so it plans under the consent
   current when it plans and every guard. A written or settled answer, and
   every `keep_current` and `reject`, is carried with a new application value,
   `settled`, admitted on both media and only on a carried row: it settles
   Attention and plans nothing. It is not ADR-0071's `recorded_only`, which
   stays F45 history that only an audiobook case may carry, with its own
   historical reason. The carried row replaces the record's answer and
   ordinal, and the record takes the new case's `(review_case_id, episode)`
   and halves, so later projections of that case do not run the check again.
   It names its root original (`carried_from`) as `previous_answer_id`, keeps
   carry eligibility, and an agreeing automatic authority on the new case is
   closed as a replacement closes it today. Outcome `carried`.
   An owner's chosen description is carried as a new
   `owner_authored_descriptions` row that keeps its root's candidate
   document verbatim and binds the new case, the current policy generation
   and the current description settings; its question row names the root
   (`carried_from`). It becomes the case's chosen advice, closes the record
   answer's authority and Automatic's description decisions on the case,
   and the record takes it. It writes the kept text while it is the case's
   chosen advice, its binding is current but for the reviewer, the advice
   request its report asks under the current cleanup choices is still its
   offer part, and the kept text still reads; a kept text the reader
   refuses at the carry gives `invalid`.
5. Otherwise (a different question, a field absent or not actionable, an
   unwritten corrective `keep_current`, or a constructor refusal): no carry,
   the record stays, and the outcome is `question_changed`,
   `target_changed`, `asked_again` or `invalid`. The field is asked again.
   A field that offers no choice follows the #3013 amendment instead.
   For an owner's chosen description the offer part is the digest of the
   advice request the case's report asks under the current cleanup choices
   (the source descriptions, the instruction and the output schema), naming
   no engine, model, key or access revision, so a change of reviewer alone
   never asks it again. The digest matches in this release's wording or any
   earlier one's, so a reworded instruction or schema does not ask it again
   either (#2973, accepted 2026-12-29); a report with nothing to advise, or
   an audiobook whose recording is not admitted, asks no question. The
   target part is the case's description, as for any description answer. The field is
   actionable where it offers the owner a choice with advice. A chosen
   description recorded without halves, before ledger format 3, is asked
   again once (`asked_again`); the owner's next choice records them. The
   record still keeps Automatic from writing the description until the
   owner chooses again or uses Resume.

A pinned field compares the library's value with `pin_fingerprint` instead of
the question, and is not carried. A carried row's idempotency digest is derived from its root
original, the case and the episode, so a work that moves X, Y, X, Y gets one
carried row per visit. A withdrawal or a `matching_changed` row is never
carried, because the record never holds one.

**Authority.** A carried answer is an owner decision formed by the server,
not by an owner request. It needs its own constructor, keeps its original's
`cause`, has its own audit event kind (an authored description's carried
row names its root in `owner_authored_description_questions` instead), and
grants exactly what its original
granted, on a later case or episode of the same book asking the same
question, within a release as after a regeneration. A carried cover
decision also names its own new owner selection on the new comparison. That is the one exception
to "an owner decision is a request with session, CSRF, Origin, target
fingerprint, case currentness and idempotency key" and to "preparation creates
no owner decision" ([security](../security.md#owner-decisions),
[publication](../security.md#publication)).

### Attention

- An active-generation automatic decision, or a current automatic description
  decision, settles a field only when the record holds no answer for the work
  and destination, or holds one with a Resume open. An active-generation
  automatic decision also does not settle while the case episode's latest
  human row for the field, pins and unpins aside, is the owner's withdrawal.
  Book matching's `matching_changed` row is not one: the answer it asks again
  reads as a pin taken back does, decided only where Automatic decided the
  field, held in Preview, and otherwise as without the answer. That field
  is asked where the case offers a decision on it, so an emptying withdrawal
  never leaves it reading as decided by Automatic; Automatic decides it again
  from the book's next case or episode ([Withdrawal and carry
  eligibility](#withdrawal-and-carry-eligibility)). A Resume over the
  withdrawal that has completed, or is open and has not failed, takes the
  withdrawal back, and Automatic's decision settles the field again. The
  description decision has no such case: an owner's description decision,
  keep current among them, removes the case's current description decision,
  Automatic authors none while such a row counts, and the owner cannot
  withdraw a description.
- Everything else that settles a field today still does: the case episode's
  latest human row that is not a withdrawal (carried rows, `settled` ones
  included), an authored description, and the owner cover pointer, except on
a case that asks the record's cover answer again. An owner
  row at or below the latest completed Resume's `over_ordinal` no longer
  settles the field, and the case page does not show it as the field's
  decision.
- A field also counts as settled while its latest carry outcome for the case
  and episode is `resume_pending` or `deferred`, and while the record holds a
  `pin_fingerprint` equal to the library's current value for the
  destination, on any case or episode. A pin that reads changed asks with the
  pin's own reason.
- **New reason `asked_again`:** the record holds an answer, the case episode's
  latest human row for the field is absent or a withdrawal, and either the
  latest outcome is `question_changed`, `target_changed`, `asked_again` or
  `invalid`, or the record is not carry-eligible. A pinned field never takes
  this reason; it is asked with the pin's own. The field shows the earlier
  answer and why it is asked: the choices changed, the value in
  Audiobookshelf changed, the owner asked to be asked again, a Resume the
  owner asked for did not finish, or the planned change was retired. This reason is distinct from Activity's existing
  `asked_again` note, which marks an answer that lapsed when a work came back
  to an earlier case in a new episode; under the record that lapse happens
  only when the question check asks again, and C3 words the note to match.

| Situation on the new case | Asked? | Automatic writes? |
| --- | --- | --- |
| Same question, answer unwritten | no (carried) | no; the owner's value writes once under consent |
| Same question, answer written or a refusal | no (carried as `settled`) | no |
| No choice offered, answer unwritten, value in Audiobookshelf the one the owner saw (#3013) | no (carried) | no; the owner's value writes once under consent |
| No choice offered, answer unwritten, Audiobookshelf already holds the chosen value (#3013) | no | no; nothing to write |
| No choice offered, answer unwritten, any other value (#3013) | yes, `asked_again`; never on Ignore | no, until Resume |
| Choices changed, field set to Automatic | yes, `asked_again` | no, until Resume |
| Choices changed, field under Ask me or in Preview | yes | no |
| Value changed in Audiobookshelf | yes | no, until Resume |
| Withdrawn, retired, or Book matching changed it | yes | no, until Resume |
| Resume requested | no | Automatic's decision plans once Resume completes |
| Resume failed, then a new case | yes, `asked_again`; Resume offered again | no; the owner's earlier answer is not written |
| Resume completed, no automatic decision on the case | yes, with the field's own reason | on the next case |

### Withdrawal and carry eligibility

- **Restore from earlier cases only.** When a new answer replaces the record,
  its `previous_answer_id` is the replaced answer if that was given on a
  different case or episode, and otherwise the replaced answer's own
  `previous_answer_id`. A carried row counts as given on its root original's
  case and episode. So A then B on one case, then withdrawing B, leaves no
  answer from that case.
- **Withdrawing the record's answer** restores `previous_answer_id` when no
  completed Resume covers it, with `carry_eligible` false (the owner said
  "ask me again": Automatic stays off, nothing carries or plans), and
  otherwise deletes the row, so Automatic decides the field at the book's next
  reading. Withdrawing a carried row therefore restores its original as not
  carry-eligible. Whether a carried copy of a written answer can be withdrawn
  follows `carried_from` to the original's plans.
- **Withdrawing another answer** leaves the record alone; a withdrawal after a
  completed Resume finds it empty and leaves it empty.
- **A withdrawal is refused beside an automatic decision** on its case only
  where that decision settles the field under [Attention](#attention): when
  the record holds no answer for the destination, or holds one with a Resume
  open. Beside a record answer an automatic decision plans nothing, so it does
  not refuse the withdrawal. This matters on a new case, where the question
  check runs after the automatic block, so a field set to Automatic can hold
  both Automatic's decision and the carried row; the owner can still withdraw
  the carried row before it writes. A withdrawal that deletes the record
  also revokes, in its transaction, the authority of an automatic decision
  already on its case for the destination, so that decision does not start
  to settle or plan; the case's latest row is then the withdrawal, so
  Automatic decides the field from the book's next case or episode. No other
  case-scoped withdrawal rule remains.

### Readers

Every automatic path reads the record by item key and destination instead of
a hold on the case: both copies of the planning query (the automatic arm, the
description arm and the cover arm), the title and subtitle bundle, the
apply-time refusal of an automatic plan, the automatic field, cover and
description mints, automatic description advice's authority, the Attention
clear test and reasons, the case page's held state and the pending Resume
work list. Title recovery keeps today's case-scoped
clause: it does not requeue a case holding an owner decision on its title.
The hold table, its
document and validator, its writers and readers, the hold carry at admission,
and the released-row tests are deleted.

### Startup

Startup stays read-only before any mutation and reads `ledger_meta` first:

| File | Startup |
| --- | --- |
| absent | created fresh |
| ledger exact, derived exact | opens |
| ledger exact, derived from another build | refuses before any write and names `regenerate-derived`; the container entry point regenerates before the server starts, or shows the waiting page |
| ledger exact, derived this build's apart from plain indexes on derived tables | the container entry point updates them in place before the server starts ([decision 11](#amendment-upgrade-on-start-2155)); the server's own open still refuses ([amendment](#amendment-plain-indexes-updated-in-place-2149)) |
| ledger from a newer build | refuses before any write and says a newer build upgraded the database: start that build again or put back the restore point (#2152); the container shows the waiting page in these words |
| ledger from an earlier build, or no `ledger_meta` | refuses: clean rebuild required until C6; after C6, names `regenerate-derived`, which migrates the ledger; for an earlier ledger, the container entry point migrates before the server starts, or shows the waiting page |
| an extra or altered ledger object | refuses, as today |
| an extra or altered derived object | refuses before any write; the container entry point regenerates before the server starts, or shows the waiting page |
| ledger exact, derived this build's, content the server's open refuses | the server's open refuses before any write; the container entry point then runs the command's check before any regeneration, and when it accepts the database, regenerates once per build with `--retire-pending` before the server starts ([amendment](#amendment-derived-state-the-open-refuses-is-regenerated-on-start-2462)); when the check refuses, nothing changes and the refusal stands as today; when the volume is too full, the waiting page says so; when the open still refuses on the start that regenerated, that start exits with the open's error; when the open refuses on a later start and the derived state is still that build's own marked regeneration, the waiting page shows with reason `stopped` and nothing changes |

The server process never drops, migrates or regenerates; the container
entry point runs the index update, the regeneration or the migration before
it. Each refusal raises one
exception family, `PersistedStateRefusal`, which first-boot detection passes
through unchanged, so the owner sees the message in file and store mode;
the entry point shows the waiting page for these, except a clean rebuild's,
which still exits with its message. Every other error keeps failing closed
as it does today.

### The offline command `regenerate-derived`

The only operation that changes derived state outside ordinary work. When
only plain indexes on derived tables differ it updates them in place instead
of regenerating ([amendment](#amendment-plain-indexes-updated-in-place-2149)).
The container entry point runs the same steps before the server starts
([decision 1](#amendment-upgrade-on-start-2155)); running it by hand on the
stopped volume is how an owner sees an open Resume request or policy check
before a run closes it, since only those stop it at its report:
`docker compose run --rm mechanical-librarian regenerate-derived`. The
container entrypoint accepts exactly three argument vectors: none (the
server, unchanged), `regenerate-derived`, and
`regenerate-derived --retire-pending`; anything else exits 2 with a one-line
usage before anything is opened. The command never contacts Audiobookshelf or
a provider, and is composed with no network client.

1. **Admission.** It opens the file through the same binding as the server, so
   it refuses while a server holds the volume. A ledger-only validator is
   passed to all three validation points of the open, so a killed old server's
   journal is recovered against the ledger alone, and derived admission is
   never lent to a dependent. The ledger must be exact (format version, every
   object, canonical documents). Before C6 a ledger mismatch refuses as clean
   rebuild required. After C6 admission also accepts a ledger at an earlier
   version that this build's chain reaches, validated at that version without
   changing it (its content is proved by migrating a private scratch copy,
   #2041); the migration itself runs only
   in step 6, after the retained backup. `integrity_check` and a foreign-key
   check of every ledger table must pass. It refuses with
   nothing to do only when no ledger migration is pending and the derived
   partition is already exact; a pending ledger migration with a current
   derived partition still runs. The volume must hold the
   retained backup plus three file sizes (the rollback journal and crash
   recovery's copies of the file and journal).
2. **The gate, from ledger rows only.** No plan stops a run. Without
   `--retire-pending` it stops while a Resume request is open or the active
   policy generation's transition is still `processing`; with the flag,
   step 4 closes these instead. A plan `planned`, or `claimed`, `stale` for
   its connection or `retryable` with no `applying` event, never stops a
   run: step 4 closes it ([upgrade on start](#amendment-upgrade-on-start-2155),
   decision 2). A plan `applying` or `reconciling`, or `retryable`, `claimed`
   or `stale` for its connection after an `applying` event (a write whose
   outcome is still unknown), never stops one either: step 4 keeps it for
   read-back ([amendment](#amendment-a-write-of-unknown-outcome-is-read-back-after-the-run-2200)). It names, per blocking item,
   the reasons it can compute offline (writes paused, a destination or
   connection suspended, preparation paused, the library no longer
   configured), and otherwise says to start the previous build and read
   Activity.
3. **The report**, per library, naming items only by item key and
   destination, never a title, author, path or value: (1) unwritten answers,
   kept if the same question is asked again and otherwise asked again (not an
   answer under an open Resume request or one whose plan list 5 names, which
   is asked again); (2)
   written answers, counted; (3) authored descriptions not yet written:
   kept if the same question is asked again and otherwise asked again; one
   recorded before ledger format 3 is asked again (as in list 1, not one
   under an open Resume request or one whose plan list 5 names); (4)
   owner cover choices not written: kept if the same cover is offered again
   and otherwise asked again; a Put back or a larger copy is asked again; (5) plans stopped for the owner, which leave Activity's
   owner-action count and no longer stop a run: an owner's answer among them
   is asked again, and Automatic decides its own field again from the next
   read. Counts are upper bounds. It also counts, in a list of their own
   that stops nothing, the writes Audiobookshelf may have received, which
   the server reads back. It also says when
   an earlier retained copy will be replaced.
4. **Decision rule.** With no flag it proceeds only when no
   Resume request or policy transition is open;
   otherwise it prints the report, writes
   nothing and exits non-zero. Every run first keeps each write that may
   have reached Audiobookshelf for read-back: a `retryable`, `claimed` or
   connection-stale plan after an `applying` event moves to `reconciling`
   (`restart_readback`) with a targeted read pending, and one `applying` or
   `reconciling` is left as it is ([amendment](#amendment-a-write-of-unknown-outcome-is-read-back-after-the-run-2200)). Every run moves `claimed` plans with no
   `applying` event to `retryable` (`not_sent`), and closes them, `planned`
   plans, and `retryable` and connection-stale plans with no `applying` event
   as `superseded` (`authority_superseded`) through the existing revocation.
   `--retire-pending` is the owner's confirmation after reading the report:
   it also closes open Resume requests
   `resume_superseded`, and settles a `processing` transition as
   `completed_with_failures`.
5. **Retained backup.** Before the transaction, under the held lock, it fills a
   private scratch copy with `VACUUM INTO`, syncs it, verifies it with
   `integrity_check` and a digest of every table against the source, and renames
   it to `/data/regeneration-backup/epoch-<n>.sqlite3` (directory `0700`, file
   `0600`, an unsafe existing entry refused), replacing any earlier copy. When
   the volume is short only because it holds the copy of this same epoch (a
   killed or failed earlier run), and that copy's ledger digest equals the
   database's, its size counts as free and it is removed immediately before
   the new copy is taken; otherwise the free-space refusal stands. Crash
   recovery ignores that directory, and first-boot detection ignores it when it
   is a private (`0700`) directory of the runtime user, failing closed on any
   other entry under that name. The artifact sweep
   does nothing, and retained-cover removals wait, while it holds a copy, for
   every caller, so the copy and the artifacts stay a pair. The owner restores it with the previous release,
   setting the provider-recovery store aside (the provider-response store
   stays), or deletes the directory once satisfied.
6. **One transaction**, `BEGIN EXCLUSIVE`, foreign keys on,
   `secure_delete=FAST`:
   1. drop every object that is not in the build's ledger list, triggers and
      views first, then children before parents;
   2. ledger writes, from ledger rows only: first any pending ledger
      migration (see [Ledger format and migrations](#ledger-format-and-migrations)); then the closures of step 4; an
      owner answer whose plan is closed keeps carry eligibility and gets no
      event; every current authority is
      revoked through the existing revocation; every owner cover pointer is
      kept (amendment decision 7); `ledger_meta` gets the next epoch and the build's derived version
      and schema digest;
   3. recreate every derived object from the build's DDL and seed the derived
      singletons; the scan table is left empty, so the server's next start
      asks every configured library to scan (a kept preparation pause still
      holds);
   4. `foreign_key_check` empty and `integrity_check` passing (it also checks
      index contents, which `quick_check` does not), or roll back;
   5. one append-only `derived_regenerations` row: epochs and versions before
      and after, build, times, the backup's digest, `decision_ordinal_hwm`
      (the owner-answer counter's value, so a decision at or below it is of
      an earlier epoch) and the counts of every list and every step, with
      each item the run set aside beside it;
   6. commit.

   A crash anywhere rolls the transaction back and the next run starts again.
   Every row the steps do not name is untouched.

After a regeneration the first-boot handover is not shown again, a kept
preparation pause stays, preparation runs from the start (reusing stored
provider answers under ADR-0101's rules), settled transitions show their
settled counts and Retry refuses for a generation with no item rows, review
history shows earlier decisions from ledger copies, and provider-recovery jobs
from before fail closed. Activity and Attention show one notice per
regeneration, until dismissed, that counts the answers kept and the answers
asked again from the regeneration's first new cases, covers included. Since
#2155 it also lists what the run set aside, says the restore point is kept,
names the fields the new build writes for the first time (#2184), and counts
the questions the reviewer was asked that it had not answered before. Since
#2200 it also says how many writes Audiobookshelf may have received just
before the run.

**Activity's automatic rows of earlier cases are lost at a regeneration** until
a later change keeps them (owner, 2026-11-24, "Later, as its own change"), as
a clean rebuild loses them today. That covers Automatic's decision rows, the
policy recorded and unchanged rows, ISBN refusals, cover safeguards,
description advice attempts, "automatic pipeline unavailable", safety
superseded, and policy transition item detail. Every write plan, its events
and owner rows survive, with the display copies above, and so do all
no-change rows, Automatic's (`automatic_policy`) included: they are ledger
audit under the criterion above, so Activity keeps its "no change required"
rows. The owner's deferral covers only the derived rows listed here. The
cover taste judge runs again, within the ledger's daily cap, for current
comparisons it has not judged before
([ADR-0112](0112-keep-the-reviewers-answers.md)), so until it has, Automatic
switches no cover by taste.

### Ledger format and migrations

- `ledger_format_version` is 1 at the cutover; startup accepts only the exact
  version. Format 4 (#2154) admits a cover's `carry_outcomes` row. Format 5
  (#2155) keeps what each regeneration set aside.
- A **ledger migration** is a forward-only, code-defined function from exactly
  version `n` to `n+1`. It runs only inside `regenerate-derived`, after
  admission and the retained backup, in the same transaction as the derived
  drop, so a migrated ledger never sits beside a derived partition it was not
  built for. It preserves `human_decisions` ordinals and row order, the record
  and its question halves.
- **A ledger change** is any change to a ledger table or document, or to a
  closed vocabulary a ledger document may hold (the policy option catalogue
  and destinations, action vocabularies, setting enumerations, decision
  causes, Book matching levels, the taste profile schema, the retained-cover
  reasons, `decision-question-v1`).
- Authority a migration makes invalid is kept as history with its authority
  row set to not current; a migration never mints authority. A resolution a
  migration rewrites carries that library's consents, as an activation does
  (#2184).
- A change whose meaning cannot be preserved for some ledger tables ships a
  migration step that also resets them, which runs only once the owner
  confirmed it ([amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)). A change that cannot keep a table no
  reset may empty is not migrated: it declares **Clean rebuild required**
  with its own decision record. There is no downgrade, generic SQL,
  configuration-supplied operation or import.
- **Guards from C4':** a ledger pin (a digest of the ledger DDL, every ledger
  document's schema version and the closed vocabularies, derived from the
  ledger decoders) that fails when it moves without a new
  `ledger_format_version`; a re-encode test that opens the frozen synthetic
  `tests/fixtures/ledger/v<n>.sqlite3`, validates it through the real decoders
  and re-encodes every document byte for byte; and a `derived_version`
  constant pinned to the derived DDL, the evaluation constants and a manual
  semantics revision, which fails when the derived digest moves without a new
  version and a **Derived regeneration required** entry. A semantic-only
  derived change that forgets the revision is caught by review, not by a test.
  The derived DDL in that pin leaves out plain indexes on derived tables; a
  second pin covers them and fails when they move without an **Index update**
  entry ([amendment](#amendment-plain-indexes-updated-in-place-2149)).
- **Markers.** Until the cutover lands every persisted-shape change declares
  **Clean rebuild required**, as today. From the cutover a derived-only change
  declares **Derived regeneration required**, and a ledger change declares
  **Clean rebuild required** until C6, then **Ledger migration**. A change to
  plain indexes on derived tables alone declares **Index update**
  ([amendment](#amendment-plain-indexes-updated-in-place-2149)). A ledger
  change that ships a reset step declares **Ledger migration** and names what
  it resets ([amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)).
- **C6 is built before 1.0**, with the first ledger change after the cutover
  as its first consumer. Every ledger migration runs inside a regeneration,
  so the owner's experience of one is the same as a derived upgrade.

\#57's gates hold for every run: integrity before and inside the transaction,
the free-space reserve, exclusivity through the binding's lock and
`BEGIN EXCLUSIVE`, the verified retained backup, restart by rollback,
rollback to the previous release by restoring the retained copy, and audit in
`derived_regenerations`.

### Stages

| Stage | Issue | What it delivers | Persisted format |
| --- | --- | --- | --- |
| C0 | #2036 (merged, c68a3d9) | Automatic's safety conditions defined once, each site checked against its declared set | none |
| C1 | #2037 | this record and the documents | none |
| C2 | #2038 | the partitions, keys and copies, the split tables, the record and its events, per-partition validation, the ported hold, pin, cover Resume, go-back and kept-case rules | **Clean rebuild required** |
| C3 | #2039 | readers and the write lane without derived rows, Activity and review history from copies, the `asked_again` reason and the upgrade notice | none |
| C4' | #2040 | `regenerate-derived`, the epoch, startup refusal, the question check and carry, `ledger_meta` (the cutover) | **Clean rebuild required** |
| C5 | optional | shadow names retired from derived objects | the first **Derived regeneration required** |
| C6 | #2041 | ledger migrations, before 1.0 | **Ledger migration** |

C2 and C4' land together with no release between them, so an owner rebuilds
once. C4' is the measuring stage: on a scratch copy of a retained 250-item
development library, inside the container's memory and `/tmp` limits, the
command must finish in under five minutes, its peak free-space use must stay
inside the gate's reserve and a kill at that peak must recover, and the owner
state proof must fail its negative controls. If the bar is missed, C2 to C4'
do not land, every upgrade stays a clean rebuild and this record is marked
rejected.

### Effect on other decisions

| Decision | Effect |
| --- | --- |
| ADR-0013 | Superseded for the application database from the C4' cutover, which changes no rule before it; every other store, and every report, configuration and internal document schema, keeps ADR-0013, its qualification bridge and its provider-evidence rules. Its exact-current rule becomes this record's startup table, its derived-only adoption route is retired by `regenerate-derived`, its exclusion of "canonical row conversion, general migration machinery" is lifted for the ledger migrations above, and its deferral of post-release migration to #57 is answered by C6. |
| ADR-0085 | From C2 the record replaces manual holds: "Holds follow the work" and the hold carry at admission, the release token, the released-row rules of "Neutral or deferred", and Amendments 1 to 6 are restated over the record as described above. Withdrawal restores only an answer from an earlier case or episode. Owner-entered values, withdrawal, reselection and their refusals are unchanged, except that an automatic decision refuses a withdrawal only where it settles the field (beside no record answer, or one with a Resume open). |
| ADR-0096 | A carried answer keeps its original's `cause`, so a later Book matching change can supersede it with `matching_changed` (which clears its carry eligibility), and a carried `matching_changed` row is never formed because valueless rows are not carried. Retained validation of a terminal decision does not re-check its offer digest against level offers a regeneration dropped; a current case's decisions keep the check. Level storage stays derived. |
| ADR-0014 | Case identity binds the derived epoch through the proposal set. |
| ADR-0034 | The transition header, with its settled counts, is ledger; a regeneration never runs while a transition is `processing`. |
| ADR-0039 | A regeneration revokes every authority through the existing revocation, superseding ready and connection-stale plans with `authority_superseded`. |
| ADR-0049, ADR-0059 | The owner cover selections and pointer are ledger and suppress automatic cover, together with the record; an unwritten owner choice is kept, and carried or asked again at the first read after a regeneration. Automatic selections and pointers are derived. |
| ADR-0057 | One file, two partitions; no shared job primitive. |
| ADR-0071 | A carried copy of a written or settled answer takes a new application value, `settled`, admitted on both media and only on a carried row; it plans nothing and reads as the owner's carried answer. F45's `recorded_only` keeps its meaning, its audiobook-only admission and its historical reason. |
| ADR-0082 | Activity reads ledger copies; the rows above are lost at a regeneration. |
| ADR-0084 | Attention triggers on ledger tables are derived objects. |
| ADR-0087 | Automatic decisions are derived; nothing decodes an old qualification digest. |
| ADR-0105 | A clear holds its field through the record, and a case is kept while a pin on the record reads changed (Amendment 1). |
| ADR-0095 | The taste profile and its builds are ledger, so a profile is kept after a regeneration. The owner selection rows copy the facts profile eligibility reads, but a build can use only a choice whose comparison is still there, so after a regeneration a new profile is built from choices made since: the count shown, the 25 and 10 thresholds and Try again read only those. Judgements and verdicts are derived. |

ADR-0077 is not amended: no read admission or currentness-fact rule changes.

### Left to the owner

These change only with the owner's own answer and are not made here. The
owner accepted this record and the `AGENTS.md` exception on 2026-11-26:

- `AGENTS.md` "Change requirements" and its ADR-0013 bullet: from the cutover,
  the owner-run offline `regenerate-derived` command is the one exception to
  "never migrates" and to "never a generic migration, import, repair,
  downgrade, or canonical-data conversion", for derived regeneration and, from
  C6, code-defined exact-predecessor ledger migrations; and the
  `derived_version` rule.
- Issue #57: rewritten as the boundary this record sets, closed by C6.
- The status of this record, and milestones.

The stage that makes them true updates `PRODUCT.md`'s persisted-state
sentence and principle 5, `CONTRIBUTING.md` and the pull request template's
markers, [Upgrades](../../operations/upgrades.md),
[compatibility](../../reference/compatibility.md#the-clean-state-rule),
[backups and recovery](../../operations/backups-and-recovery.md), the
[SQLite topology](../sqlite-topology.md) and the
[security model](../security.md).

## Consequences

### Positive

- After the cutover a derived upgrade keeps settings and secrets, consents,
  suspensions and pauses, the owner's answers, cover choices, links and taste,
  and all decision and write history, with no first-run setup.
- An owner's answer survives re-reads and upgrades alike, and is written once
  when it was not yet written, so a report-only owner does not answer again
  what they already answered.
- One record replaces the per-case hold and its carry, deleting the class of
  defect ADR-0085's amendments patched one at a time.
- Automatic keeps running across an upgrade wherever the owner has not
  answered.

### Negative

- Every answered field stays off-limits to Automatic until Resume, everywhere,
  as it has been within a work since Amendment 1.
- A carried answer is an owner decision the server forms. The exception rests
  on the question being a faithful identity: a new build that offers the same
  values with the same lineage rules for different reasons still carries.
- Activity's automatic rows of earlier cases are lost at each regeneration
  until the later change.
- Cover review, description advice and taste judging are paid again only
  for questions not already answered; undecided fields are asked again.
- The retained backup holds a secret-bearing copy in store mode and stops
  artifact cleanup until the owner deletes it; a restore sets the
  provider-recovery store aside and loses its pending jobs.
- Without `--retire-pending` the gate can stay shut while writes are paused
  or a connection is down, until an open Resume request or policy check
  finishes. A field whose write is unconfirmed after a run waits while
  Audiobookshelf cannot be reached ([amendment](#amendment-a-write-of-unknown-outcome-is-read-back-after-the-run-2200)).
- C2 is large (about 15 product files and 36 test files), and C2 and C4' cost
  owners one more clean rebuild.

### Neutral or deferred

- Keeping Activity's automatic rows across a regeneration, for example as an
  append-only archive of their words, is its own later change.
- Binding `--retire-pending` to the report's digest, and a random epoch nonce,
  are possible follow-ups; neither is needed for safety.
- Clean rebuilds still start Activity empty.

## Alternatives considered

### Two stores re-attached by stable keys ("C-full")

Keeping decisions on the same case ids across a regeneration needed an
evaluation tier, case admission registry, ledger episodes and a replay window.
Three review rounds refuted its same-id mechanisms, and it kept decisions on
about one past rebuild in five for roughly twice the code.

### Defer until after 1.0

Every upgrade would stay a clean rebuild, and 1.0 could promise nothing about
upgrades.

### Hold every latest decision at a regeneration

The first form of this design turned every latest owner decision into a hold.
Every decided field would come back held after each upgrade and need Resume
one at a time, the chore the owner rejected.

### Carry only blocking

A carried answer would settle Attention and keep Automatic off but never
plan, so every unwritten value is asked again after each upgrade. It avoids
the authority exception; the owner chose full effect.

### Keep automatic decisions in the ledger

Every qualification rotation would need a migration, or the open would have to
decode old digests, reversing ADR-0087.

### Regenerate silently at startup

It would retire unwritten decisions and in-flight writes without the owner's
choice, and startup would gain migration authority. Reversed in part by the
[upgrade-on-start amendment](#amendment-upgrade-on-start-2155), by the
owner's answer.

## Validation

Documentation checks and the document-versions test prove C1. Each later
stage proves its part against the fake Audiobookshelf target through the real
admission, evaluation, planning query and planner:

- **C0 (merged):** every site checked against its declared condition set over
  the full posture and safety matrix.
- **C2:** no ledger table has a foreign key to a derived table, and every
  ledger document decodes and the file opens with every derived row deleted;
  each relaxed validator refuses a mutated copy, and a live plan's checks are
  not relaxed; the record equals its recomputation after every case below;
  pins, cover Resume, the hold fixes, going back and the kept case behave as
  before on the record.
- **C3:** Activity, review history and the write lane run with every derived
  row of earlier cases deleted, reading copies, and never raise.
- **C4' and C2 together:** the six cases of the automatic decisions audit
  (title corrected after Automatic's read-back, a previous value put back,
  answers given in Preview, while paused and under Ask me) write nothing
  automatically on any later read; genres; an unwritten answer written exactly
  once and Automatic's after Resume; Resume on a field that abstains; Resume
  during a re-read; Resume, then a failed scan, then a same-question re-read
  plans nothing, shows the field as asked and closes the request superseded; withdrawal in each order; `--retire-pending`; a plan in
  flight across a re-read; every row of the Attention table, set to Automatic
  and in Preview; a return to an earlier case; a group target; description
  advice for both owner sources; covers; and the owner state across a
  regeneration on a file whose derived partition comes from a frozen earlier
  release. Negative controls: without the record clause on the automatic arm,
  without the owner-arm record test, without step 0, without the Attention
  clause, with the expected target replaced by the seen target alone, and with
  an epoch source that never increments, the matching cases fail.
- **C4' command:** each blocking state refuses with nothing written; the flag's
  transitions; the backup verified, retained and restorable with the previous
  release; recovery and first boot ignore it and the sweep waits for it; drop
  order, planted objects, append-only audit, value-free output, no network
  client, the three argument vectors, and `PersistedStateRefusal` in both
  modes; and the measuring bar above.
- **C6:** a frozen synthetic v1 ledger migrates to v2 inside the command and
  matches the expected dump, a newer ledger is refused ("This database was
  upgraded by a newer build. Start that build again, or put back the restore
  point."), and a kill during the
  migration rolls back with the retained backup intact.

## Amendment: plain indexes updated in place (#2149)

Accepted 2026-12-09, the owner's nine decisions as the investigation
recommended them.

**Context.** A derived index is a named derived object, so adding one moved
`derived_schema_digest` and forced a regeneration and a full re-read. One of
the six `DERIVED_VERSION` bumps after the cutover (#2116) changed six indexes
and nothing else. A re-read reusing every stored provider answer took 79% of a
first preparation on a 960-work test copy and downloaded every cover image
again, so index changes were held back and batched. ADR-0013's adoption route
was first made for this case and was retired here without a recorded reason;
each earlier retirement had the same cause, a frozen predecessor stranded by
the next schema change. This amendment freezes no predecessor.

**Plain index.** Made by its own `CREATE INDEX` on a derived table; not
unique; keyed only by stored columns in the binary collation; with no `WHERE`
clause, or one that only compares stored columns with constants (`=`, `IS
[NOT] NULL`, `[NOT] IN` a list of constants, joined by `AND`). SQLite's own
description decides it (`pragma_index_list`, `pragma_index_xinfo`,
`pragma_table_xinfo` and the stored SQL), read by a strict tokenizer that
refuses anything else. Not plain: a unique index, an index over an expression,
a collation or an application function, an index SQLite makes for a
constraint, and every index on a ledger table. Those regenerate or migrate as
before.

**Digest.** `derived_schema_digest` and the `DERIVED_VERSION` pin cover every
derived object except plain indexes. A change to plain indexes alone moves
neither, takes no new `DERIVED_VERSION`, and declares **Index update** against
a second pin of the plain-index set. A derived table's other indexes are
created before its plain ones, so an update keeps a fresh build's per-table
index order.

**Startup** gains no authority. It accepts only a database whose every object
is exactly this build's and never creates or drops an index. When the ledger
is exact, `ledger_meta` names this build's derived version and digest, its
browse facts are current, and the only differences are plain indexes on
derived tables, the server's open refuses before any write with the
regeneration words, `DerivedIndexUpdateRequired`, in file and store mode;
the container entry point updates them first (upgrade on start, decision 11).

**The index update.** `regenerate-derived` admits such a database as any
other, with the same reserve and ledger dry run, and takes the verified
retained backup (step 5). It applies no gate, prints no report and needs no
flag, because it retires nothing. In one `BEGIN EXCLUSIVE` transaction, with
temporary files for sorting, it drops the stored plain indexes of each
affected derived table, creates that table's plain indexes from this build's
DDL in creation order, and runs the open's whole validation over the result,
`integrity_check` included. It writes no ledger row, moves no epoch, and reads
or changes no table row. An extra plain index put on a derived table by hand
goes the same way. One value-free operational event records each update; no
`derived_regenerations` row is written and the ledger format is unchanged.

**Anything else.** If any object other than a plain index on a derived table
differs, the run is a regeneration or a refusal exactly as before.

**Failure.** A failure rolls the transaction back and leaves the database as
it was. A full volume or temporary area while the indexes are built rolls it
back and the run goes on as a regeneration, under every rule of one, with the
backup already taken. Copies of earlier epochs are kept beside the new copy
until the update or the regeneration is saved, so a fallback that stops at the
gate or the report keeps the restore point from the last regeneration. A copy
of the current epoch, left by an earlier index update or by a run that saved
nothing, is replaced as before: the new copy holds the database as it stands,
and an update in place brings its indexes to either release.

**Not an adoption plan.** No predecessor schema is named or frozen and no step
is written per change. The only DDL the update runs is this build's own index
DDL and `DROP INDEX` on a plain index it does not declare, so a build with this
amendment also puts its own plain indexes back over a later build's database.

**Consequences.** An index-only upgrade takes seconds, keeps every derived row
and needs no re-read. The update also puts right plain indexes added or
removed by hand, which startup refused outright before; that needs write
access to the volume, changes no row, and the full open check runs before
anything is saved. A build from before this amendment still regenerates when
it meets a later build's indexes. The change that brought it takes
`DERIVED_VERSION` 8, because the digest's definition changed. Reconciling
indexes when the server opens the database stays out of scope; the container
entry point updates them before (decision 11). The re-read after
evaluation-rule changes and cover re-downloads stay out of scope too.

**Validation.** Every index of the build is classified from SQLite's own
description; negative controls move only the index pin for a plain index, the
derived pin for a unique, expression, collation or application-function
index, and the ledger pin for an index on a ledger table. From a populated
store of another plain-index set the update gives a fresh store's objects and
per-table index order with every row unchanged, in both directions, on
development SQLite and on the shipped 3.40.1, and the review reads' plan
assertions hold on the updated store. The ledger, `ledger_meta`, the epoch and
every waiting plan, Resume and policy check are unchanged; any other
difference leaves the update unrun; a kill inside the transaction or at commit
leaves the earlier store, which the earlier build opens; a full temporary area
rolls back to a regeneration with one backup; and startup refuses before any
write in both modes.

## Amendment: upgrade on start (#2155)

- Status: accepted (2026-12-11, the owner's own answer), as drafted on
  #2155, with the stages fitted to the owner's split of #2155 the same day.
- Issues: #2152 (the newer-build refusal), #2162 (waiting writes), #2163
  (index update on start and the waiting page), #2164 (delete the restore
  point), #2155 (upgrade on start), #2154 (cover choices kept across a
  regeneration), #2153 (authored descriptions carried), #2156 (reset step,
  built by [its own amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)).

### Owner answers this amendment rests on

Given on 2026-12-09; the last on 2026-12-10.

| Question | Answer |
| --- | --- |
| When an upgrade would set aside choices not yet in Audiobookshelf, go ahead and list them afterwards, or wait for a click? | Go ahead, list after |
| Should an answer whose write was still waiting carry across an upgrade instead of being asked again? | Yes, carry it |
| Should unwritten cover choices carry when the same cover is offered again? | Yes, carry them |
| Keep the restore point until replaced or deleted by the owner, or delete it after a set time? | Keep until I delete |
| Should ledger migrations also run on start? | Run on start |
| When a change cannot keep answers, keep settings and reset only the answers? | Yes, keep settings |
| Should a description the owner chose carry when the question is the same? | I think descriptions make sense to carry |
| Does "Destructive work always remains separately authorized and never runs unattended" allow an upgrade on start that keeps the whole ledger? | Yes, I think it allows it |
| Is it right that an index-only upgrade on start shows no notice? | Yes, no notice |

### Context

After the cutover the owner still had to stop the container and run
`regenerate-derived` for every **Derived regeneration required** or
**Ledger migration** entry: five and one in the first 13 days. A refused
start exits, so it restart-loops under the supported compose file, and an
owner who deploys through a stack manager has no convenient way to run a
one-off command on the volume. The owner's words: "Every time a user
updates we can't expect them to run that command every time."

Two rules of the command were also stricter than an ordinary re-read. A
re-read that moves a work to a new case closes every plan still waiting on
the old case and leaves the record's carry eligibility alone (#1658);
`--retire-pending` cleared it. A plan stopped for the owner holds only its
own decision, and a changed value in Audiobookshelf already gives the work
a new case that Automatic decides again (#1430); the command stopped at
such a plan.

Since #2149 the command updates plain indexes on derived tables in place
when they are the only difference, in seconds and with every row kept.
Startup still refuses such a database and names the command, so the
smallest upgrade also needs it run by hand.

### Decision

1. **Upgrade on start.** The container entry point, before it composes the
   server, admits the application database as `regenerate-derived` does.
   When derived state is from another build, or the ledger is at an
   earlier format this build's chain reaches, and nothing in decision 3
   blocks, it runs the command's steps 1 to 6 as with `--retire-pending`
   and then starts the server. A ledger migration runs the same way, and
   an index update runs under decision 11. The
   entry point gains no authority the command lacks: it uses the same
   application service, gates, free-space reserve, verified retained
   backup and single transaction, and composes no network client. The
   server's own open never regenerates or migrates: "Startup never drops,
   migrates or regenerates" now describes the server process.
2. **Waiting writes, for every run, started by the command or on start.**
   An automatic plan never sent is closed as `authority_superseded` (a
   claimed one first goes to `retryable`, `not_sent`) and no longer stops
   a run. An owner answer whose plan was never sent has that plan closed
   the same way and keeps carry eligibility: it is an unwritten answer,
   carried if the next read asks the same question and written once under
   the consent then current. It gets no `retired` event. A plan stopped
   for the owner no longer stops a run: an owner's record answer is asked
   again, and Automatic decides its own field again from the next read, as
   on any new case.
3. **What blocks a run on start.** A refusal for space, integrity, an
   unsafe backup folder or the lock; a ledger from a newer build; and a
   reset step (decision 8). A write that may have reached Audiobookshelf no
   longer blocks one: the run keeps it for read-back ([amendment](#amendment-a-write-of-unknown-outcome-is-read-back-after-the-run-2200)).
4. **The waiting page.** When a run is blocked the entry point does not
   exit. It serves liveness, readiness (`upgrade_waiting`, not ready) and
   one fixed page that names the reason and the next step, with no title,
   item id, count or value, and no action other than decision 8's reset
   confirmation, which the page offers only while a pending migration
   resets something ([amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)). The
   process composes no
   Audiobookshelf, provider or reviewer client, scheduler, preparation or
   write worker. Each container start makes at most one attempt, plus one
   for each reset confirmation the page hands back
   ([amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)). The
   lock is awaited for at most the compose file's stop grace period.
5. **The notice.** After a run on start, the upgrade notice in Activity
   and Attention lists what was set aside until dismissed, each with its
   work: an authored description or a cover choice that could not be kept
   (decisions 7 and 10), a Resume request closed and a policy check
   settled. It also says that a restore point exists, which fields the new
   build writes for the first time (#2184), and that reviewer work is being
   done again, only when some is and only for questions not already
   answered.
6. **The restore point** is kept until the next run replaces it or the
   owner deletes it from Settings. Nothing deletes it on a timer. Cover-
   file cleanup and retained-cover removals wait while it exists, as
   today, so the copy and the artifact store stay a pair. A ledger from a
   newer build is refused in its own words, "This database was upgraded by
   a newer build. Start that build again, or put back the restore point,"
   never as a clean rebuild.
7. **Cover choices are kept across a regeneration.** An owner cover
   pointer that names an unwritten selection is no longer repointed or
   deleted by the run. On the first read after it, the choice stands when
   the work's new comparison offers a candidate with the same transport
   digest as the record's cover answer; otherwise the cover is asked again
   and shows the earlier choice (as built in #2154: its day and its
   picture). The record keeps Automatic off the cover
   in both cases, as today. This replaces "Covers are not carried by the
   question check."
8. **Reset steps.** A ledger change whose meaning cannot be kept for some
   ledger tables ships a code-defined step from the exact previous format
   that empties only the tables it names, at its own place in the chain
   and so before the revocation, and keeps
   `owner_settings`, `owner_setting_secrets`, `reviewer_access`,
   `reviewer_access_secrets` and the owner part of preparation control. It
   never runs by itself: the waiting page asks for the owner password, with
   the exact Host and Origin, a token made for that process and the digest
   of the ledger and the steps the page showed. It is not an import, a
   generic migration or a downgrade. **Clean rebuild required** remains
   for a database with no `ledger_meta` or an altered object, and for a
   change that cannot keep a table no reset may empty
   ([amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)).
   The mechanism is built ahead of its first use, and this build's chain
   has no reset step. The [amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156) gives the rules.
9. **The command stays**, with its report and flag. Without the flag it
   still stops at its report when a Resume request or policy check would
   be closed. Decisions 7 (#2154) and 10 (#2153) have landed, so a cover
   choice or an authored description no longer stops it. It is how an
   owner reads the report before anything is set aside.
10. **An authored description is carried when the question is the same.**
    The question check gains an offer part for an authored description:
    the digest of the advice request the chosen text answered (the
    instruction, the source descriptions tied to the work and the cleanup
    choices), which the kept candidate document already holds. When the
    new case's offer part and target part match, the server records the
    authored description again for the new case, naming its original, and
    it plans once under the consent then current. The reviewer's model,
    key and access are not part of the question. Otherwise it is asked
    again with the earlier text shown, as today. This applies to every
    new case, after a regeneration or an ordinary re-read, and replaces
    "An authored description is not carried" in the question check.
11. **An index update runs on start too.** When the only difference is
    plain indexes on derived tables, the entry point runs the index update
    of the [plain-index amendment](#amendment-plain-indexes-updated-in-place-2149)
    exactly as the command does, then starts the server. It changes no row
    and no plan, so it sets nothing aside, raises no notice, and is not
    blocked by a write under way; decisions 2 and 5 do not apply. Too
    little space, a failed integrity check, an unsafe backup folder or the
    lock show the waiting page. Its restore point replaces the earlier one
    once the update is saved, as with the command. If the volume or the
    temporary area fills and the update goes on as a regeneration, that
    regeneration is a run on start under decisions 1 to 6. A plain index
    put on a derived table by hand is removed the same way.

### Effect on "Regenerate silently at startup"

This amendment reverses that rejection in part, by the owner's answer. A
run on start may set aside owner choices that are not yet written, without
asking first. It is not silent: every item is listed afterwards with its
work, a verified restore point is kept, nothing in Audiobookshelf changes,
and no write is sent again, and none is recorded as written or not written
until it is read back ([amendment](#amendment-a-write-of-unknown-outcome-is-read-back-after-the-run-2200)). Startup's
new authority is the command's, no wider.

### Effect on the plain-index amendment

Its "Startup gains no authority" stays true of the server's open, which
never creates or drops an index. The entry point now runs the update that
amendment describes before the server opens anything, so "Reconciling
indexes when the server opens the database" is still out of scope.

### Effect on the product boundary

`PRODUCT.md` keeps destructive work separately authorized and never
unattended. By the owner's reading, that sentence is about the library
and about state that cannot be made again. A run on start changes nothing
in the library, keeps the whole ledger, drops only what preparation makes
again, and leaves a verified restore point, so it is not destructive work
in that sense. The one step that discards owner state, a reset step,
never runs without the owner password, given for that reset on the waiting
page (decision 8, [amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)).

### Stages

Decision 6's refusal wording lands first and by itself (#2152). Then each
of these lands with its own change: decision 2, for the command (#2162);
decisions 4 and 11, the index update on start and the waiting page (#2163);
decision 6's Settings control (#2164); and decisions 1, 3, 5 and 9, the run
on start (#2155), last of the four. Decision 7
lands with its own change (#2154), before or after; decision 10 lands with
#2153. Decision 7 landed with #2154 (ledger format 4). Decisions 4 and 11
landed with #2163. Decision 6's Settings control landed with #2164.
Decisions 1, 3, 5 and 9 landed with #2155 (ledger format 5). Decision 8's
mechanism is built with #2156, before any change needs it; no change ships
a reset step yet ([amendment](#amendment-the-reset-step-is-built-before-its-first-use-2156)).

### Consequences

Positive: no owner runs a command to upgrade; a refused start no longer
restart-loops; a rollback is never told to wipe the volume; an upgrade and
an ordinary re-read treat a waiting answer the same way; an index-only
upgrade takes seconds and asks nothing of the owner.

Negative: the container entry point can write the canonical database; an
open Resume and a running policy check, and an authored description
recorded before #2153, are set aside before the owner sees it; an upgrade
can repeat reviewer work unattended; every upgrade but an index-only one still reads
every library again, which on a 960-work throwaway copy took 79% of the
first preparation's time; a plain index put on a derived table by hand is
removed at the next start, where startup used to refuse.

### Validation

The startup matrix (absent, exact, plain indexes only, derived from
another build, earlier ledger, newer ledger, no `ledger_meta`, altered object) by pending state,
in file and store mode; a kill in the backup, inside the transaction and
at commit, with one attempt and one copy per start; a second process on
the lock; the waiting page's route table and composed clients; the
owner-state proof of C4' through a run on start; each rule of decision 2
run both across a re-read and across a regeneration, with the two
agreeing; the notice's list against the ledger; decision 7 with the same
cover offered again and with it gone; decision 10 with the same source
descriptions and with one changed; decision 11 with a write under way,
leaving every row and plan unchanged and raising no notice, and with a
full temporary area, going on as a run on start; and a rollback drill
across an index-only, a derived-only and a ledger upgrade.

## Amendment: the reviewer's answers are kept (#2150, ADR-0112)

After a regeneration the cover taste judge judges the current comparisons
again, but a question it answered before is answered from its kept answer
without a request and without counting against the daily cap
([ADR-0112](0112-keep-the-reviewers-answers.md)). Cover review and description
advice likewise send no request for a question already answered; only new
questions are paid for.

## Amendment: the restore point is deleted after 30 days (#2187)

- Status: accepted (2026-12-14, the owner's own answer), as drafted.

It replaces decision 6 of the upgrade-on-start amendment and its answer "Keep
until I delete", step 5's sentence on the artifact sweep, the plain-index
amendment's sentence on copies of earlier epochs, decision 11's sentence on
its restore point, and the consequence that the backup stops artifact
cleanup.

| Question | Answer |
| --- | --- |
| Keep the restore point until replaced or deleted, or delete it after a set time? | Delete it 30 days after it was taken |
| Should cover cleanup wait while a restore point is kept? | No: keep the files that existed when it was taken |
| Should an index update keep its own copy or the earlier one? | The earlier one |

1. **Lapse.** The server deletes the restore point 30 days after its newest
   copy was taken, with Settings' delete and its checks, when a server
   generation starts and while it runs, in file and store mode. A copy's
   time is the later of the time its list records and its file's
   modification time, on the container's clock. A folder with no copy, or
   one Settings would refuse, has no day and is not deleted on a timer.
   The waiting page and setup delete nothing. Settings shows the day, and
   so does the upgrade notice.
2. **Cleanup beside the copy.** Each copy has `epoch-<n>.files`, the names
   in the artifact store and, of the retained-cover store, only the originals
   the copy can still put back (ADR-0093's #1418 amendment), when it was taken,
   written after the copy's rename and deleted before the copy. While a
   restore point is held, the sweep keeps what any held copy's list names
   and retained-cover removals skip those originals; anything else follows
   the usual rules. A held copy without a readable list keeps every file.
3. **Index update.** Once saved, an index update deletes its own copy and
   keeps earlier copies. A fallback regeneration replaces them as before.

**Effect on the product boundary.** The owner's decision is the separate
authorization this needs: the day is shown in Settings beforehand, and only
the restore point's own copy of the database is removed; nothing in the
library or the ledger changes.

**Validation.** A kill between the copy's rename and its list, and between
the newest list and the newest copy, leaves a copy that keeps every file;
a file added after the take is removed while the copy is held and every
listed file stays; a restore point is not deleted one second before its
day and is deleted at it, in both modes; an index update over an earlier
copy leaves it byte-identical.

## Amendment: a Resume follows its own book's work (#2198)

Status: accepted (accepted by the owner on 2026-12-14) (#2198)

A requested scan that ends with failures used to write `resume_failed` for
every open Resume on it. Since ADR-0031's #2198 amendment a scan with failed
works completes, so a Resume now follows its own book: it writes
`resume_failed` when that book's work on the scan fails, and completes only
once that work completes. A scan that still ends `completed_with_failures` (a
discovery failure, or works still changing after three rediscoveries) fails
every open Resume on it, as before.

## Amendment: a write of unknown outcome is read back after the run (#2200)

A write the previous build sent but did not confirm stopped every run, so a
container that updated while Audiobookshelf restarted served only the waiting
page until the owner started the previous build. The new build can settle the
write itself: its plan, history and pending read are ledger state, and the
server already reads such a write back on every restart.

1. **It no longer blocks.** Upgrade-on-start decision 3 no longer lists a
   plan `applying`, `reconciling`, or `retryable`, `claimed` or
   connection-stale after an `applying` event. Such a plan stops no run, on
   start or by the command, with or without the flag.
2. **The run keeps it for read-back.** In step 4, before the revocation,
   every run moves each such `retryable`, `claimed` or connection-stale plan
   to `reconciling` (`restart_readback`) with a targeted read pending,
   keeping its attempt, claim token and whole history; a plan already
   `applying` or `reconciling` is left as it is. The revocation then
   withdraws its authority like every other, so it is never sent again; it
   can only be read back.
3. **The new build reads it back first.** The server reads each one back
   through ADR-0039's reconciliation at start. Until it is settled, the
   field's ready plans wait unclaimed and its pending decisions are not
   planned, as under a field hold. The read decides: the desired value is
   `verified`; the value from before closes it `stale` (`not_applied`), an
   owner answer stays an unwritten answer and is carried as decision 2
   carries one, and Automatic decides its field again from the next read; a
   third value stops it for the owner, as today.
4. **Nothing is guessed.** A read-back that meets a lost connection
   (ADR-0039's list) records nothing about the outcome; the plan waits for
   its connection and is read again once the connection is reached, with no
   attempt limit, since it sends nothing. A definite refusal for the book, a
   `4xx` other than `408` or `429` and a `404` included, closes it `stale`
   (`restart_readback`): not confirmed, assumed neither written nor not.
5. **What is said.** The command's report counts these writes in their own
   list, which stops nothing. The upgrade notice in Activity says how many
   there were when there were any; each read-back's outcome is an ordinary
   row in Activity. The waiting page loses this reason.
6. **The restore point is unchanged.** Putting it back with the previous
   release finds each such plan as it was before the run, and the previous
   build reads it back itself.

This replaces "no run starts while a write to Audiobookshelf is unsettled"
under "Effect on Regenerate silently at startup" with "no write is sent
again, and none is recorded as written or not written until it is read
back". The negative consequence "the gate can stay shut while … a write's
outcome is unknown" no longer holds for a write; in its place, a field whose
write is unconfirmed waits while Audiobookshelf cannot be reached.

## Amendment: consent kept across upgrades (#2184)

Accepted 2026-12-14 by the owner's own answer, from the owner's decision that
no upgrade lapses write consent.

**Context.** A consent binds the destination set, the envelope schema and the
library's resolution. A build that changed any of them, or a migration that
rewrote a resolution, lapsed that library's consents, and nothing was written
until the owner granted again. Most owners upgrade on a schedule and do not
open the application afterwards.

**The carry.** In step 6, ledger writes, the run reads each library's
resolution before the chain. After the revocation it carries every consent
current under the previous format's envelope to this build's, as an
activation does
([ADR-0039, Consent across upgrades](0039-continuous-guarded-application.md#consent-across-upgrades)).
At an unbound generation 1, whose resolution is this build's code, every
consent current for a resolved library carries.
A destination this build adds is granted to each library whose consent was
carried. A lapsed consent stays lapsed. A library with consent before the
chain that resolves no policy after it, or whose resolution cannot be read,
rolls the run back. The audit row counts consents carried and added.

**The guard.** `ledger_migrations` freezes each format's destination set and
envelope schema. The ledger pin covers them, a probe of the envelope and the
consent basis kinds, so a change to any of them takes a new format.

**Effect on this record.** "A resolution a migration rewrites lapses that
library's consents" becomes "is carried by the run". Decision 5 of the
upgrade-on-start amendment lists the fields each build since the notice was
last dismissed writes for the first time, in place of the libraries whose
consents lapsed. Its negative consequence "an upgrade can lapse consent" no
longer holds.

**Validation.** A run over a ledger whose envelope moved carries every current
consent and adds each new destination. It carries no lapsed or revoked consent
and leaves an unresolved library lapsed. A derived-only run writes no consent
row. Moving the destination set or the envelope schema without a new format
fails the pin.

## Amendment: three stores set aside on start (#2202)

- Status: accepted (2026-12-15, the owner's own answer), as drafted.

A build that changed the schema of the catalogue, the provider-recovery
database or the session database stopped the container until the owner moved
the file aside; in store mode a changed catalogue left Library unavailable
instead.

The server's own open of these stores keeps ADR-0013's rule and refuses any
other schema.

Before the server starts, the container entry point checks each store without
changing it. When the file is the runtime user's own, opens, passes SQLite's
integrity check and its own CHECK constraints, and its objects or catalogue
version differ from this build's, the entry point moves it, with any
`-journal` file beside it and, for the catalogue, any `-wal` or `-shm` file,
into `/data/set-aside/<store>-<time>/`, and the server creates a fresh store.
A file with a rollback journal is checked on a private copy with the journal
applied. A later build's file is moved the same way. A recovery or session
database with a `-wal` or `-shm` file beside it, and anything else, is left
for the server's open, which refuses as today.

The move holds the volume's lock; while another process holds it, the waiting
page shows. A start interrupted during a move finishes it before any store
opens.

One `store_set_aside` log line names each store moved. A set-aside folder is
deleted at the first start 30 days after it was made.

**Effect on the product boundary.** These stores hold only what the product
makes again: the next scan fills the catalogue, pending provider retries with
their backoff and history are lost, and every browser signs in again. Nothing
in the library or the ledger changes, so this is not destructive work in
PRODUCT.md's sense.

## Amendment: kept answers set aside on start (#2244)

- Status: accepted (2026-12-16, the owner's own answer), as drafted.

The #2202 amendment left out the provider-response, reviewer-answer and
cover-download databases (ADR-0101, ADR-0112, ADR-0113). After a build changed
one's schema, the server refused it at every start, so every provider request
went live, every reviewer request was paid for again and every cover was
downloaded again until the owner moved the file.

The container entry point now checks these three with the other stores and
moves one into `/data/set-aside/<store>-<time>/` under the same conditions:
the runtime user's own `0600` file in a private `private/`, with a
rollback-journal header, that opens, passes SQLite's integrity check and its
own CHECK constraints, and whose objects differ from this build's, earlier or
later. The server then creates a fresh store; its own open still refuses any
other schema. A file whose objects are this build's is read no further than
its schema, so a large store costs nothing at an ordinary start; the integrity
check reads the whole file once, at the start that moves it.

Unlike the other stores, one with a `-journal`, `-wal` or `-shm` file beside
it is left for its opener, which rolls a journal back and refuses another
schema as before, and the next start moves it once nothing is beside it.
Checking a private copy, as for the other stores, would copy up to 8 GiB and
could make a start wait on a full volume for a store whose loss costs only
requests.

A move of one of these stores that cannot finish shows the waiting page, as for
the other stores. First-run setup also starts beside a private `set-aside/`
folder holding only kept stores a start moved, with a `private/` the move left
empty or holding only kept stores. One `store_set_aside` log line names each
store moved, as `provider_responses`, `reviewer_answers` or `cover_downloads`;
a folder is deleted at the first start 30 days after it was made.

A `0600` file of no bytes, which a crash before a store's first commit leaves,
is no longer refused: the server's open creates the store in it as if it were
absent.

## Amendment: a chosen cover is checked on every new case (#2246, #2240)

A cover answer was checked only where it was given before the latest
regeneration, and a check that could not finish waited for the case's next
comparison or publication, which may be months away. This changes the cover
rules in "Resume automatic handling", the retry in "The question check" and
upgrade-on-start decision 7.

1. **Every new case.** A cover answer not yet written is checked on each new
   case, within a release as after a regeneration, at its first complete
   comparison. The case is skipped once it has a final outcome row for the
   answer.
2. **Provisional rows.** While the answer's write is under way or a Resume
   over it is open, the cover's row is `deferred` or `resume_pending`, as any
   field's is, and is retried when the plan reaches a terminal state or the
   Resume ends.
3. **A refused check.** Where a published case's check is refused for a reason
   that may pass, such as evidence that cannot be read, the answer is put off
   with a `deferred` row, and the writer's next pass checks it again. A
   refusal that repeats leaves the row as it is. If the row cannot be written,
   the case is published without it. A check that runs before the case is
   published, or finds no current comparison, or one made while sources were
   still answering, writes no row. The retries at startup, dormant start and
   scan start still do not look for covers.
4. **A retry that settles an answer** names its case to the writer, which
   plans a carried answer then rather than at its next walk, and to the open
   pages that show the case.

## Amendment: a chosen cover on a case that takes no comparison (#2268)

Status: accepted (accepted by the owner on 2026-12-24) (#2268)

A cover answer not yet written is checked at a new case's first complete
comparison, and a case kept for a recent write or a changed pin takes no
cover comparison (ADR-0105). On such a case nothing checked the answer, the
old case's change closed, nothing was written and nobody was asked, while
Covers still showed the cover as the owner's choice. This amends decision 1
of [a chosen cover is checked on every new
case](#amendment-a-chosen-cover-is-checked-on-every-new-case-2246-2240).

1. **The choice waits.** A case that takes no comparison neither carries
   nor asks the cover: its check writes no row, as decision 3 there already
   has it for a case with no current comparison. The answer and the pointer
   stay, and the next case that offers covers checks the answer at its
   first complete comparison, so the owner's picture is still used if that
   comparison offers it.
2. **Not shown as chosen.** While the work's current case has no comparison,
   Covers does not show the cover as the owner's choice, since nothing will
   be written from it. It shows the work as for any other work with no
   comparison.

## Amendment: a chosen description is checked on its own case (#2175)

- Status: accepted (2026-12-16, the owner's own answer) for decisions 1 to 3:
  "a pending owner description whose settings binding fails is asked again,
  showing the earlier choice and keeping its text. It is not dropped."
  Decision 4, the narrower rule for what a choice writes under, accepted
  by the owner on 2026-12-24, with the automatic-application switch left
  out for carried rows too.

An owner's chosen description that could no longer write on the case it was
chosen on stayed a change waiting: nothing wrote it and nothing asked it, and
the writer refused it at every pass. This adds to "The question check", and
to step 4's rule for what a chosen description writes under.

1. **Its own case.** A chosen description not yet written is also checked on
   the case and episode it was chosen on, or carried to, at each projection
   of that case while it is the work's current one. While it may write its
   text there it stands, and the check writes no row.
2. **Asked again, not dropped.** Once it may not write, the case no longer
   asks its question. Steps 0 to 2 apply as for any answer, and the outcome
   is then `question_changed` (`asked_again` for one recorded without
   halves). The field is asked in Attention. The row, its kept text, the
   case's chosen advice and the record stay as they are, so the page shows
   the earlier choice and the record keeps Automatic off the description
   until the owner chooses again or uses Resume. It is no longer a change
   waiting and plans nothing.
3. **Provisional rows** are retried as any field's are, until the answer is
   written or has its final outcome.
4. **What a choice on its own case writes under.** A description the owner
   chose on a case writes while it is the case's chosen advice, its case,
   target and policy generation are current, its candidate still answers
   the advice request its report asks under the current cleanup choices,
   and the description reviewer, model and profile are the ones that wrote
   it (ADR-0062), or are what a later release runs the same model family on
   (#2973, accepted 2026-12-29). It no longer holds to the reviewer access
   revision or to any description setting other than the cleanup choices, so a save for
   another reviewer task or the automatic-application switch leaves it
   writing. A changed cleanup choice, description reviewer
   or profile asks it again by decision 2. A carried row still names no
   reviewer, and of the description settings it now holds only to the
   cleanup choices its offer was carried under, so the automatic-application
   switch leaves it writing too. This narrows step 4's "the current
   description settings" for a carried row.

## Amendment: the notice names its run and keeps every list (#2195, #2232)

- Status: accepted (2026-12-16, the owner's own answer), with the sentence
  "A copy of the database from before the latest upgrade is kept".

It amends decision 5 of the upgrade-on-start amendment and the consequence
that Activity and Attention show one notice per regeneration.

1. **Every list.** The notice is the latest regeneration's, and it lists what
   every regeneration since the last dismissed one set aside, in run order,
   a work two runs listed once. Its counts stay the latest run's. A start
   that runs again before the owner dismissed the notice no longer hides
   what the earlier run set aside.
2. **The run's own copy.** The notice says a restore point is kept only
   while it holds `epoch-<n>.sqlite3` for the epoch before the latest run,
   the copy that run took before it changed the database. Holding only a
   copy an index update or a later failed run took, or none, leaves the
   sentence out.
3. **The run's identity.** The dismissal names the run as
   `<regeneration_id>-<finished_at>`, and only the latest run is dismissed.
   Restoring the database and running the same build again gives the new
   run the restored run's id with a later finish, so a page left open
   before the restore is refused as stale and reads the new notice.
   Dismissing the latest run ends every earlier one's notice.

No ledger or derived version changes, and no regeneration or clean rebuild
is needed; the notice's response is `upgrade-notice-v4`. A clock set back
to the exact second the restored run finished is the one case the identity
cannot tell apart.

## Amendment: a start on an altered ledger exits with one line (#2379)

- Status: accepted by the owner (2026-12-25).

It amends the Startup table's row "an extra or altered ledger object |
refuses, as today" and the sentence after the table, "except a clean
rebuild's, which still exits with its message. Every other error keeps
failing closed as it does today".

A container start that meets a ledger table, index or trigger that is
missing, or stored differently from what its ledger format expects (this
build's format, or an earlier one this build migrates), still refuses
before any write and changes nothing. It now raises
`PersistedStateRefusal` like the other refusals, and the container exits
with one line, the words `regenerate-derived` already uses for it: "The
database's records do not match this build, so nothing was changed. Start
the build that made it, or restore your backup of /data." It does not show
the waiting page. An extra object on a ledger table is unchanged by this
amendment. The owner decided this on 2026-12-24 (question 2 of the docs
check).

## Amendment: the reset step is built before its first use (#2156)

- Status: accepted (2026-12-24, the owner's own answer), as drafted. The
  owner chose "Build it now" that day, which approved building the
  mechanism before a change needs it, then accepted this text.
- Issues: #2156 (the reset step), #2155 (upgrade on start, whose decisions
  4 and 8 this amends), #2184 (consent kept across upgrades).

It replaces four parts of decision 8 of the
[upgrade-on-start amendment](#amendment-upgrade-on-start-2155): "after the
revocation", "the signed-in owner … with the session, Host, Origin, CSRF
token, an idempotency key and the digest of the report shown", "**Clean
rebuild required** remains only for a database with no `ledger_meta` or an
altered object", and "No reset step is built until a change needs one". It
also replaces decision 4's "which
exists only once a change ships a reset step" and its one attempt per start
where a confirmation is given, the Stages sentence on decision 8, and "A
change whose meaning cannot be preserved is not migrated" under
[Ledger format and migrations](#ledger-format-and-migrations). It adds to
decision 5 and moves the notice's response from `upgrade-notice-v4`. Those
passages now read as this amendment has them, each with a link here.

### Owner answers this amendment rests on

| Question | Answer |
| --- | --- |
| When a change cannot keep answers, keep settings and reset only the answers? | Yes, keep settings (as recorded for #2155, 2026-12-09 to 10) |
| May an upgrade make the owner grant write permission again? | No: no upgrade lapses write consent (the decision the #2184 amendment records, accepted 2026-12-14) |
| Build the settings-keeping reset (#2156) now, or with its first real use? | Build it now (2026-12-24) |
| Accept the reset step's ADR amendment, rule exception and wording? | Accept as drafted (2026-12-24) |

### Context

Decision 8 permitted a reset step and deferred building it to the first
change that needed one. That change would then carry two things at once: a
ledger format that discards owner state, and the first code that empties
ledger tables, takes a password without a session and runs a second attempt
in one start. The owner chose to build and review the mechanism by itself,
while nothing depends on it.

Reading the code against decision 8 showed four places where its text could
not be built as written:

- "After the revocation." The chain runs first in the transaction and the
  revocation follows it, so a step empties its tables at its own place in
  the chain.
- "The signed-in owner … with the session." The waiting process opens no
  store, so it has no session to read, and it sets no cookie.
- "An idempotency key." Once the confirmed run commits, the ledger is at
  this build's format and a repeated confirmation finds nothing to do.
- "Keeps `owner_settings` …" named five tables. The write-history rule in
  `AGENTS.md` ("a durable audit record") and #2184 add more that no reset
  may empty.

### Decision

1. **Built now, with no step.** The mechanism lands with #2156. This
   build's migration chain has no reset step, and a test holds the chain to
   the rules below.
2. **What a step declares.** A migration step may name the tables of its
   source format that it empties, each child before its parent, and the
   words the owner reads for them, one line for each thing reset. The
   runner refuses a step that gives tables without words or words without
   tables, names a table twice, names a table its source format lacks, or
   gives a word that is blank or over 200 characters. A chain whose steps
   name more than 16 words in all is refused too, so the page and the
   notice list at most 16.
3. **What no reset empties.** The runner refuses a step that names
   `ledger_meta`; `owner_settings`, `owner_setting_secrets`,
   `reviewer_access`, `reviewer_access_secrets` or
   `review_preparation_owner_control`, the tables every reset keeps;
   `field_effect_consents`, because no upgrade asks for write permission
   again (#2184), or `metadata_policy_resolutions`, which carrying it reads;
   `field_effect_suspensions` or `field_effect_hold_steps`, the write
   holds and their back-off steps, which ADR-0039 keeps across upgrades; or write
   history, which is `field_effects`, every table
   whose foreign keys reach it, `field_effect_authorities` and
   `field_effect_no_changes`. A test also holds every step to four rules
   the runner does not check: it names no table a fresh database already
   holds rows in, none of the run's own record tables
   (`derived_regenerations`, `regeneration_set_aside`,
   `regeneration_notice_dismissals`), every referencing table before the
   table it references, and it does not replace or create a kept table.
4. **Answers that write history names stay.** Because write history is
   never emptied, a reset cannot empty the owner's answers once write
   history names one of them. The case proved is a no-change row whose
   owner decision is gone: validation refuses that ledger
   (`_validate_no_changes`), so the start stops with the `stopped` page
   before any confirmation is offered, with nothing changed and no restore
   point taken.
5. **How a reset runs.** The chain runs inside the run's one transaction,
   after the verified restore point. At a reset step the runner records the
   kept tables' rows, drops the triggers on the named tables, deletes their
   rows in the declared order, creates the triggers again from their stored
   SQL, and then runs the step. After the step each named table must be
   empty or gone and every kept row unchanged, or the run is refused and
   rolls back. The chain's own check of the rows it keeps
   (`human_decisions`, `owner_field_answers` and `owner_field_events`)
   skips exactly the tables some step resets. No reset may name the two
   authority tables, so their check runs over every chain, one that resets
   included. The revocation follows
   the chain, as in every run. Admission's dry run performs the reset on its
   private copy first and validates the result. A run that resets
   `owner_field_answers` lists no answer as set aside, since none is left to
   ask again.
6. **A pending reset stops every run until it is confirmed.** Admission
   reports the steps' words in order, a word two steps name listed once,
   and one digest: an HMAC-SHA-256 over
   every ledger table's digest, the source and target formats, and each
   pending step's source format, tables and words. Its key is 32 random
   bytes the start's store makes for itself and never shows, so the digest
   says nothing about the rows to someone who reads it, and one from
   another process never matches. A run goes ahead only when it is given
   that digest, compared inside the session that holds the database's lock,
   the same session that then runs the reset. Without it the run changes
   nothing and takes no restore point. A different digest does the same and
   is reported as out of date.
7. **The page.** While a reset is pending the waiting page lists the words
   under "Nothing has been changed yet. This upgrade resets what it cannot
   keep:", then says "Your settings, write permissions, API keys and owner
   password are kept.", "Finish upgrade first copies the database as it is
   now: the restore point. It is deleted after 30 days, when you delete it
   in Settings, or when a later upgrade takes its own. To keep what is reset
   for longer, back up /data before you finish." and "To keep everything as
   it is, start the previous build again." It has one form, the owner password and a Finish
   upgrade button, sent to `POST /finish-update`. A form from before a
   restart says "The container restarted after this page was shown, so
   nothing was reset. This page is now current: enter the owner password
   again to finish the upgrade."; the start's own second attempt that finds
   another ledger says "The database changed after this page was shown, so
   nothing was reset. Check the list above, then finish the upgrade." With
   no usable verifier the page leaves out the restore point and previous
   build lines and gives the reason as its alert, one for each case: a
   hash file that cannot be read or holds no usable Argon2id hash (file
   mode), no stored verifier, and a stored verifier this build cannot
   check, one that is not Argon2id or needs rehashing (store mode), which
   says "The owner password in this database is stored in a form this
   build cannot check, so the upgrade cannot finish. Start the previous
   build, set the owner password again in Settings, then start this build
   again." With no stored verifier there is no owner password, so only
   then is the kept line "Your settings, write permissions and API keys
   are kept." The finishing page says "Mechanical Librarian starts in a few
   minutes. Until then the link below does not answer." over a plain link
   to `/`, "Open Mechanical Librarian", since reloading the answer to a
   form would send it again. The readiness and owner health words are the
   waiting page's own, and the log reason is `reset`.
8. **The password is the authority, for that one request.** The form is
   answered without a session or a cookie. The route checks, in this order:
   the exact Host, as on every request but the health words (`400`); the
   exact Origin (`403`); a body of at most 4 KiB (`413`; a client that
   leaves mid-body gets `400`); exactly one `password`, `token` and
   `digest` and nothing else (`400`); that the token is the one made for
   this process and the digest is the page's, both compared in constant
   time (`409`, with the page and its restart line, not counted as an
   attempt); a password of 1 to 1,024 UTF-8 bytes (`400`, not counted, since
   it is never verified); the attempt limit, five from one client and 100
   in all in 300 seconds, counted in the process's memory (`429`); and the
   password against the owner's Argon2 verifier (`401`; a verifier that
   raises instead gets `500` with the code `runtime`, as at sign-in). The
   verifier is the hash file's in file mode and the stored
   one, read at admission, in store mode. Without a usable verifier the
   page has no form and no such route, and says why. On success the route
   answers the "Upgrading" page, the waiting server stops and the start
   gets the digest. The page validates the field itself (`novalidate`), so
   an empty one gets its own line, and focus returns to the field whenever
   a line is shown.
9. **One more attempt for each confirmation.** A start makes its one
   attempt. When that attempt ends at a pending reset and the page hands
   back a confirmed digest, the start makes one more attempt with it. If
   the ledger changed meanwhile, that attempt ends at the page again,
   marked out of date. Any other waiting page ends the start as before.
10. **The command stops.** `regenerate-derived` cannot confirm a reset.
    With or without `--retire-pending` it stops before its report, prints
    "Nothing was changed. This upgrade resets what it cannot keep:", the
    words, the kept sentence and "Start the container, then finish the
    upgrade on its page with the owner password. To keep everything as it
    is, start the previous build.", and exits 1.
11. **The notice.** After a run that reset something, the upgrade notice
    in Activity lists the words first, under "The upgrade reset:". The
    Attention rail's one sentence counts them ("The upgrade reset 1 thing.
    Activity lists it.") unless the new build's newly written fields take
    its place. The list covers every run since the last dismissed notice,
    a word two runs name listed once. Nothing new is stored: each run's audit row
    already names the ledger formats it migrated between, and the steps
    between them give the words. The notice's response is
    `upgrade-notice-v5`. This adds to decision 5.
12. **The changelog marker.** A change that ships a reset step declares
    **Ledger migration**, and its entry names what it resets. **Clean
    rebuild required** is not used for it.

### Effect on the product boundary

`PRODUCT.md` keeps destructive work separately authorized and never
unattended. A reset discards owner state, so it is destructive work in that
sense. The owner password, given on the page that lists what is reset, is
its separate authorization, and no start or command runs it without that.

### Effect on `AGENTS.md`

"No helper without a consumer" gains one exception: this mechanism, which
has no production step. "Change requirements" says a ledger change that
cannot keep some tables ships a reset step under this amendment.

### Consequences

Positive: the first change that cannot keep a ledger table adds one step and
its words, with the emptying, the confirmation and the second attempt
already built and reviewed; the owner keeps settings, keys, password,
consent and write history across such a change, where a clean rebuild lost
them.

Negative: production code with no production caller, exercised only by
steps the tests inject; a listener that needs no sign-in now accepts one
form and checks a password; 100 attempts in five minutes from anyone who
can reach the port close the form to the owner until they age out; a
confirmed start admits the database twice; in store mode a database whose
setup never set a password cannot finish such an upgrade and must go back
to the previous build; and a change that cannot keep a table named in decision 3 has no
reset to ship and needs its own decision record.

### Validation

A reset step run over the frozen format 7 fixture empties its tables
before the step and leaves their triggers and every other row as they were.
The runner refuses each table of decision 3, an unknown table, a table
named twice, a step without both tables and words, a blank, non-text or
overlong word and a chain of more than 16 words. A parent emptied
before its child, a step that changes a kept table and a step that fills
its table again are each refused. A reset of the owner's decisions passes
the chain and the start then stops, unchanged and with no restore point.
The declaration rules pass for this build's chain and for six injected
resets, the longest word and the most words among them, and fail one negative control per rule. A pending reset waits and
changes nothing, runs only for its own digest, and its replay has nothing
to do; the digest moves with the rows, either format, the tables and the
words, and one made by another process is out of date. A kill inside a
confirmed reset, after the deletes and at commit, rolls back, and the rerun
completes. The form's refusals are each tested in
order, with the body at 4,096 and 4,097 bytes, a client that leaves
mid-body, both attempt limits and their window, a stale token or digest
and a password outside its bounds not counted, and the password checked
off the event loop. A real listener in file and store mode, direct,
behind a proxy and over `http`, answers the page, refuses a wrong password,
accepts the right one, stops by itself and returns the digest. The container
start runs the confirmed reset once and serves; left unconfirmed, it changes
nothing. The command stops before its report with and without the flag.
The notice lists what each run since the dismissal reset, in run order,
through a later run that resets nothing, and lists nothing for a run whose
audit row names no migration. A browser run covers the page at three
widths, light and dark, at 200% text, in keyboard order, with an empty
field, the wrong password, a form from before a restart and the right
password, each refusal returning focus to the field, the finishing page's
link as a plain `GET`, and the two pages without a form.

## Amendment: a value changed in Audiobookshelf holds its field (#2367, ADR-0085 Amendment 7)

- Status: accepted (accepted by the owner on 2026-12-24; the clause on the
  `field_effect_no_changes` index, added after review, was accepted by a
  decision card on 2026-12-25).

It amends "One record of the owner's answer" ("every automatic path reads
it"), the ledger classification, Attention and its table of situations.

1. **A ledger table beside the record.** `owner_library_edits` holds one
   append-only row for each change noticed in a field the record holds no
   answer for: the item key and destination; an ordinal taken from the
   owner-answer counter in the projection's transaction; what the product
   last left in the field (`basis_kind` `write` or `no_change`, the plan or
   no-change decision id, and its value's version); the library's value
   (its version and a copy); the case it was noticed on, as provenance only;
   and when. It is ledger: regeneration, `--retire-pending` and a store set
   aside keep it, and it references no derived row.
2. **When it holds.** A row holds its field while it is the field's latest,
   no Resume request for the field at or above its ordinal stands (one that
   was superseded does not count), and the record holds no answer for the
   field. The owner's next answer takes a higher ordinal, so the record then
   speaks for the field; a Resume asked over that answer takes an
   `over_ordinal` above the row, so it hands the field back.
3. **Read by every automatic path.** The automatic mint's conflict test and
   automatic description admission treat a holding row as they treat a pin
   on the record: Automatic records nothing for the field or its bundle.
   No plan or apply-time check needs it, because a write planned before the
   change no longer matches its pre-image and goes stale.
4. **Attention.** A holding row asks its field where the case offers a
   decision, and the row's insert refreshes that field's attention facts. The
   table of situations gains a row:

   | Situation on the new case | Asked? | Automatic writes? |
   | --- | --- | --- |
   | Value changed in Audiobookshelf after a write or keep, no answer on the record | yes | no, until the owner answers |

**Ledger migration** from format 7 to 8: one step creates the empty table,
its index and triggers, and an index on `field_effect_no_changes` by item key,
destination and time, so a field's latest keep is read without a scan.
`DERIVED_VERSION` moves to 28 for the attention trigger, so the container's
start regenerates derived state once. No clean rebuild is needed.

## Amendment: derived state the open refuses is regenerated on start (#2462)

- Status: accepted (2026-12-25, the owner's own answer), as drafted. The
  owner chose the behaviour on a decision card on 2026-12-24.

Two defects (#2444, #2445) left derived preparation rows out of step with
their work rows. The objects and versions were this build's, so the Startup
table's "opens" row applied, yet the server's open refused the content.
Every start exited with `first boot state is unavailable`,
`regenerate-derived` said "Nothing to regenerate" and the upgrade on start
did nothing. Settings could not be reached, so the owner had no repair.

When the server's own open refuses a database that is current for this
build, because its derived state no longer fits together, the container
entry point first checks the database as `regenerate-derived` checks one
before any regeneration: the ledger's structure, a dry run over a scratch
copy that includes the open's own content checks, and room on the volume.
When that admission accepts the database, the entry point runs the command's
steps once with `--retire-pending`, restore point included, as a full
regeneration, then starts the server. The ledger is kept. Preparation starts
again from the beginning, and unwritten answers are kept or asked again as
in any regeneration. On a start that regenerates this way, one
`derived_regeneration` log line with `outcome` `refused` comes before the
usual `started` and `regenerated`. When admission refuses, for an altered
ledger object, a newer build's ledger, ledger content the command itself
refuses or another container holding `/data`, nothing changes, the earlier
restore point stays and the start exits with the open's own error as today.
When the volume is too full, the waiting page says so and nothing changes.

The regeneration happens once per build. Its audit row is marked with
`rebuilt_at_start` in its counts document. When a later start finds the open
refusing again and the derived state is still the one that build's own
marked regeneration made, with no regeneration since, the entry point does
not regenerate again. It shows the waiting page with reason `stopped` and
nothing changes. A newer build tries once more. An ordinary upgrade's
regeneration does not count as the marked one. When the regeneration
finishes and the open still refuses on that same start, that start exits
with the open's error as today, and the next start shows the waiting page.
So the container never regenerates on every restart, automatic or by hand.
The restore point that regeneration took holds the database as the open
refused it. The server process still never regenerates.

**Effect on "Regenerate silently at startup".** The
[upgrade-on-start amendment](#amendment-upgrade-on-start-2155) gave startup
the command's authority over another build's database. This extends it to
this build's database when the open refuses its content, by the owner's
answer, and no wider: the steps and the restore point are the command's.

## Amendment: an extra index or trigger on a ledger table is dropped on start (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends the row "an extra or altered ledger object | refuses, as today" in
the Startup table, for indexes and triggers. The two cases differ:

- **Altered or missing.** A ledger index or trigger that is missing, or stored
  differently from this build's, refuses. The server's own open,
  `regenerate-derived` and a container start all refuse it and leave this
  database unchanged.
- **Extra.** An index or trigger that was added to a ledger table by hand
  counts as derived. The server's own open refuses it. `regenerate-derived`
  drops it and rebuilds the derived state, and a container start does the same
  before the server opens the database, or shows the waiting page.

The plain-index amendment (#2149) already says this for an index, and a
trigger goes the same way. A start has done it since the upgrade-on-start
change (#2185, 2026-12-14). The record changes because the difference reaches
only a database edited by hand, and the regeneration takes its restore point
first. No owner decision was found on record before 2026-12-24.

## Amendment: a log beside the provider-recovery database (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24; the sentence on
  #2302 was added, and accepted by a decision card, on 2026-12-25)

This amends "A recovery or session database with a `-wal` or `-shm` file
beside it, and anything else, is left for the server's open, which refuses as
today" in the amendment on three stores set aside on start (#2202). Neither
database is moved, as written. What the server's open does next differs:

- **Session database.** It refuses because of the `-wal` or `-shm` file
  itself.
- **Provider-recovery database.** Its open does not look for the file. It
  refuses when SQLite cannot open or read the database, or for what the
  database holds, such as another build's schema or a failed integrity check.
  Since #2302 it also refuses a symbolic link, anything that is not a regular
  file, and a file the runtime user does not own.
  A leftover `-wal` or `-shm` file that SQLite can open or ignore does not
  stop the start.

The provider-recovery open has worked this way since #628 (2026-08-14), so the
sentence was too wide when it was written. The record changes because adding
the refusal would turn a start that works into one that stops. The owner
accepted that amendment as drafted; no owner decision on this point was found
on record before 2026-12-24.

## Amendment: comparisons a plain index may use (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends the list "(`=`, `IS [NOT] NULL`, `[NOT] IN` a list of constants,
joined by `AND`)" in the plain-index amendment (#2149). A plain index's
`WHERE` clause may also compare a stored column with a constant by `<>`, `<`,
`<=`, `>` or `>=`. `==` and `!=`, SQLite's other spellings of `=` and `<>`,
count too. Everything else in that definition stands.

The code has accepted these since that amendment was built (#2157,
2026-12-10). The record changes because they fit its own words, a clause that
"only compares stored columns with constants", and only the list was short. No
owner decision was found on record before 2026-12-24.

## Amendment: restore points and set-aside folders count from when they reached the volume (#2769)

- Status: accepted (2026-12-25, the owner's own answer), as drafted.

This amends decision 1 of the amendment on deleting the restore point after
30 days (#2187), "A copy's time is the later of the time its list records and
its file's modification time, on the container's clock", and the sentence "A
set-aside folder is deleted at the first start 30 days after it was made" in
the amendment on three stores set aside on start (#2202), and the same
sentence in the amendment on kept answers set aside on start (#2244).

Both times came from the container's clock when the copy was made. When that
clock was behind, the 30 days had already passed once it was right again, and
the copy was deleted at once.

1. **Restore point.** A copy's time is the latest of the time its list
   records, its file's modification time and its file's status-change time.
   The file system sets the status-change time when the file reaches the
   volume, by a copy, a move or a restore, and no program can set it back.
2. **Set-aside folder.** A folder is deleted at the first start 30 days after
   the later of the time in its name and the folder's status-change time.
3. **Clock steps.** The container reads its clock when it starts, before an
   upgrade may take a restore point. Each later check of the restore point,
   in any server generation of that process, compares how far the clock moved
   since the previous reading with the time that passed. When the clock moved
   more than a minute further, the check first sets each copy, each list and
   each set-aside folder to the permissions it already has. That renews the
   status-change time and nothing else, so each counts 30 days from then. A
   start that sees such a step renews the set-aside folders the same way
   before it deletes any, and deletes none when that renewal fails. The
   comparison, the renewal and the delete run in one hold of the
   application's admission and gate. A check whose renewal fails deletes
   nothing, and the next check renews first.
4. A renewal never moves a time earlier: a copy or folder whose status-change
   time is already ahead of the clock is left as it is. A clock that ran
   ahead, or steps back, only moves the day later.

**Effect on the product boundary.** Copies are kept longer, never shorter.
Settings shows the later day. Nothing in the library or the ledger changes.

**Validation.** A copy whose list and file times are 30 days old but which
reached the volume today is kept; a step forward of more than a minute renews
each copy's time and leaves the restore point's revision as it was, and one of
a minute or less, a step back or a sleep does not; a set-aside folder named 40
days ago but made today is kept until 30 days from today.

## Amendment: a page while a start checks the database (#2852)

- Status: accepted (2026-12-27, the owner's own answer), as drafted.

This adds to the amendment on derived state the open refuses (#2462) and to
upgrade on start. It changes no check and no refusal.

While the server's open checks the application database, the container entry
point answers on the review listener with one fixed page that says so. The
check, its order and every refusal are unchanged, and until it passes nothing
from the database is served, saved or sent. The page names no work, count or
step, needs no sign-in, sets no cookie and may use only a small fixed share of
one processor. The three health paths answer `503 checking`, and every API
request answers 503 with the code `checking`. When the open passes, the server
takes over the listener. When it refuses, the page stops and the start goes on
as this record says.

## Amendment: title, subtitle and series are asked one by one (#2986)

- Status: accepted (2026-12-29, the owner's own answers), as drafted. The
  owner accepted decision 4 for 1.0; #2989 is to close that gap later.

This amends "The question" under "The question check". The three fields shared
one question, so a settled series was asked again whenever a source offered
another title. The group still shares one offer digest on a decision, and a
Book matching change on the case an answer was given on still asks by it.

1. **Own choices.** A title, subtitle or series answer is asked again only
   when that field's own choices, or its own value in Audiobookshelf, changed.
   A changed Book matching level still asks again, as before.
2. **Earlier answers.** An answer given before this change was kept with the
   choices of all three fields. It stays settled where none of the three
   changed, or where its own field's choices did not and the reading it was
   given on is still stored. An upgrade that rebuilds derived state removes
   that reading, so there an earlier answer is asked once more when any of the
   three changed.
3. **Ignore.** A title, subtitle or series choice not yet written, on a field
   since set to Ignore, is written without waiting for the other two.
4. **Book matching changed around an upgrade.** An upgrade that rebuilds
   derived state also removes the level an answer was given at. If the level
   changes before the book is next read, only the field's own choices are
   compared.

**Effect on stored state.** No ledger or derived version moves. A kept half
names the fields it covers, so both forms stay `decision-question-v1`.

**Validation.** Within a release and across a regeneration, a series answer
whose title choices change and a title answer whose series choices change are
carried, and a field whose own choices change is asked again; the same for
answers kept over all three fields, as decision 2 says; a series
is asked again when Book matching changed the title choices since it was
answered, on a later case, on the answered case when the book returns to it,
and after a time on Ignore; a
waiting title on Ignore is carried beside a series that is asked again.

## Amendment: an answer still to be written is never dropped (#3013)

- Status: accepted (2026-12-30, the owner's own answer)

This amends steps 3 to 5 under "The question check" and the `asked_again`
reason under "Attention", for every text field. When a new reading left a
field with nothing to choose, the check read the owner's answer as settling
it. An answer whose write was still waiting, with writes off, paused or not
permitted, was then never written, while the page said the owner had decided
the field.

1. **Kept.** Where the new review offers no choice on a field, an answer still
   to be written is carried as it stands, as on Ignore (#2721), when
   Audiobookshelf holds the value the owner saw. It is written once, when
   writing is allowed. It keeps its own question, so a later review that
   offers choices again compares those.
2. **Asked again.** Where Audiobookshelf holds another value, or the write
   stopped or was retired, the field asks again although it offers no choice.
   It names the earlier answer and why, and the owner enters a value or pins
   the current one. A field on Ignore still never asks, but no longer reads as
   decided by the owner.
3. **Settled as before.** An answer with nothing left to write settles the
   field: one already written, one whose value Audiobookshelf already holds
   (unless its write stopped, which asks), a keep, and one the owner handed
   back.
4. **The book keeps a review** for such an answer when nothing else on it needs
   the owner.
5. **Answers an earlier upgrade dropped** are still in the record, so the next
   check of their book follows this rule.

Covers and descriptions chosen from the adviser keep their own rules.

**Effect on stored state.** The derived version moves, for the Attention rule.
No ledger format moves, and `carry_outcomes` keeps its closed set: on a field
that offers no choice `question_changed` says the answer settles it, and the
other three say its write was lost.

**Validation.** Within a release and across a regeneration, a typed or chosen
title is carried onto a review that offers none, twice, and written once; asks
again over another library title and is answered by a typed value or a pin; is
not asked where the library already holds it; and is compared with the choices
it answered when they return. A kept title stays settled, Ignore never asks,
a book with nothing else to decide keeps its review, and an answer an earlier
build dropped is carried by the next upgrade.

## Amendment note: the ADR-0095 row edited in place (2026-11-26)

This note records history and changes nothing. After the owner accepted this
record on 2026-11-26, #2054 edited the ADR-0095 row under "Effect on other
decisions" the same day. The row said "an owner's earlier picks keep counting
after a regeneration"; it now says a new profile "is built from choices made
since". No owner decision for that row was found on record; #2054 says the
owner agreed its new on-screen sentences, one of which is "N of 25 picks saved
since the upgrade". This note covers that row only, not later edits to other
parts of the text above.
