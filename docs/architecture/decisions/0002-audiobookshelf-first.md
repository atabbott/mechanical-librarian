# ADR-0002: Build the First Adapter for Audiobookshelf

- Status: accepted
- Date: 2026-07-10
- Owners: project maintainers
- Supersedes: none
- Superseded by: none

## Context

Audiobookshelf can present ebooks and audiobooks in one service and exposes
supported metadata and cover APIs. This provides a coherent first production
target while the domain remains capable of supporting other services later.

## Decision

The first stable integration targets Audiobookshelf book libraries for ebooks
and audiobooks. Audiobookshelf-specific fields, payloads, events, and
capabilities stay inside its adapter.

Core domain names must not use `abs` or assume audiobook-only behavior.

## Consequences

### Positive

- One adapter proves both ebook and audiobook workflows.
- Supported APIs avoid direct database writes.
- Capability-detected notifications can reduce latency while polling remains a
  reliable reconciliation path.

### Negative

- Early fixtures and operational evidence may overrepresent Audiobookshelf.
- Service API changes require compatibility detection and contract maintenance.

### Neutral or deferred

- Calibre-Web/Calibre support remains a later adapter and cannot distort the
  initial core.

## Validation

- The domain test suite runs without importing the Audiobookshelf adapter.
- A fake service passes inventory, apply, verification, optional-notification,
  polling, and failure contract tests.
- Unsupported service fields are reported, never applied through fallback DB
  or UI automation.

## Amendment: Audiobookshelf names already in stored values (2026-12-24)

- Status: accepted (accepted by the owner on 2026-12-24)

This narrows "Core domain names must not use `abs`" and
"Audiobookshelf-specific fields, payloads, events, and capabilities stay
inside its adapter". The domain holds these Audiobookshelf names, with the
constants that carry them, and each is part of a stored value:

- `abs`, the kind of a cover that came from the library, and the start of that
  source's id, in reports;
- `audiobookshelf_record`, the kind of Audiobookshelf's own metadata file
  beside an audiobook, in reports;
- `audiobookshelf-audio-set-v1`, which is hashed into the identity of an
  audiobook with more than one file;
- `publishedYear` and `publishedDate`, the names of the publication-year and
  publication-date fields, in reports;
- `audiobookshelf`, the adapter name in the stored connection settings.

They stay. The naming rule covers any other name. It does not cover sentences
shown to the owner, which name Audiobookshelf because that is the service they
use. No domain module imports the adapter, and no name may assume audiobooks
only.

`publishedYear` and `abs` have been there since July 2026 (#348, #298). The
record changes because renaming any of these would change stored formats or
ids and show the owner nothing. No owner decision was found on record before
2026-12-24.
