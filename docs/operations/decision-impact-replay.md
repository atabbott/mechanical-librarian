# Decision-impact replay

`scripts/decision_impact_replay.py` shows what a change to the automatic
rules does to a library: it decides a copy of the library's stored evidence
again under two or more builds and lists every field they decide differently,
with the reason each gives and what waits in Attention before and after
(#1418). It is a workbench tool, not part of the installed product.

Run it from a checkout, against a copy of the application database:

```
uv run python scripts/decision_impact_replay.py run --database "$COPY" \
  --output "$RESULTS" --build "$BEFORE" --build "$AFTER"
```

`$COPY` is a copy of the database, taken as
[owner labels](owner-labels.md#copy-the-database) describes, and `$RESULTS` a
folder that does not exist yet. Keep both outside any checkout. Each
`--build` is a commit of this repository, the earliest first. Name the commits
between them too, and each step is reported apart, so a change can be traced
to what landed between two of them.

The tool opens the copy read-only. Each build works on a temporary copy of its
own, asks no source and reads nothing from Audiobookshelf. The builds run side
by side, and each needs free disk space for one more copy.

Every build must read the copy's reports and its ledger. A copy with a newer
ledger than a build's is refused. A report of another version is counted under
`not_replayed`, and never upgraded, so a build with another report version
compares nothing.

Take the copy once the library is prepared. A reading whose preparation has not
finished is not read, and `not_prepared` counts those.

## What a build does

Each build first runs its own derived regeneration, the one the container runs
when it starts, so your answers, pins and Settings are carried as an upgrade
carries them. It then publishes, proposes, admits and decides the report of
every prepared work again, as preparation does, and reads each field's state
back:

| State | Meaning |
| --- | --- |
| `asks` | The field is in Attention. |
| `owner` | The owner answered it. |
| `fills` | Automatic writes a value into an empty field. |
| `replaces` | Automatic writes a value over another. |
| `keeps` | Automatic keeps the current value. |
| `none` | Nothing is proposed or decided. |
| `unreadable` | Audiobookshelf's value could not be read, and nothing is decided. |

A field that would be written both times, with two different values, is listed
as moving to `another_value`. A field that asks under both builds is not
listed, even when the answers it offers or its reasons differ.

A work that fails under a build is counted under `not_replayed` and left out of
the comparison, and `not_compared` counts the works only one build replayed.

Where a build has the derived version that wrote the copy, `fidelity` counts
the fields whose stored state is the replay's state. Read it first: the
fields that differ hold something the reports do not, such as a description
adviser's decision, and the replay cannot speak for them.

## Covers

Comparing covers needs the pictures, which the database does not hold. So
covers are in neither the field changes nor the Attention counts. The cover
rules are run again over each comparison the copy stores, and the report gives
their outcomes and reasons, the covers they leave out, the ones that only a
title and author match offers, and the groups of one picture.

Covers recovered from an EPUB with a malformed cover declaration, and each
refusal, are counted from the stored reports. A change to how a file is read,
or to what a source is asked, shows only once the works are prepared again.

## The admission rule ledger

`--ledger` also runs the
[admission rule ledger](../product/admission-rule-ledger.md) in its four forms
over what the last build prepared. It needs the repository's full history, not
a shallow clone. The rebuilt copy has no cover comparisons, so read covers
from the replay's own report and not from the ledger's cover rows.

## The results

| File | Holds |
| --- | --- |
| `decision-impact.md` | The tables, for reading |
| `decision-impact.json` | The same counts as one `decision-impact-replay-v1` document |
| `admission-ledger*.md` | With `--ledger`, one page for each form |
| `private/changed.json` | Each changed field, with its book's title and both values |
| `private/<commit>.json` | Everything one build decided |

The two `decision-impact` files hold counts, field and state names, reason
codes and commits. Any other text stops the tool before it writes them. The
ledger's pages also describe its rules. The files in
`private/` hold titles and values from the library: keep them on the computer
that holds the copy, and delete them with it.
