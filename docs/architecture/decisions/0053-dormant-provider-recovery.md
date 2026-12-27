# ADR-0053: Dormant provider recovery eligibility

- Status: accepted
- Date: 2026-08-14
- Owners: project maintainers
- Supersedes: none
- Superseded by: none

## Context

Provider failures must not repeatedly contact a failing provider or leak a
credential/configuration condition into Activity. F24 authorizes one durable,
provider- and configuration-scoped canary before bounded sibling fanout.

## Decision

Persist a closed provider-connection, adapter, and scope recovery state. A
transient or rate-limited failure waits for a bounded delay; authentication,
authorization, and configuration failures are dormant until the operator
increments `provider_recovery_generation` in `config-v6` and restarts. The
store atomically leases one due provider cohort for five minutes. Exact job and
canary ownership is renewed from a fresh clock between target preflight, the bounded
60-second provider call, publication, and each proposal, admission, and
projection stage; no individual credential-bearing or local transaction stage
may silently consume the next stage's lease. The existing preparation supervisor is its
only wake, clock, drain, and shutdown owner; it has no independent queue or
endpoint. A successful canary may process remaining durable members in that
finite provider cohort once. Canary success first commits an explicit durable
fanout phase;
each sibling then receives its own lease, so restart can continue partial fanout
without extending the provider lease or repeating the canary. A shared failure
requeues the canary, publishes no successor, has zero fanout,
and takes Retry-After when supplied before bounded backoff. Target and package
drift close safely without a provider call.
Staleness retires only the affected member; another exact-current member may
become the canary. If package cutover commits before fanout authorization, the
persisted predecessor-to-successor lineage recognizes that completed canary on
restart and authorizes fanout without another provider request.

Health rows are exact-current and events are append-only. Existing state must
match this exact schema; there are no migrations or imports.

Startup first performs a read-only compatibility check that rejects a persisted
generation newer than configuration before either database changes or outbox
delivery. It then drains committed package-cutover outbox rows into durable exact
jobs and advances
every older row. A delivered job at the configured generation is the durable
provenance that authorizes an authentication or authorization wake; without it
the row remains dormant. Checking
can only transition through strict lease completion. Terminal health
observations are atomic and idempotent: checking, fanout, and dormant take precedence,
and a dormant observation replaces waiting once without rescheduling repeated
transient or rate-limited observations.

The recovery database is created atomically only when its named objects are
absent; unrelated SQLite objects are preserved, while partial or mismatched
recovery objects fail closed. Its one shared connection serializes every query
and transaction across worker threads and closes after the supervisor drains.

## Amendment: quota-aware recovery pacing (2026-08-27)

The application now owns one closed recovery classifier used by both initial
report qualification and retry successors. Google Books accepts only its exact
closed API reason vocabulary; Hardcover accepts only its exact current
`RateLimit` response grammar or exact legacy remaining/reset pair.
Exact burst evidence produces a bounded short wait. Exact daily exhaustion
waits until the provider's documented reset boundary: Pacific midnight for
Google Books and UTC midnight for Hardcover. Missing, malformed,
contradictory, or unknown evidence remains generic rate limiting and cannot
claim either distinction.

Google Books, Hardcover, and Open Library each receive one shared one-second
request-start pacer across foreground and recovery work inside a composed run.
A burst- or daily-quota-deferred failure neither increments recovery health nor
spends a job execution attempt. This amendment changes no recovery-database
shape. The two new persisted report diagnostics are governed by ADR-0017 and
require the `metadata-report-v29` clean rebuild under ADR-0013.

## Amendment: decided-field quota dispatch (2026-09-01)

Once exact-current recovery work exists after provider quota pressure, its
durable job records the closed, application-classified dispatch reason:
missing independent corroboration, zero provider evidence, settleable
disagreement, then blanket scan. Claims order those classes and retain the
former `member_id` tie-break. The persisted reason is the recovery request's
accounting diagnostic and is exposed through the existing bounded Activity
recovery projection; it carries no provider payload or query text.

For each `(connection, adapter, generation)`, one canonical health owner
atomically freezes a finite cohort from every currently due, eligible and
unblocked scope. Claims use strict `(dispatch reason rank, member_id, scope)`
order inside that provider-wide cohort. Jobs registered or changed later are
unstamped and cannot enter it, including a newly due higher-ranked job; they
remain reachable in the next cohort, so arrivals cannot starve already frozen
blanket work. Unchanged registration preserves its ordinal. Per-scope health
continues to own eligibility, backoff and Activity outcomes, while only the
canonical owner carries the cohort lease and cutoff. This bounded ownership
makes restart and competing-worker claims deterministic without adding a queue
or scheduler. The recovery-store schema is exact-current under ADR-0013:
existing pre-release recovery state requires a clean rebuild, with no migration
or repair.

