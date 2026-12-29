# Qualification records

An option can be Automatic only when a qualification record names it. The
record lists the exact options and operations that Mechanical Librarian can
decide without you. It grants no write permission and prepares no write to your
library. It also leaves the choice of sources unchanged. Mechanical Librarian
still checks every write as
[ADR-0037](../architecture/decisions/0037-origin-neutral-guarded-field-effects.md)
requires. How each field uses Automatic is in the
[automation policy](automation-policy.md).

## Current compact authority

Each of the three current records holds one `authority` object:

| Record | Media | What it holds |
| --- | --- | --- |
| [Ebook core fields (F19a)](../reference/f19a-qualification-current.json) | Ebook | Permitted operations for title, contributors, date, language and publisher |
| [Ebook rich metadata (F20)](../reference/f20-rich-metadata-qualification-current.json) | Ebook | The rich-metadata options it permits, and a qualification result for each option in [the table below](#ebook-rich-metadata-results) |
| [Audiobook (F46)](../reference/f46-audiobook-qualification-current.json) | Audiobook | Named audiobook operations, each written as `category:option:audiobook_<field>_<operation>` (for example `genres:add:audiobook_genres_fill`), and the title/subtitle pair. Every other audiobook operation is your choice. The record also still lists one retired operation, `cover_order:replace_if_strictly_better:audiobook_cover_replace`, which is never automatic |

Each `authority` object holds the family, the media and the permitted
operations. The F20 object also holds the rich-metadata results, and the F46
object holds the paired operations. The code holds each object's SHA-256 digest,
taken over its canonical JSON. Every automatic decision carries the digest of
the record that names its option. Mechanical Librarian reads no JSON record, Git
history or network archive while it runs. Each record is there for the check
that compares it with the digest in the code.

Mechanical Librarian rejects a stored decision that carries any digest other
than the current one. Automatic decisions are rebuilt by preparation, so a
release that changes a record's digest also has a new derived-state version,
and the container regenerates them when it starts
([upgrades](../operations/upgrades.md#upgrading)).

### Ebook rich-metadata results

| Result | Meaning | Options |
| --- | --- | --- |
| `passing_automatic` | Can be Automatic | `subtitle:fill_empty`, `subtitle:replace_descriptive`, all three ebook `series` fill options, the fill, add and replace options of `genres` and of `tags`, `description_fill:safe_plain_text` and both `isbn_form` options |
| `not_qualified` | Never Automatic on an ebook | `subtitle:corroborated_split`, `description_fill:google_visible_text` |
| `insufficient_coverage` | Never Automatic on an ebook | both `asin` options |
| `policy_only` | Writes nothing. It is the default | `tags:off` |
| `passing_human_only` | Never Automatic on an ebook | `explicit:unsupported` |

You keep Ask me or Ignore for every option except `explicit:unsupported`,
which is always Not supported.

### Separate records

These have their own digests in `src/` and are not part of the three records
above:

- The [contributor-display record (F38)](../reference/f38-contributor-display-qualification-manifest-v1.json)
  grants only `contributor_names:canonical:provider_consensus_display`.
- The cover election qualification grants ebook
  `cover_order:fixed_source_order`.
- The [cover replacement record](../reference/cover-replacement-qualification-manifest-v1.json)
  grants the replacements the measured cover rules choose, over a confirmed or
  unconfirmed current cover, except an audiobook's confirmed one. The
  [taste switch record](../reference/cover-taste-replacement-qualification-manifest-v1.json)
  grants the switches the taste profile chooses, with the same exception, for
  the builder and judge instructions it names.
- An empty ebook ISBN chosen from the
  [file's own statement](automation-policy.md#identifiers) needs no record of
  its own ([ADR-0080](../architecture/decisions/0080-isbn-evidence-without-image.md)).
- Replacing a current ISBN that is
  [not a valid one](automation-policy.md#identifiers) has its own record,
  whichever rule chose the replacement. The record does not exist yet, so
  Automatic writes no replacement. A field set to Automatic shows the current
  ISBN with the note "Not a valid ISBN", offers the valid one and says why it
  is left to you.

No record grants an option or operation outside its own family and media. The
two ebook records, the contributor-display record and the cover election
qualification grant no audiobook operation. The audiobook record grants no ebook
option
([ADR-0073](../architecture/decisions/0073-audiobook-decision-qualification.md)).

## When a record changes

Under [ADR-0087](../architecture/decisions/0087-operation-bound-qualification-authority.md),
a record's digest is taken over what it permits, not over the code.

- The digest changes when a change adds, removes or alters a permitted
  operation, result or pair. It also changes when a permitted operation can
  make a different kind of write to your library.
- Widening needs new measurement too. Widening means a new operation, or a
  broader write under an existing one. Add fresh aggregate evidence to the
  provenance record. Narrowing changes the digest without new measurement.
- No other code change alters the digest. That includes changes to evidence,
  preview, wording, storage, scheduling and source lookups. Such a change needs
  the same proof of behaviour, security and build as any other change.

When the digest must change, update the record and its digest in the code
together. Give the change a new `DERIVED_VERSION`, which
`tests/architecture/test_derived_version.py` asks for. Then run:

```sh
uv run python scripts/verify_qualification_records.py
```

It checks that each record has exactly the fields it should. It also checks
that each digest in the code equals the digest of its record's `authority`
object. It reads that digest from the one top-level assignment that sets it.

## Evidence for the grants

The shared [provenance record](../reference/qualification-provenance-current.json)
holds the measurements behind the current grants. They are the audiobook
measurement, the shared ebook measurement and the ISBN measurement. The record
never holds the measurement files themselves. For each set of files, it holds
only a digest and a file count. For each of the three records, it also names the
earlier record its measurement came from, by path, digest and commit. Neither
the digests nor these references ever change. Existing measurements are frozen
and never run again. A widening adds new evidence beside them. The record does
not claim a test on fresh held-out cases or new quality scores for earlier
measurements. No measurement wrote to a live library. The limits the record
states also apply. For example, the record's development data shows that the
parts of the product that use these grants match the measurements. It does not
show accuracy or coverage across a whole library.
