# ADR-0055: Pause review preparation by target connection

## Status

Accepted.

## Context

One Audiobookshelf connection can serve several prepared libraries. TLS,
authentication, authorization, and transport failures are connection conditions,
not item or metadata-provider failures. Retrying each work independently would
needlessly repeat a broken target call and could discard valid prior checkpoints.

## Decision

Persist one exact-current, value-free condition per configured target connection.
It blocks claims only for that connection while retaining queued work at its
first uncommitted stage and all immutable report, proposal, and package state.
An authenticated CSRF-bound owner action owns one epoch-checked, bounded TLS
probe. A successful probe marks the condition recovered and wakes the existing
supervisor; a failed or interrupted probe remains safely paused. Each scan also
persists a nullable qualification epoch: discovery performs its adapter-owned
probe exactly once before enumeration, records success before dispatch, and
resets that marker only for a later scan cycle. Recovery authorizes retained
held scans with its successful epoch, so they resume without a redundant probe.

## Consequences

Unrelated connections continue preparation and completed packages stay visible.
The operational record contains only a closed condition code, state, epoch, and
counts. Pre-release clean-schema policy applies: absent, prior, extra, or
corrupt database state fails closed rather than migrating existing data.

## Amendment: an unavailable connection is checked again by itself (#2186)

Status: accepted (accepted by the owner on pending the owner's answer) (#2186)

The condition code `unavailable` covers a timeout, a dropped connection and
any non-200 answer. Most of these pass by themselves: Audiobookshelf restarting
for its own update, or a reverse proxy answering 502 meanwhile. Writes already
wait out the same outage
([ADR-0039](0039-continuous-guarded-application.md)), while preparation waited
for the owner.

The supervisor now checks a paused `unavailable` condition again by itself,
through the same epoch-checked begin and finish and the same bounded probe as
the owner's action. Automatic checks are due 1, 5, 15 and 60 minutes after the
condition last changed, then every 60 minutes. The count of automatic checks is
kept in memory only, so a restart or a settings save starts the schedule again
and the first check after a restart is due one minute after the condition last
changed. No automatic check runs while the owner has paused preparation, while
preparation is stopped for recovery, or while the service is starting or
draining. The check runs on the supervisor's scheduling lane and holds neither
the database nor the web gate across the probe.

A successful automatic check recovers the connection exactly as the owner's
does. A failed one leaves the condition paused with the code it observed. Only
`unavailable` is checked again: `tls`, `authentication` and `authorization`
still wait for the owner, because time does not fix them. The owner's action
stays and is never delayed by the schedule; a failed owner check moves the next
automatic check back without resetting the count.

The record gains no field and no version moves: the schedule reads the existing
code, state and update time. The preparation view carries the time of the next
automatic check, null when none will run, so the notice can say when.