## Consequences

### Positive

- A restart and competing manual/background workers cannot duplicate canary or
  sibling egress.
- Operators have one explicit, documented recovery wake mechanism.

### Negative

- A claimed canary is bounded to one exact-current finite provider cohort.

### Neutral or deferred

- Activity exposes aggregate recovery state and closed dispatch-reason names;
  there is no owner retry control, bulk recovery, or target metadata write.

## Validation

Unit tests cover bounded delays, dormancy, all-state generation reconciliation,
idempotent observation, strict lease completion, restart, stale leases, and
schema corruption.

## Amendment: shared Google burst admission (#1082)

The composed Google request pacer retains an observed burst deadline under its
existing admission lock. Exact burst responses may extend the deadline; suppressed
requests cannot renew it. HTTP runs outside the lock and previously admitted work
may complete. Initial ebook, terminal audiobook and successor recovery read the
remaining wait through a trusted same-process callback. Only exact burst evidence
or wholly undispatched inherited Google rate-limited work may use that reading;
actual generic or conflicting rate limits keep existing precedence. Known expired
state uses the existing minimum delay; unknown state remains distinct.

The hold is process-local. Existing committed recovery records retain restart
eligibility; no new persistence or coordination contract is added. The callback
is not part of configuration identity. iTunes overflow remains terminal because
its narrowing flag leaves the request term identical; widening or truncating its
candidate bound would change the evidence contract and is not adopted.

