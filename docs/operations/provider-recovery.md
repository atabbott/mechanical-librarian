# Provider recovery

When a metadata provider lookup fails in a way that can clear by itself, such
as a rate limit or a temporary outage, the failure is recorded and the lookup
is retried automatically on the schedule below. A refused key or permission
stops a source's lookups until the source answers another lookup, or you fix
the cause and press **Retry now**. A configuration failure waits for
**Retry now**. Recovery never writes to Audiobookshelf.

The design is in
[ADR-0053](../architecture/decisions/0053-dormant-provider-recovery.md) and
[ADR-0054](../architecture/decisions/0054-scoped-provider-successors.md). The
store is described in
[SQLite topology](../architecture/sqlite-topology.md#provider-recovery-database).

## Retry schedule

A failure sets the next attempt, on the first report and on every retry:

| Failure | Next attempt |
| --- | --- |
| Burst throttling, identified from the provider's own response | After the provider's burst window |
| Daily quota exhausted | After the provider's daily reset |
| Other rate limiting, or rate-limit evidence that is missing, malformed or unknown | After a valid `Retry-After` of 1 second to 24 hours (a longer one waits 24 hours), otherwise 2, 4, 8, 16 and 24 hours, then once a day |
| Temporary failure | After a 503's valid `Retry-After` of more than 1 minute, up to 24 hours (a longer one waits 24 hours), otherwise 2, 4, 8, 16 and 24 hours, then once a day. A `Retry-After` of 1 minute or less is retried within the request itself, and if that fails the same schedule applies |
| Authentication or authorisation | When the source next answers a lookup, or on **Retry now**. After a check that did not end the refusal, no sooner than 24 hours after it |
| Configuration | Dormant until **Retry now** |

An ebook's refused lookup is checked once more, usually 2 hours later, before
it stops the source in that library. That check can come within 24 hours of
one for another library, and so can the check of a new book in a library whose
stopped lookups had all ended. A check already due in another library keeps its
time until the source next answers a lookup.

A wait the source asks for replaces the step it falls in, shorter or longer,
and the attempt that follows still uses one of the item's five tries.
`Retry-After` may be a number of seconds or a date; a date is rounded up to
the next whole second. A 503 counts only when it asks for more than a minute.
Google Books' burst and daily limits keep their own rows, whatever wait the
response names.

Each item has five tries. An item that has used them steps aside so the next
one is tried. While the source keeps failing, once none has a try left every
item that stepped aside gets five new tries and the source is retried once a
day, for as long as the failure lasts. Once the source answers, items that
stepped aside get one more try at once; an item that keeps failing while the
source answers others is given up. A source whose only item never succeeds
looks the same as an outage and is retried once a day. A scope shows as
exhausted when a lookup gets an answer that cannot be retried, when an item is
given up, or when it has no lookups left to retry. Burst, daily-quota and
pacing waits do not use up an attempt. A later burst or daily-quota response
can lengthen a wait that follows a temporary failure or other rate limiting,
but never shortens it. When the wait is itself only a burst or daily-quota
wait, the latest response replaces it, sooner or later, but never within the
24 hours after a refused check.

Provider specifics:

- **Google Books.** A burst response holds every Google lookup in the running
  process for 100 seconds, and a daily-limit response holds them until the
  next midnight Pacific time. Google names both as a rate limit; the limit in
  the response's details says which it is.
- **Hardcover.** A depleted burst bucket waits 60 seconds. A depleted daily
  bucket holds every Hardcover lookup until the next midnight UTC, the reset
  its response gives. Covers are still downloaded.
- **While a source is held**, later lookups record a rate limit for the
  remaining wait instead of sending a request, and Find this book says when
  the source can be asked again.
- **iTunes Search.** The store throttles with an empty 403 that clears within
  seconds. It is a rate limit, retried after a short backoff and, for an
  ebook, then on the rate-limit schedule above, never a refused key: iTunes
  sends none. An upgrade does not change an iTunes lookup that an earlier
  build made dormant on this 403. It wakes when iTunes next answers an ebook
  lookup, or on **Retry now**; from then on it is retried as a rate limit.
- **Pacing.** Each source has one pacer, shared by normal preparation,
  recovery and owner searches, set inside the source's published limit:
  - iTunes Search starts at most one search every 3 seconds, since Apple
    allows about 20 a minute
    ([Search API](https://performance-partners.apple.com/search-api)). Its
    covers come from Apple's image hosts and keep their own one-second clock.
  - Hardcover counts each top-level field of a request against 60 a minute
    with a burst of 10
    ([rate limits](https://github.com/hardcoverapp/hardcover-docs/blob/main/src/content/docs/api/Getting-Started.mdx#rate-limits)),
    so a request of n fields holds the next one for n seconds: 3 for an ISBN
    search, 2 for a title search or a linked book, 1 for an edition page. Its
    cover downloads keep their own one-second clock.
  - Open Library starts at most one request a second, its limit for
    unidentified clients (three for identified ones)
    ([API usage](https://openlibrary.org/developers/api)).
  - Google Books, Inventaire, Audible, Audnexus and AudioSilo start at most
    one request a second. None publishes a lower limit: Google sets quota per
    Cloud project, Inventaire states none, Audible's catalog API is
    undocumented, and the Audnexus and AudioSilo servers default to 100 a
    minute and 100 a second per client.

  The pacer and its holds are in memory: a restart loses them, and so does any
  settings save in the browser, Retry now included, so the next lookup asks
  the source again. A recorded wait survives a restart and an ordinary
  settings save; Retry now ends it for every outstanding lookup.

Header values themselves are never stored.

## Time limits

Each item has a 60-second provider window during preparation. Each provider
gets at most 20 seconds of it; a provider that runs out of its share records a
temporary failure. A recovery retry gives its single provider the whole 60
seconds.

A retry keeps the covers the report already had. Edition covers are fetched
only when an item is prepared.

## Retry now

After fixing a dormant cause (a key, a permission, a setting), press
**Retry now** in the popover of the status icon in the workspace header, which
lists every source and library with lookups waiting. Library opens that popover
from a short source cue. Settings shows a compact count of waits needing you
and routine retries, with account-attributable details in Metadata sources.
Its Retry now command appears only when a source needs you: nothing will retry
it unless you act, its key is missing or refused, or its lookups have waited
24 hours without recovering. Either place offers it only while some lookups
wait, since with none it has nothing to retry. Time spent waiting for a daily quota does not
count toward the 24 hours, and Retry now starts them again. Retry now raises
`provider_recovery_generation` by exactly one through an ordinary Settings
save:

- The request carries the generation you saw. A second press, another tab or a
  changed settings revision is refused with `provider_recovery_stale` or
  `settings_stale` and changes nothing.
- In file mode the command is refused with `settings_managed_by_file`. Raise
  `provider_recovery_generation` by one in `config.json` and restart instead
  ([configuration](../reference/configuration.md#provider-recovery-generation)).
- If the save fails, nothing changes. If the save commits but applying it
  fails, the service stops rather than run on old settings; restart it and the
  new generation takes effect.

Retry now requeues every outstanding lookup at once. A scope with none is
never left dormant: a dormant one waits to be checked again, one caught
mid-check ends as exhausted, and any other keeps its state. A lookup that
fails there later is still retried.

Only a live answer from the source also wakes a refused key or permission. No
environment variable, file watcher or configuration hash wakes anything. The
answer must have been asked for after the last known refusal, so a
[held answer](metadata-report.md#held-provider-answers) wakes nothing. It
wakes the source in every library on that connection. A woken scope that had
lookups waiting shows as recovered once none is waiting or failed: usually
because a retry succeeded, but also when every waiting lookup was out of date
and no provider was asked.

The same popover offers **Scan now**, and **Retry** after a scan that ended
with failures. Both start a new preparation cycle for a library, which tries
its works that could not finish at once. They do not change the recovery
schedule.

## What recovery does

A recovery worker runs inside the server. A scope is one connection, provider
and library. For each provider connection with scopes due it:

1. Claims one item as a canary for all of them and retries only the lanes that
   can be retried.
2. If the canary succeeds, retries the other due items of those scopes, each
   under its own lease. Shutdown stops between items; restart resumes without
   repeating a completed item.
3. Publishes each result as a new immutable report through the normal proposal,
   admission and review-package steps. The previous package stays visible
   until the new one replaces it. If ordinary preparation takes a step of that
   work first, recovery waits up to five minutes for it to finish; past that
   the retry is counted as failed, though preparation still finishes the item.
   If a rescan is still finding the library's items, or the service stops,
   before the steps run, the item is kept as it was and a later try (after
   restart, if the service stopped) finishes them without asking the provider
   again.

A failure shared by the whole provider creates no new report and does not
retry the other items; every scope that was due waits under the schedule
above, or goes dormant on a refused key or permission or a configuration
failure. A no-match is a successful result.

Before contacting a provider, the isolated EPUB or audio inspector rechecks the
book's files. If they have changed, recovery for that item is refused. Stale
packages, requests, deadlines and target changes close safely without
retrying other items.

Startup refuses a recovery store whose generation is newer than the
configuration, before changing anything. It then delivers queued enrolments; a
scope seen for the first time waits the two-hour temporary-failure delay rather
than calling the provider at once. A failed enrolment stays queued for a later
start and does not block others.

If the server cannot record a preparation's failure after a package switch,
preparation stops and asks for a service restart; see
[observability](observability.md#preparation-stopped). Restart keeps the
three-attempt preparation limit and does not repeat committed work.

In file mode you can also run one recovery claim by hand with
`mechanical-librarian provider-recovery`, giving the server's `--config`,
`--database`, `--catalogue` and `--artifacts` paths. It uses the same claims
and leases as the worker but, as a separate process, not the server's pacing
or holds. The command reads a complete `config.json`, so it does not run in
store mode; use Retry now there.

## Audiobooks and ebooks

Audiobook lookups use only Audible, Audnexus, AudioSilo, Hardcover, iTunes
Search and Open Library; ebook lookups use only Google Books, Hardcover,
Inventaire, iTunes Search and Open Library. Recovery and failure evidence cover
only the providers of the work's media kind, except iTunes Search on an
audiobook: it is asked once for a cover and never retried. A queued job for any
other provider closes as `stale` without a request.

## What is not retried

- A structural failure before a report is published is recorded as `unknown`.
  Recovery does not retry it; preparation tries the book again on its own
  schedule ([review case](review-case.md#preparation)). Fix the cause, then
  use **Scan now** to try it at once.
- Missing ISBNs, malformed evidence, too many candidates, insufficient input,
  a response over the size limit and a book that needs more lookups than one
  plan allows are final for that report.
- A lookup the adapter itself failed is recorded as `adapter_fault` and is not
  retried: it fails the same way each time. A provider that could not be
  reached is still retried.
- An ebook's iTunes Search lookup that returns more than five candidates is
  final; the adapter does not truncate or repeat the query. An audiobook's
  keeps the first five that match and is never retried, whatever it returned.
- A construction or dispatch error during a retry publishes nothing; only the
  provider's final `http_429` response can set the retry delay.

## What Activity shows

Activity’s Progress view shows each scope’s phase: waiting, checking, retrying items,
recovered, dormant (configuration or authentication) or exhausted, with scope
or item counts and the next eligible time. The next eligible time is when a
retry may start, not an estimate of when it will finish. The reason shown is
the latest failure for the current state; a later transition clears it.
Completed books stay available in Library while providers wait. Activity has no
retry control of its own.

Recovery state holds only connection, provider, scope, generation, phase,
attempt and timing data, plus the internal identifiers needed to resume. It
never stores credentials, provider responses, retry headers, query values or
file paths, and Activity, logs and API responses never show the internal
identifiers.

## Recovery history

Each recovery event is recorded with the job and health change it describes.
A settled item records `outcome`, `job_attempt`, `physical_requests` (at most
54) and `request_count_status` (`observed`, `partial` or `unknown`). A retry
never reuses a [held answer](metadata-report.md#held-provider-answers): it
asks live and replaces what is held, so every request it counts was sent. This history is neither a complete request log
nor a billing record. The matching
stderr lines are in [observability](observability.md#provider-logs).
