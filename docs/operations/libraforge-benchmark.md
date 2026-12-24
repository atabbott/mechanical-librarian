# LibraForge benchmark

LibraForge published a public audiobook matching benchmark: 4,044 audiobooks
listed by their original folder, file name, tags and length, 3,622 of them
with a confirmed Audible listing to score against. Two workbench tools
run it on your computer: `scripts/libraforge_benchmark.py` rebuilds the
library as silent audio and feeds it to a throwaway install, and
`scripts/libraforge_score.py` scores what that install would write. Neither
is part of the installed product.

The run is private. The book list, the library, the copies and the results
stay on your computer: both tools refuse any output folder inside the
checkout, and the book list and results are owner-only. Whether to publish a
result is decided at 1.0. The benchmark is never used to tune a rule, choose
a pass mark or stand in for a qualification record.

## What you need

- A checkout at the commit you are measuring, and Docker.
- About 7 GB of free disk for the library.
- FFmpeg, for the four MP3 books and the one Ogg book. Every other book is
  written without it.
- About 27 hours for the full list, which is paced (step 5).

## 1. Fetch the book list

```
uv run python scripts/libraforge_benchmark.py fetch --out ~/libraforge
```

This downloads `benchmark-books.json` from the benchmark's `gh-pages` branch
into `~/libraforge` (folder 700, file 600) and prints its SHA-256, the number
of books and their total hours. Record the SHA-256 with the result. The
list's licence is not stated, so never copy it anywhere else.

## 2. Build the library

```
uv run python scripts/libraforge_benchmark.py generate \
    --books ~/libraforge/benchmark-books.json --library ~/libraforge/staging
uv run python scripts/libraforge_benchmark.py verify \
    --books ~/libraforge/benchmark-books.json --library ~/libraforge/staging
```

`generate` writes each book at its original path, with its original tags,
and as long as the real book. Mechanical Librarian admits a recording only
when its running time agrees with a listing to within 90 seconds, so the
benchmark's own one-second mock files would keep every book from matching.

- An `m4b` or `m4a` book is one silent AAC frame repeated for the book's
  length, at 8 kHz mono, with a single sample size so no per-frame table is
  stored. That is about 113 KB per hour, 6 GB for the whole list, written in
  seconds. The tags are `mdta` keys, as in the benchmark's own mock files.
- FFmpeg encodes the MP3 and Ogg books in a few minutes, at about 1 MB per
  hour. Mechanical Librarian reads only M4B, M4A and MP3 audio, so the Ogg
  book is never matched.

`--sample N --seed S` writes a seeded sample instead. Give `verify` and the
scorer the same two options, or every book left out counts as not prepared.
`--resume` keeps books already written.

`verify` reads every file with the product's own probe and prints how many
read back at the listed length (within one second) with every tag
unchanged. Expect `ok` for all.

## 3. Start a throwaway Audiobookshelf

Use a new, empty library folder (here `~/libraforge/library`), mounted
read-only:

```
mkdir ~/libraforge/library ~/libraforge/abs-config ~/libraforge/abs-metadata
docker run -d --name libraforge-abs -p 127.0.0.1:13378:80 \
    -v ~/libraforge/library:/audiobooks:ro \
    -v ~/libraforge/abs-config:/config -v ~/libraforge/abs-metadata:/metadata \
    ghcr.io/advplyr/audiobookshelf:2.39.0
```

At `http://localhost:13378`, create the root user, then one Books library
named `Benchmark` with the folder `/audiobooks`. Leave its other settings at
their defaults and never run Match. Under Settings, API keys, create a key
and save it to `~/libraforge/abs-token` (mode 600). Note the library's ID
from the address bar.

## 4. Start a throwaway Mechanical Librarian

