# ADR-0113: Keep downloaded covers and reuse them, checked like live ones

- Status: accepted (2026-12-13, the owner's own answer)
- Date: 2026-12-11
- Owners: project maintainers
- Issues: #2151
- Amends: ADR-0101 (the cover image bytes it left out, and decision 10),
  ADR-0112 (decision 11)
- Supersedes: none
- Superseded by: none
- Amended by: [ADR-0108](0108-ledger-and-derived-state.md) (#2244, accepted
  2026-12-16: a file of another schema is set aside)

## Context

Every cover a source offers is downloaded again whenever a book is prepared,
and a regeneration prepares every book. Provider answers are kept
(ADR-0101) and so are the reviewer's (ADR-0112), so after an upgrade the
cover downloads were the only requests a re-read repeated. On a copy of 960
works that was 2.94 GB for one re-read.

The artifact store cannot serve them. It holds only the covers the current
reports name, it removes the rest at startup once no restore point is kept,
and a clean rebuild empties it.

## Decision

1. **Kept downloads.** Before a cover request, preparation and Find this
   book's previews look in a store of earlier downloads. A cover found there
   is used and no request is sent, and no pacing wait is taken during
   preparation.
2. **Key.** A download is kept under the address exactly as requested and
   whether Open Library's fixed redirect route was allowed. For Open
   Library that is the constructed `covers.openlibrary.org` address, never a
   hop. No header, provider, book or source id is part of the key, so two
   books that offer the same address share one download.
3. **What is kept.** The bytes, their SHA-256 and length, the media type,
   the final host family for Open Library, and when they were fetched.
   No address, header or contact email. Each picture's bytes are kept once,
   however many addresses gave them.
4. **Only clean downloads.** A download is kept once its bytes have been
   decoded. A timeout, a refused or unsafe answer, a redirect that is not
   allowed, or bytes that do not decode keep nothing, and are tried again at
   the next read.
5. **Checked like a live one.** A kept cover's final host, media type, size
   (8 MiB at most) and digest are checked when it is read, and its bytes go
   through the same isolated decoder as a download. A cover that fails is
   deleted, one value-free event is written, and the cover is fetched.
6. **Freshness follows the source.** When ADR-0101 asks a book's sources
   live (the weekly search of an unmatched audiobook and its requeue, and a
   book's 90-day search under ADR-0102), that book's covers are fetched
   again and replace what is kept. A failed fetch removes the kept cover. A
   provider recovery retry fetches no cover, so it changes nothing here.
7. **Store.** `/data/private/cover-downloads.sqlite`, beside ADR-0101's and
   ADR-0112's stores and under the same rules: created owner-only when
   absent, the exact schema accepted and anything else refused unchanged,
   no network inside a write, a 1,000 ms busy timeout. A regeneration never
   touches it.
8. **Bound.** At most 8 GiB of cover bytes. After each download is kept,
   the downloads fetched longest ago are removed until the store is under
   the bound. A cover still named by a newer address stays.
9. **Failure.** A store that cannot be opened or used never stops startup,
   preparation or a preview: covers are downloaded as before and one
   `cover_download_store` event names the fault. The contributor and batch
   commands use no store.
10. **Kept across a clean rebuild.** The owner may carry this file across a
    clean rebuild. First-run setup starts on a volume whose `private/` holds
    any of the three kept files (ADR-0101, ADR-0112 and this one), each with
    its rollback journal if one is beside it, and nothing else.

## Consequences

### Positive

- A re-read after an upgrade, or after a clean rebuild that keeps the file,
  downloads only covers that are new or that failed before. On a 48-work
  synthetic library the re-read went from 339 requests and 21.9 MB to 33
  requests and 0.1 MB, all of them earlier failures.
- Hardcover's one-second cover pacing is skipped for kept covers.
- Nothing in the application database changes. Deleting the file costs only
  downloads.

### Negative

- Disk: about one copy of each cover picture. That was 334 MB per 1,000 works
  on the synthetic library and is estimated at 0.2 to 0.7 GB on a real one.
  Most of it duplicates originals the artifact store also holds.
- A failed cover, such as an Open Library cover that does not exist, is
  asked for at every read.
- A cover is reused until its book is searched again. A source that changes
  a picture at the same address is seen at that search.
- A library whose covers exceed the bound gets little reuse: a re-read in the
  same order removes what it will need next.
- The file holds cover images of the owner's books and of covers previewed
  in Find this book. It is private evidence like the provider answers and is
  read by no report, diagnostic or support bundle.
- Each kept cover is still decoded, so a re-read saves the network and the
  pacing, not the decoding.

### Neutral or deferred

- Keeping a failed download.
- Reusing covers in the contributor and batch commands.

## Alternatives considered

### Keeping only the record and the artifact store's bytes

The record alone is small, but its bytes come from the artifact store. On
the synthetic library that fetched 37 of 48 works' collapsed covers again
after any restart without a restore point, and 287 of 339 requests after a
clean rebuild.

### Also recording what was learned from covers the artifact store dropped

It would decide the same-art collapse from stored measures without decoding
the bytes, and would still fetch everything after a clean rebuild.

### A table in an existing private store

Each store accepts only its exact schema, so a new table would make every
existing file unusable. The bound and the advice on deleting it differ too.

### Hard links into the artifact store

They would save the duplicate disk, but would tie a cache to a store that
must match the database, and backup tools copy links as separate files.

## Validation

- `tests/unit/test_cover_download_store.py`: admission, refusal unchanged,
  each read check, an overlong value refused unread, a hit writes nothing,
  the newer download wins, shared pictures, the bound and its index, two
  processes, and a write killed mid-commit.
- `tests/unit/test_cover_observer.py`: a hit sends no request and waits for
  no pacing; a copy the decoder refuses is deleted and fetched; failures
  keep nothing; a search fetches again and replaces.
- `tests/unit/test_owner_previews.py`: previews use and keep downloads;
  Open Library's route is followed.
- `tests/integration/test_cover_download_reuse.py`: prepare, regenerate,
  read again downloads no cover, against the count without a store; a
  searched book fetches its covers and no other book's; the bound holds
  over a larger library; the store survives the command and a clean
  rebuild.
- `tests/unit/test_first_boot.py`: setup starts and resumes with the file
  kept; anything else in `private/` fails closed.
- `tests/unit/test_remote_cover.py`: unchanged.

## Amendment: set aside after a schema change (#2244, ADR-0108)

A file of another schema is no longer refused at every start: before the
server opens it, the container moves it to `/data/set-aside/` and the store
starts empty
([ADR-0108](0108-ledger-and-derived-state.md#amendment-kept-answers-set-aside-on-start-2244)).
Decision 9 still holds for a damaged or unsafe file, except that a move that
cannot finish shows the waiting page. Decision 10 also admits a private
`set-aside/` folder beside `private/`, and a `private/` that move left empty.
