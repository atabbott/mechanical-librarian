"""The match-dropout measurement counts what a real store's report pairs say (#1353).

Every report is built from real adapter answers (Hardcover and Open Library
through mock transports) or the carried-recording fixtures, round-tripped
through the report codec and published through the real repository, so each
outcome is read through the same seams the product uses. The answer times are
set per report, because pairing reads nothing else.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import httpx
import pytest
import scripts.match_dropout_measurement as measurement

from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.application.metadata_report import observe_provider
from mechanical_librarian.domain.metadata_report import (
    PROVIDER_AUTHORITIES,
    LocalClaim,
    MetadataReport,
    ProviderObservation,
    ProviderStatus,
)
from tests.support.audiobook_reports import recorded_dispatch
from tests.support.hardcover_evidence import hardcover_answer
from tests.unit import test_carried_recording_admission as carried
from tests.unit.test_work_route_measurement import (
    _OPEN_LIBRARY_PAYLOAD,
    AUTHOR,
    TITLE,
    _plan,
    _report,
)

_START = 1_700_000_000.0
_DAY = 86_400.0
_OTHER_TITLE = "A Wholly Different Harbour"


def _hardcover(
    day: float, *books: tuple[int, str], status: int = 200
) -> ProviderObservation:
    """Hardcover's audiobook WORK answer on a given day, through the real adapter.

    Each book is (id, title) and credits this target's author; a status other
    than 200 makes every request fail.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status, json={})
        if json.loads(request.content)["operationName"] == "AudioEditions":
            return httpx.Response(200, json={"data": {"editions": []}})
        return httpx.Response(
            200,
            json=hardcover_answer(
                request,
                [],
                [
                    {
                        "id": identity,
                        "title": title,
                        "description": None,
                        "release_date": None,
                        "image": None,
                        "contributions": [
                            {
                                "id": 100,
                                "contribution": None,
                                "author": {"id": 7, "name": AUTHOR},
                            }
                        ],
                        "book_series": [],
                        "taggings": [],
                    }
                    for identity, title in books
                ],
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = HardcoverMetadataProvider(
            "hardcover",
            client,
            262_144,
            clock=lambda: 0.0,
            wall_clock=lambda: _START + day * _DAY,
            sleep=lambda _seconds: None,
            jitter=lambda: 0.0,
        )
        return recorded_dispatch(
            observe_provider("hardcover", "hardcover", provider, _plan()).observation
        )


def _open_library(
    day: float, *, listed: bool = True, status: int = 200
) -> ProviderObservation:
    """Open Library's linked work on a given day, a search without it, or a
    failure of every request when status is not 200."""
    responses = json.loads(
        _OPEN_LIBRARY_PAYLOAD.read_text()
        .replace("Synthetic Journey", TITLE)
        .replace("Example Author", AUTHOR)
    )
    if not listed:
        responses["/search.json"] = {"docs": []}

    def handler(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status, json={})
        return httpx.Response(200, json=responses[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenLibraryMetadataProvider(
            "open_library",
            client,
            262_144,
            pacer=OpenLibraryPacer(sleep=lambda _: None),
            clock=lambda: 0.0,
            wall_clock=lambda: _START + day * _DAY,
        )
        return recorded_dispatch(
            observe_provider(
                "open_library", "open_library", provider, _plan()
            ).observation
        )


def _matched(day: float) -> ProviderObservation:
    return _hardcover(day, (10, TITLE))


def _store(database: Path, *files: tuple[MetadataReport, ...]) -> None:
    """Publish each file's reports in order, each replacing the one before."""
    repository = open_repository(database)
    try:
        for reports in files:
            previous: MetadataReport | None = None
            for report in reports:
                repository.publish(
                    report,
                    lambda: True,
                    None if previous is None else previous.report_id,
                )
                previous = report
    finally:
        repository.close()


def _measure(database: Path) -> dict[str, object]:
    connection = measurement._open_read_only(database)
    try:
        return measurement.assemble_report(measurement.measure(connection))
    finally:
        connection.close()


def _hardcover_outcomes(document: dict[str, object]) -> dict[str, int]:
    sources = cast("dict[str, dict[str, object]]", document["sources"])
    hardcover = sources["hardcover"]
    outcomes = cast("dict[str, dict[str, object]]", hardcover["outcomes"])
    return {
        **{name: cast("int", value["count"]) for name, value in outcomes.items()},
        **cast("dict[str, int]", hardcover["left_out"]),
    }


def _pair_library() -> tuple[tuple[MetadataReport, ...], ...]:
    """One file per outcome, each searched again 30 days later, and two
    drops that the pairing filters must leave out."""
    return (
        (_report("kept", _matched(0)), _report("kept", _matched(30))),
        (_report("gone", _matched(0)), _report("gone", _hardcover(30))),
        (
            _report("refused", _matched(0)),
            _report("refused", _hardcover(30, (10, _OTHER_TITLE))),
        ),
        (
            _report("replaced", _matched(0)),
            _report("replaced", _hardcover(30, (11, TITLE))),
        ),
        (
            _report("failed", _matched(0)),
            _report("failed", _hardcover(30, (10, TITLE), status=503)),
        ),
        # Open Library failed beside the match, so the report a day later is
        # its recovery successor: the drop there is not a search's.
        (
            _report("recovered", _matched(0), _open_library(0, status=503)),
            _report("recovered", _hardcover(1), _open_library(1)),
        ),
        # Nothing failed, so a report three days later is a requested refresh.
        (
            _report("refreshed", _matched(0)),
            _report("refreshed", _hardcover(3)),
        ),
    )


def test_each_outcome_of_a_later_search_is_counted_once(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, *_pair_library())

    document = _measure(database)

    assert _hardcover_outcomes(document) == {
        "kept": 1,
        "replaced": 1,
        "listed_not_admitted": 1,
        "not_listed": 1,
        "source_failed": 1,
        "not_asked": 0,
        "answer_held": 0,
        "refused_list_truncated": 0,
    }
    assert document["pairing"] == {
        "reports": 14,
        "current_reports": 7,
        "files": 7,
        "reports_without_time": 0,
        "consecutive_pairs": 7,
        "removed": {
            "no_new_answer": 0,
            "recovery_successor": 1,
            "requested_refresh": 1,
            "prior_unmatched": 0,
        },
        "measured": 5,
        "completed_by_recovery": 0,
    }
    hardcover = cast("dict[str, dict[str, object]]", document["sources"])["hardcover"]
    assert hardcover["prior_matches"] == 5
    assert hardcover["answered"] == 4
    not_listed = cast("dict[str, object]", hardcover["outcomes"])["not_listed"]
    assert not_listed == {
        "count": 1,
        "share": 0.25,
        "wilson_low": 0.0456,
        "wilson_high": 0.6994,
    }
    assert hardcover["answer_interval_days"] == {
        **dict.fromkeys(measurement.AGE_LABELS, 0),
        "30_to_90": 4,
    }
    assert hardcover["prior_answer_age_days"] == {
        **dict.fromkeys(measurement.AGE_LABELS, 0),
        "under_1": 4,
    }
    assert document["books"] == {
        "searches": 5,
        "identified": 2,
        "identified_lost_source": 0,
        "identified_lost_source_not_listed": 0,
        "identified_nothing": 3,
        "identified_nothing_every_match_not_listed": 1,
        "identified_nothing_source_failed": 1,
    }
    assert document["recording_carry"] == {
        "pairs": 0,
        **dict.fromkeys(measurement.CARRY_OUTCOMES, 0),
    }


def test_a_negative_control_counts_exactly_one_drop(tmp_path: Path) -> None:
    """Kept searches, filtered drops and one real drop give a drop count of 1."""
    database = tmp_path / "application.sqlite3"
    _store(
        database,
        (
            _report("steady", _matched(0)),
            _report("steady", _matched(30)),
            _report("steady", _matched(60)),
        ),
        (
            _report("dropped", _matched(0)),
            _report("dropped", _matched(30)),
            _report("dropped", _hardcover(60)),
            # Found again two days later: a refresh, not a scheduled search.
            _report("dropped", _matched(62)),
        ),
        (
            _report("recovered", _matched(0), _open_library(0, status=503)),
            _report("recovered", _hardcover(2), _open_library(2)),
        ),
    )

    document = _measure(database)

    outcomes = _hardcover_outcomes(document)
    assert outcomes["not_listed"] == 1
    assert outcomes["kept"] == 3
    assert sum(outcomes[name] for name in measurement.OUTCOMES) == 4
    pairing = cast("dict[str, object]", document["pairing"])
    assert pairing["removed"] == {
        "no_new_answer": 0,
        "recovery_successor": 1,
        "requested_refresh": 1,
        "prior_unmatched": 0,
    }


def test_a_book_that_keeps_one_source_but_loses_another_is_counted(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    _store(
        database,
        (
            _report("two", _matched(0), _open_library(0)),
            _report("two", _matched(40), _open_library(40, listed=False)),
        ),
    )

    document = _measure(database)

    sources = cast("dict[str, dict[str, object]]", document["sources"])
    assert set(sources) == {"hardcover", "open_library"}
    open_library = cast("dict[str, dict[str, object]]", sources["open_library"])
    assert open_library["outcomes"]["not_listed"]["count"] == 1
    assert _hardcover_outcomes(document)["kept"] == 1
    books = cast("dict[str, int]", document["books"])
    assert books["identified"] == 1
    assert books["identified_lost_source"] == 1
    assert books["identified_lost_source_not_listed"] == 1
    assert books["identified_nothing"] == 0


def test_a_held_answer_is_left_out_and_its_age_shows(tmp_path: Path) -> None:
    """A later report holding Hardcover's earlier answer did not ask it again."""
    database = tmp_path / "application.sqlite3"
    held = _matched(0)
    _store(
        database,
        (
            _report("held", held, _open_library(0)),
            _report("held", held, _open_library(30)),
            _report("held", _matched(45), _open_library(45)),
        ),
    )

    document = _measure(database)

    outcomes = _hardcover_outcomes(document)
    assert outcomes["answer_held"] == 1
    assert outcomes["kept"] == 1
    hardcover = cast("dict[str, dict[str, object]]", document["sources"])["hardcover"]
    # The second report held the day-0 answer, 30 days old when it was made.
    assert hardcover["prior_answer_age_days"]["30_to_90"] == 1
    assert hardcover["answer_interval_days"]["30_to_90"] == 1


@pytest.mark.parametrize(("listed", "outcome"), ((False, "not_listed"), (True, "kept")))
def test_a_search_completed_by_recovery_is_compared_once(
    tmp_path: Path, listed: bool, outcome: str
) -> None:
    """A rate-limited search's recovery answer is compared with the search
    before it, so a drop it shows is counted, once, and not left out."""
    database = tmp_path / "application.sqlite3"
    recovered = _matched(90.1) if listed else _hardcover(90.1)
    _store(
        database,
        (
            _report("limited", _matched(0)),
            _report("limited", _hardcover(90, (10, TITLE), status=429)),
            _report("limited", recovered),
        ),
    )

    document = _measure(database)

    outcomes = _hardcover_outcomes(document)
    assert outcomes[outcome] == 1
    assert sum(outcomes.values()) == 1
    pairing = cast("dict[str, object]", document["pairing"])
    assert pairing["removed"] == {
        "no_new_answer": 0,
        "recovery_successor": 1,
        "requested_refresh": 0,
        "prior_unmatched": 0,
    }
    assert (pairing["measured"], pairing["completed_by_recovery"]) == (1, 1)
    hardcover = cast("dict[str, dict[str, object]]", document["sources"])["hardcover"]
    assert hardcover["prior_matches"] == 1


def test_pairs_without_a_new_answer_or_an_earlier_match_are_removed(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    _store(
        database,
        # Re-prepared from held answers: no answer newer than the first report.
        (
            _report("held", _matched(0), _open_library(0)),
            _report("held", _matched(0), _open_library(-1)),
        ),
        # Nothing matched before, so nothing could drop.
        (_report("late", _hardcover(0)), _report("late", _matched(30))),
    )

    document = _measure(database)

    pairing = cast("dict[str, object]", document["pairing"])
    assert pairing["removed"] == {
        "no_new_answer": 1,
        "recovery_successor": 0,
        "requested_refresh": 0,
        "prior_unmatched": 1,
    }
    assert pairing["measured"] == 0
    assert document["sources"] == {}


def test_a_truncated_refused_list_and_an_absent_source_are_left_out(
    tmp_path: Path,
) -> None:
    refused = _hardcover(
        30, *((20 + index, f"{_OTHER_TITLE} {index}") for index in range(5))
    )
    # One refused record past the bound, as a union over several lanes keeps.
    truncated = replace(
        refused,
        identity_refused_candidates=refused.identity_refused_candidates[1:],
        identity_refused_truncated=1,
    )
    database = tmp_path / "application.sqlite3"
    _store(
        database,
        (_report("bounded", _matched(0)), _report("bounded", truncated)),
        (
            _report("absent", _matched(0), _open_library(0)),
            _report("absent", _open_library(30)),
        ),
    )

    document = _measure(database)

    outcomes = _hardcover_outcomes(document)
    assert outcomes["refused_list_truncated"] == 1
    assert outcomes["not_asked"] == 1
    assert sum(outcomes[name] for name in measurement.OUTCOMES) == 0


def _carried_report(
    day: float, claims: tuple[LocalClaim, ...], observation: ProviderObservation
) -> MetadataReport:
    """A carried-recording fixture report whose catalogue answered on that day."""
    accessed = datetime.fromtimestamp(_START + day * _DAY, UTC)
    stamped = replace(
        observation,
        accessed_at=accessed.isoformat(timespec="microseconds").replace("+00:00", "Z"),
    )
    report = carried._report(claims, (stamped,))
    return MetadataReport.from_json(report.to_json())


def test_the_recording_carry_sentinel_counts_verified_and_refuted(
    tmp_path: Path,
) -> None:
    fresh = carried._claims(carried=None)
    claims = carried._claims()
    product = carried._candidate("audible", (carried._CARRIED,))
    database = tmp_path / "application.sqlite3"
    _store(
        database,
        (
            _carried_report(0, fresh, carried._catalogue(fresh, search=(product,))),
            _carried_report(30, claims, carried._catalogue(claims, carried=(product,))),
            _carried_report(
                60, claims, carried._catalogue(claims, carried=ProviderStatus.NO_MATCH)
            ),
        ),
    )

    document = _measure(database)

    assert document["recording_carry"] == {
        "pairs": 2,
        "verified": 1,
        "kept_unverified": 0,
        "refuted": 1,
        "not_carried": 0,
    }
    # The catalogue product is also the book's exact work match: verified, it
    # is kept; refuted, the catalogue answered without it.
    catalogue = cast("dict[str, dict[str, object]]", document["sources"])
    outcomes = cast(
        "dict[str, dict[str, int]]", catalogue["audible_catalog"]["outcomes"]
    )
    assert (outcomes["kept"]["count"], outcomes["not_listed"]["count"]) == (1, 1)


def _strings(value: object) -> set[str]:
    if isinstance(value, dict):
        mapping = cast("dict[object, object]", value)
        return {
            *(str(key) for key in mapping),
            *(item for child in mapping.values() for item in _strings(child)),
        }
    if isinstance(value, list):
        return {
            item for child in cast("list[object]", value) for item in _strings(child)
        }
    return {value} if isinstance(value, str) else set()


_VOCABULARY = frozenset(
    {
        measurement.MATCH_DROPOUT_MEASUREMENT_SCHEMA,
        *measurement.OUTCOMES,
        *measurement.LEFT_OUT,
        *measurement.REMOVALS,
        *measurement.CARRY_OUTCOMES,
        *measurement.AGE_LABELS,
        *(name for name in PROVIDER_AUTHORITIES if name is not None),
        measurement.UNATTRIBUTED,
        "answer_interval_days",
        "answered",
        "books",
        "completed_by_recovery",
        "consecutive_pairs",
        "count",
        "current_reports",
        "files",
        "identified",
        "identified_lost_source",
        "identified_lost_source_not_listed",
        "identified_nothing",
        "identified_nothing_every_match_not_listed",
        "identified_nothing_source_failed",
        "left_out",
        "measured",
        "minimum_gap_days",
        "outcomes",
        "pairing",
        "pairs",
        "prior_answer_age_days",
        "prior_matches",
        "recording_carry",
        "removed",
        "reports",
        "reports_without_time",
        "schema",
        "searches",
        "share",
        "sources",
        "wilson_high",
        "wilson_low",
    }
)


def test_main_is_read_only_and_prints_aggregates_only(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, *_pair_library())
    before = hashlib.sha256(database.read_bytes()).hexdigest()

    stdout = io.StringIO()
    assert measurement.main(["--database", str(database)], stdout) == 0

    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    connection = measurement._open_read_only(database)
    try:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("CREATE TABLE probe(value)")
    finally:
        connection.close()
    output = stdout.getvalue()
    document = json.loads(output)
    assert document["schema"] == "match-dropout-measurement-v1"
    assert document["minimum_gap_days"] == 7
    assert _strings(document) <= _VOCABULARY
    for secret in (
        TITLE,
        AUTHOR,
        _OTHER_TITLE,
        '"primary"',
        '"audio"',
        "hardcover-work",
        "OL5W",
        "report_",
        hashlib.sha256(b"kept").hexdigest(),
        "2023-",
        str(tmp_path),
    ):
        assert secret not in output


def test_main_refuses_a_missing_or_unreadable_store(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="names no application database"):
        measurement.main(["--database", str(tmp_path / "absent.sqlite3")])
    foreign = tmp_path / "foreign.sqlite3"
    sqlite3.connect(foreign).close()
    with pytest.raises(SystemExit, match="checkout can read"):
        measurement.main(["--database", str(foreign)], io.StringIO())


def test_an_empty_store_prints_zero_counts_and_no_interval(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    open_repository(database).close()

    document = _measure(database)

    assert document["sources"] == {}
    assert cast("dict[str, int]", document["pairing"])["measured"] == 0
    assert measurement.wilson_interval(0, 0) is None
    low, high = cast("tuple[float, float]", measurement.wilson_interval(0, 300))
    # Plan risk 9: 0 drops in 300 pairs bounds the rate near 1%.
    assert low == pytest.approx(0.0, abs=1e-12)
    assert 0.012 < high < 0.013
