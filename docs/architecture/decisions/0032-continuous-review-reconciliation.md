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
