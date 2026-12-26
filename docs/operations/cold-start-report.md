# Cold-start report

`scripts/cold_start_report.py` measures preparation on a real library. It is
a workbench tool, not part of the installed product. Run it from a checkout
against copies of the databases and of the install's settings. If the install
has `/data/config.json`, give a copy of it with `--config`:

```
uv run python scripts/cold_start_report.py \
    --config /copy/config.json \
    --database /copy/application.sqlite3 \
    --catalogue /copy/catalogue.sqlite3 \
    --mount-root books=/host/path/to/mount \
    --stage-timings /copy/stage-timings.json \
    --recovery-database /copy/provider-recovery.sqlite
```

If the settings are saved in the app, give `--environment` a file of the
container's variables instead. Save it while the app is running, from the
folder that holds `compose.yaml`:

```
docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$(docker compose ps -q mechanical-librarian)" | grep '^ML_' > /copy/environment.txt
```

The report reads the saved settings from the `--database` copy and the media
mounts from the file's `ML_` lines, and no other line:

```
uv run python scripts/cold_start_report.py \
    --environment /copy/environment.txt \
    --database /copy/application.sqlite3 \
    --catalogue /copy/catalogue.sqlite3
```

An install that mounts `review-bootstrap.json` gives a copy of that file with
`--bootstrap` in place of `--environment`.

It changes none of the copies, can run at any time, and prints one
`cold-start-report-v11` JSON document. Reading a catalogue copy can leave
`catalogue.sqlite3-shm` and `catalogue.sqlite3-wal` beside it. Give only one
of `--config`, `--environment` and `--bootstrap`. With either of the last two,
a copy that holds no finished setup, a library whose media mount the file
does not list, or a variable the install would refuse stops the report.

[Rebuild checks](rebuild-checks.md) runs this report and the other read-only
checks over one folder of copies. The
[settled-library report](settled-library-report.md) embeds this report and
says whether the install has finished its work.

- `--mount-root NAME=PATH` (optional, repeatable) maps a configured mount to a
  host path, because the install's settings record container paths;
  without it the container path is walked.
- `--stage-timings` (optional) is a copy of the diagnostic stage-timing file,
  mode 0600 in a 0700 directory owned by the user running the report.
- `--recovery-database` (optional) is a copy of the provider recovery
  database.

A named optional file that is missing or unreadable stops the report; an
omitted one gives a `null` block.

## Privacy

The report is aggregate-only: configured names, destinations, reason codes,
file extensions and counts. It never holds a title, author, filename, media
path or item identifier. Attention reuses the Attention surface's own SQL, so
the report agrees with the interface.

With `--environment` or `--bootstrap`, the application database copy also
holds the keys saved in the app. The report never prints them. Keep the copy owner-only and delete it
after the run.

## Per-library blocks

Each library carries these blocks, defined fully in the script's docstrings.

