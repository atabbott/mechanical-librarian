# Settled-library report

`scripts/settled_library_report.py` says whether an always-on install has
finished its work on a library and, once it has, what that library asks of
the owner. It is a workbench tool, not part of the installed product. Run it
from the checkout the install was built from, against copies of the install's
files, with the [cold-start report](cold-start-report.md)'s arguments:

```
uv run python scripts/settled_library_report.py \
    --environment /copy/environment.txt \
    --database /copy/application.sqlite3 \
    --catalogue /copy/catalogue.sqlite3 \
    --recovery-database /copy/provider-recovery.sqlite
```

`environment.txt` is a file of the container's variables. The
[cold-start report](cold-start-report.md)'s page shows how to save it, while
the app is running. Give `--bootstrap /copy/review-bootstrap.json` in its
place when the install mounts that file, or `--config /copy/config.json` when
the install has `config.json`.

The report refuses what the cold-start report refuses, changes none of the
copies, and prints one `settled-library-report-v1` JSON document. The
cold-start report built from the same reads is under `cold_start`, unchanged,
with the same `generated_at`. [Rebuild checks](rebuild-checks.md) saves it as
`settled-library-report.json`. Take the other copies with the app stopped, as
rebuild checks describes.

## What it answers

| Question | Key |
| --- | --- |
| Has the install finished, and does anything wait for the owner? | `quiescence.quiescent`, `quiescence.settled`, `quiescence.waiting_for_owner` |
| How long did it take to go quiet? | `quiescence.timing` |
| How many questions per 100 books, per medium? | `headline`, `libraries[].media` |
| What did automatic decisions do? | `libraries[].automatic_decisions` |
| Why did automatic decisions abstain? | `libraries[].abstentions` |
| How many works failed at extraction, and why? | `libraries[].extraction_failures` |
| How often were providers throttled, failing or without a match? | `libraries[].lane_outcomes`, `cold_start.recovery_events` |
| How did audiobook discovery go? | `libraries[].audiobook_discovery` |
| How fast is the owner's screen? | `interaction_latency`, always `null`: [measure it on the running install](#how-fast-the-pages-answer) |

## Quiet and settled

`quiescence.quiescent` is true when nothing can still run by itself: every
count under `will_run` is zero. Those are scans and works in flight, stale
works, failed works waiting on their backoff, works a written cover or a new
book link marked for the next discovery to prepare again
(`works_marked_to_prepare_again`), libraries a save gave a source that no scan
has looked up yet (`libraries_given_a_source`), undelivered recovery handoffs,
description and reviewer requests, failed cover answers the reviewer is asked again on
their own schedule (`cover_answers_retrying`), chosen covers whose check
waited on a comparison made while a source was still answering, which the next
discovery compares again now that none is
(`cover_checks_waiting_on_a_source`), connections waiting to be checked, and
provider recovery jobs that can still run, including one that runs only if
another job's try answers or fails. The two cover counts hold finished works
only, because discovery reads no other work's cover. A finished work's
scheduled search, a kept case's retirement and the library poll are left out;
`scheduled` gives when the next of each is due. So is the scheduler's question
about a refused field asked through a write that waits for the owner: it can
lift the refusal but cannot write.

