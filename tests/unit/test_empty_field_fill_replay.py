"""The offline empty-field fill replay (#1311) over a synthetic application store.

Every report is built with the one-proven-record builders in
``tests/support/proven_record_reports.py`` and stored through the real
repository in ``tmp_path``; no snapshot data is used. The "before" side of a
comparison is main's build. One process cannot import main, so a test that
needs main's verdict states it in a main-side file made from this build's
emission, with only the verdict main gave changed.
"""

from __future__ import annotations

import hashlib
import io
import json
import stat
from pathlib import Path

import pytest
from scripts import empty_field_fill_replay as replay

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    canonical_json,
    report_content_address,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.proven_record_reports import (
    _TITLE,
    _audio_record,
    _audiobook,
    _candidate,
    _ebook,
)

_MAIN_SERIES_REASON = "target_work_applicability_unproved"


def _as_item(report: MetadataReport, item: str) -> MetadataReport:
    """The same report for another library item, so each is its own case."""
    data = json.loads(report.to_json())
    data["target"]["item"] = item
    data.pop("report_id")
    data["report_id"] = report_content_address(data)
    return MetadataReport.from_json(canonical_json(data))


def _store(path: Path, reports: dict[str, MetadataReport]) -> Path:
    repository = open_repository(path)
    try:
        for name, report in reports.items():
            stored = _as_item(report, f"item-{name}")
            repository.publish(stored, lambda: True)
            proposal = evaluate_report(stored)
            repository.publish_proposal(proposal)
            repository.admit_review_case(proposal)
    finally:
        repository.close()
    return path


def _reports() -> dict[str, MetadataReport]:
    return {
        # The ISBN lane proves the catalogue record; another record with the
        # same claims reached no lane and so proves nothing. On main it kept
        # the series from filling; under the new rule it no longer blocks.
        "agreeing": _ebook(_candidate("catalogue"), _candidate("other-0")),
        "audiobook": _audiobook(_audio_record("other-0")),
    }


def _run(*argv: str) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    code = replay.main(list(argv), stdout=stdout, stderr=stderr)
    return code, stdout.getvalue(), stderr.getvalue()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _emit(database: Path, output: Path) -> dict[str, object]:
    code, stdout, stderr = _run(
        "emit", "--database", str(database), "--output", str(output)
    )
    assert (code, stderr) == (0, ""), stderr
    loaded: dict[str, object] = json.loads(output.read_text(encoding="utf-8"))
    return loaded


