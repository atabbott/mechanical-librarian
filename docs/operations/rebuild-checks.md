# Rebuild checks

`scripts/rebuild_checks.py` runs the read-only workbench checks over one
folder of copies and saves each result in a new owner-only folder: the
[cold-start report](cold-start-report.md), the
[settled-library report](settled-library-report.md), the
[work-route measurement](work-route-measurement.md), the
[match-dropout measurement](match-dropout-measurement.md), the
[Hardcover series sample](hardcover-series-sample.md) and, when the checkout
has its script, the partial-author replay. It works whether the
install keeps its settings in `config.json` or saved in the app. It is a
workbench tool, not part of the installed product.

## The copies folder

Put the copies in one folder you own, named as they are in the install:

| Name | Copied from | Needed |
| --- | --- | --- |
| `application.sqlite3` | `/data/application.sqlite3` | Always. |
| `catalogue.sqlite3` | `/data/catalogue.sqlite3` | For the cold-start report's catalogue figures. Without it they are `null`. |
| `config.json` | `/data/config.json` | When the install has one. It then decides the settings. |
| `environment.txt` | The container's variables, saved with the command below | When settings are saved in the app. |
| `review-bootstrap.json` | `review-bootstrap.json` beside `compose.yaml` | In place of `environment.txt`, when the install mounts that file. |
| `provider-recovery.sqlite` | `/data/private/provider-recovery.sqlite` | For the cold-start report's recovery figures and the settled-library report's quiet and settled flags. Without it they are `null`. |

The files in `/data` belong to the container's user (UID 65532) with mode
0600, and so does a `review-bootstrap.json`. With Docker Desktop the volume is
inside its virtual machine, not on your disk. So copy them through a helper
container, which also hands the copies to you.

Make the copies folder outside the checkout (here `~/ml-copies`), so no copy
can end up in a commit:

```
mkdir -m 700 ~/ml-copies
```

While the app is running, from the folder that holds `compose.yaml`, save the
container's variables. The checks read only the lines that start with `ML_`:

```
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$(docker compose ps -q mechanical-librarian)" | grep '^ML_' > ~/ml-copies/environment.txt
```

Then find the volume name, or the folder, mounted at `/data`:

```
docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{if .Name}}{{.Name}}{{else}}{{.Source}}{{end}}{{end}}{{end}}' "$(docker compose ps -q mechanical-librarian)"
```

Stop the app with `docker compose down` (without `-v`) so the databases are
complete, then copy the files, replacing `<volume-or-folder>` with what the
command above printed:

```
docker run --rm -v <volume-or-folder>:/data:ro -v ~/ml-copies:/out debian:bookworm-slim sh -c "cp /data/application.sqlite3 /data/catalogue.sqlite3 /out/; cp /data/config.json /out/ 2>/dev/null; cp /data/private/provider-recovery.sqlite /out/ 2>/dev/null; chown -R $(id -u):$(id -g) /out && chmod 600 /out/*"
```

Start the app again with `docker compose up -d`.

If the install mounts `review-bootstrap.json`, do not save `environment.txt`.
From the folder that holds the file, copy it with the others: add
`-v "$PWD/review-bootstrap.json":/in/review-bootstrap.json:ro` before
`debian:bookworm-slim`, and `cp /in/review-bootstrap.json /out/;` before
`chown`. With both files in the folder, the cold-start report and the
Hardcover series sample are not written.

Copies taken while the app runs can disagree with each other, so always stop
it first.

## Running it

Run it from the checkout the install was built from, and give it a new folder
for the results:

```
uv run python scripts/rebuild_checks.py --copies ~/ml-copies --output ~/ml-results
```

To map a media mount or list a different number of Hardcover links, add the
options described below the table, for example:

```
uv run python scripts/rebuild_checks.py --copies ~/ml-copies --output ~/ml-results \
    --mount-root books=/host/path/to/mount --limit 50
```

| File | Check |
| --- | --- |
| `cold-start-report.json` | The cold-start report, read with `config.json` when the copies hold it, otherwise with `environment.txt` or `review-bootstrap.json`. |
| `settled-library-report.json` | The settled-library report, read with the same copies. |
| `work-route-measurement.json` | The work-route measurement. |
| `work-route-provenance.json` | The work-route measurement's provenance fragment (`--provenance`). |
| `match-dropout-measurement.json` | The match-dropout measurement. |
| `hardcover-series-sample.txt` | The Hardcover series sample, with links at the address the install's own settings record. |
| `partial-author-replay.json` | The partial-author replay, when the checkout has `scripts/partial_author_replay.py`. Otherwise it is skipped, and a skip is not a failure. |
| `summary.txt` | The lines it printed. |

- `--mount-root NAME=PATH` (optional, repeatable) maps a media mount to a
  folder on this computer, for the cold-start report's file counts. Without
  it the report walks the container path.
- `--limit` (optional) is how many Hardcover links to list, from 1 to 500
  (default 50).

The output folder must not exist yet; it is created with mode 0700 and each
file with mode 0600, so an earlier run is never overwritten.

It prints one line per check. One failing check does not stop the others,
and leaves no file: its line says why. Copies with none of `config.json`,
`environment.txt` and `review-bootstrap.json` still give both work-route
files and the match-dropout measurement. The last line says
whether every check finished, and the exit status is 0 if so and 1 if not.

No check uses the network, and none changes a copy. Nothing is written
outside the output folder, except that reading the catalogue copy can leave
`catalogue.sqlite3-shm` and `catalogue.sqlite3-wal` beside it.

## Privacy

The results hold names from your settings, closed codes, counts and Library
links, never a title, author, path or saved key. The copies hold your library's
records and, with settings saved in the app, its keys: keep the copies folder
owner-only and delete it after the run.
