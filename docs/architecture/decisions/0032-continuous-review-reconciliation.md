# ADR-0032: Activate bounded continuous review reconciliation

- Status: accepted
- Date: 2026-08-07
- Owners: project maintainers
- Supersedes: the polling deferral and complete-baseline catalogue publication boundary in ADR-0031

## Context

ADR-0031 delivered an owner-requested persisted preparation pipeline. F17a must
make that same decision-only pipeline the supported container's quiet background
reconciliation path without introducing a generic scheduler or write authority.

## Decision

`review-serve` requests every configured library on first startup and again at
one global bounded interval measured from its last terminal success. Duplicate
automatic and owner requests coalesce in the existing per-library scan record.
Credential and configuration failures remain terminal until the operator
corrects the configuration and explicitly retries validation. Transient
provider unavailability resets work to extraction and recovers automatically
behind the durable shared circuit deadline. A separate persisted recovery count
bounds that automatic cycle to three attempts before the failure becomes
terminal and actionable.

One durable singleton control record owns pause state, fair-claim sequence, and
the bounded shared provider circuit deadline. Pause prevents new scan admission
but does not cancel persisted work. Two fixed lanes remain the global in-flight
limit. Claims prefer a different library, age backlog work, and reserve every
fourth claim for recently changed work. Provider adapters retain their bounded
`Retry-After` handling and shared dispatch pacers. Only transient aggregate or
lane failures open the circuit. It persists the greater of its bounded
exponential delay and a provider-supplied `Retry-After`, including one returned
on the final provider-local attempt. Terminal technical failures do not delay
unrelated work, and success from another in-flight work cannot shorten an
unexpired deadline.
Work reuse is bound to a canonical fingerprint of the material Audiobookshelf
review inputs. Stable media revisions keep volatile service activity timestamps
out of that identity; an absent material revision or an independently
unversioned cover conservatively falls back to the item timestamp. The clean
catalogue schema advances to `catalogue-v2` to retain that fingerprint.
The absent or configuration-stale catalogue baseline is published progressively
per successfully observed library, replacing ADR-0031's all-library initial
publication boundary so one unavailable connection cannot block healthy ones.

The authenticated shell exposes one compact activity control only while work is
active or operational action is needed. Its popover contains bounded counts and
pause, resume, and eligible retry controls. It never exposes raw jobs, rates,
provider payloads, secrets, paths, or metadata values.

## Consequences

The supported container now performs report-only reconciliation unattended and
survives restart with the same bounded scheduling state. Configuration gains
only `review.library_polling_interval_seconds`; concurrency and provider tuning
remain maintainer-owned. The path still cannot decide fields, construct an apply
plan, mutate a target or media file, delete data, release, tag, or deploy.

## Validation

Unit, browser, scale, clean-schema, architecture, generated-contract, and exact
installed-`review-serve` checks cover startup, interval resumption, coalescing,
pause/resume, retry eligibility, material-source drift, fair bounded claims,
circuit recovery, compact activity, keyboard focus, responsive layout, and zero
target/media writes. The installed-artifact integration processes 1,000 works
across three libraries, admits a newly discovered work during backlog, invokes
the installed `review-serve` console, interrupts and restarts automatic
discovery, authenticates to its final exact progress projection, distinguishes
transient recovery from credential correction, stays below the bounded memory
ceiling, and writes no target or media file.

## Amendment: works keep the order they were found in (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This amends "Claims prefer a different library, age backlog work, and reserve
every fourth claim for recently changed work". Only the first part still
holds. The limit of two actions at once is unchanged.

Today a queued scan is claimed before any work. Then the next library by name
after the last one served is taken, among those with work ready to claim,
going back to the first at the end. Within that library the ready work with
the lowest position is claimed. A scan gives a work its position when it
queues it, and the work keeps it from stage to stage. Neither the time a work
has waited nor a recent change moves it forward.

This has been so since #840 (2026-08-23). The record changes because issue
#826 found that ordering by the time of the last stage held back the first
finished works until most of a library had been read. No owner decision was
found on record before 2026-12-24.

## Amendment: a scan reads only the items whose list row changed (#2373)

Status: accepted (accepted by the owner on 2026-12-24) (#2373)

Each scan read Audiobookshelf's item list and then every item's detail again,
1 + floor(N/100) + 1 + N requests whether or not anything changed, since the
list ends only at a page that isn't full (#2621): 1,012 requests for 1,000
books. The detail is what the catalogue entry, and so the source
fingerprint, is built from.

Measured on Audiobookshelf 2.39.0 and 3.0.1 with the same results, an item's
`updatedAt` alone does not show every change the entry reads. Renaming or
deleting a tag or genre across the library, renaming or merging authors,
renaming a series, renaming or removing a narrator, and reordering or
excluding tracks all leave it as it was. Every measured change the entry reads
does change some key of the item's row in the minified list the scan already
reads, except reordering tracks, which changes only the detail.

A scan therefore keeps the previous entry, and reads no detail, for an item
whose whole list row is unchanged, by a digest of the row as returned, and
whose entry was read less than 24 hours ago and since the scan stages' first
scan. Every other item is read as before: a new item, a changed row, an
entry read before a start, an upgrade or a settings save, one read 24 hours
ago or more or at a time later than now, an item that changed while it was
read, and an item whose preparation found its files changed since its entry
was read. The record of those items is kept in memory only, because every
entry is read after a start anyway. A configuration change already makes the catalogue stale, so its
next scan reads everything. The 24-hour read is the safety net for changes the
row does not show, track order among them, and for any Audiobookshelf version
that behaves differently. Scan now follows the same rule; a restart reads
everything.

The catalogue keeps each entry's row digest and read time, outside the source
fingerprint and outside an entry's equality, so the move to `catalogue-v6`
prepares no work again and needs no clean rebuild
([ADR-0013](0013-pre-release-clean-schema.md)). An unchanged library of 1,000
books costs 12 requests a scan instead of 1,012.
