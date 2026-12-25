# Owner labels

Two tools list the fields where your choice is the evidence a measurement
needs. Each choice you make on a listed field is one label. A third writes a
sample of ISBN fills for you to check, and two more check a sample of your
library's works by eye and score it. All five are workbench tools, not part of
the installed product. Run them from the checkout you built the install from.

## Copy the database

The tools read a copy of the application database, never the live one. From
the folder that holds `compose.yaml`:

```
docker compose stop mechanical-librarian
mkdir -p -m 700 ~/ml-labels
docker cp "$(docker compose ps -aq mechanical-librarian)":/data/application.sqlite3 ~/ml-labels/
docker compose start mechanical-librarian
COPY=~/ml-labels/application.sqlite3
```

Stopping the container first lets it write every change into
`application.sqlite3`. The copy belongs to you, so the tools can read it. It
holds your library's records and, with settings stored in the app, its
secrets: keep it owner-only and delete it after the run.

## Relaxations

[ADR-0092](../architecture/decisions/0092-keep-the-automatic-decision-abstention-gate.md)
keeps fields in manual review that one of five narrow relaxations would fill
automatically. A relaxation can be switched on only on the strength of your
labels. To list the fields each one would fill:

```
uv run python scripts/relaxation_label_sample.py --database "$COPY"
```

It opens the copy read-only and writes nothing. For each relaxation it prints
how many fields are left to decide and how many you already decided. Then it
prints one Library link per field, up to 50. Opening a link selects the field
on the work's page: choose the right value, or enter your own. A field you
already decided is left out, including one decided before a rescan. A
withdrawn decision lists the field again. Take a new copy to see what is left.

It replays every work's decision under this checkout first. A copy from an
install with other decision rules is refused, and so is a copy with changes
still in `application.sqlite3-wal`. A work that could not be checked is
counted at the end and left out.

| Name in the output | Relaxation |
| --- | --- |
| Authors with one agreeing source | `authors_one_correlation` |
| Titles with two agreeing sources and no match in the book file | `title_two_correlations_without_local` |
| Publishers with two agreeing sources and no match in the book file | `publisher_two_correlations_without_local` |
| Languages with two agreeing sources and no match in the book file | `language_two_correlations_without_local` |
| Publication dates to the day with one agreeing source | `published_date_day_one_correlation` |

When you have decided them, take a new copy and read your labels with the
[admission-rule ledger](../product/admission-rule-ledger.md):

```
REV=$(git rev-parse HEAD)
SCRATCH=$(mktemp -d)
git archive --format=tar --prefix=source/ "$REV" src scripts | tar -x -C "$SCRATCH"
uv run python scripts/admission_rule_ledger.py \
    --snapshot library "$COPY" "$REV" \
    --source-root library "$SCRATCH/source" \
    --a6-abstention --format markdown
```

The checkout must hold full history. A shallow clone is refused, and
`git fetch --unshallow` fills it in. The "Owner labels" table has a row for
each relaxation, counting the fields you decided. It shows how many you
accepted, entered, kept current or rejected. It also shows how often you chose
the value the relaxation would have filled, with that rate's Wilson 95% lower
limit. A decision made before a rescan counts once. ADR-0092 proposes a lower
limit of at least 0.95, which takes at least 73 labels without an error. The
pass mark is yours to set. The table applies none.

## Work-route offers

The [work-route measurement](work-route-measurement.md) scores Hardcover's and
Open Library's description, genres and narrators from your decisions on the
values they offer for an audiobook Audible cannot match. To list those offers:

```
uv run python scripts/work_route_offer_sample.py --database "$COPY"
```

It opens the copy read-only and writes nothing. For each field it prints how
many offers are left to decide and how many you already decided. Then it
prints one Library link per field, up to 50, with the providers that offer the
value. Only empty fields are listed. A field you already decided is left out.
A withdrawn decision lists it again. When you have decided them, take a new
copy and run the work-route measurement on it.

## File-stated ISBNs