def _as_main(
    emitted: dict[str, object], path: Path, *, series_reason: str | None
) -> Path:
    """A main-side file: this build's emission, with main's series verdict
    for the agreeing ebook when ``series_reason`` is given."""
    document = json.loads(json.dumps(emitted))
    document["rule"] = replay.BEFORE_RULE
    if series_reason is not None:
        for work in document["works"].values():
            if work["medium"] == "ebook":
                work["fields"]["series"].update(
                    outcome="abstain",
                    reason=series_reason,
                    digest=None,
                    value=None,
                )
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _strings(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {s for item in value.values() for s in _strings(item)}
    if isinstance(value, list):
        return {s for item in value for s in _strings(item)}
    return {value} if isinstance(value, str) else set()


@pytest.fixture
def compared(tmp_path: Path) -> tuple[Path, dict[str, object], Path]:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    emitted = _emit(database, after)
    before = _as_main(
        emitted, tmp_path / "before.json", series_reason=_MAIN_SERIES_REASON
    )
    detail = tmp_path / "detail.json"
    code, stdout, stderr = _run(
        "compare",
        "--before",
        str(before),
        "--after",
        str(after),
        "--detail",
        str(detail),
    )
    assert (code, stderr) == (0, ""), stderr
    return database, json.loads(stdout), detail


def test_this_build_states_the_new_rule() -> None:
    assert replay.this_rule() == replay.AFTER_RULE


def test_a_series_is_newly_filled_beside_an_agreeing_record_that_proves_nothing(
    tmp_path: Path,
    compared: tuple[Path, dict[str, object], Path],
) -> None:
    _database, document, detail = compared
    fields = document["fields"]
    assert isinstance(fields, dict)
    ebook = fields["ebook"]
    assert ebook["series"]["newly_filled"] == 1
    assert ebook["series"]["still_not_filled"] == 0
    assert ebook["description_fill"]["filled_same_value"] == 1
    assert ebook["genres"]["filled_same_value"] == 1
    assert sum(ebook["series"][change] for change in replay.CHANGES) == 1
    assert document["reports"] == {
        "read": 2,
        "replayed": 2,
        "not_replayed": {
            "before": dict.fromkeys(replay.NOT_REPLAYED, 0),
            "after": dict.fromkeys(replay.NOT_REPLAYED, 0),
        },
        "replayed_by_one_build_only": 0,
    }
    assert document["refusals_before"]["ebook"]["series"] == {_MAIN_SERIES_REASON: 1}

    written = json.loads(detail.read_text(encoding="utf-8"))
    newly = written["newly_filled"]["series"]
    assert newly["total"] == 1
    (entry,) = newly["sample"]
    assert entry["title"] == _TITLE
    assert entry["medium"] == "ebook"
    assert entry["before"] is None
    assert entry["after"] == [{"name": "Slough House", "sequence": "3"}]
    assert entry["before_reason"] == _MAIN_SERIES_REASON
    assert {record["provider"] for record in entry["records_after"]} == {
        "catalogue",
        "other-0",
    }
    assert all(record["states_value"] for record in entry["records_after"])


def test_the_aggregate_holds_no_title(
    compared: tuple[Path, dict[str, object], Path],
) -> None:
    _database, document, _detail = compared
    strings = _strings(document)
    assert strings <= replay.vocabulary()
    assert _TITLE not in json.dumps(document)
    assert "catalogue" not in strings


def test_a_string_outside_the_vocabulary_raises() -> None:
    with pytest.raises(replay.Refusal):
        replay.require_aggregate({"fields": {_TITLE: 1}})
    with pytest.raises(replay.Refusal):
        replay.require_aggregate({"fields": "x"})
    with pytest.raises(replay.Refusal):
        replay.require_aggregate({"fields": -1})
    replay.require_aggregate({"fields": {"ebook": {"series": {"newly_filled": 1}}}})


def test_the_detail_file_is_created_owner_only(
    compared: tuple[Path, dict[str, object], Path],
) -> None:
    _database, document, detail = compared
    assert document["detail_written"] is True
    assert stat.S_IMODE(detail.stat().st_mode) == 0o600


def test_an_existing_detail_path_is_refused(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    before = _as_main(
        _emit(database, after), tmp_path / "before.json", series_reason=None
    )
    detail = tmp_path / "detail.json"
    detail.write_text("kept", encoding="utf-8")

    code, stdout, stderr = _run(
        "compare",
        "--before",
        str(before),
        "--after",
        str(after),
        "--detail",
        str(detail),
    )

    assert (code, stdout) == (2, "")
    assert stderr == "empty-field-fill-replay: detail path already exists\n"
    assert detail.read_text(encoding="utf-8") == "kept"


def test_the_emission_is_owner_only_and_never_replaced(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    output = tmp_path / "after.json"
    _emit(database, output)
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    kept = output.read_bytes()

    code, stdout, stderr = _run(
        "emit", "--database", str(database), "--output", str(output)
    )

    assert (code, stdout) == (2, "")
    assert stderr == "empty-field-fill-replay: output path already exists\n"
    assert output.read_bytes() == kept


def test_the_database_is_unchanged_byte_for_byte(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    before = _digest(database)
    names = sorted(path.name for path in tmp_path.iterdir())

    emitted = _emit(database, tmp_path / "after.json")

    assert _digest(database) == before
    assert emitted["database_sha256"] == before
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(
        [*names, "after.json"]
    )


@pytest.mark.parametrize(
    ("text", "reason"),
    (
        ('{"schema_version": "metadata-report-v94"}', "schema_unsupported"),
        ("[]", "schema_unsupported"),
        (f'{{"schema_version": "{replay.REPORT_SCHEMA}"}}', "replay_failed"),
        ("not json", "replay_failed"),
    ),
    ids=("previous_schema", "not_an_object", "unparseable_current", "not_json"),
)
def test_a_report_on_another_schema_is_not_replayed(text: str, reason: str) -> None:
    emission = replay.Emission()
    replay.emit_report(text, emission)
    assert emission.read == 1
    assert dict(emission.not_replayed) == {reason: 1}
    assert emission.works == {}


def test_comparing_files_from_different_databases_is_refused(tmp_path: Path) -> None:
    first = _store(tmp_path / "first.sqlite3", _reports())
    second = _store(tmp_path / "second.sqlite3", {"agreeing": _reports()["agreeing"]})
    after = tmp_path / "after.json"
    _emit(first, after)
    before = _as_main(
        _emit(second, tmp_path / "other.json"),
        tmp_path / "before.json",
        series_reason=None,
    )

    code, stdout, stderr = _run(
        "compare", "--before", str(before), "--after", str(after)
    )

    assert (code, stdout) == (2, "")
    assert stderr == "empty-field-fill-replay: the files read different databases\n"


def test_two_emissions_of_the_new_rule_are_refused(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    _emit(database, after)
    again = tmp_path / "again.json"
    _emit(database, again)

    code, stdout, stderr = _run(
        "compare", "--before", str(again), "--after", str(after)
    )

    assert (code, stdout) == (2, "")
    assert stderr == (
        "empty-field-fill-replay: --before must come from main's build "
        "and --after from this one's\n"
    )
