# ADR 0011: Isolated EPUB inspector owns its package model

## Status

Accepted

## Supersedes

[ADR-0007](0007-transient-epub-package-child.md). ADR-0011 replaces its
package-report parent/child JSON protocol with the private in-memory package
model and opening-result-only child boundary.

## Decision

The EPUB adapter owns package declarations, observations, citations, and usage
used to select opening resources. This model is private to the child and is
not a generic extraction port or a serialized parent protocol. One child opens
one archive once, passes that session to opening extraction, and returns only
the typed opening result.

The live title report remains the sole public consumer. Retired package/opening
diagnostics, generic local-evidence contract, controller alias, and qualifier
registry are removed.

## Consequences

Hostile archive and source-stability controls remain. A future format must earn
any shared seam separately. Persisted `local_evidence_id` remains storage-only.

## Amendment 1: the Kindle header reader (#751)

- Status: accepted (accepted by the owner on 2026-12-25)

An AZW3 or MOBI primary ebook is read by a second inspector built on this
one's template. They share no seam: the child's process, limits and
confinement are common to both, and nothing of the EPUB package model is.

- The child runs it as its `kindle_header` capability over the passed
  descriptor, under the same address-space, CPU, wall-clock, descriptor and
  process limits. It takes no snapshot. It makes three positional reads: the
  78-byte database header, the record table and record 0. The parent digests
  the whole file before the child starts and again after it ends, so a file
  replaced during the read is refused `unstable_source`.
- The reader follows only record 0, never a text record, the KF8 boundary
  record, an image or a resource. It decompresses nothing and decodes no
  DRM. Every offset and length is checked against the bytes actually read,
  within the bounds of `kindle-header-limits-v1`.
- Its protocol is `kindle-inspection-v1`, which returns one closed outcome.
  A success carries the file's fingerprint, three closed facts (declared
  encryption, format generation, cover declared) and the decoded header
  values. A refusal carries no value. The parent turns the values into
  `kindle_header` claims under the shared projection grammar, and the
  report's `local.kindle` section names the record each claim was read from.
- The format facts come from community documentation, the MobileRead wiki's
  MOBI and PDB pages. No third-party reader code is used.