Install it as in [deployment](deployment.md), from a clone at the commit you
are measuring, under the Compose project name `libraforge-ml`. Compose names
the data volume after the project, and the default project name is the
folder's name, so a clone in a folder named like your real install's would
open that install's data. First check the name is unused:
`docker compose ls -a` and `docker volume ls` show nothing with
`libraforge-ml`. Then, in that clone, run `export COMPOSE_PROJECT_NAME=libraforge-ml`
in the shell you use for every `docker compose` command below, including the
copy and the clean-up. Give it
the library folder as a read-only media mount whose service path is
`/audiobooks` ([media mounts](deployment.md#media-mounts)). Connect it to
`http://host.docker.internal:13378` with the API key.

That address works with Docker Desktop, as on a Mac. On Docker Engine for
Linux, either put both containers on one Docker network and use
`http://libraforge-abs:80`, or publish Audiobookshelf without `127.0.0.1:`
(which opens it to your network) and add
`extra_hosts: ["host.docker.internal:host-gateway"]` to the install's
service.

In setup:

- Choose the `Benchmark` library as audiobooks only and keep the sources it
  ticks.
- Add your Hardcover key and Open Library contact as you would at home, and
  no AI reviewer.
- Leave Policy as shipped and never grant write consent, so the install
  stays report-only.

In Settings, set Library polling interval to 1 minute, so each batch is
prepared as it arrives.

## 5. Feed the books

```
uv run python scripts/libraforge_benchmark.py feed \
    --books ~/libraforge/benchmark-books.json \
    --staging ~/libraforge/staging --library ~/libraforge/library \
    --per-hour 150 --batch 2 \
    --abs-url http://localhost:13378 \
    --abs-token-file ~/libraforge/abs-token --abs-library-id LIBRARY_ID
```

Replace `LIBRARY_ID` with the ID from step 3. Both tools connect directly,
as the product's own clients do: they ignore proxy settings and follow no
redirect, so the key goes only to that address, and `feed` stops if a scan
request gets anything but success.

`feed` moves two listed books at a time from staging into the library, asks
Audiobookshelf to scan, then waits until the next two are due. It moves only
the files the book list names, checks every one before moving any, and
refuses staging and library folders that overlap. Give it the same
`--sample` and `--seed` as `generate`. Preparation
contacts the sources only for new books, so this paces the whole run. In a
50-book proof each book cost 4.3 source requests on average, retries
included. So 150 books an hour is about 11 requests a minute across all
sources, and the full list takes about 27 hours. It prints its progress and
can be stopped and started again; it skips the books already in the
library. Run it again once it has stopped for good, even with every book
moved: it then asks for one more scan, in case the last one never went out.

## 6. Copy and score

`feed` returns right after asking for the last scan, so the last books may
not have reached Mechanical Librarian yet. Wait until Audiobookshelf's
`Benchmark` library shows every book (4,044 for the whole list, or your
sample size), then at least two polling intervals more, until Library shows
the same number of books and nothing still preparing. Then stop the
throwaway install and copy its databases as in
[rebuild checks](rebuild-checks.md#the-copies-folder), into
`~/libraforge/copies`. Then:

```
uv run python scripts/libraforge_score.py \
    --database ~/libraforge/copies/application.sqlite3 \
    --catalogue ~/libraforge/copies/catalogue.sqlite3 \
    --books ~/libraforge/benchmark-books.json \
    --hand-check ~/libraforge/results/hand-check.json
```

It prints counts per verdict, the fields behind each, and the seconds from
the first to the last source answer, and writes the hand-check list,
creating `~/libraforge/results` (700) if it is missing. `not_prepared`
should be at most 1, the Ogg book. More means the last books were not
prepared yet: start the install again, wait, copy again and score into a new
hand-check path. The
[cold-start report](cold-start-report.md) over the same copies gives the
requests each source received.

Record privately, never on an issue: the commit, the date, the book list's
SHA-256, the scorer's output, the run time, and the limits under
[What the run does not show](#what-the-run-does-not-show).

## Verdicts

Each book is matched to its Audiobookshelf item by folder and gets one
verdict, checked in this order. The last column is LibraForge's own category
letter for the same outcome.

| Verdict | Meaning | LibraForge |
| --- | --- | --- |
| `written_right` | An automatic decision would write a value from the listed recording, or, where the source has no ASIN, from a book with the listed title and a listed author's full name | C, P, S |
| `written_unconfirmed` | The best source has no ASIN and matches only loosely: one title begins the other, or only a surname is shared | C, P, S or W, by hand |
| `written_another_recording` | The right book, but a value from another ASIN; counted against Mechanical Librarian | E |
| `written_wrong` | A value from another book | W, s |
| `written_from_files` | Every value it would write comes from the book's own tags, so the match says nothing | N |
| `held_right`, `held_unconfirmed`, `held_another_recording`, `held_wrong` | Nothing applied; the book is in Attention for a field other than its cover, judged by each held field's leading value | H, h |
| `held_without_option` | In Attention, but no held field offers a source's value | H |
| `nothing_written` | Prepared, nothing applied or held | N |
| `not_prepared` | No preparation result for the book's item | N |
| `not_scored` | The benchmark has no confirmed listing for it | U |

A value comes from the best source that states it, so a value the listed
recording states is right even when a sibling listing states it too. A book
takes its worst value.

A source's book is the listed one when its title is the listed title, or one
begins with the other at a word break, and it credits one of the listed
authors, by full name or surname. For a source without an ASIN, only the
exact title and a full name count as right, since the next book of a series
passes the looser match.

The title and author check is a first pass. Every wrong, unconfirmed and
another-recording book, written or held, is in the hand-check list, with its
path, the listing and the sources Mechanical Librarian
would write or leads with. Check each by hand. A listing for the same
recording in another Audible marketplace shows here as another recording
until you do.

The list is mode 600 and holds titles, so it stays on your computer, as does
anything a failed run prints.

## What the run does not show

- The files have no chapters and no cover art, so no chapter evidence and no
  cover review take part.
- Mechanical Librarian reads the book's own folder and file names, not the
  author and series folders above them.
- The benchmark scores the fields a tool leaves on the book. This run scores
  the book a written or held value comes from, not each field's wording.
- The answer key is LibraForge's: largely listings LibraForge itself applied,
  checked with Claude under human supervision, with 0.9% found wrong on a
  second audit.

## Clean up

Remove the Audiobookshelf container with `docker rm -f libraforge-abs`. In
the throwaway clone, with `COMPOSE_PROJECT_NAME=libraforge-ml` still set,
check that
`docker volume ls --filter label=com.docker.compose.project=libraforge-ml`
lists only `libraforge-ml_mechanical-librarian-data`, then run
`docker compose down -v`, which deletes that volume. Delete
`~/libraforge/library`. Keep the book list,
the copies and the results with your record.