Writes to the library count too, read through the write scheduler's own
queries. Under `will_run`: a chosen cover whose case is no longer its work's
current one, which the scheduler retires on its next pass
(`cover_decisions_to_retire`), a pending decision whose library and field
have the owner's consent (`writes_pending`), a ready write (`writes_ready`),
one the stop interrupted or that owes a read-back (`writes_interrupted`), a
stopped write that is tried again after its wait (`writes_retrying`), a
cleanup a write owes that has attempts left (`write_cleanups`), and a
cleanup tried again daily after its three attempts failed
(`write_cleanups_daily`, below). A pending decision with consent
whose field the library refused, for permission or because it has no such
field, is `writes_refused_by_library`: the scheduler asks the library again
by itself, about every ten minutes, and writes once it allows the field,
so the install is not quiet until the owner grants it on the library or
takes the consent back. A stopped write held because the library refused
its field, or the subtitle it carries, is `writes_held_by_library_refusal`
for the same reason: on each idle walk, at most every ten minutes and also
while writes are paused, the scheduler asks the library about each refused
field through one of its stopped writes, and an answer that allows the
field lifts the refusal, so the write is tried again after its wait (#2454).
While its connection is lost or held, such a write is not counted here but under
`writes_held`: the scheduler probes one waiting item on that connection
and asks the library about that item's field, so the write may go again if
it, or another write of its field, is the probe and the answer allows the
field. Once the connection answers again, the scheduler asks about the
refused field by itself.

Under `waiting_for_owner`: a pending decision without consent
(`writes_awaiting_permission`), a write held by paused writes
(`writes_paused`), an automatic write held while Automatic is off, which only
the owner's Turn on Automatic restores (`writes_automatic_off`), a ready or
stopped automatic write held by Automatic's safety pause or a safety
suspension of its field's lane, which only the owner's Resume automatic
decisions or Recover lifts (`writes_automatic_safety`), and a write that
stopped for the owner (`writes_stopped`). A ready write that Automatic's
safety holds waits unclaimed while other writes go out (#2338). While writes
are paused, the automatic-off and safety holds count under `writes_paused`. A
report-only install, one with no consent given, plans no write: its decisions
wait for permission, so it can be quiet but not settled. A value the owner
changed in Audiobookshelf after the product last set it adds no write:
Automatic decides nothing for that field until the owner answers it, so it
counts only as a question in `headline`, and the install can be settled with
it asked ([ADR-0085](../architecture/decisions/0085-owner-entered-values-withdrawal-and-reselection.md),
Amendment 7).

Some writes wait on what the copies do not hold, and `undetermined` counts
them, with `undetermined_reason: write_readiness_needs_live_state`: a ready
write deferred until its work is read again, its work's new reading is
admitted (an automatic write decided on the reading it replaced), its check or
another write of its field ends, or its field's hold lifts
(`writes_deferred`); a stopped write held by a lost connection, also one whose
field the library refused, or by an unread book link (`writes_held`); a
read-back waiting for its lost connection, which the scheduler asks about on
every pass (`writes_waiting_for_target`); and a pending decision the report
cannot read or bind to its case (`writes_unresolved`), which includes a chosen
cover waiting to be written: that also needs the live cover rules and the
picture's file. While any is counted, neither flag is true. A chosen cover
whose library has no consent to write covers is not among them: it is written
in neither case, so it counts under `writes_awaiting_permission`, also when
the live cover rules would retire it instead. A storage fault reading a
decision stops the report, as it stops the scheduler.

A case kept for a recent write goes back to admission at the first discovery
once the write is 30 days old, and admission retires it unless a pin on the
work has changed. The headline can then move with no provider request:
`kept_for_recent_write` counts those cases, a changed pin included, and
`next_kept_retirement_at` gives the first retirement. One at or before
`generated_at` is due at the next discovery.

A failed work, a recovery job whose source failed its last checks, and a
cleanup a write owes that failed its three attempts are tried again once a
day for as long as they keep failing. The cleanup is either the removal of a
retained cover or the cleanup of a write's recovery bytes.
`quiescent_apart_from_daily_retries` is true when only those are left; the
counts are `failed_retrying_daily`, `recovery_jobs_daily` and
`write_cleanups_daily`. The first two are also counted in `failed_retrying`
and `recovery_jobs`; a cleanup of either kind is counted under
`write_cleanups` while it has attempts left and under `write_cleanups_daily`
once it has none, whether or not its next day has come.

`settled` is true when the install is quiet, every recovery job is finished
or given up, and nothing waits for the owner: no failed work waiting for Scan
now or Retry (a refused key or setting) or for its item to change (an item
with no audio or ebook file, an unreadable or oversized one, or an audiobook
of too many files, which no pass tries again), no cover answer that failed six times in a row (asked again
only by a reviewer save or Scan now), no refused connection, preparation not
paused, no write held for the owner and no recovery job held by a dormant
provider (`waiting_for_owner`). A given-up job stays given up until the
owner's Retry now.

Without `--recovery-database` neither can be known: the three flags,
`settlement` and the recovery counts are `null`, with
`unavailable_reason: no_recovery_database`.

## Elapsed time

`quiescence.timing` holds epoch seconds. The report cannot see when the
install went quiet, only bounds on it:

- `earliest_request_at` is the earliest scan request still recorded. Scan now
  overwrites it, so it can be later than the first scan.
- `last_provider_activity_at` is the later of the last recovery job attempt
  and the last provider access any current report records.
- `elapsed_to_quiescence_seconds` is the time between the two, a lower bound,
  given only when the install is quiet. Otherwise it is `null` and
  `elapsed_to_quiescence_unavailable_reason` says why: `no_recovery_database`
  when quiet is unknown, `not_quiescent`, `no_request_or_activity`, or
  `activity_before_earliest_request` when Scan now overwrote the request time
  after the last provider request.
- `elapsed_upper_bound_seconds` runs from the earliest request to
  `generated_at`, which is at or after the copy.

## How fast the pages answer

`scripts/owner_latency_probe.py` measures the running install, not the copies.
Run it from the checkout, on a machine that can open the install's pages, when
`quiescence.quiescent` is true. It needs the browser that
`uv run playwright install chromium` installs, and asks for the owner password:

```
uv run python scripts/owner_latency_probe.py http://192.0.2.10:8080
```

It opens the pages in a browser of its own and prints one
`owner-latency-report-v1` JSON document. `interactions` gives `n`, `p50_ms`,
`p95_ms` and `max_ms` for each thing it did:

- `cold_*`: the sign-in page, signing in and a reload, each time in a new
  browser that starts with nothing cached (`--cold`, 5 times). It does not
  restart the install.
- the rest: a reload, searching, the next page of works, opening a work, the
  Activity filters, moving between pages, the Attention and background activity
  panels and signing in again, all in the last of those browsers (`--warm`,
  30 rounds).

They follow the owner journey in
`tests/slow/test_owner_browser_responsiveness.py`, without the choices it
records. A time starts at the press or keystroke, or for a page load when the
page starts to load, and ends when the answer is on the page, so it includes
the network between the two machines. That test waits for its own made-up
library's text and starts its clock a little earlier, so compare the probe's
figures with its targets, not sample for sample with its results. `--search`
sets the word it searches the Library for; the default is `the`.
`not_measured` names what this install had nothing to show for, such as a
second page or, with no activity in the last 30 days, the Activity filters.

The probe only reads. Its browser can send nothing to the install but reads,
the sign-in and the sign-out, and nothing to any other address;
`requests_stopped` counts what it held back. Each sign-in starts a session and
the probe signs out of it, unless the install stops answering. The report
holds no title, address, search word or library name.

## Keys

| Key | Contents |
| --- | --- |
| `headline` | Questions (attention fields) and books asking per 100 books, on the stored cover authority with covers, for every configured library, by medium, and on the live cover authority under `live`. `null` per 100 with no books. |
| `quiescence` | The flags above, `will_run`, `waiting_for_owner`, `undetermined`, `scheduled` and `timing`. |
| `settlement` | Recovery jobs by class (`completed`, `terminal`, `will_run`, `waiting_for_owner`, `inconsistent`) and by rule, per provider and library in `groups`, with the store's own `activity` and `throttling` reads. |
| `libraries[].media` | Per medium: items by package outcome, `works` (all but report-only), `eligible` (with proposals), `cases`, and `attention_stored` and `attention_live` (works asking and their share, cases, fields, fields per case and the cold-start composition by destination, cause and class). |
| `libraries[].lane_outcomes` | Each provider's lane end states as `answered`, `no_match`, `throttled`, `source_failure`, `refused`, `not_asked` or `unknown`. |
| `libraries[].extraction_failures` | Failed works at extraction by medium and failure code, `retrying` or `waiting_for_owner`, and how many name a track. `failures_by_stage` counts every failed work. |
| `libraries[].automatic_decisions` | The latest policy generation's decision on each field of each current case, as `keep`, `ignore`, `fill`, `replace` or `same_as_current`, with `excluded_earlier_generations`. |
| `libraries[].abstentions` | Per medium, the automatic abstentions of each case's current shadow outcome set by field and reason, and `other_total`. An abstention on a field offered without asking still counts here, though it asks nothing in `headline`. |
| `libraries[].audiobook_discovery` | Cold-start's audiobook figures side by side: reports, without a retained recording candidate, evidence only and its share, dispatches per item, items a provider never dispatched for, and attention fields on cases. |
| `interaction_latency` | Always `null`, with `interaction_latency_unavailable_reason: live_host_measurement`. |

A recovery job is classed by the first rule it meets, under the settings'
`provider_recovery_generation`: `completed`; `pending_generation` (written
under an earlier generation, queued again when the settings take effect);
`dormant`; `scheduled` (queued or running before its fifth try under a
waiting, checking or fanout scope); `stale`; `ended_early` (failed before its
fifth try, or kept below it by a fanout that gave it up); `spent_requeued` (spent, and the next claim queues it again);
`spent_given_up` (spent, and never tried again whatever the tries it waits
on do: its scope gave up before the last attempt; or its scope, waiting or
checking, has nothing else to try before its last attempt and no claim in
progress closes it along with its cohort; or it is in the cohort of the claim
the stop interrupted, which gives it up once the cohort's tries answer, while
a failed try finds no other job of its scope still queued and gives the scope
up before its last attempt, a failed canary first moving the scope one attempt
on); `spent_pending` (spent, and tried again if some try it waits on answers
or fails); otherwise `inconsistent`, which includes a job
from a newer generation than the settings. A spent job has used its fifth
try: it failed it, was queued again after it, or was running it when the
install stopped. The next claim fails the last two first. The copies come
from a stopped install, so every running try is one the stop interrupted.

Throttling, source failures and no-match answers are counted three ways, and
they do not add up to each other: requests in `cold_start.libraries[].dispatches`,
recovery attempts in `cold_start.recovery_events.providers[].classes`, and
lane end states in `lane_outcomes`. Recovery attempts are global, because the
recovery store records no work for them.

## Limits

- It measures no interaction latency; that needs the
  [running install](#how-fast-the-pages-answer).
- Live attention is `null` for a library with a current cover consideration,
  as in the [cold-start report](cold-start-report.md); use the stored basis.
- Reviewer requests in flight are counted for the whole install, since they
  name no library.
- Failed cover answers are counted whether or not a cover reviewer is ready,
  which the copies cannot say. A case kept for a recent write asks no advice,
  so its failed answer is not counted. A chosen cover whose check waited on a
  source is counted whether or not the install composes a cover service,
  which discovery needs to compare it again and the copies cannot say.
- Writes are counted for configured libraries, by what the write scheduler
  does next. It does not say whether a write will land: that needs the
  library's answers. A pending automatic choice equal to the field's value is
  recorded as no change at the scheduler's next pass instead of being written;
  the report counts it like any other pending decision. A refused field is
  read from the refusal the scheduler last recorded; the library may allow it
  by now. The scheduler also asks about a refused field through a stopped
  write that has used its rounds or that Automatic's safety holds; an
  allowing answer lifts the refusal, but that write still waits for the
  owner, so it is counted under `writes_stopped` or
  `writes_automatic_safety`. A retained cover's removal that a kept restore point withholds,
  because its list names the original or a held copy has no readable list,
  is counted by its attempts like any other, though it waits for that
  restore point: the server deletes the restore point by itself 30 days
  after its newest copy, and the copies need not hold its lists.
- `next_library_poll_at` is `null` when a library's latest scan did not
  complete or the settings have no review section: a scan that ended with
  failures waits on a backoff the install keeps in memory.

## Privacy

The report holds configured connection, library and provider names, closed
codes, counts and epoch seconds. It never holds a title, author, path, file
name, item, report, case or member identifier, failure detail or provider
access time. The copies hold the library's records and, with settings saved
in the app, its keys: keep them owner-only and delete them after the run.
