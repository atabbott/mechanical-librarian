# ADR-0080: Verify ebook ISBN identity independently of image retrieval

Status: Accepted

## Context

A downloaded cover image is transport evidence, not additional bibliographic
identity. Requiring it prevents useful ISBN election when exact accepted edition
provenance is retained but acquisition failed (#1077).

## Decision

Remove only the retrieved-image prerequisite from empty ebook ISBN election.
Retain valid edition-scoped ebook claims, exact accepted provider/candidate/work
and reference binding, resolved work, unrelated-evidence refusal, publication
compatibility, and one verified ISBN family. Keep the existing single-caller
identity helper as the directly testable boundary. Inventaire ISBN lookup retains
its existing exact edition/work provenance in an absent-cover descriptor when no
image is supplied. Malformed images still reject; work searches gain no edition
authority. Do not change cover acquisition or selection authority.

## Consequences

Policy v32 and successor compact qualification bindings require a clean rebuild.
Old outcomes are not reinterpreted; report and shadow-outcome schemas stay fixed.
Representation options, populated-value preservation, Ask/Ignore, owner-final,
consent, backup, currentness, optimistic concurrency, read-back and audit remain.
No provider call or new write capability is introduced. Bounded exposed-development
qualification and synthetic persisted/guarded-effect proofs validate the change;
no new holdout or population accuracy claim is made.

## Amendment: an ISBN the file states (2026-12-24, #2253)

Status: accepted (accepted by the owner on 2026-12-24)

An empty ebook ISBN may also be elected from the file's own statement. Every
condition must hold:

1. The file states the ISBN as accepted local identifier evidence: the
   package's unique identifier, an ISBN the copyright page labels as the
   ebook's, or the same unlabelled ISBN in both the package and the copyright
   page.
2. A second witness states the same ISBN family: a source record whose claim
   is accepted or associated for this work, or else the package and the
   copyright page together. The second case is one file, so it is weaker and
   records its own reason.
3. Once ISBN-10 and ISBN-13 forms are joined, it is the only ISBN family on
   offer.
4. No ISBN of that family in the file is labelled print, hardcover, paperback
   or ambiguous. Catalogue form words such as `pbk.`, `hbk.`, `cloth` and
   `alk. paper` are print labels, and another format named beside the ISBN,
   such as an audiobook or Kindle, makes it ambiguous.
5. No source record of that family is unrelated to this work or names another
   book.
6. The back of the book, which is read without telling which edition a label
   names, states no other ISBN, and an ISBN there with any format named on its
   line or the line before counts as ambiguous.
7. The ISBN is not a placeholder: a repeated digit, the counting sequence, or
   an ISBN-13 outside the 978 and 979 prefixes.

Each case records its own reason, apart from `verified_manifestation_isbn`.
Automatic writes both, as it writes any other ISBN fill. The owner checked no
sample: the owner's decision of 2026-12-27 (#2898) stands in place of the
fresh measurement [ADR-0087](0087-operation-bound-qualification-authority.md)
asks for before a broader write. On one full library every ISBN the rule fills
was checked against public sources, not by the owner: each belongs to its book,
most as an ebook edition and the rest with no format stated.
The known risk is a file that carries a print edition's or another book's ISBN
with no label saying so. The rule fills an empty field only, never an
audiobook or an ASIN, and filling an ISBN does not by itself confirm which
work a source record belongs to.
Derived regeneration required; no provider call or write capability is added.
Proposal policy `fixed-conservative-v54` and derived version 25 carry the
change.

## Amendment: invalid ISBN or ASIN (#2429, #2452)

Status: accepted (accepted by the owner on 2026-12-25, #2429)

- Now: "The ISBN is not a placeholder: a repeated digit, the counting sequence,
  or an ISBN-13 outside the 978 and 979 prefixes."
- Becomes: "The ISBN is not a placeholder: a repeated digit or the counting
  sequence. Thirteen digits outside the 978 and 979 prefixes are not an ISBN at
  all (#2452)."
- Now: "The rule fills an empty field only, never an audiobook or an ASIN, and
  filling an ISBN does not by itself confirm which work a source record belongs
  to."
- Becomes: "The rule fills an empty field or replaces a current ISBN that is
  not valid, never an audiobook or an ASIN, and neither by itself confirms
  which work a source record belongs to. The replacement has its own
  qualification identity. Automatic does not write it until an owner
  qualification record names it. Until then the value is offered and the field
  is left to the owner with a sentence saying why (#2429)."

## Amendment: an ISBN-10 written as its ISBN-13 (#2992)

Status: accepted (accepted by the owner on 2026-12-29) (#2992)

Under "Prefer ISBN-13", a valid ebook ISBN-10 is replaced by the ISBN-13 of
the same ISBN when a source accepted for this edition states that form. The
file stating it is not enough. Without such a source the ISBN-10 stays, and so
does any other valid ISBN. "Use the ISBN as recorded" and the ASIN are
unchanged.