| Key | Contents |
| --- | --- |
| `scan` | Latest preparation scan: state, discovered total, timestamps. |
| `works` | Current, attention, quiet, ready, blocked and absent works. An in-flight `report_only` package counts once its proposals are complete. |
| `attention_fields` | Attention by destination, exact cause and cause class (conflict, owner_subjective, capability, absence, safety, other). |
| `attention_per_case` | Attention cases, fields and fields per case on the live cover authority, by medium (`audiobook`, `ebook`), with and without covers. |
| `attention_stored_basis` | Attention read from the cover authority stored with each consideration, with its own `per_case` block. Always present. |
| `providers` | Lane outcomes per configured provider; `zero_lane` marks one with no lane. |
| `works_without_provider_candidates` | Works with no candidates from any source. |
| `not_matched` | Library's Not matched works: `total` and `by_reason` (`refused`, `unavailable`, `no_match`). |
| `timing` | First-ready latency, elapsed time, works per hour, projected remaining. |
| `scan_fidelity` | Mount files by extension, catalogue items by classification and format, ledger works. |
| `automatic_decision_corroboration` | Automatic decisions by corroborating provider sources (`0`, `1`, `2`, `3_plus`), counted as in `automatic_decisions`. |
| `automatic_decisions` | Automatic decisions on current cases, per destination and `outcome`. A field counts once, under the latest policy that decided it. |
| `automatic_decisions_earlier_generations` | Decisions on the same fields that earlier policies left in the store. |
| `audiobook_dispatch` | How each audiobook report's lanes ended, by kind, provider class, Audible ladder depth, runtime `band` and `near_miss`. |
| `audiobook_outcomes` | Audiobook reports split into `recording_admitted`, `work_only` and `evidence_only`; `hardcover_witness` counts what Hardcover's audio editions say about each ([ADR-0090](../architecture/decisions/0090-hardcover-audio-edition-witness.md)); `companion` counts reports whose item holds an EPUB (`reports`, `unreadable`), and how that EPUB was used: `isbn_lane_kept_book`, `linked_edition`, `title_alternative`, `work_fallback`, and `recording_admitted` for those whose recording was admitted by any route (#1468); `recording_admission_bases` counts, library-wide, the reports a stated runtime admitted a recording for by how it was found: `target` on the audiobook's own title and authors, otherwise `companion_isbn_work`, `companion_work`, `companion_title`, `path_leaf` or `title_tag`, the route the owner is told of; a report whose read names no route, because a product was kept on the target or none was left once the carried edition's precedence applied, counts as `target` (#1723). |
| `audiobook_cover_reads` | Audiobookshelf cover read states; `without_read` counts reports with none. |
| `audiobook_sidecars` | Audiobook sidecar manifests, closed codes only: `reports` with any entry; `entries` by `kind` and `binding`; documents by `refusals`; documents by field withheld as `echoed` or `disputed` (#1481); and `byte_order_mark`: documents that start with a byte-order mark by `kind`, how many would belong if read without the mark, their recorded values by field as `agree`, `differ` or `no_tag` against the audio file's own tags, and entries whose values were omitted for size (#1796). |
| `dispatches` | Initial, retry and replayed provider requests, per item and per provider, and `never_dispatched`. A [held answer](metadata-report.md#held-provider-answers) served in place of a request counts as one. |

The offline report has no live cover policy. A library with a current cover
consideration reports its attention figures, and the top-level ones, as `null`
with `attention_unavailable_reason: current_cover_authority_unavailable`. Use
`attention_stored_basis` instead. Only the attention figures go null; total
works, scan, provider, timing and fidelity figures remain. Historical cover
considerations do not trigger this.

### Attention per case

Attention is measured as fields per case. A case is one current review case
with at least one owner-visible attention field; with covers excluded, a case
whose only attention field is its cover is not counted. EPUB narrator and
explicit fields are never counted, as the interface never shows them.
`attention_per_case` reads the live cover authority and is `null` when that is
unavailable; `attention_stored_basis.per_case` reads each cover's stored
authority, so it is always available offline. A cover whose provider is under
a recovery check can move either figure: a consideration recorded during the
check stays manually unready until the cover is considered again.

Each `evidence_only` or `work_only` audiobook report has exactly one reason.
`audiobook_outcomes` counts the `work_only` ones in `work_only_by_reason` and
both together in `not_recording_admitted`. The reason is judged in this order
from the report's lanes' runtime bands:

1. `no_retained_recording_candidate`: no lane kept a candidate;
2. `tight_product_refused_by_title`: every band `unstated`, but a product
   refused on an ASIN lane states a tight runtime;
3. `no_comparable_runtime`: every band `unstated` otherwise;
4. `runtime_contradiction`: every band `outside`;
5. `runtime_near_miss_only_or_mixed`: anything else.

`starved` provider counts are a lower bound
([ADR-0064](../architecture/decisions/0064-audiobook-provider-evidence-vocabularies.md)).
`never_dispatched` counts audiobooks an enabled provider sent no request for.

## Recovery blocks

With `--recovery-database`:

- `recovery_jobs` counts jobs by provider, adapter, target connection,
  library and state.
- `recovery_events` is global. It gives the latest event and job attempt
  times, per-provider attempts, outcomes, `classes` (`throttle`,
  `source_failure`, `no_match`, `completed`), `physical_requests` and
  `health_outcomes`.

For total requests, add only the `throttle` and `source_failure` entries of
`physical_requests.by_class` to `dispatches`; the other classes publish a
report and are already counted there.

## Top level and determinism

Top-level totals give the quiet fraction for configured libraries. The
determinism block flags works
in one library with identical content and target context but different
persisted proposal results.

## Timing and limits

Throughput comes from the scan and work ledgers. The diagnostic timing ring
holds at most 256 samples and is off by default, so `stage_timings` describes
only its tail: per stage and wait class, the count and p50, p95 and maximum
milliseconds.

Until a repeated scan publishes its new catalogue generation, the previous
cycle's work and absence rows are hidden.

The mount walk counts regular files by extension without following symlinks,
up to 1,000,000. Over the cap, or on any unreadable directory, it records
`null` rather than partial counts. An unreadable catalogue gives `null` for the
top-level `catalogue_generation` and for the catalogue items by classification
and format; the mount and ledger figures stay.

## Persistence census

`scripts/persistence_census.py` reads copies of the two databases and prints
table row counts, the index inventory, and hot-query plans with full-table
scans flagged.
