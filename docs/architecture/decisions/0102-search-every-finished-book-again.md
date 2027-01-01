# ADR-0102: Search every finished book again

- Status: accepted (accepted by the owner on 2026-12-07)
- Date: 2026-11-15
- Owners: project maintainers
- Issues: #1916, #747
- Amends: ADR-0089 (which works are searched again, and what a search may
  replace) and ADR-0101 decision 5 (a third thing that asks live)
- Supersedes: none
- Superseded by: none
- Amended by: [a search reads the current book
  link](#amendment-a-search-reads-the-current-book-link-2246) (#2246, accepted);
  [a failed search is compared source by
  source](#amendment-a-failed-search-is-compared-source-by-source-2357) (#2357,
  accepted by the owner on 2026-12-25); [any reading in which a source cannot
  answer keeps
  everything](#amendment-any-reading-in-which-a-source-cannot-answer-keeps-everything-2713)
  (#2713, accepted by the owner on 2026-12-25);
  [a reading that keeps everything stores no
  report](#amendment-a-reading-that-keeps-everything-stores-no-report-2684)
  (#2684, accepted by the owner on 2026-12-27);
  [a search that ends a genres wait is
  kept](#amendment-a-search-that-ends-a-genres-wait-is-kept-2983) (#2983,
  accepted by the owner on 2026-12-29);
  [ADR-0111](0111-look-a-matched-record-up-before-letting-it-go.md)
  (accepted 2026-12-08: decision 5 gains a record kept through a lookup, and
  decision 6 no longer leaves #1353 out of scope)

## Context

A finished work keeps the answers it was first prepared with for as long as
its file, source and producer fingerprints are unchanged. Only an audiobook
that admitted no recording is searched again, weekly (ADR-0089), and a held
provider answer is reused whatever its age (ADR-0101 decision 5). Sources keep
gaining data, so the owner asked that every book be searched again after a set
period, and that the pace follow the size of the library rather than a fixed
daily limit: as many as needed to search everything every 90 days.

## Decision

1. **Period.** `REFRESH_INTERVAL_SECONDS` is 90 days. `RESEARCH_INTERVAL_SECONDS`
   stays seven days and is also the least time any finished work waits before
   it is searched again.
2. **Slot.** A work's phase is the last sixteen hex digits of its work id
   modulo the period. `next_research_slot(work_id, t)` is the first time
   strictly after `t` congruent to that phase: `t + 1 + ((phase - t - 1) mod
   period)`, always within `(t, t + period]`. Work ids are SHA-256 digests, so
   phases spread evenly and about N/90 of N finished works come due each day,
   whatever N is. Nothing counts or limits them, and no state is added.
3. **Mark.** The mark is ADR-0089's `research_not_before`, written in the
   publication transaction:
   - a matched audiobook or an ebook, prepared or kept: its slot after
     publication plus seven days, so between 7 and 97 days later;
   - an audiobook that admitted no recording: the earlier of a week on and its
     next slot, so its weekly search goes on and its slot search happens once a
     period;
   - a search kept because it failed: a week on;
   - a terminal provider failure: none; a transient one leaves the mark as it
     was.
   A provider-retry successor takes its mark by the same rule. A changed file,
   a stale report, a requested refresh, a failed provider stage or a scan
   reset by `recover_review_pipeline` after its library id or producer
   changed still starts the work afresh and clears the mark. A work finished
   before this decision has no mark; the next scan that keeps it complete
   gives it its slot after the scan plus seven days, with no backfill.
4. **Live ask.** A due work returns to extraction and is claimed holding a
   mark that has passed, so every provider asks live and replaces what is
   held, as ADR-0101 already does for ADR-0089's search. Pacing, quotas and
   provider recovery are unchanged.
5. **What a search may replace.** Only a claim whose mark had passed by its
   publication is considered, and only while the item's current package names
   a report of the same file that the publication just replaced. A package
   that names a proposal set or case must also agree with the item's case
   lineage; an evidence-only package names neither, so a lineage row left
   beside it does not matter.
   Everything stays — the case, its decisions, both report pointers and the
   work's outcome — and the new report is not stored, when any of these
   holds:
   - **Same proposals.** The new report, evaluated as the proposal stage would
     evaluate it (under the library's bound policy, or with none bound under
     the built-in policy), addresses the same proposal set when addressed over
     the prior report. The report id and access times never take part. An
     evaluation that cannot be made counts as a change.
   - **Failed search.** In the new report a provider could not answer: a
     provider or lane status is one provider recovery retries
     (`PROVIDER_RECOVERY_ELIGIBLE_STATUSES`: a later ask may answer
     differently), and the prior report had none. Any other status, such as a
     candidate limit, is an answer, and the other rules decide.
   - **Weekly search.** A weekly search, one before which no slot time has
     passed since the previous publication (`next_research_slot(work_id,
     mark - week) > completed_at`), of an audiobook that again admits no
     recording, while a case is open: ADR-0089's rule, unchanged. Once a slot
     time has passed, the search is that period's slot search even if a weekly
     mark fired it. The retry a week after a failed search is a weekly search
     in this sense, so for an audiobook that then admits no recording this
     rule applies until its next slot.
   - **Nothing identified.** A search that now identifies nothing (its report
     admits no work identity) never takes a case away, whatever fired it. A
     search that stops listing a book is a more likely cause than the book
     having no match, and letting a match go is #1353's subject.
   Otherwise the ordinary path runs: proposal, admission and supersession as
   after any change. Holds carry as ADR-0085 says; decisions do not.
6. **Out of scope.** Looking a matched record up by identity when a search
   stops listing it (#1353), per-field freshness and evidence-diffed
   re-proposals (the rest of #747), any setting, a provider-only search that
   does not re-read the files (ADR-0089 defers it), and carrying decisions
   across a changed case (#1346).

## Consequences

### Positive

- Every finished book meets new source data within 97 days of being
  prepared, at a steady pace that grows with the library.
- The owner's review queue changes only when the new answers would propose
  something different.
- No schema, report-schema, policy-version or API change.

### Negative

- Each search re-reads its book's files and asks every source live, about
  four times a year per book.
- A search that changes something stores its report and keeps the one it
  replaces: about 107 KB each, measured on 10,000 made-up books (#2684). No
  rule removes superseded reports yet; that is separate work.
- A search that changes nothing leaves only its work's next time, so what its
  sources answered cannot be read later.
- If a source answers identical asks with different values that reach
  proposals, that book gets a new case every 90 days.
- Comparing proposals evaluates the new report inside the publication
  transaction, about 4 to 12 ms on 10 to 23 KB test reports, once per due work.
- A kept work that had a pending policy-transition item has that item closed
  as stale, as the ordinary path does when the work's report changes; the
  transition does not wait for a preparation that will not come.

### Neutral or deferred

- After downtime every overdue work is queued by the next scan and claimed one
  at a time; each one's next mark returns to its own phase.
- Preparing a whole library at once, as after a clean rebuild, spreads its
  first searches over days 7 to 97.

## Alternatives considered

### A fixed daily limit

Twenty-five books a day cannot search a 5,000-book library every 90 days. The
owner asked for the pace to follow the library.

### A counter or queue table

A per-work slot derived from the work id needs no new column, table or clean
rebuild.

### Compare proposal set ids directly

A proposal set is addressed over its report id, and a live ask always changes
the report id through each provider's access time, so every search would look
changed.

### Let a search that identifies nothing take the case away

Such a search most often means a source stopped listing the book (#1316).
Taking the case away would retire it and close the writes waiting on it, as
an ordinary re-preparation that identifies nothing does (#1953), for a book
nothing has changed. Letting a match go is #1353's subject.

## Validation

- `tests/unit/test_unmatched_recording_research.py`: every table unchanged
  after each kind of kept reading and after ten in a row, a stop before the
  commit, the covers it fetched, and the source failures it still records; the
  slot arithmetic and its even spread; a matched work's mark and its slot search asking live; the
  legacy mark at the next scan; a search with the same proposals, with
  different ones, that failed over a complete or an incomplete report, and
  that identifies nothing over a case or over no case; an unmatched
  audiobook's weekly and slot searches, including a weekly mark that fires
  after the slot; a failed search over complete evidence, with or without a
  leftover lineage; a candidate limit counted as an answer; a recovery reset
  and an unfired mark that take the ordinary path; a book link added,
  confirmed or withdrawn while a search is queued; the policy seam, unbound
  and unreadable; the backlog after downtime; provider-retry successors.
- `tests/integration/test_preparation_waiting_writes.py`: under a bound policy
  with destinations, a search with the same proposals keeps the owner's
  decision, Automatic's decisions and a waiting write, which is still written
  once; a changed search supersedes the case, closes the waiting write and
  carries the hold exactly as a requested refresh does, and meets a write in
  flight as a refresh does.

## Amendment: a search reads the current book link (#2246)

Decision 5 gains one condition. A search keeps everything only when its report
and the current one read the same book link, or both read none. A search that
read a link the owner changed while it was queued keeps nothing and takes the
ordinary path, so the case is read under the new link
([ADR-0104](0104-owner-identity-links.md#amendment-a-change-decided-under-an-old-link-waits-2246)).

## Amendment: a failed search is compared source by source (#2357)

Decision 5's "Failed search" rule kept everything only when the prior report
had no failure at all, so one source that had already failed there switched
the rule off. An outage of another source then read as that source no longer
saying what it had said: Automatic could write a field two sources disagreed
on, and questions the owner had answered were asked again. The owner chose to
compare source by source: a source that answered before and cannot now leaves
its fields as they were.

The rule now reads as follows. A failure is a status in
`PROVIDER_RECOVERY_ELIGIBLE_STATUSES`, or `malformed` or `oversized`: an
unreadable answer is never evidence that a value is absent
([automation policy](../../product/automation-policy.md)). Provider recovery's
own set is unchanged. Any other status, such as a candidate or query limit, is
an answer. A
source that answered in the prior report, on at least one lane or, if it asked
none, by its status, fails anew when any of these holds:

- it asked no lanes and its status fails in the new report;
- one of its lanes fails in the new report, and that lane had not failed in
  the prior report. A lane is one query, and it is the same lane when its
  identity is the same;
- one of its lanes fails in the new report, and a record it matched in the
  prior report, or that the new report carried for it, is no longer matched
  there as
  [ADR-0111](0111-look-a-matched-record-up-before-letting-it-go.md) matches a
  record (an edition still listed does not count once its book is no longer
  admitted): a source with a failed lane is not asked for a record its search
  let go.

A source that asked lanes is compared lane by lane and never by its own
status, which is an aggregate: one lane that could not answer can outrank
another lane's `no_match`.

When any source fails anew, everything stays and the mark is a week on
(decision 3), as under the old rule. A source that the prior report did not
have, or that answered nothing there, supported no value there, and neither
did a lane that had already failed there unless a record goes unmatched as
above.
Their failure now changes nothing, and the other rules of decision 5 decide.

One case changes the other way: a failing source that the prior report did not
have used to keep everything, and no longer holds the other sources back. The
rule applies only to the searches decision 5 covers; an ordinary re-read is
unchanged. No schema, version or rebuild changes.

A source that keeps answering unreadably holds the book back at every weekly
search, as one that stays down does: the kept report and case stay until it
can be read again, or until a requested refresh or another fresh start
prepares the book again.

Validation. `tests/unit/test_unmatched_recording_research.py`: a failed search
where every source had answered, where the failing source had already failed,
and where the report did not have that source.
`tests/integration/test_scheduled_search_outage.py`: with two sources naming
two titles and Automatic on, a search in which one of them cannot answer, or
answers unreadably, writes nothing, keeps the case and is asked again a week
on, whether or not a third source had already failed; the owner's waiting
choice stays queued; a source that had already failed holds nothing back, so
two sources that now agree take the ordinary path; `_newly_failed` lane by
lane, over a source whose status is a failing aggregate, over a title lost
beside a failing lane by a source that matched no record, over a source that
had failed as a whole or was not in the report, and over a candidate limit.
`tests/unit/test_record_lookup.py`: through the Hardcover adapter, a carried
book no longer admitted beside an ISBN lane that is down at both searches, or
beside a search answered with a maintenance page, fails anew, though its
edition is still listed in the first.

## Amendment: any reading in which a source cannot answer keeps everything (#2713)

The #2357 rule covered only scheduled searches. Any other reading of a
finished book, such as an upgrade's or one after a library edit, asks a source
live when its request changed or nothing is held
([ADR-0101](0101-reuse-stored-provider-answers.md)). When a source that had
answered could not answer then, Automatic could write a field two sources
disagreed on, and an answered question was asked again. The owner chose to
keep the old report.

The #2357 failed-search rule now applies to every reading of the same file
under the same book link. When a source fails anew, the current report, its
case and its decisions stay, the new report is not stored, and the mark is a
week on. The other rules of decision 5 stay the scheduled search's alone. A
changed file or book link still prepares the book afresh.

This replaces the #2357 amendment's "an ordinary re-read is unchanged" and "or
until a requested refresh or another fresh start prepares the book again". The
hold ends at the first reading in which the source answers. Until then the
other sources' new answers, the owner's library edits and the reading after a
verified write wait, a week at a time. No package is published, so provider
recovery queues nothing, and a policy transition item waiting on the book fails
as stale ([ADR-0034](0034-atomic-policy-generation-cutover.md)). The owner's
waiting choice stays queued. No schema, version or rebuild changes.

Validation. `tests/integration/test_scheduled_search_outage.py`: each case of
a source that cannot answer, or answers unreadably, also as an ordinary
reading; an answered question that is not asked again; and a kept reading
compared with the report from before the outage at the next weekly search.

## Amendment: a reading that keeps everything stores no report (#2684)

2026-12-27 (#2684, accepted by the owner on 2026-12-27).

A reading that keeps the current report no longer stores its own. This covers
every reading that keeps the current report, including the weekly searches of
unmatched audiobooks (ADR-0089) and readings held back because a source was
down (#2713). Reports already stored are not removed.

The match-dropout measurement no longer sees a search that keeps the current
report, so its figures can read too high or too low from now on. Activity's
Book link row shows the title and author in the book's last stored report, not
those a later search read and did not store.

No decision or write needs these reports, and at four searches a book a year
they would add up to about 4 GB a year for 10,000 books. The measurement's
[page](../../operations/match-dropout-measurement.md) states its limit. The
publication writes the report, compares it, and undoes it in the same
transaction, so the report, its browse facts, its cover references and the
pointers it moved leave no trace. An audiobook's failed sources are still
recorded for provider recovery; an ebook's are not, as before. Covers fetched
for such a report are removed after the next start.

No schema, version or rebuild changes.

## Amendment: a search that ends a genres wait is kept (#2983)

2026-12-29 (#2983, accepted by the owner on 2026-12-29).

"Same proposals" has one exception. When a book's genres wait only because a
lookup failed, and a new search has no failed lookup, the new report is stored
and the book is prepared from it. For Tidy and add, a candidate limit counts as
an answer, as decision 5 already says.

Under Tidy and add, Automatic tidies a book no source gives a genre once every
lookup has answered (#1347). The proposals say nothing of that wait, so the
kept report named the old failure and the book waited for good. Each such search
stores one more report. Genres the owner pinned, answered or changed in
Audiobookshelf do not wait for a lookup, and a book without a review has no
genres to tidy, so those books keep the earlier report. No schema changes. The
decision policy becomes `deterministic-shadow-decision-policy-v45` and the
derived version 82, so an upgrade regenerates what is derived once.

Validation. `tests/integration/test_genre_wait_searches.py`: the book is
prepared again and its genres written once its lookup answers; it keeps
everything while a lookup still fails, under the other two genre choices, where
the owner holds the genres, on a book without a review, and at the next search after the wait has ended.
