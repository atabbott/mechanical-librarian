# Review cases

A review case is the owner's unit of review for one target. It binds one exact
current [ProposalSet](proposal-set.md) to its report, target and file.
Preparation admits cases itself; the owner decides them in the workspace
([review experience](../product/review-experience.md)). Contributors run
admission through the `case-admit` and `case-inspect`
[workbench](../development/contributor-workbench.md) scenarios.

## Admission

Admission returns one typed result:

| Result | Meaning |
| --- | --- |
| `admitted` | A new case for an actionable ProposalSet. |
| `replayed` | The same exact inputs; the existing case is returned. |
| `superseded` | A new case replaces the active prior case. |
| `no_case` | Nothing actionable, and no active prior case. No empty case is made. |
| `retired` | Nothing actionable; the active prior case is retired. |
| `stale` | The report or media pointer lost currentness. |

A ProposalSet is actionable when any result is `propose_change`,
`acceptable_choice` or `unresolved_choice`, or when a bibliographic combination
keeps title, subtitle and series as they are.

A work written recently keeps its case. When preparation admits a work with
nothing actionable whose latest verified write, of any field and origin, is
under 30 days old, the result is `admitted` or `superseded` with the
transition reason `recent_write`, and your answers and pins apply as on any
case. Only preparation passes the time; the `case-admit` scenario retires as
before. A kept case adds no Attention fact except a pinned field whose value
changed: a field you made a choice on in an earlier case reads as decided there, and
preparation asks no cover or description advice for it. An
actionable result replaces it as usual. The first scan of the unchanged work
once the write is 30 days old sends it back to admission, which retires the
case ([ADR-0105](../architecture/decisions/0105-going-back-after-a-write.md)).
A pinned field whose value changed also keeps the work's case while nothing
is actionable, on any admission, so the change is asked instead of retiring
with the case. Without a recent write the reason is `actionable`; a case kept
for its write and a changed pin replays after the 30 days until the pin no
longer reads changed (ADR-0105, Amendment 1).
A re-preparation that identifies nothing retires a kept case like any other
(below); if the work is identified again while the write is under 30 days
old, admission keeps its case again.

