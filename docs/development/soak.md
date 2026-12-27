# Soak: simulated weeks of unattended running

`scripts/soak` runs the product through simulated weeks in hours and compares
the last day with the first. It answers what no test tier asks: what grows, what
slows, and what stops until the owner acts. It is a maintainer's tool. No gate
runs it.

```shell
export ML_REACT_ASSET_DIR=/path/to/a/built/frontend
uv run python -m scripts.soak run /tmp/soak --works 200 --days 33
uv run python -m scripts.soak report /tmp/soak
```

A stopped run continues when the same command is given again. Preparing the
library takes about a second a book. A simulated day then costs the library
scans: one request to Audiobookshelf for each item at each scan, so a large
library wants a longer `--poll`.

## What is real

The container's own entry point runs the server, with its stores, threads,
parser children and restarts. Books are generated EPUB and MP4 files. Writes are
consented to on the first day and are made to a fake Audiobookshelf in another
process, which keeps them.

## What is not

- **Time.** The process has a virtual clock. It runs at the real speed while the
  server works, 30 times faster while a source's pacer waits, and jumps ahead by
  up to `--step` seconds when every thread is idle. A leak that needs an idle
  wake-up each second shows only with `--step 1`, on a small library.
- **The sources.** One transport answers for all of them, keeps the limits
  Hardcover, Google Books and iTunes publish, and counts every request.
- **AI reviewers.** None is configured.
- **An upgrade.** It is the same build with a later derived version, so it
  rebuilds derived state and migrates no ledger.

`scripts/soak/plan.py` holds the calendar: books added, edited, replaced and
removed every day, a bulk import, restarts, a kill, an upgrade, outages of
Audiobookshelf and of each source, and a refused Hardcover key, the one fault
that needs the owner.

## Reading the result

The report prints each store's size and each table's rows on the first and last
day, the most requests a source got in a day and in any 60 seconds, the time
each start took, and every change of the [owner word](../operations/observability.md).
Judge growth against what the calendar added: reports and write history grow
with changed books, and nothing removes superseded reports. A search that
changes nothing stores no report.

Cover downloads are counted under the host they come from and not under their
source, because the published limits are for a source's API and covers have a
pace of their own. Keep `--step` under 300: the owner word turns to
`needs_owner` when it is five minutes old, so a longer jump shows changes that
no owner would see.

`log.jsonl` in the run's folder has the figures of every day.

The process also holds the fakes, so its memory reads about 40 MiB higher than
the server's own. A run is a comparison of days, not a measure of an
installation.
