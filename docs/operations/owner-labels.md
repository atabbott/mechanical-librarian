# Owner labels

Two tools list the fields where your choice is the evidence a measurement
needs. Each choice you make on a listed field is one label. Two more check a
sample of your library's works by eye and score it. Two more do the same for
the genres your genre list would write. All six are workbench tools, not part
of the installed product. Run them from the checkout you built the install
from.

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
Load labels file reads that file back, in another browser for instance. Press
Save labels before you close the sheet, because a browser sometimes opens a
page from a file without the answers it saved. 50 works take about 1 to 2.5
hours. The first round measures it.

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

## Genre list check

Automatic writes genres read through your
[genre list](../architecture/decisions/0118-a-genre-list-for-each-library.md)
because a check like this one passed on a real library before that shipped
([totals](../reference/qualification-provenance-current.json)). Run it to see
how well the list reads your own books. Each library has its own list, so the
check is for one library. To write the sheet:

```
uv run python scripts/genre_list_sample.py --database "$COPY" \
    --output ~/ml-labels/genres.html --library "Your library"
```

`--library` is needed when the copy holds more than one library with works
to judge; the command names them if you leave it out. It opens the copy
read-only and writes one file. The sample is 100 works the list would write
genres on, with 30 more in reserve, drawn from ebooks and audiobooks in
proportion to how many such works each has. The genres are the ones your
library's list, with your own changes, reads from the sources, including
genres your Book matching level fills. A work whose genres you decided is
left out, and so is one whose sources share no genre, where Automatic chooses
nothing. So is an audiobook whose recording nobody accepted: Automatic
writes no genres there, except in place of genres that name only the
recording's format. Genres Tidy and add would remove from a book are not
judged. The
command prints the library, these counts for each medium and the seed, never
a title, genre, link or path. When the library has fewer works to judge than
the size, the command and the sheet say so: the check cannot pass at that
size.

Each sheet has a new random seed. The sheet and its labels file keep it.
`--seed` makes the same sheet again, for example after losing the file. Never
use it after you change the list: a sheet you used to correct the list would
then be judged a second time, and it would measure those same works.

Open the file in Chrome or Firefox. It shows one work at a time: its title,
authors and medium, the genres the list would write, any genre on the book it
would rename, the genres the book holds now and the source names they were
read from. Say whether every genre it would write belongs to the book: Right
when every one belongs, Wrong when any does not. A missing genre is not
wrong. Not sure brings in the next work from the reserve. Your answers save in
the browser as you go. Save labels downloads them as
`genre-list-check-labels.json`, and Load labels file reads that file back.
Press it before you close the sheet, as for the library sheet above.
An answer is kept with the genres it was given for. When the sheet opens or
loads a file, it drops each answer whose genres the list now writes otherwise
and says how many works to judge again.

An AI with web search can judge first. Give it the sheet, and ask it for a
labels file in the form Save labels writes, with `by` set to `ai`. It should
check each book against at least one public source other than the ones the
sheet names, answer `right` or `wrong`, and put what it found in `note`, at
most 1,000 characters. For a book it cannot settle, `answer` is `null`. It
should judge the reserve too, since your Not sure brings those in. Load that
file into the sheet. It opens on the first book the AI left, shows what it
found, and passes the books it judged; Previous work shows those too, and your
answer replaces the AI's. The AI and its searches see your books' titles and
authors.

To score the labels, give the same copy the sheet was made from:

```
uv run python scripts/genre_list_score.py --database "$COPY" \
    --labels ~/Downloads/genre-list-check-labels.json
```

It draws the sheet's sample again from the library, seed, size and reserve in
the labels file, and counts only the works the sheet asked about, in the
sheet's order. A reserve work counts only in place of one you were not sure
of. Labels for other works are counted apart, as not in this sample. A later
copy with new or changed works needs a new sheet: when the works the list
would write genres on have changed since the sheet was made, or the labels
file was edited, the sample cannot be drawn again and the command refuses.
It refuses labels from another library's sheet. When you marked so many works
Not sure that the reserve ran out, it says so: make a sheet with a larger
`--reserve`.

It prints the library, the seed and the size, how many works are judged,
right, wrong and not sure, how many of them you and an AI judged if one did,
and how many changed since you judged them, then the share right with its
Wilson 95% lower limit, and PASS, FAIL, NOT FINISHED or CANNOT PASS. A label
counts only while the list would still write the genres you judged. When any
label changed since, it says "The list changed after these books were judged.
Make a new sheet." and never gives PASS. The check passes with 100 works
judged and at most 4 wrong, and fails as soon as 5 are wrong. `--size` does not
change that: a sheet of fewer than 100 works cannot pass, and of a larger one
only the first 100 count. `--wrong-list
~/ml-labels/genres-wrong.tsv` also writes the wrong works, with their genres
and source names, so you can correct the list. A field that starts with `=`,
`+`, `-` or `@` begins with `'` there, so a spreadsheet shows it as text.
After you correct the list, make a new sheet to check it.

The sheet and the wrong list hold your library's titles and genres. Only your
user account can read them, and the tools refuse a path inside the checkout
or one where a file already exists. Delete them when you have finished.
`--size` (1 to 500) and `--reserve` set how many works the sheet asks about and
how many more it holds. `--origin` works
as under Options below, for each work's Library link.

## Options

The relaxation and work-route tools print links and counts only. Add
`--origin https://host:port` if you open Mechanical Librarian at another
address than http://localhost:8080, and `--limit N` (1 to 500) for more than
50 links per list.