An empty ebook ISBN can be chosen from the ISBN the file itself states
([automation policy](../product/automation-policy.md#identifiers)). Automatic
writes none of these fills until you have checked a sample of them. To write
the sample:

```
uv run python scripts/file_isbn_sample.py --database "$COPY" \
    --output ~/ml-labels/file-isbns.tsv
```

It opens the copy read-only and writes one file. It reads the choices the
install already stored, so take the copy from an install running this
checkout's build. The sample is 40 works drawn at random, split evenly between
two cases. In `source`, a source record for the same book states the ISBN the
file states. In `page`, the file states it in both its package details and its
copyright page. A case with fewer works than its share gives all it has. The
command prints the seed and, for each case, how many works the library has and
how many the sample took. It prints no title, ISBN, link or path.

The file is tab-separated, with one row for each work: the case, the title,
the authors, the ISBN, what supports it, a Library link that selects the ISBN
field, and an empty `answer` column. In `answer`, write `ebook ISBN`,
`print ISBN`, `other book` or `cannot tell`.

The file holds your library's titles, authors and ISBNs. Only your user
account can read it, and the tool refuses a path inside the checkout or one
where a file already exists. Keep it on your own machine and delete it when
you have finished. No tool reads the file back. Automatic starts writing a
case only when a later build has that case's
[qualification record](../product/rich-metadata-qualification.md#separate-records).

## Library correctness

The correctness sheet asks you to check a random sample of works by eye, field
by field. The score then estimates what share of each field is right across
the library. To write the sheet:

```
uv run python scripts/correctness_sample.py --database "$COPY" \
    --output ~/ml-labels/correctness.html
```

It opens the copy read-only and writes one file. The sample is 50 works drawn
at random, with 10 more in reserve. Each field of a work is in one group:
decided by you, needs you, changed by Automatic, kept by Automatic or not
decided. The sheet asks about the last three, with the value the field holds
once Mechanical Librarian's decisions apply, even before it is written. A
field you decided counts as right. A field that needs you, or whose value
could not be read, is left out. ISBN, ASIN, cover and explicit content are not
asked, and neither are an ebook's narrators. The command prints the seed and
counts, never a title, value, link or path.

Open the file in Chrome or Firefox. It shows one work at a time: each field's
value, with Right, Wrong and Not sure. For genres, tags and description, Right
means acceptable. An empty field is judged too. Skip this work brings in the
next work from the reserve. The sheet times each work while it is shown, so
press Pause when you stop. If your computer sleeps with the sheet open, a gap
of more than 5 minutes counts as 1 second. Your answers save in the browser as
you go. Save labels downloads them as `library-correctness-labels.json`, and
Load labels file reads that file back, in another browser for instance. 50
works take about 1 to 2.5 hours. The first round measures it.

To score the labels, give the same copy or a later one:

```
uv run python scripts/correctness_score.py --database "$COPY" \
    --labels ~/Downloads/library-correctness-labels.json
```

For each field it prints the share right and its 95% range, starting with the
field whose range reaches lowest. The share weighs each group's share right by
the group's size in the library, with your decisions counted as right. A
group with works in the library but none you checked counts as half right,
with the widest range. Each group's line says how many works it holds, how
many you checked and how many were wrong. A field checked on fewer than 20
works has a range too wide to steer anything. A label counts only while the
field still holds the value you checked. One whose value changed since is
counted apart. Not sure is left out of the share. Then it prints how long the
round took, and how long 50 and 100 works take at the median pace.
`--format json` prints the same figures as JSON. The output holds counts and
percentages only, so you can share it.

The sheet holds your library's titles and values. Only your user account can
read it, and the tool refuses a path inside the checkout or one where a file
already exists. The labels file holds your answers and a fingerprint of each
value, never a title, value or item. Delete both when you have finished.

`--audiobookshelf-origin https://host:port` adds a link from each work to it
in Audiobookshelf. `--size N` (1 to 500) sets how many works to check,
`--reserve N` (0 to 500) how many can replace skipped ones, and `--seed N`
draws another sample; the default is 746. The same seed on a later copy keeps
the works both copies hold, in the same order.

## Options

The relaxation and work-route tools print links and counts only. Add
`--origin https://host:port` if you open Mechanical Librarian at another
address than http://localhost:8080, and `--limit N` (1 to 500) for more than
50 links per list.

The ISBN sample takes `--origin` too, for the links in its file. `--size N`
(1 to 1,000) sets how many works it samples, and `--seed N` draws another
sample. The same seed on the same copy gives the same sample; the default is
2253.