Audible later widens its fetched search page, not its retained bound (#1256):
an audiobook search with a composed runtime reads one 25-product page and
narrows it by the loose runtime band before the unchanged five-candidate bound
applies. ADR-0064 records that evidence contract. iTunes is unchanged.

## Amendment: Owner Retry now (2026-10)

The operator generation stays the only wake. An owner may now raise it from the
browser: `POST /api/v1/provider-recovery/retry` carries the generation the owner
saw and composes the ordinary owner Settings write with exactly that generation
plus one, the same revision check and no secret write. A mismatched generation
is refused as `provider_recovery_stale` and a file-managed deployment as
`settings_managed_by_file`, so two presses raise it once and the file stays the
authority where it is one. No queue, wake, pacing, budget or egress path is
added, and Activity keeps no retry control.

The runtime rebuild that a saved generation triggers used to drain the outbox
and reconcile the recovery store while preparing the successor, before the
settings commit. A commit that then failed left the store's generation ahead of
the configuration, and the next start refused it. Under store authority that
cutover is now deferred until the commit succeeds. A cutover that fails after
the commit fails the service closed: it answers unavailable and requests a
shutdown rather than resuming the predecessor on superseded settings, and the
restart delivers the committed generation.
File-authority startup keeps reconciling inline, because it commits nothing.

The Library and Settings notice reads one bounded, read-only projection of
unrecovered health: per library and adapter, the state, latest reason, deferred
job count, next eligible time and a closed remedy. It names no provider
instance, credential, request or work.

## Amendment: slow retry after spent attempts (#2206)

Status: accepted (accepted by the owner on 2026-12-15) (#2206)

A temporary failure no longer leaves a scope with no automatic retry. Each job
keeps its five execution attempts, and a job that has spent them is still no
longer claimed, so a member whose own lookup keeps failing cannot hold the
scope's canary and the next member is checked instead. When a scope would
otherwise end `exhausted` while members stopped only because their attempts
were spent, it looks at whether its source is still failing. Once its recovery
attempt has reached its last backoff step, so that the provider has kept
failing, those members are queued again with no attempts used and the scope
keeps its wait, or waits 24 hours if it has none; retries therefore continue
once a day for as long as the source keeps failing, one canary at a time, with
no change to pacing, quotas or the egress of a check. After a check in which
the provider answered, they are queued with one attempt left and are due at
once, and the recovery attempt restarts; a member that then fails again while
its source answers others is ended, as before. A scope whose only member never
succeeds cannot be told apart from an outage and is retried daily. A check
whose lookups all went stale got no answer, so it is judged by the rule for a
failed check. Members spent by lost leases do not raise the recovery attempt,
so a member that keeps losing its lease is ended unless the recovery attempt is
already at its last backoff step.

A job ended by a non-retryable answer stays failed. A scope still ends
`exhausted` when a lookup gets an answer that cannot be retried, when a member
is ended as above, or when it has no lookups left to retry. Attempts are not
recorded per outcome, so a job whose fifth attempt drew a non-retryable answer
at the last backoff step is queued again once and ends failed on its next such
answer. Dormant authentication, authorization and configuration failures, burst
and daily-quota waits, and Retry now are unchanged.

The same rule applies to scopes settled this way when the build starts: the
recovery cycle requeues the spent members of a scope exhausted at its last
backoff step, which then waits 24 hours, and gives members spent before a scope
recovered one attempt at once. The recovery-store schema is unchanged, so no
rebuild or migration follows.

## Amendment: pacing within published limits (#2300)

Each source's shared request-start pacer is set inside that source's published
limit, and a request the source counts as several costs that many intervals.
Hardcover counts each top-level field of a request against its 60 a minute, so
its one-second pacer holds the next start for one second per field of the
request just started: three for the ISBN document, two for the title and
linked-book documents, one for an edition page. An owner search reserves its
document's whole price in its one wait.
Hardcover covers keep their own one-second clock. Google Books and Open Library
keep one request a second. The pacer stays in memory, so no store, report or
derived version moves and no rebuild follows.

## Amendment: Retry now reopens a source with nothing left to retry (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "A delivered job at the configured generation is the durable
provenance that authorizes an authentication or authorization wake; without it
the row remains dormant". When the operator generation is raised, by Retry now
or in the configuration, a dormant scope with no outstanding job becomes
`waiting`, due at once. If it still has no job when it is checked, it ends
`exhausted`. In either state a lookup that joins later is claimed and retried.
Until the generation is raised, a dormant scope with no outstanding job stays
dormant.

A scope with no outstanding job in another state is not parked as dormant
either. A `waiting`, `exhausted` or `recovered` one keeps its state, and a
`checking` or `fanout` one, whose lease is dropped, ends `exhausted`.

This has been so since #1532 (2026-10-31). The record changes because the old
rule left a later rate limit on such a source unretried, which was the defect
in issue #1375. No owner decision was found on record before 2026-12-24.

## Amendment: a spent daily quota holds its source (#2652, #2662)

Status: accepted (accepted by the owner on 2026-12-25) (#2652)

When Google Books or Hardcover answers that its daily quota is spent, nothing
looks that source up until the quota renews: not preparation, recovery or an
owner's search. Google Books waits until midnight Pacific, and Hardcover for
the time its answer gives, at most 24 hours. Answers already stored are still
used, and Hardcover covers are still downloaded.

A lookup that the hold stops is recorded as rate limited and waits for the
rest of the hold, which uses no attempt, unless the source had answered it
with another rate limit. An owner's search is refused at once, with the time
the source can be asked again.

One hold covers every connection to the source. It is kept in memory only, so
a restart, a saved settings change or Retry now ends it.

Two more answers count as a spent day: a Google Books burst reason when every
limit in its error details has the unit `1/d/{project}`, and a Hardcover
`RateLimit` header with the `daily` entry alone and nothing remaining. A
shorter `Retry-After` still holds no preparation lookup.

## Amendment: a refused source wakes when it answers (#2676)

Status: accepted (accepted by the owner on 2026-12-27) (#2676)

This amends "authentication, authorization, and configuration failures are
dormant until the operator increments `provider_recovery_generation`" and "The
operator generation stays the only wake." The rule becomes:

A source stopped by a refused key or permission also wakes when it answers a
live request asked after its last known refusal. Every library stopped on that
connection is then checked, at once or, if its last check did not end the
refusal, 24 hours after that check. A wrong setting still waits for Retry now.

A held answer proves nothing. The 24 hours run from the connection's newest
such check, and a library already waiting for an earlier time moves to it at
the source's next answer. A library not yet known to be refused, or whose
stopped lookups had all ended when a new book came, keeps its own first check,
which can come inside those 24 hours.

It also amends "Until the generation is raised, a dormant scope with no
outstanding job stays dormant", which becomes: until the generation is raised
or its source answers, a dormant scope with no outstanding job stays dormant.

The scope moves to `waiting` with its attempt restarted, so an incident for the
source ends at the wake and returns if the check is refused. An audiobook's
refusal while its scope is already dormant is remembered in memory only, so a
restart loses it; an ebook's is not remembered, because recovery learns of it
at the scope's first check. An answer older than such a refusal can then wake
the source: that costs one check, and the incident is gone until that check, up
to 24 hours later. Jobs keep their five attempts, and no store or schema
changes.
