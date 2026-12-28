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

from mechanical_librarian.adapters.persistence import schema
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
    _linked,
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
    emitted: dict[str, object],
    path: Path,
    item: str | None = None,
    **fields: dict[str, object],
) -> Path:
    """A main-side file: this build's emission at main's rule and derived
    version, with main's verdict for each named field of ``item-<item>``."""
    document = json.loads(json.dumps(emitted))
    document["rule"] = replay.BEFORE_RULE
    document["derived_version"] = replay.MAIN_DERIVED_VERSION
    document["source_changed"] = False
    for key, work in document["works"].items():
        if item is not None and json.loads(key)[2] == f"item-{item}":
            for name, verdict in fields.items():
                work["fields"][name].update(verdict)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _abstained(reason: str) -> dict[str, object]:
    return {"outcome": "abstain", "reason": reason, "digest": None, "value": None}


def _projected(value: object) -> dict[str, object]:
    return {
        "outcome": "projected",
        "reason": None,
        "left_to_owner": None,
        "digest": "0" * 64,
        "value": value,
    }


def _compare(
    tmp_path: Path,
    reports: dict[str, MetadataReport],
    item: str | None = None,
    *,
    detail: bool = True,
    **fields: dict[str, object],
) -> tuple[dict[str, object], dict[str, object] | None]:
    database = _store(tmp_path / "application.sqlite3", reports)
    after = tmp_path / "after.json"
    before = _as_main(_emit(database, after), tmp_path / "before.json", item, **fields)
    written = tmp_path / "detail.json"
    code, stdout, stderr = _run(
        "compare",
        "--before",
        str(before),
        "--after",
        str(after),
        *(("--detail", str(written)) if detail else ()),
    )
    assert (code, stderr) == (0, ""), stderr
    return json.loads(stdout), (
        json.loads(written.read_text(encoding="utf-8")) if detail else None
    )


def _changes(**counts: int) -> dict[str, int]:
    return {change: counts.get(change, 0) for change in replay.CHANGES}


