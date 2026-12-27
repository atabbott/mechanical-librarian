# ADR-0114: Tell an outside monitor when work waits on the owner

- Status: accepted (2026-12-15, the owner's own answer)
- Date: 2026-12-15
- Owners: project maintainers
- Issues: #2208
- Amends: none
- Supersedes: none
- Superseded by: none
- Amended by: #2245 (writes that stopped; accepted 2026-12-16, the owner's own answer), #2688 (library scans that fail until the owner acts; accepted 2026-12-25, the owner's own answer), #2711 (writes that keep failing; accepted 2026-12-25, the owner's own answer), #2211 (cleanups tried again daily; accepted 2026-12-24, the owner's own answer), #2676 (a source that answers again ends its own wait; accepted 2026-12-27, the owner's own answer), #2852 (while a start checks the database; accepted 2026-12-27, the owner's own answer), [ADR-0120](0120-limit-what-the-reviewer-spends.md) (one more condition that is not counted; accepted 2026-12-27, the owner's own answer)

## Context

Mechanical Librarian is meant to run unattended after setup. When some of
that work stops until the owner acts, nothing outside the app shows it.
`/health/ready` answers `ready` whenever the server has started and is not
draining, so Docker, Portainer and an uptime monitor report the container
healthy while, for example, Audiobookshelf has refused the key and no
library is being scanned. Owner stops appear only in the signed-in status
and screens.

Since #2190, #2197, #2203 and #2207 most stops recover by themselves: an
Audiobookshelf outage is checked again on a backoff, a server error around a
write holds the field for a while and lifts, a book that failed is tried
again, and a source that keeps failing is retried daily. What still waits
for the owner is a short list, and every item on it is something only the
owner can fix: a refused key or certificate, a setting, a missing
permission, or the upgrade waiting page.

The signed-in status (`operational-status-v2`) does not say this either. It
shows every failed book as needing the owner, although most are now tried
again; it leaves out a refused Audiobookshelf connection, a source whose key
was refused, and a write permission Audiobookshelf took away; and it gives
an Automatic suspension the owner set the same label as one Automatic set
itself after it could not record a decision.

The observability page says the product "raises no external alerts", and
notifications sent from the product are planned after the first release
(scope.md). A health endpoint that a monitor reads is not a notification:
the product sends nothing.

## Decision

1. **One rule for "waits on the owner".** A condition counts when it stops
   some unattended work and nothing in the product will clear it without
   the owner. Today that is:
   - Audiobookshelf refused the connection's key, permission or certificate;
   - a book failed on a refused key or setting and waits for Scan now or
     Retry;
   - a metadata source whose key, permission or setting was refused, or
     whose lookups ended with books still waiting, waits for Retry now or,
     after a refused key or permission, for the source to answer another lookup
     (#2676, accepted by the owner on 2026-12-27);
   - Audiobookshelf's key no longer has permission to write a field the
     owner consented to;
   - Automatic suspended itself because it could not record a decision,
     and waits for Recover in Policy;
   - preparation stopped and needs a restart;
   - a write tried 12 times without success, or until its history had room
     for no more tries, a description whose formatting can't be written, or a
     cover whose write failed, waits for Try again in Activity or for the
     field to be chosen again (#2245);
   - a library's scan failed because the libraries together pass 10,000
     books, Audiobookshelf no longer has the library, or an answer was over
     the Audiobookshelf response limit (#2688);
   - the write worker's passes have failed for 30 minutes with nothing written on an error the worker does not expect, never an Audiobookshelf outage or retry, in practice a database or disk Mechanical Librarian can't use: the worker still tries every few seconds and the first pass that completes, or that applies or settles a write even if it then fails, clears it, but a fault that has lasted that long is treated as the owner's to fix. A pass that applies or settles a write before it fails starts the 30 minutes over from that failure. The report is held in memory, so a restart clears it and the 30 minutes start again if the fault is still there (#2711);
   - the upgrade waiting page, whatever its reason.

   Not counted: anything that retries by itself (outages, throttling,
   server errors, books and sources on a backoff, writes still being tried
   again); the owner's own choices
   (preparation, writes or Automatic paused, Automatic suspended by the
   owner, consent not given, fields held by the owner); and review work (books and fields waiting for
   the owner's decision, including a field asked again because its value
   changed). The signed-in status and the endpoint below use the same rule.
   Two conditions above are exceptions. A source that refused a key or
   permission counts, although it also clears by itself once the source
   answers another lookup (#2676). The write worker fault retries by itself,
   but once it has lasted 30 minutes with nothing written it counts until a
   pass completes or a write is applied or settled (#2711).

2. **`GET /health/owner`.** Credential-free, exempt from the origin check
   like `/health/live` and `/health/ready`, not in the API schema. It
   answers fixed words only:
   - `200 ok` when nothing waits on the owner;
   - `503 needs_owner` when something does;
   - while not ready, exactly what `/health/ready` answers (`503 draining`);
   - on the upgrade waiting page, `503 needs_owner`.

   It names no connection, library, book, field, count or reason. Setup
   mode does not serve it.

3. **Bounded cost.** The answer is computed in the background at most once
   a minute and the route returns the last answer, so requests never read
   the database. If a refresh fails, the last answer stands for five
   minutes and then becomes `needs_owner`.

4. **Container health unchanged.** The image's `HEALTHCHECK` and the Compose
   `healthcheck` keep reading `/health/ready`. A container that only needs
   the owner stays healthy, so a tool that restarts unhealthy containers
   does not restart it.

5. **Signed-in status.** `operational-status-v4`: incidents use the same
   rule; a failed book that will be tried again is `automatic_recovery`; a
   refused connection, a refused or ended source and a lost write
   permission are listed; the owner's suspension is `owner_suspension` and
   Automatic's own pause is `automatic_pause`; and
   `summary.needs_owner` is computed before the 64-incident limit, so a long
   list cannot hide an owner stop. Since #2245 a write being tried again is
   `automatic_recovery`/`write_retry`, a stopped one is
   `owner_action_required`/`write_stopped`, and the `service_incompatibility`
   kind is gone, since its cases are now tried again. Since #2711 the status is operational-status-v5: writes that keep failing are owner_action_required/write_failing with the runtime scope.

## Consequences

### Positive

- An uptime monitor (Uptime Kuma, a NAS alert, a dashboard) can alert the
  owner the moment unattended work stops for them, without a sign-in.
- The signed-in status stops calling retrying books owner work and lists
  the stops it missed.
- Requests to the endpoint cost no database read, however many arrive.

### Negative

- One more anonymous bit: anyone who can reach the port can learn that the
  service is waiting on its owner. Readiness already discloses whether it
  is serving or on the waiting page. No detail leaves.
- The answer can be up to a minute old, and a failed refresh can delay a
  change by five minutes.
- Docker and Portainer still show the container as healthy. The owner has
  to point a monitor at `/health/owner` to be told.

### Neutral or deferred

- Notifications the product sends itself stay after the first release.
- Setup mode, before the owner has claimed the volume.

## Alternatives considered

### Mark the container unhealthy while work waits on the owner

Portainer and `docker ps` would show it with no monitor to set up. But
autoheal tools common beside media servers restart unhealthy containers,
which fixes none of these stops and restarts the service every few minutes;
`depends_on: service_healthy` would hold other services back; and
"unhealthy" would no longer mean the service is not serving.

### Reuse `/health/ready` with a different word

A monitor that checks readiness would start alerting on owner stops without
being asked to, and the container check would have to tell the words apart.

### A signed-in or token-protected endpoint

Most monitors can send a header, but the token would be another secret to
create, store and rotate, to protect one bit that readiness already sits
beside.

### Count review work too

Books waiting for review are the normal state of a library, so the answer
would be `needs_owner` almost always and a monitor would be ignored.

## Validation

- `tests/unit/test_operations.py`: every counted cause answers
  `needs_owner`, every retrying, owner-chosen and review cause answers
  `ok`; an owner stop after 64 other incidents still counts; the refresh
  bound and the five-minute stale rule.
- `tests/unit/test_review_web_transport.py` and
  `tests/unit/test_upgrade_waiting_page.py`: the route's words and codes,
  origin exemption, security headers, and every waiting reason.
- An integration test on real stores: a book failed on a refused setting
  answers `needs_owner`, Scan now answers `ok`, and a book failed for a
  temporary reason answers `ok`.
- `tests/unit/test_continuous_write_loop_failures.py`, `tests/unit/test_operations.py` and `tests/integration/test_owner_health.py` (#2711): 30 minutes of unexpected pass failures with nothing written, a database another connection keeps locked included, answer `needs_owner` and set Activity's `writes_failing`; the first completed pass clears both, and so does a write that lands in a pass that then fails; a failure after a pass that wrote starts a new run; a lock that clears sooner, an expected failure and an Audiobookshelf outage stay quiet.

## Amendment: a refused source counts while a lookup waits (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "a metadata source whose key, permission or setting was refused,
or whose lookups ended with books still waiting, waits for Retry now or, after
a refused key or permission, for the source to answer another lookup" in
decision 1; its words from "or, after" on came later (#2676, accepted by
the owner on 2026-12-27). A refused source counts only while at least one of its
lookups waits on it, as the second half already says for lookups that ended.
With none waiting it does not make the monitor report `needs_owner`.

This has been so since the monitor was built (#2209, 2026-12-15). The record
changes because the rule above it counts a condition only when it stops some
unattended work, and a refused source with nothing waiting stops none. No
owner decision was found on record before 2026-12-24.

## Amendment note: decisions 1 and 5 edited in place for #2245 (2026-12-16)

This note records history and changes nothing. #2266 added stopped writes to
the reasons counted in decision 1 and "writes still being tried again" to those
not counted. In decision 5 it changed `operational-status-v3` to
`operational-status-v4` and added the sentence that begins "Since #2245". It
also removed the deferred item that said a write that stopped for good "is not
counted until what clears it is decided". The owner's acceptance of 2026-12-16
is on the "Amended by" line above and in #2266.

## Amendment note: decisions 1 and 5 edited in place for #2711 (2026-12-25)

This note records history and changes nothing. #2743 added writes that keep
failing to the reasons counted in decision 1, with the sentence that makes them
the one exception among work that is tried again. In decision 5 it added the
sentence that begins "Since #2711", which names `operational-status-v5`. The
owner's acceptance of 2026-12-25 is on the "Amended by" line above and in
#2711. A second review corrected the counting before merge: the 30 minutes
count only passes that failed with no write landing, a write that lands ends a
report, and a restart clears it.

## Amendment: cleanups tried again daily (#2211)

- Status: accepted (2026-12-24, the owner's own answer)

It adds one cause to what decision 5 says the signed-in status carries.
Decisions 1 to 4 stand as written.

1. **Tried again until it succeeds.** A cleanup removes a cover recovery
   file or a kept original. One that has failed three times is tried again
   once a day after each failed try, with no last try. A restart does not
   try it sooner. Before this, it was never tried again and nothing showed
   it.
2. **Listed in the signed-in status.** While it waits it is
   `automatic_recovery`/`cleanup_retry`: one runtime incident whose count is
   how many are waiting, up to 64. A kept original that a held restore point
   names is not removed until that restore point is deleted or lapses. If
   its removal has failed three times, it stays listed until then.
3. **Not counted.** It retries by itself, so ADR decision 1 already
   excludes it. `/health/owner` and `summary.needs_owner` do not count it. Activity
   does not show it.
4. **No version moves.** The status keeps its version (`operational-status-v4`
   when this was accepted): `cause` was already an open code, and no
   existing value changes meaning.

**Validation.** `tests/unit/test_operations.py`: `cleanup_retry` answers
`ok`. `tests/unit/test_field_effects.py` and
`tests/unit/test_cover_retention.py`: a cleanup out of attempts is not tried
before a day has passed, is tried once a day after it, and is counted in
the one incident while it waits.

## Amendment: while a start checks the database (#2852)

- Status: accepted (2026-12-27, the owner's own answer), as drafted.

This adds to decision 2, beside "while not ready, exactly what `/health/ready`
answers (`503 draining`)", for the page of
[ADR-0108](0108-ledger-and-derived-state.md)'s amendment for #2852.

While a start checks the database, both answer `503 checking`. Nothing waits on
the owner then.