A scheduled search whose proposals equal the current case's, that fails at a
provider, or that now identifies nothing never reaches admission, unless it
read a book link the owner changed while it was queued
([metadata report](metadata-report.md#after-the-report)).

Admission failures are redacted to `incompatible`, `currentness` (a currentness
check that did not finish), `persistence` or `configuration`; a failed
Audiobookshelf connection keeps its own error. The workbench shows only
`failed`, `invalid` or `refused`.

A case binds the exact ProposalSet, report, target and file identity, and
projects the exact bibliographic-relationships document. Exact schema
versions are listed under
[current versions](../reference/compatibility.md#current-versions).

- Preserve selections are rechecked against the bound target field, so a
  changed value, or a change between missing, null and empty, changes case
  identity.
- Each destination's proposal ID binds the report, target, policy, media kind,
  derived epoch and result set but not the relationship projection. Adding or
  removing a tuple changes the case identity without renaming an unchanged
  field proposal.
- When candidates leave no safe combination
  (`no_safe_bibliographic_combination`), title, subtitle and series are all
  manual, except a title elected with `isbn_creator_supported_title`.

The admission transaction recomputes the policy evaluator's output from the
bound report. Any other ProposalSet is `incompatible` and publishes nothing.
Admission makes no decision, plan or write.

A newer report makes an earlier case historical without rewriting it.
A re-preparation whose report identifies no book retires the work's case: the
work shows as unmatched, its case is no longer current, and once the book is
identified again its case opens afresh. A scheduled search that identifies
nothing under the same book link keeps the case instead
([ADR-0102](../architecture/decisions/0102-search-every-finished-book-again.md)).
When preparation admits or retires a work past a case, a write still waiting
for Audiobookshelf to come back on that case closes, and a cover's restore
point is removed.
Inspection never writes.
Earlier schemas are refused; rebuild from a clean state
([compatibility](../reference/compatibility.md)).

## Audiobook cases

An audiobook case is admitted, decided and read exactly as an ebook's. Its
decisions carry `application='apply'` and use the one guarded path
([ADR-0071](../architecture/decisions/0071-book-media-guarded-application.md)).

When only the book, not the recording, is supported, the case offers series,
title, description, genre, publication date and cover choices, and a narrator
choice from an audio edition Audible cannot confirm, never subtitle
([review experience](../product/review-experience.md)). Such a case prepares
its cover consideration with no image observer, and never an authored
description. This work-only scope gives no authority to Automatic, except the
genre fill over a list of format words
([ADR-0073](../architecture/decisions/0073-audiobook-decision-qualification.md)),
or to any other field.

Audiobook Automatic needs the exact field, option and operation named by the
audiobook qualification record
([automation policy](../product/automation-policy.md)); other candidates stay
owner decisions. A fill record cannot authorize a replacement, because the
desired value is bound to the recorded pre-value and qualification digest.

A legacy `recorded_only` decision is read-only history on an audiobook case:
refused as a command, never planned, and stale on an ebook case
([ADR-0069](../architecture/decisions/0069-audiobook-review-cases-and-terminal-outcomes.md)).

## Field classification

Library, Attention and case detail share one closed field classification:

- `needs_attention` and `manual_fallback` are the only states that join
  Attention and that Next visits. An automatic abstention is `manual_fallback`,
  unless an [offer rule](proposal-set.md#evaluation-rules) answers it.
- `automatic_recorded` stays inspectable and editable but is not owner work.
- `human_recorded` is a recorded owner decision or a pin in force. A pinned
  field whose library value changed is `needs_attention` until the owner pins
  it again, unpins it or chooses another value. A pin on a chosen value that
  is not yet written leaves the field as its decision reads.
- `unsupported` explains the missing capability without offering an empty
  value.
- `owner_choosable` is an editable field that is neither queued nor counted,
  such as a tag or ASIN fill under Ask me, a recording's narrators outside
  "Authors and narrators: Ask me", or a choice an offer rule names, such as an
  audiobook ASIN a source confirms beside another offered ASIN.

The list and both counts always agree.

## Preparation

For each item, preparation refreshes the [catalogue](catalogue.md), builds a
[metadata report](metadata-report.md), creates a ProposalSet, admits a case and
projects it into Library and Attention. It records automatic decisions only
where the active policy and safety posture qualify them
([automation policy](../product/automation-policy.md)). It adds no owner
decision, plan, write or deletion.

- **When it runs.** On first start, then
  `review.library_polling_interval_seconds` (default 300) after each scan
  that completes. A scan reads a work's details again only when the work is
  new or its row in Audiobookshelf's list changed, and reads every work at
  least once a day. A library whose scan ends with failures, because its
  discovery failed or its works were still changing after three
  rediscoveries, is scanned again by itself 1 hour later, then 2, 4, 8 and
  16 hours apart, then every 24 hours, never sooner than the polling
  interval. Background activity says when. **Scan now** and **Retry** start a
  new cycle for one library at once. A Settings save that gives a library a
  source it did not have does the same for that library, or at Resume if
  preparation is paused; a scan under way starts again with the new source.
  Repeated requests coalesce.
- **Concurrency.** Two fixed lanes let ready work pass a slow item. They
  serialize catalogue publication and share provider pacing.
- **Reuse.** An unchanged work is reused; a changed source or producer
  restarts at extraction; a partial work resumes at its first missing stage.
  Each scan takes over every work in its library.
- **Publication.** The report, ProposalSet, case (or no-case disposition) and
  projection publish together as one package, only after projection succeeds.
  During a refresh the last package stays browseable; failed or stale work
  never replaces it.
- **Restart.** Claims are persisted before work. A restart returns running
  work to the queue, or marks it failed once its attempts are spent, and
  invents no result. Work queued again by a Settings or Policy change joins
  its library's latest scan, and queued work a finished scan left behind is
  picked up at the next claim or restart. If that library's discovery failed,
  the change lists the library again first, as Retry does.
- **New libraries.** A library added in Settings joins scans once the new
  runtime is published, and waits visibly while preparation is paused.
- **Absences.** Missing or ineligible items retire current lineages only if
  a confirming discovery agrees and the scan ends with no discovery failure
  and no work still changing. A failed item is present. An item
  Audiobookshelf lists but cannot give is present, never absent
  ([catalogue](catalogue.md#items-that-cannot-be-read)). The catalogue
  baseline builds one library at a time, so an unavailable library does not
  block healthy ones.
- **Drift.** An item that disappears, or a file that appears during
  extraction, publishes nothing and triggers bounded rediscovery. A failed
  rediscovery ends the scan.
- **Provider lanes.** A failed or no-match lane stays visible without erasing
  other evidence or delaying other work
  ([provider recovery](provider-recovery.md)).
- **Failures.** An item that fails before a package exists appears in Library
  only, with recovery guidance. An unread item is enrolled as such a failure:
  `item_no_media`, `item_unreadable` or `item_oversized`, or `stale` for a
  changed one, which rediscovers. An audiobook of more than 512 audio files is
  enrolled too, as `multi_file_budget_exceeded`. A failed item does not stop its library:
  the scan completes and keeps polling, and Background activity still says
  the library needs attention. An unchanged failed item is tried again 1 hour
  after it failed, then 2, 4, 8 and 16 hours after each later failure, then
  every 24 hours. A changed file, source or producer tries it at once, and
  Scan now or Retry tries every failed item of the library at once; pressed
  after the run has scanned the library three times, they take effect at the
  next scan. An item whose source refused its key or settings
  (`authentication`, `configuration`) is not tried again by itself. A library
  whose discovery fails keeps its reason, shown in Background activity.
  Requesting description advice, or resuming preparation while advice waits,
  starts a scan. Resuming preparation also starts a scan of each library
  holding a work whose changed book link no scan has read yet. Advice
  requested while a scan runs, or left waiting by a Book matching check,
  gets one more scan once that scan ends, as long as the run has not already
  scanned the library three times. So does a Current covers save made while
  a scan runs. Fix the cause and use Scan now; never edit SQLite.
- **Pause** stops new admissions without cancelling committed work.

A target connection failure (TLS, authentication, authorization or
availability) pauses only that connection's queued work; see
[catalogue](catalogue.md#connection-failures).

If preparation cannot commit its progress, it stops; see
[Preparation stopped](observability.md#preparation-stopped).

## Serving the workspace

`review-serve` serves the authenticated workspace and API:

```sh
mechanical-librarian review-serve --config config.json \
  --database reports.sqlite --catalogue catalogue.sqlite \
  --artifacts artifacts --host 127.0.0.1 --port 8443
```

`review.canonical_origin` must be the exact browser origin, including a
non-default port. Its scheme, with the TLS paths and trusted proxy list,
selects HTTP, direct HTTPS or HTTPS behind a trusted proxy
([configuration](../reference/configuration.md)). Transport, sign-in and
request rules are in [security](../architecture/security.md). The application
never issues or renews certificates; to rotate one, replace the files and
restart.
`/health/live`, `/health/ready` and `/health/owner` are the only anonymous data
([observability](observability.md)). Started this way too, the server checks
the database before it answers; only the container's start shows a page
meanwhile.

## Decisions over the API

`/api/v1` serves case detail, evidence, history, Library, Attention, one
field-decision operation and authenticated OpenAPI. The
[OpenAPI document](../reference/review-openapi-v1.json) is the exact wire
contract.

A field decision names the displayed proposal ID and target fingerprint and
one outcome: `accept` (with the exact proposed value), `keep_current`,
`reject`, `owner_entered` (with the owner's value), `withdraw`, `pin` or
`unpin`. The owner's value is text for a title, subtitle or publisher, a genre
subset, 1 to 32 names for authors or an audiobook's narrators, 1 to 16 series, or
`{"kind":"empty","value":null}`, which clears a subtitle, publisher, genres or
narrators and is sent to Audiobookshelf as `null` or `[]`. It needs a
16–128 character `Idempotency-Key` and the session CSRF token. A
field-decision body is capped at 8 KiB and a sign-in body at 2 KiB; a larger
body is refused before parsing.

- A retry with the same key and payload returns the original decision.
  Conflicts and stale state fail with no partial decision or event.
- Errors: `404` for an absent case, `401` for an invalid session, `403` for a
  CSRF mismatch, `503` for a persistence outage. An owner value is refused
  with `422`: `owner_value_required` for an empty title, authors or series,
  `owner_value_invalid` for a value outside its bounds and
  `owner_value_unchanged` for the field's current value, which on the case
  that wrote the field is the written value. An accept of the value the
  case's latest write holds is refused the same way while the owner decision
  that made that write is still the field's answer and no Resume automatic
  handling is open over it. Otherwise, except for a cover,
  it is recorded with nothing to write: it holds the field, is never
  pending, and Activity lists it as kept. A second such accept is refused
  the same way. On the case that wrote the field, `keep_current` writes back
  the value the case read; where that was empty, a clearable field goes back
  to empty and any other field is refused as `owner_value_required`. Where
  it read a description with formatting that can't be written, such as a
  link, the keep is refused with `409 restore_unavailable`, and the field's
  `restore_unavailable` is true. Where the case's latest write already holds
  that value, the keep is recorded as a plain keep and writes nothing.
- "Use previous value" and the previous names and series are offered only
  while the field reads its latest verified write's value, and never when the
  value that write replaced was empty: emptying the field is that choice.
- In a names value, a name the field already lists (current, proposed by a
  source or previous) is taken as it is spelled, even with an invisible
  spelling mark such as a Persian joiner, a soft hyphen or a direction mark, so
  names can be added beside it, and previous names with such a
  mark are offered. A mark in a name the owner types or changes is still
  `owner_value_invalid`. Two names that differ only by such a mark count as one
  name, so a list with both is refused the same way.
- A series value holds 1 to 16 series, each a name and a number or null. The
  series the field has come first, in its order and with its capitals, and
  new ones follow, because Audiobookshelf keeps them so. Any other order, other
  capitals for one of them, or two names that differ only by case, composition
  or an invisible mark is `owner_value_invalid`; an empty list is
  `owner_value_required`. A name or number the field, a source or the previous
  value lists is taken as it is spelled.
- An authors value lists the authors the field already holds in their current
  order and in the spelling Audiobookshelf holds, matched by lower case, with
  new names after them, because Audiobookshelf stores authors that way and a
  write in another order or spelling never reads back as sent (#2880, #2884).
  Any other order or spelling is `owner_value_invalid`; the names entry
  arranges what the owner types and records the held spelling. A keep or
  accept of authors on the case that wrote them is `unsupported` when
  Audiobookshelf would store the value in another order or spelling (#2884).
  Narrators keep the owner's order.
- A pin is refused with `409 pin_change_waiting` while a change to the field
  that is not the owner's standing answer waits to be written or was written
  and not yet read back by a scan, while the field shows the owner's choice from
  the review this one replaced because its write is not finished, or while the
  owner's choice of the advised
  description stands; the field's `change_written` is true while the refusal
  waits only for that scan, because nothing of the change is still to be
  written. A pin is refused with
  `409 answer_changed` when the owner's decision on the case is not the
  `expected_decision_id` the request sends, null for none, so a page never pins
  a choice made since in another tab, and with
  `409 already_pinned` when the field is already pinned at this value; an
  unpin is refused with `409 not_pinned`, and a withdrawal with `409 pinned`
  while the field is pinned.
- The response's `confirmation` is `confirmed` with the current case, or
  `unavailable` if readback failed after commit. Unavailable is still
  recorded; the browser offers a reload and never resubmits.

Library, Attention and Covers reads hold at most 50 works, with query-bound
cursors; a Covers cursor can also read the page before.
Each response comes from one database snapshot, so a concurrent decision shows
throughout or not at all. A decision cannot create automatic authority, plan,
write or widen into a bulk operation.

## Policy activation

Policy drafts start from the active policy. Validate, create, read and preview
are deterministic, versioned operations, and the owner may activate only the
exact previewed draft ([automation policy](../product/automation-policy.md)).
The preview compares active and draft projections for up to 20 sampled cases;
its counts cover all the work an activation would prepare again. Preview
grants no consent or effect authority.

Activation is one transaction: it stores the resolved per-library policy,
retires every current unapplied old-policy case, fixes the transition total and
switches the active generation. A finished work, which has no case, joins the
transition when the new policy stops ignoring a field its proposals left alone,
since the change may give it something to decide; any other finished work is
left as it is. Successors return through ordinary preparation
from retained evidence, with no decision transfer or write. The exception is a
work whose report predates a write the product verified: that report no longer
says what Audiobookshelf holds, so the work is read again, after a discovery
of its library when its scan is idle, and its new case starts from the written
value. Its transition item counts as checked on the new report. Once an
automatic decision has been recorded, leaving Automatic reactivates the
unchanged policy. A current automatic cover selection or a current automatic
description decision counts as one; a description counts
even under a policy with no automatic destination, since a decision admitted
while an earlier policy set Description to Automatic can outlive that policy. Each work
then returns as its same case, which continues its episode: the owner's
answers, holds and queued writes on it stay current, since no decision moves
to a successor case. A work written since its report is read again instead,
and gets a new case. A work still
retired by an earlier change of policy when that happens starts a new episode
on return, as any case does after a policy change. An automatic
decision writes only in the Automatic posture, and one from an earlier policy
generation no longer decides its field. Confirming Automatic requeues every
complete current work to projection, so the field is decided again from what
Preview showed, and so is a work first prepared in Preview. Works of a library
Settings no longer lists are left alone, and requeued when it is added back.
A queued write whose authority is withdrawn only for now waits rather than
going stale, and a waiting write holds no other write back. An automatic write
waits outside Automatic and while automatic decisions are paused or suspended
for its field, and an owner's write waits while its case is retired by that
reactivation and not yet returned. An automatic write also waits while its
work has a newer current report than its case was admitted from: preparation
has read the work again and not yet admitted that report. Admission then
closes the write with its case, and Automatic decides the field from the new
reading.
A write waiting for Audiobookshelf to come back closes when it could never be
written: on a change of policy, whose case does not return, and for an
automatic field write when leaving Automatic, whose earlier-generation decision
no longer decides its field. One whose case an earlier activation retired and
preparation could not bring back closes at the next activation.

The transition status survives restart. `completed_with_failures` keeps typed
diagnostics and a retry. Retry restarts failed items whose evidence is still
current, reads a work written since its report again as activation does, shows
items that moved to a newer report as reconciled, and leaves an item with no
preparation work failed. Work prepared after activation uses the new policy at
once; the transition total stays fixed. Acknowledging a finished
transition only dismisses its notice, and a new activation acknowledges any
undismissed one. Activations cannot overlap. A retry after a lost response
returns the original transition.

## Recovering title decisions

In Policy, expand Safety and choose Release the hold on Title and subtitle.
Eligible completed books re-evaluate their retained evidence; Library shows
"Started when the hold on Title and subtitle was released", and Activity
records a supported unchanged title as no change.
Recovery applies no metadata, and work waits until the last blocking control
(such as Pause) is cleared. Books whose current case has an owner decision on
the title, and books with stale evidence, Ask or Ignore policy, or work in
progress, are not requeued; a held book's new title stays held until automatic
handling resumes. No eligible books is a successful recovery. A failed request
keeps the suspension; inspect the state and retry.

## Covers

Detail shows the current cover and up to 12 report-bound alternatives. The
owner keeps the current cover, chooses an original, or takes no action;
reviewer observations and policy never choose
([review experience](../product/review-experience.md)). Setup and Settings
recommend GPT-6 Luna (`openai/gpt-6-luna`) as the cover reviewer.

- Only preparation and an explicit retry run the observer; reads never do.
  Without a working reviewer, manual choices stay usable.
- Saving a new cover reviewer model, service or profile compares each
  current case's cover again, once, as a Policy cover change does, with
  Activity naming the reviewer change; a save that leaves them as they were
  compares no cover whose answer was given. A cover the owner kept or left
  stays decided. A
  comparison whose reviewer answer failed is compared again after a reviewer
  save while the cover reviewer has its key, once at Scan now or Retry, and
  by itself 1, 2, 4, 8 and 16 hours after each failed attempt in a row under
  the same model, then no more. A failure copied to a new Book matching
  level is not a new attempt, and the wait runs from the attempt itself.
  A comparison the owner decided is not compared again for a failed answer,
  and an answer the reviewer has kept is used before it is asked.
- A reviewer service that refuses for lack of credit, or at a spending limit
  set on its account, is paused for every task: nothing more is sent to it,
  and books are prepared without its advice. Activity and Settings → Reviewer
  name the service. One question is let through 1, 2, 4, 8 and 16 hours after
  successive refusals, then once a day. While a cover comparison is waiting
  for that service, it is asked at that time by itself and both pages show the
  time. If an internal fault stops that question before it is sent, the pause
  stays as it is and that cover is tried again 1, 2, 4, 8 and 16 hours after
  each failed attempt in a row, then once a day, and both pages show that
  time. With none waiting, no time is shown and the next question the service
  is asked after that time is the one let through. Any answer ends the pause,
  and so does a reviewer settings save; Check again in Settings → Reviewer
  checks the saved key, and a passed check ends it too. Each comparison left
  without an answer is then asked again, and each description rewrite that
  failed on that service is asked again once. These refusals do not count
  toward the failed-answer pace above. Try again on a
  [taste profile](../product/cover-taste-profile.md) is sent at once, pause or
  not; a service used only for taste profiles waits for it.
- Cover comparisons and description rewrites each have a daily limit, 5,000
  requests by default, counted per UTC day whatever the service. At the
  limit nothing more is sent for that task until UTC midnight, books are
  prepared without its advice, and Activity and Settings → Reviewer say so.
  A comparison or description refused this way says so and offers no Retry,
  and no failed comparison is asked again while the limit holds. After midnight
  each one left out is asked once more. A description that was sent and failed
  is not one of them: it offers Retry. These refusals do
  not count toward the failed-answer pace above.
- A cover the owner chose and has not had written is checked against its
  case's new comparison. It is asked again unless the same picture is offered
  and Audiobookshelf still has the cover it was chosen over. It is also asked
  again where the picture's match is contradicted, or is not confirmed and the
  owner did not accept that when choosing, or where a write of it stopped for
  the owner. A larger copy or Put back is asked again even where both hold,
  as the check cannot match its picture.
  A reading with no cover comparison, such as a work kept unchanged after a
  recent write (ADR-0105), checks nothing: the choice is kept, Covers does
  not show it as chosen, nobody is asked, and the next reading that offers
  covers checks it. A cover compared while a source was still answering is
  compared once more at the first library scan that finds no source
  answering for that work, which checks the choice then. A source waiting
  for its next retry after a failure is not answering.
- A cover or field choice still waiting to be written when its work is
  prepared again is not checked until that change ends. Meanwhile the new
  case shows it as the owner's choice, as the earlier case did.
- Identity contradictions, unavailable artifacts and active searches are
  refused. Keep current stays available when every alternative is ineligible.
- A choice can be revised until a cover effect is claimed. Each revision
  checks the exact selection token; a stale response needs a reload.
- A choice is applied only through Activity consent and the guarded path,
  after every currentness, capability, backup and readback gate passes. There
  is no bulk or model-selected cover application.

The installed `cover-review` command (`show`, `history`, `keep`, `select`,
`no-action`) uses the same service as the API; `--help` lists its options.
Deciding commands check the selection ID that `show` prints. Retry an
uncertain command with its original idempotency key, expected selection,
artifact and flags.

## Activity from the command line

`review-activity` takes only `--config` and `--database` and prints the
Activity ledger read-only. It reads no service credential, never contacts
Audiobookshelf, and reports capability from persisted suspension evidence,
otherwise `not_ready`.