def _strings(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {s for item in value.values() for s in _strings(item)}
    if isinstance(value, list):
        return {s for item in value for s in _strings(item)}
    return {value} if isinstance(value, str) else set()


@pytest.fixture
def compared(tmp_path: Path) -> tuple[dict[str, object], dict[str, object]]:
    document, detail = _compare(
        tmp_path,
        _reports(),
        "agreeing",
        series=_abstained(_MAIN_SERIES_REASON),
    )
    assert detail is not None
    return document, detail


def test_this_build_states_the_new_rule() -> None:
    assert replay.this_rule() == replay.AFTER_RULE


def test_a_series_is_newly_filled_beside_an_agreeing_record_that_proves_nothing(
    compared: tuple[dict[str, object], dict[str, object]],
) -> None:
    document, detail = compared
    ebook = document["fields"]["ebook"]
    assert ebook["series"]["automatic"] == _changes(newly_filled=1)
    assert ebook["series"]["projected"] == _changes(newly_filled=1)
    assert ebook["description_fill"]["automatic"] == _changes(filled_same_value=1)
    assert ebook["genres"]["automatic"] == _changes(filled_same_value=1)
    assert document["audiobook_automatic"] == {
        name: _changes(filled_same_value=1) for name in replay.FIELDS
    }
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
    assert (document["derived_version_before"], document["derived_version_after"]) == (
        replay.MAIN_DERIVED_VERSION,
        schema.DERIVED_VERSION,
    )

    newly = detail["newly_filled"]["series"]
    assert newly["total"] == 1
    (entry,) = newly["sample"]
    assert entry["title"] == _TITLE
    assert entry["medium"] == "ebook"
    assert entry["before"] is None
    assert entry["after"] == [{"name": "Slough House", "sequence": "3"}]
    assert entry["before_reason"] == _MAIN_SERIES_REASON
    assert entry["after_left_to_owner"] is None
    assert {record["provider"] for record in entry["records_after"]} == {
        "catalogue",
        "other-0",
    }
    assert all(record["states_value"] for record in entry["records_after"])


def test_a_field_no_longer_filled_is_counted_and_listed(tmp_path: Path) -> None:
    document, detail = _compare(
        tmp_path,
        {"unproved": _ebook(None, _candidate("other-0"))},
        "unproved",
        genres=_projected(["Mystery", "Thriller"]),
    )
    genres = document["fields"]["ebook"]["genres"]
    assert genres["automatic"] == _changes(no_longer_filled=1)
    assert document["refusals_after"]["ebook"]["genres"] == {
        "target_work_applicability_unproved": 1
    }
    listed = detail["no_longer_filled"]["genres"]
    assert listed["total"] == 1
    assert listed["entries"][0]["before"] == ["Mystery", "Thriller"]
    assert listed["entries"][0]["after"] is None


def test_a_field_filled_with_a_different_value_is_counted_and_listed(
    tmp_path: Path,
) -> None:
    document, detail = _compare(
        tmp_path,
        {"agreeing": _reports()["agreeing"]},
        "agreeing",
        description_fill=_projected("Another description."),
    )
    description = document["fields"]["ebook"]["description_fill"]
    assert description["automatic"] == _changes(filled_different_value=1)
    listed = detail["filled_different_value"]["description_fill"]
    assert listed["total"] == 1
    assert listed["entries"][0]["before"] == "Another description."


def test_a_set_field_whose_verdict_changed_is_counted_apart(tmp_path: Path) -> None:
    document, detail = _compare(
        tmp_path,
        {"set": _ebook(_candidate("catalogue"), populated=True)},
        "set",
        series=_projected([{"name": "Other", "sequence": "2"}]),
    )
    ebook = document["fields"]["ebook"]
    assert ebook["target_held_changed"] == {
        "series": 1,
        "description_fill": 0,
        "genres": 0,
    }
    assert ebook["series"]["automatic"] == _changes()
    assert detail["target_held_changed"]["series"]["total"] == 1


def test_a_value_automatic_leaves_to_the_owner_is_not_counted_as_written(
    tmp_path: Path,
) -> None:
    document, detail = _compare(
        tmp_path,
        {"linked": _linked()},
        "linked",
        series=_abstained(_MAIN_SERIES_REASON),
    )
    series = document["fields"]["ebook"]["series"]
    assert series["projected"] == _changes(newly_filled=1)
    assert series["automatic"] == _changes(still_not_filled=1)
    left = document["left_to_owner_after"]["ebook"]
    assert left == {name: {"owner_link_unqualified": 1} for name in replay.FIELDS}
    assert detail["newly_filled"]["series"]["total"] == 0


def test_an_unlisted_reason_is_counted_without_its_text(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    emitted = _emit(database, after)
    before = _as_main(emitted, tmp_path / "before.json")
    for work in emitted["works"].values():
        if work["medium"] == "ebook":
            work["fields"]["series"].update(_abstained("a_reason_no_build_has"))
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(emitted), encoding="utf-8")

    code, stdout, stderr = _run(
        "compare", "--before", str(before), "--after", str(changed)
    )

    assert (code, stderr) == (0, "")
    document = json.loads(stdout)
    assert document["refusals_after"]["ebook"]["series"] == {"unlisted_reason": 1}
    assert "a_reason_no_build_has" not in stdout


def test_compare_without_detail_writes_nothing(tmp_path: Path) -> None:
    document, detail = _compare(tmp_path, _reports(), detail=False)
    assert detail is None
    assert document["detail_written"] is False
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "after.json",
        "application.sqlite3",
        "before.json",
    ]


def test_the_sample_past_its_size_is_the_same_every_run() -> None:
    entries: list[dict[str, object]] = [{"title": str(index)} for index in range(50)]
    first = replay.sample(entries, 40)
    again = replay.sample(list(entries), 40)
    assert first == again
    assert first["total"] == 50
    chosen = first["sample"]
    assert isinstance(chosen, list) and len(chosen) == 40
    assert len({entry["title"] for entry in chosen}) == 40
    assert chosen != entries[:40]
    assert replay.sample(entries[:3], 40) == {"total": 3, "sample": entries[:3]}


def test_the_aggregate_holds_no_title(
    compared: tuple[dict[str, object], dict[str, object]],
) -> None:
    document, _detail = compared
    strings = _strings(document) - {
        value
        for value in (document["commit_before"], document["commit_after"])
        if isinstance(value, str)
    }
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
    with pytest.raises(replay.Refusal):
        replay.require_aggregate({"commit_before": _TITLE})
    replay.require_aggregate({"fields": {"ebook": {"series": {"newly_filled": 1}}}})
    replay.require_aggregate({"commit_before": "a" * 40, "commit_after": None})


