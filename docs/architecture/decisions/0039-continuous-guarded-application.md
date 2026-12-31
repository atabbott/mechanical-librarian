# ADR-0039: Continuous guarded application without target CAS

Status: Accepted

[ADR-0085](0085-owner-entered-values-withdrawal-and-reselection.md) amends manual holds:
admission carries a work's active hold to its successor case, and its
Amendment 1 has every owner answer but a withdrawal set a hold.
Issue #1370 amends consent across an owner's policy activation: see
[Consent across policy activation](#consent-across-policy-activation).
Issue #2184 amends consent across upgrades, and #2772 adds its item 5: see
[Consent across upgrades](#consent-across-upgrades).
Issue #2418 amends consent across a changed library: see
[Consent across a changed library](#consent-across-a-changed-library).
Issue #1402 amends recovery: a stranded claim returns unsent, and a plan a lost
connection staled is planned again within a bound. Issue #1415 extends that to
cover plans.
Issues #1599 and #1657 amend policy activation for waiting plans, and #1658
amends preparation. Issue #2566 reads back, rather than closes, such a plan
whose request may have reached Audiobookshelf: see item 4 of
[Consent across policy activation](#consent-across-policy-activation).
Issue #2812 reads back, rather than closes, a waiting plan whose consent ends
after its request may have reached Audiobookshelf: see
[Read-back across an upgrade](#read-back-across-an-upgrade).
Issue #2188 amends capability suspension: see
[Server errors around a write](#server-errors-around-a-write).
Issue #2200 amends reconciliation for a write kept across an upgrade: see
[Read-back across an upgrade](#read-back-across-an-upgrade).
Issue #2245 amends writes that stopped: see
[Writes that stopped](#writes-that-stopped).

[ADR-0108](0108-ledger-and-derived-state.md) (accepted 2026-11-26) amends what
a regeneration does to authority and waiting plans: see its [Effect on other
decisions](0108-ledger-and-derived-state.md#effect-on-other-decisions).

## Context

ADR-0037 and the Audiobookshelf canary proved the common guarded field-effect
kernel, but Audiobookshelf does not provide a supported value-and-version
compare-and-set operation. Continuous operation cannot depend on that service
capability arriving later. The product must retain useful automatic and human
application while making the remaining same-field race explicit and bounded.

## Decision

Compose the guarded Audiobookshelf adapter into the installed review runtime
only after an authenticated owner grants library-scoped consent for the currently
eligible subset of the existing 14 ebook destinations. Connection unavailability
blocks consent, while an insufficient permission or incompatible field excludes
only that destination; a library needs at least one eligible destination. Any new
destination, action kind, or authority scope requires fresh consent. Consent also binds the exact resolved
policy semantics and qualified automatic categories, so a semantic policy
change invalidates it before scheduling and again at claim. Consent is not
inferred from a decision, configuration, or an earlier canary, and a policy
activation only carries consent the owner already gave. Activity discloses every included and excluded destination before the
owner submits the exact subset. The command accepts only an identical fresh
probe result, and partially consented libraries remain available for later
incremental consent.

Use the normalized value of the exact destination as the target version. A
change to another Audiobookshelf item field therefore does not invalidate an
otherwise current plan. A change to the planned destination does. Immediately
before a claim, recheck durable decision authority, policy identity, consent,
dependencies, backup readiness, capability state, pause state, and that exact
field value. After the claim, issue exactly one destination-minimal request and
read the destination back through the existing ADR-0037 reconciliation path.
Audiobookshelf still has no CAS: another actor can change the same field between
our final read and the service accepting our request. The product states that
limitation and never blindly retries an ambiguous request.

Run human and qualified automatic decisions through the same field-effect
kernel. One instance-scoped mutation slot serializes every library and origin;
durable selection alternates away from the last library when another is ready.
Siblings remain independent. A manual decision supersedes only unclaimed
automatic authority for that field and records an explicit active manual hold.
Returning to automatic first requests a fresh exact-current scan and retains the
hold until that named scan completes successfully. The release compares the
durable hold token, so a later manual decision cannot be released by an older
scan; incomplete, failed, or interrupted scans leave automatic scheduling off.
A superseded unclaimed plan may
be planned again only after current authority, target, dependency, consent, and
capability checks; its complete event history remains intact. A policy
demotion or generation change prevents unclaimed automatic work from becoming
current, while already claimed work finishes to its durable checkpoint: a
request already sent reaches verification or reconciliation, and a claim that
sent nothing returns to `retryable` as `not_sent`, applied later only through
every guard and a fresh claim.

A plan staled only because its connection was unavailable, refused by a
connection-scoped capability observation or by a lost pre-read, is stale with
`connection` and releases its decision. While it waits, one of the library's
waiting plans is observed each pass. The connection counts as reached only
when `GET /api/me` succeeded for an active account that can reach the library
and `GET /api/items/{id}` returned a readable item or a definite refusal: a
`4xx` other than `408` or `429`, a 404 included. A transport failure or timeout
on either request, a rejected key, an inactive or unselected account, a `5xx`,
`408` or `429`, or an unreadable or oversized body keeps the plan waiting with
its bound untouched, since none of those answered for this book and the owner or
the service recovers them without losing the decision. Once reached, the lost
connection is cleared and the decision is planned again into the same plan, restored
to the state the stale interrupted with its attempt, claim token, and whole
history, and every guard runs again in order. A withdrawn permission or field
then stales through its own code. The third such re-plan of one decision is the
last: the next connection stale is `connection_exhausted`, so a missing item
stops waiting for its connection; it is then tried again as a stopped write,
and once its wait has passed it is its library's probe, so the lost connection
clears when the service answers (#2245). A decision that met the lost
connection before it had a plan waits the same way: its library's probe
alternates between its waiting plans and that decision's own item, and once the
connection is reached the decision is planned for the first time through every
guard, spending no re-plan attempt (#1423).
A retry whose earlier outcome was unknown is never sent again: when its
pre-read shows the desired value at the desired version it is `verified` with no
request. A cover plan waits the same way, keeping its consideration and
recovery copy with no cleanup until it is superseded or ends
`connection_exhausted` (#1415).

Withdrawn authority or consent supersedes a `retryable` plan or a
connection-stale plan waiting on it; neither sends anything. One whose consent
ends after its history reached `applying` is read back instead, as
[Read-back across an upgrade](#read-back-across-an-upgrade) says (#2812).
A superseded or abandoned plan whose history reached `applying` is never planned
afresh, since that would send an unknown outcome again. A superseded automatic
cover is planned again only once its recovery cleanup has completed, and the
scheduler starts over once that cleanup completes; the re-plan retires that
discharged cleanup with the terminal state it belonged to.

Pause and library consent revocation stop new claims. They do not interrupt a
claimed service request. Startup recovers only claimed, applying, verifying, or
reconciling work and its persisted actions and cleanup obligations; a claimed
plan it finds sent nothing and returns to `retryable` as `not_sent`, or as
`target_failure` when an earlier attempt's request may have landed, so the
retry's read can still record it as written (#2162). Backup
readiness means the exact-current SQLite store passes its consistency check and
is outside a transaction so the documented stopped-volume backup can be made;
it is not a claim that an external backup copy exists.

Add Activity as the only new permanent navigation destination. Its ordinary
history read makes no backup-readiness claim and does not select a permission
example. Opening the write-permission disclosure explicitly checks readiness
and presents bounded per-destination scope, representative before/after context,
safety constraints, and confirmation. The fresh consistency check and permission
snapshot must name the same database revision; drift is unavailable and requires
an explicit retry. A separate generation-owned query-only reader keeps this
check independent of history and root owner admission. Both readers drain before
their dependencies close. The response is a point-in-time disclosure, not perpetual
atomicity: confirmation and preclaim retain their fresh checks and authority.
Library, Attention,
Policy, and Detail retain their accepted hierarchy and language. Capability
failure removes only the affected field from actionable Library and Attention
projections while Detail retains its visible read-only evidence and explanation;
it does not create a queue console or dashboard. Denied observations are
persisted. A successful read-only observation clears only an older permission,
field-shape, or connection-availability suspension it can disprove; it never
clears `unexpected_effect_behavior` and preserves a later failure even when
serialized application work resumes after an observation.

### Consent across policy activation

Amended by #1370, because activating an edited policy silently withdrew every
library's write permission and the product then showed writes as calm.

1. An owner's policy activation carries each library's consent that is current
   for the outgoing resolved policy to the incoming one, inside the
   activation's own transaction and before its state changes. Connection,
   library, destination and action are identical, and the consent records the
   activation's transition and the consent it replaced as its basis. A replay,
   a no-op or a refused activation carries nothing. Entering Preview from
   automatic at the unbound first generation resolves every configured
   library, as activation does, and later generations reuse the stored
   resolutions, so a consented library holding no current work keeps its
   consent.
2. Consent is still never inferred from a decision, configuration, a canary or
   any other policy path. Only an owner's grant, a policy activation or an
   upgrade run creates it. A carry never widens it, except that an upgrade run
   adds each destination its build adds, for a library that held consent
   before the run.
3. Revoking consent, or a library the active policy does not resolve, still
   lapses it. Activity and Library state the lapse with its reason, and
   Activity never reads as calm while no library holds consent.
4. Ready plans are not rewritten. A plan made under the replaced consent goes
   stale at its claim, and current work is planned under the carried consent.
   A plan waiting for its connection whose case the activation retires for
   good, because the policy changed, is superseded in the activation's
   transaction with `authority_superseded`, with a cover's cleanup; so is one
   waiting on a field automatic decision when leaving Automatic reactivates the
   unchanged policy, since an earlier generation's decision never authorizes
   again (#1599). A later activation closes the same way, whatever its origin,
   a plan still waiting on a case an earlier activation retired and preparation
   never readmitted, since that case can return only as a new episode (#1657).
   Preparation closes the same way, in the transaction that admits or retires
   a work, every plan of that work still waiting on a case other than its
   current one, since such a case can return only as a new episode (#1658).
   A plan among these whose history reached `applying`, so that its request
   may have reached Audiobookshelf, is not closed unread: in the same
   transaction it moves to `reconciling` (`restart_readback`) with its read
   pending and its authority withdrawn, and is reconciled as
   [Read-back across an upgrade](#read-back-across-an-upgrade) says. It is
   never sent again, and no other plan writes the field until that read
   settles (#2566).
   A waiting plan whose case returns as itself keeps waiting and is planned
   again into the same plan.

### Consent across upgrades

Accepted by the owner on 2026-12-14 (#2184): no upgrade lapses write consent.

1. Every upgrade run carries each library's consent that was current before
   it to the new build's envelope, in the run's own transaction, as an
   activation does. The consent records the run's epoch and the consent it
   replaced. At an unbound generation 1, whose resolution is this build's
   code, every consent current for a resolved library carries.
2. A destination the new build adds is granted to each library that held
   consent before the run, under the same connection. Its first write still
   needs a capability observation at plan and at claim, and a refusal
   suspends it.
3. A consent that had lapsed before the run is not carried, and a library
   that held none gets none.
4. Each ledger format records its destination set and envelope schema, and
   the ledger pin covers them, so a build that changes either ships a
   migration and therefore a run.
5. A consent names one action, `apply_field`. It covers setting a field and
   the owner clearing one ([ADR-0105](0105-going-back-after-a-write.md)). A
   build that adds another kind of write to a destination, such as emptying
   a field without the owner's own answer, asks the owner for consent to
   that kind before its first write. An upgrade run never grants it, unlike
   a destination the build adds (point 2). Writes already consented to go on
   meanwhile. Accepted by the owner on 2026-12-25 (#2772).

This replaces, for later builds, the lapse ADR-0071 describes when a
destination is added.

### Consent across a changed library

Amended by #2418, because a consent followed a configured library to
whichever Audiobookshelf library ID Settings later named for it.

1. The authority scope a consent is given for includes the Audiobookshelf
   library ID the library names when the consent is granted.
2. While Settings or the configuration file names another library ID for
   that library, on the same server or another, the consent reads as lapsed
   with reason `library_changed`. Activity states the lapse and its reason,
   and the applier neither plans nor claims under the consent.
3. The endpoint is not part of the scope. The owner's answers and pins also
   follow the library's items to a new address, and Audiobookshelf library
   IDs are unique per library, so a new address for the same library ID
   keeps the consent.
4. An owner's grant binds the consent to the library ID named then and
   retires the consent it replaces. Plans waiting under the retired consent
   are superseded as under any replaced consent.
5. Naming the original library ID again before a new grant makes the
   earlier consent current again, since nothing was withdrawn.
6. A consent kept from a build before this one has no binding. When the
   process starts, the Settings it starts with, never a Settings change's
   candidate, bind each such consent to the library ID they name, for
   every configured library that holds a current consent. A current
   consent for a library those Settings do not name is bound to no
   library: nothing records the library it was given for, so it reads as
   lapsed whichever library ID Settings later name for that library, even
   the original one, until the owner grants again. A claim still binds an
   unbound consent as a backstop, but it never replaces a binding,
   including a binding to no library; only a grant does. Binding only at
   the next claim
   would let a library with nothing to write keep its permission after
   Settings point it at another library. One case remains: a
   configuration file edited while the product is stopped across the
   upgrade binds the edited ID, since nothing records the earlier one.
7. The binding is per connection and library, not per consent, so a policy
   activation and an upgrade carry keep it.

### Server errors around a write

Amended by #2188, because one `5xx` answer around a write, often a reverse
proxy's 502 while Audiobookshelf restarts, recorded
`unexpected_effect_behavior` for that field on the whole connection, and
nothing lifted it.

1. A `5xx`, `408` or `429` answer to the read before a write, the cover read,
   the write itself or its read-back is a lost connection, as a timeout or
   dropped connection already is (#1382). It records the connection-scoped
   `connection_unavailable` suspension, never a field one, and is waited out
   as above. A write that may have reached the service is still reconciled by
   reading the destination back and is never sent again blind.
2. A `413` answer to the write refuses that one request as too large. It
   records no suspension: the read-back decides the change, which takes its
   own bounded retries and then stops as not written, while the field's other
   changes, smaller covers among them, carry on.
3. Any other unexpected answer still records `unexpected_effect_behavior` for
   that field on that connection, but as a hold that lifts, not for good. The
   first lasts an hour from the last such answer; each later one on the same
   field lasts twice as long as the one before, up to a day, and the field is
   then tried once a day for as long as the answers continue. A verified write
   to the field starts its next hold at an hour again. The field's step is
   ledger state (`field_effect_hold_steps`, ledger migration), kept across
   the hold's lift and across restarts and upgrades. A write verified while a
   hold still runs leaves that hold its recorded length.
4. While a hold lasts, the field's ready plans wait unclaimed, as a plan
   deferred for its posture does (#1568), and its pending decisions are not
   planned. A plan whose read before the write meets the answer sent nothing,
   so it waits the same way instead of becoming stale. A read-only
   observation still never clears a hold.
5. When a hold's time has passed, the scheduler lifts it and starts the
   schedule over, so the field's waiting plans meet every guard again and its
   pending decisions are planned. Each change keeps its three tries, counted
   at the claim as before this amendment, so a try whose last read before the
   write fails still counts; the hold only spaces them out, and only one
   change is tried per lift while the answers continue. Once a change has
   stopped, each later round allows one send (#2245).
6. A hold recorded before this amendment reads as the first step and lifts an
   hour after its last answer, on the first pass after the upgrade. A plan
   that a hold had already made stale before this amendment stays stale.
7. Activity says the field waits before trying again.

### Read-back across an upgrade

A write kept for read-back across an upgrade (ADR-0108, #2200) is reconciled
with its authority withdrawn. Its read alone decides it: `verified`, not
written (`not_applied`), or a third value. A lost connection keeps it waiting
for its connection with no attempt limit and nothing recorded, and
withdrawing authority or consent never closes it unread. It is never sent
again.

A waiting plan whose history reached `applying` is kept for the same
read-back, in the same transaction, when its consent is revoked or replaced by
a grant (#2812). One whose request was still on its way then, or whose consent
a carry replaced, is read the same way at its next try. Only the read happens
without consent. Unlike a plan of item 4 of
[Consent across policy activation](#consent-across-policy-activation), its
decision keeps its authority: a write the read finds not written ends `stale`
with `consent`, and one whose read fails for another reason than a lost
connection ends `stale` with `restart_readback`. After either, a new consent
plans the decision again as a new plan, which reads before it writes.

### Writes that stopped

Amended by #2245, because a write that stopped after its tries kept its
decision and nothing planned it again, so the field was never written and
nothing said so.

1. A write that stops after its last try, after three faults from the
   service, on a failed backup check, on a refused permission or field, after
   its third re-plan for a lost connection, or on an authority check while its
   decision is still current and its case is still the work's current case, is
   tried again. A cover is not: one whose write failed waits to be chosen
   again.
2. It is tried again on the curve of
   [Server errors around a write](#server-errors-around-a-write): an hour after
   it stopped, twice as long after each further stop, up to a day, then once a
   day. Each round allows one send and every guard runs again at the claim.
3. While the owner's own pause or suspension holds, a permission waits to be
   restored, or the work has not been read with its current book link, the
   write spends no rounds. Once the permission is restored, its stopped
   writes are tried on the next pass.
4. After 12 rounds the write stops trying and waits for the owner. Activity
   offers Try again, which sends it once more; choosing the field again also
   plans it. A round or a Try again runs only while the plan's history has
   room for one more round's events within the 100 that Activity reads;
   after that the write waits for the field to be chosen again.
5. A description whose formatting cannot be written is not tried again,
   because the same check refuses it each time. It waits for the owner at
   once.
6. This replaces "terminal" for `connection_exhausted` above: the missing item
   still stops waiting for its connection, but is tried on this curve. A
   removed item retires its case, and the try then stops on its authority.
   A change still has its three tries before its first stop.
7. A write stopped before this amendment is not tried again: the upgrade that
   brings it regenerates derived state, which withdraws the old write's
   authority, and the new build plans the field from its own decisions.
8. A write that stopped because consent was withdrawn releases its decision,
   as a lost connection's does, so granting consent again plans it under the
   new consent, as [Consent across policy activation](#consent-across-policy-activation)
   already describes.
9. A change that ended before it was sent, because the value in Audiobookshelf,
   a value it depends on or its own authority had changed, releases its decision
   when the work returns to the same case (#2944). The change is then planned
   again and meets every guard again. This never applies to a write that was
   sent or may have been sent, to one the owner refused or replaced, or to a
   cover.

## Consequences

The installed product can continuously apply current human and qualified
automatic decisions to explicitly consented disposable or operator-selected
Audiobookshelf libraries. Normal media mounts remain read-only; embedded-file
writes, rollback/Undo, destructive operations, bulk approval, and production
qualification remain out of scope. Cover upload continues to use the immutable
artifact and private recovery seams.

The remaining target race is intentionally visible and covered by qualification.
Useful field-local progress is an owned product capability and has no upstream
CAS prerequisite, but the product does not claim cross-system atomicity. All 14 destinations, both
origins, multiple libraries, restart, drift, pause, revocation, manual hold, and
capability suspension must qualify through the exact installed artifact and
supported service versions. Deterministic fake-service qualification owns the
exhaustive ambiguity, bounded-retry, policy-demotion, and scheduling-fairness
proof that cannot be induced safely or repeatably through the service.

The database remains pre-release exact-current under ADR-0013. No migration,
release, deployment, tag, package publication, or production-service authority
is created by this decision.

## Amendment: there is no `verifying` state (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This corrects "Startup recovers only claimed, applying, verifying, or
reconciling work". No plan has ever had a `verifying` state. Startup recovers
`claimed`, `applying` and `reconciling` plans, and their persisted actions and
cleanup obligations.

A plan is in one of nine states: `planned`, `claimed`, `applying`,
`reconciling`, `retryable`, `verified`, `stale`, `superseded` or `abandoned`.
The record changes because the word was a mistake and adding the state would
serve nothing. No owner decision was found on record before 2026-12-24.

## Amendment: a full database check answers for 15 minutes (2026-12-25)

- Status: accepted (accepted by the owner on 2026-12-25)

This amends "Backup readiness means the exact-current SQLite store passes its
consistency check" and, for the preclaim only, "confirmation and preclaim
retain their fresh checks" (#2654). Confirmation and the permission disclosure
still run the full check each time.

A write needs a full check that passed, started less than 15 minutes ago, and
since which the database file shows only the server's own saves. When that
cannot be shown, the write runs the full check first. So it runs before the
first write after a start, after a change by another program that the server
can see, and after a save the server did not follow. Both runs of the guards
still ask for backup readiness, in the same place as before. The second takes
the first's answer, so a write runs the full check at most once unless the file
is touched in between or those 15 minutes end in between.

The server knows the file by its change counter, device, inode, size and
modification time. Each save it follows moves the expected state on to the file
as it is when the save ends. Any other difference in these facts costs one full
check.

The check reads the whole database, and ran twice before each write: about 2.5
seconds at 1.75 GB. The owner chose "When touched, or every 15 min". The card
said: "Writes go out without delay; a silently failing disk could go unnoticed
for 15 minutes." and "A file changed by another program still stops the very
next write." So damage that leaves no trace on the file can go unnoticed for
up to 15 minutes. Before, the next write found it.

The card's last sentence does not hold for every change. A change that another
program makes through SQLite is always seen. Bytes that another program writes
into the file in any other way can show by their new time stamp alone. They are
not seen when:

- it writes them while the server is saving something that changes the
  database: their new time stamp is taken as the save's;
- it writes them straight after a save, within the same step of a file clock
  that moves in steps of milliseconds (Linux before 6.13): they get the same
  time stamp;
- it writes them through a memory map onto a page already marked changed: they
  get no new time stamp; or
- it puts the old time stamp back.

Until the next full check, writes can then go out on a damaged database. That
check finds the damage, at most 15 minutes later: no write goes out on a check
that is 15 minutes old. The owner accepted this wording on 2026-12-26.
