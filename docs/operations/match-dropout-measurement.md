# Match-dropout measurement

`scripts/match_dropout_measurement.py` measures how often a source that
matched a book stops listing that record when the book is searched again,
and what happened instead. Its result decides which sources get a direct
lookup of a record the search no longer lists (#1353). It is a workbench
tool, not part of the installed product.

Run it from the checkout that wrote the reports, against a copy of the
application database:

```
uv run python scripts/match_dropout_measurement.py --database "$COPY"
```

`$COPY` is a copy of the database, taken as
[owner labels](owner-labels.md#copy-the-database) describes, kept outside
any checkout. The [rebuild checks](rebuild-checks.md) also run it, saving
`match-dropout-measurement.json`.

It opens the copy read-only, writes nothing and prints one
`match-dropout-measurement-v1` JSON document. A database that is missing, or
that this checkout cannot read, stops it. The checkout reads only reports of
its own report version, so a database written by an older build needs a
checkout at that build's commit with this script added.

## How reports are paired

Reports have no time of their own. For each file (the same item and file
identity), the tool orders the stored reports by their newest provider answer
time (`accessed_at`) and pairs each report with the next one. A report with
no answer time at all cannot be ordered and is counted in
`reports_without_time`.

A pair is left out, and counted under `pairing.removed`, when:

| Reason | Meaning |
| --- | --- |
| `no_new_answer` | The later report asked no source again: a re-preparation from held answers. |
| `recovery_successor` | The earlier report had a failed provider or lane, which provider recovery retries, and the later one came within the minimum gap. |
| `requested_refresh` | Any other later report within the minimum gap, such as a refresh you asked for. |
| `prior_unmatched` | The earlier report had no exact book match from any source. |

The minimum gap (`minimum_gap_days`) is the scheduled re-search interval,
7 days. The remaining pairs are `measured`.

When a measured pair's later search had a failed source and provider
recovery answered it within the gap, the earlier report is compared with the
last recovery successor instead, which holds the search's answers as
recovery completed them. A drop that only the recovery answer shows is then
counted once, against the search before it, and not left out as a failure.
`completed_by_recovery` counts those pairs; the successor pairs themselves
are still counted under `recovery_successor`.

## Reading the output

`sources` has one entry per source authority (for example `hardcover`) that
had an exact book match in the earlier report of a measured pair.
`prior_matches` counts those pairs. The later report's answer from that
source is one of:

| Outcome | Meaning |
| --- | --- |
| `kept` | The same record is still the exact match. |
| `replaced` | Another record from that source is the exact match instead. |
| `listed_not_admitted` | The source still lists the record, but it is not admitted. |
| `not_listed` | The source answered without the record: the #1353 case. |

These four are `answered`, and each has a `count`, a `share` of the answered
pairs and a 95% Wilson interval (`wilson_low`, `wilson_high`). A source with
no measured dropout shows `not_listed` 0 with `wilson_high` as its upper
bound. `left_out` counts the pairs not in that denominator:

| Left out | Meaning |
| --- | --- |
| `source_failed` | The source, or one of its lanes, did not answer. |
| `not_asked` | The source was absent, disabled, not needed or had no input. |
| `answer_held` | The later report holds the same answer from that source, so it was not asked again (#1064). |
| `refused_list_truncated` | The record is not listed, but the report's bounded list of refused answers dropped some, so it may have been. |

Each answered pair also counts two ages in days: `answer_interval_days`, the
time between the two answers from that source, and `prior_answer_age_days`,
how old the earlier answer already was when its report was made. A held
answer shows there as an age above `under_1`, and the source then had longer
to drop the record than the gap between the reports suggests.

`books` counts measured pairs once per book. `identified` means the later
search still identified the book: an exact match from any source, or an
admitted recording. `identified_lost_source` counts those that lost at least
one source's match (`listed_not_admitted` or `not_listed`), and
`identified_lost_source_not_listed` those where a loss was `not_listed`.
`identified_nothing` counts searches that identified nothing,
`identified_nothing_every_match_not_listed` those where every earlier match
was `not_listed`, and `identified_nothing_source_failed` those where a source
failed.

`recording_carry` is a sentinel for the carried recording (ADR-0088). Over
pairs past the time filters whose earlier report carries an admitted ASIN
forward, it counts whether the later report `verified` the carry by direct
lookup, kept it unverified (`kept_unverified`) while a lookup failed,
`refuted` it, or no longer carried it (`not_carried`).

## Limits

- **Pairing is a heuristic.** Reports carry no time or trigger, so the
  minimum gap stands in for "a scheduled search". An audiobook with no
  admitted recording is searched weekly, and its search can come sooner than
  7 days when its slot falls first: those pairs are counted as
  `requested_refresh`. A recovery successor more than 7 days later is counted
  as a search. Check `pairing.removed` against what you expect.
- **Searches that keep the current report are not seen.** Since #2684 such a
  search stores none. One that found the same again would count as `kept`,
  but one that now identifies nothing also keeps the report, and its lost
  records are missing too. So on a database written since then a share can
  read too high or too low. Use them only for searches stored before.
- **Only stored reports are seen.** Reports are rebuilt by a regeneration,
  which the container runs when an upgrade needs it and which drops the
  earlier ones: copy the database before upgrading.
- **Listed but not admitted is seen only where a report keeps refused
  answers.** A report keeps a source's refused book answers only when none of
  that source's lanes admitted anything: one admitted record empties the
  refused list. So an earlier record now refused beside another admitted
  record reads as `replaced` when the new record is an exact match, and
  otherwise as `not_listed`, not `listed_not_admitted`.
- **Sample size.** With about 300 measured pairs for a source, 0 drops gives
  a 95% upper bound of about 1%. A rarer dropout cannot be told from zero.
- **Aggregates only.** The output cannot be traced back to a book, so a
  surprising count is investigated in the Library, not from this output.

## Privacy

The output holds source authorities, closed codes and counts. It never holds
a title, author, identifier, path, record id or report id.