def test_the_detail_file_is_created_owner_only(tmp_path: Path) -> None:
    _compare(tmp_path, _reports())
    detail = tmp_path / "detail.json"
    assert stat.S_IMODE(detail.stat().st_mode) == 0o600
    assert json.loads(detail.read_text(encoding="utf-8"))["schema"] == (
        replay.DETAIL_SCHEMA
    )


def test_a_main_side_emission_at_another_derived_version_is_refused(
    tmp_path: Path,
) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    before = _as_main(_emit(database, after), tmp_path / "before.json")
    document = json.loads(before.read_text(encoding="utf-8"))
    document["derived_version"] = replay.MAIN_DERIVED_VERSION - 1
    before.write_text(json.dumps(document), encoding="utf-8")

    code, stdout, stderr = _run(
        "compare", "--before", str(before), "--after", str(after)
    )

    assert (code, stdout) == (2, "")
    assert stderr == (
        "empty-field-fill-replay: --before is not from main's build at derived "
        f"version {replay.MAIN_DERIVED_VERSION}\n"
    )


def test_the_emission_records_its_build(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    emitted = _emit(database, tmp_path / "after.json")
    assert emitted["rule"] == replay.AFTER_RULE
    assert emitted["derived_version"] == schema.DERIVED_VERSION
    commit, _changed = replay.build_commit()
    assert emitted["commit"] == commit


def test_an_after_file_from_another_commit_is_refused(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    before = _as_main(_emit(database, after), tmp_path / "before.json")
    document = json.loads(after.read_text(encoding="utf-8"))
    document["commit"] = "a" * 40
    after.write_text(json.dumps(document), encoding="utf-8")

    code, stdout, stderr = _compare_files(before, after)

    assert (code, stdout) == (2, "")
    assert "not from this checkout's build" in stderr


def test_an_existing_detail_path_is_refused(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    before = _as_main(_emit(database, after), tmp_path / "before.json")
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


def _after_edit(after: Path, item: str, name: str, **verdict: object) -> None:
    """Edit one field of ``item-<item>`` in an emitted file, as ``_as_main`` does."""
    document = json.loads(after.read_text(encoding="utf-8"))
    for key, work in document["works"].items():
        if json.loads(key)[2] == f"item-{item}":
            work["fields"][name].update(verdict)
    after.write_text(json.dumps(document), encoding="utf-8")


def _compare_files(before: Path, after: Path) -> tuple[int, str, str]:
    return _run("compare", "--before", str(before), "--after", str(after))


def test_a_projection_left_to_the_owner_is_split_from_the_automatic_count(
    tmp_path: Path,
) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    before = _as_main(
        _emit(database, after),
        tmp_path / "before.json",
        "audiobook",
        series=_abstained(_MAIN_SERIES_REASON),
    )
    _after_edit(after, "audiobook", "series", left_to_owner="automatic_unqualified")

    code, stdout, stderr = _compare_files(before, after)

    assert (code, stderr) == (0, "")
    document = json.loads(stdout)
    assert document["audiobook_automatic"]["series"]["still_not_filled"] == 1
    series = document["fields"]["audiobook"]["series"]
    assert series["projected"]["newly_filled"] == 1
    assert series["automatic"]["still_not_filled"] == 1
    assert document["left_to_owner_after"]["audiobook"]["series"] == {
        "automatic_unqualified": 1
    }


def test_a_main_side_with_changed_code_is_refused(tmp_path: Path) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    before = _as_main(_emit(database, after), tmp_path / "before.json")
    document = json.loads(before.read_text(encoding="utf-8"))
    document["source_changed"] = True
    before.write_text(json.dumps(document), encoding="utf-8")

    code, stdout, stderr = _compare_files(before, after)

    assert (code, stdout) == (2, "")
    assert stderr == (
        "empty-field-fill-replay: --before comes from a main checkout with "
        "changed code\n"
    )


@pytest.mark.parametrize("changed", (False, True))
def test_the_after_sides_changed_code_is_shown_as_a_flag(
    tmp_path: Path, changed: bool
) -> None:
    database = _store(tmp_path / "application.sqlite3", _reports())
    after = tmp_path / "after.json"
    before = _as_main(_emit(database, after), tmp_path / "before.json")
    document = json.loads(after.read_text(encoding="utf-8"))
    document["source_changed"] = changed
    after.write_text(json.dumps(document), encoding="utf-8")

    code, stdout, stderr = _compare_files(before, after)

    assert (code, stderr) == (0, "")
    assert json.loads(stdout)["source_changed_after"] is changed
