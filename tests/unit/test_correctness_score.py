"""The library-correctness score from the sheet's labels (#2778).

The estimate is checked against a hand-computed case of the research
simulation's ``strat_wilson_neff``; the reading of labels runs against the
product-built store the sheet's tests use.
"""

from __future__ import annotations

import hashlib
import io
import json
from collections import Counter
from pathlib import Path
from typing import Any, cast

import pytest
import scripts.correctness_sample as correctness
import scripts.correctness_score as score
import scripts.hardcover_series_sample as series_sample

from tests.support.correctness_stores import (
    CURRENT_TITLE,
    SOURCE_TITLE,
    audiobook_tags_store,
    decision_store,
)

GONE = hashlib.sha256(b"a work no longer in the library").hexdigest()


def test_the_estimate_matches_a_hand_computed_case() -> None:
    """Owner 10, changed 20 (3 of 4 right), kept 30 (5 of 5 right, no
    variance) and none 40 (unlabelled); 2 owner works in the sample.

    est = 0.1 + 0.2 * 0.75 + 0.3 * 1 + 0.4 * 0.5 = 0.75
    var = 0.2² * 0.75 * 0.25 / 3 * (1 - 4/20) + 0 + 0.4² * 0.25 = 0.042
    n = 4 + 5 + 2 = 11; n_eff = min(0.75 * 0.25 / 0.042, 50 * 11) = 4.4643
    """
    tally = score.Tally(
        population=Counter(owner=10, changed=20, kept=30, none=40, needs_you=7),
        checked=Counter(changed=4, kept=5),
        wrong=Counter(changed=1),
        owner_sampled=2,
    )

    result = score.estimate(tally)

    assert result is not None
    assert result.share == pytest.approx(0.75)
    assert result.effective == pytest.approx(0.1875 / 0.042)
    assert result.range == pytest.approx((0.318004, 0.950743), abs=1e-6)


def test_no_variance_falls_back_to_the_labelled_works() -> None:
    tally = score.Tally(
        population=Counter(owner=5, changed=10),
        checked=Counter(changed=10),
        owner_sampled=1,
    )

    result = score.estimate(tally)

    assert result is not None
    assert result.share == 1.0
    assert result.effective == 11.0
    low, high = cast("tuple[float, float]", result.range)
    assert 0.7 < low < high <= 1.0
    assert score.estimate(score.Tally(population=Counter(none=3))) is None


def _labels(path: Path, works: list[dict[str, object]]) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": correctness.LABELS_SCHEMA,
                "sample_code": "0" * 64,
                "seed": correctness.DEFAULT_SEED,
                "size": correctness.DEFAULT_SIZE,
                "works": works,
            }
        ),
        encoding="utf-8",
    )
    return path


def _labelled(tmp_path: Path) -> tuple[Path, Path]:
    """The decision store, and labels on two of its works, a skipped one and
    one the copy no longer holds."""
    database = tmp_path / "application.sqlite3"
    decision_store(database)
    works = {work.item_id: work for work in correctness.read_copy(database)}

    def label(item: str, field: str, answer: str) -> dict[str, str]:
        digest = works[item].fields[field].digest
        return {"digest": cast("str", digest), "answer": answer}

    labels = _labels(
        tmp_path / "labels.json",
        [
            {
                "key": works["a"].key,
                "status": "checked",
                "seconds": 100,
                "fields": {
                    "title": label("a", "title", "right"),
                    "authors": label("a", "authors", "wrong"),
                    "subtitle": label("a", "subtitle", "not_sure"),
                    # The value changed since the owner checked it.
                    "description": {"digest": "f" * 64, "answer": "right"},
                },
            },
            {
                "key": works["b"].key,
                "status": "checked",
                "seconds": 200,
                "fields": {"authors": label("b", "authors", "right")},
            },
            {"key": works["c"].key, "status": "skipped", "seconds": 30, "fields": {}},
            {"key": GONE, "status": "checked", "seconds": 50, "fields": {}},
        ],
    )
    return database, labels


def _score(database: Path, labels: Path, *extra: str) -> str:
    stdout = io.StringIO()
    assert (
        score.main(
            ["--labels", str(labels), "--database", str(database), *extra], stdout
        )
        == 0
    )
    return stdout.getvalue()


def test_a_label_counts_only_while_it_describes_the_copy(tmp_path: Path) -> None:
    database, labels = _labelled(tmp_path)

    result = json.loads(_score(database, labels, "--format", "json"))

    assert (result["works_checked"], result["works_gone"]) == (2, 1)
    fields = {value["field"]: value for value in result["fields"]}
    assert set(fields) == set(correctness.FIELDS) - {"narrators"}
    title = fields["title"]
    assert (title["checked"], title["not_sure"], title["lapsed"]) == (1, 0, 0)
    assert title["groups"]["changed"] == {
        "in_library": 1,
        "checked": 1,
        "wrong": 0,
        "expected_wrong": 0,
    }
    assert title["groups"]["none"]["in_library"] == 1
    assert title["needs_you"] == 1
    authors = fields["authors"]
    # Not decided on all three works, one of two labels wrong:
    # var = 0.25 / 1 * (1 - 2/3), so n_eff = 0.25 / var = 3.
    assert authors["share"] == pytest.approx(0.5)
    assert authors["effective_works"] == pytest.approx(3.0)
    assert authors["groups"]["none"]["expected_wrong"] == 2
    # The owner's language on the checked work counts; the share is exact.
    language = fields["language"]
    assert (language["owner"], language["needs_you"], language["share"]) == (1, 2, 1.0)
    assert language["effective_works"] == 1.0
    assert fields["subtitle"]["not_sure"] == 1
    assert fields["subtitle"]["unreadable"] == 1
    assert fields["subtitle"]["share"] is None
    assert fields["description"]["lapsed"] == 1
    lows = [value["range"][0] for value in result["fields"] if value["range"]]
    assert lows == sorted(lows)
    assert result["fields"][-1]["range"] is None
    assert result["timing"] == {
        "works_checked": 3,
        "works_skipped": 1,
        "total_seconds": 380,
        "median_seconds": 100,
        "mean_seconds": 117,
        "seconds_for_50": 5000,
        "seconds_for_100": 10000,
    }


def test_an_audiobook_whose_tags_automatic_unites_is_scored(tmp_path: Path) -> None:
    """The union Automatic writes is no alternative of the proposal set; the
    copy still reads and the label on it counts."""
    database = tmp_path / "application.sqlite3"
    audiobook_tags_store(database)
    (work,) = correctness.read_copy(database)
    tags = work.fields["tags"]
    labels = _labels(
        tmp_path / "labels.json",
        [
            {
                "key": work.key,
                "status": "checked",
                "seconds": 60,
                "fields": {
                    "tags": {"digest": cast("str", tags.digest), "answer": "right"}
                },
            }
        ],
    )

    result = json.loads(_score(database, labels, "--format", "json"))

    fields = {value["field"]: value for value in result["fields"]}
    assert (fields["tags"]["checked"], fields["tags"]["lapsed"]) == (1, 0)
    assert fields["tags"]["groups"]["changed"]["checked"] == 1


def test_the_text_says_each_share_its_groups_and_the_time(tmp_path: Path) -> None:
    database, labels = _labelled(tmp_path)

    lines = _score(database, labels).splitlines()

    assert lines[:2] == [
        "Library correctness from 2 checked works.",
        "1 checked work is no longer in this library and is left out.",
    ]
    authors = lines.index(next(line for line in lines if line.startswith("Authors:")))
    assert lines[authors].startswith("Authors: 50.0% right, 95% range ")
    assert lines[authors + 1 : authors + 4] == [
        "  2 works checked for it. Not sure: 0. Changed since you checked it: 0.",
        "  Not decided: 3 in the library, 2 checked, 1 wrong, "
        "about 2 wrong in the library.",
        "  Fewer than 20 works checked: the range is too wide to steer anything.",
    ]
    assert "  Decided by you: 1 in the library." in lines
    assert "  Needs you: 2 in the library, left out." in lines
    assert "  Unreadable: 1 in the library, left out." in lines
    assert "Subtitle: no checked works yet." in lines
    assert lines[-3:] == [
        "Time: 3 works checked and 1 skipped in 6 minutes 20 seconds.",
        "A checked work took 1 minute 40 seconds at the median and "
        "1 minute 57 seconds on average.",
        "At the median, 50 works take about 1 hour 23 minutes and 100 works "
        "about 2 hours 47 minutes.",
    ]
    printed = "\n".join(lines)
    for secret in (CURRENT_TITLE, SOURCE_TITLE, "Ada Author", GONE, str(tmp_path)):
        assert secret not in printed


def _valid() -> dict[str, Any]:
    return {
        "schema_version": correctness.LABELS_SCHEMA,
        "sample_code": "0" * 64,
        "seed": 1,
        "size": 1,
        "works": [
            {
                "key": "a" * 64,
                "status": "checked",
                "seconds": 1,
                "fields": {"title": {"digest": "b" * 64, "answer": "right"}},
            }
        ],
    }


def _damaged(case: str) -> str:
    document = _valid()
    work = document["works"][0]
    if case == "not_json":
        return "{"
    if case == "schema":
        document["schema_version"] = "library-correctness-labels-v0"
    elif case == "answer":
        work["fields"]["title"]["answer"] = "maybe"
    elif case == "answer_object":
        work["fields"]["title"]["answer"] = {}
    elif case == "answer_list":
        work["fields"]["title"]["answer"] = ["right"]
    elif case == "status_object":
        work["status"] = {}
    elif case == "status_list":
        work["status"] = ["checked"]
    elif case == "field":
        work["fields"]["isbn"] = work["fields"].pop("title")
    elif case == "seconds":
        work["seconds"] = True
    elif case == "duplicate":
        document["works"].append(dict(work))
    elif case == "skipped_with_labels":
        work["status"] = "skipped"
    elif case == "extra_key":
        work["title"] = "A title"
    return json.dumps(document)


@pytest.mark.parametrize(
    "case",
    [
        "not_json",
        "schema",
        "answer",
        "answer_object",
        "answer_list",
        "status_object",
        "status_list",
        "field",
        "seconds",
        "duplicate",
        "skipped_with_labels",
        "extra_key",
    ],
    ids=[
        "not_json",
        "schema",
        "answer",
        "answer_object",
        "answer_list",
        "status_object",
        "status_list",
        "field",
        "seconds",
        "duplicate",
        "skipped_with_labels",
        "extra_key",
    ],
)
def test_a_file_the_sheet_did_not_save_is_refused(tmp_path: Path, case: str) -> None:
    labels = tmp_path / "labels.json"
    labels.write_text(_damaged(case), encoding="utf-8")

    with pytest.raises(SystemExit) as refused:
        score.main(
            ["--labels", str(labels), "--database", str(tmp_path / "absent")],
            io.StringIO(),
        )

    assert refused.value.code == score._NOT_LABELS


def test_a_missing_labels_file_or_copy_is_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as no_labels:
        score.main(
            ["--labels", str(tmp_path / "absent.json"), "--database", "x"],
            io.StringIO(),
        )
    assert no_labels.value.code == score._NO_LABELS
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(_valid()), encoding="utf-8")
    with pytest.raises(SystemExit) as no_copy:
        score.main(
            ["--labels", str(labels), "--database", str(tmp_path / "absent")],
            io.StringIO(),
        )
    assert no_copy.value.code == series_sample._MISSING


def test_a_duration_reads_in_hours_minutes_and_seconds() -> None:
    assert score._duration(1) == "1 second"
    assert score._duration(60) == "1 minute"
    assert score._duration(125) == "2 minutes 5 seconds"
    assert score._duration(3600) == "1 hour"
    assert score._duration(7290) == "2 hours 2 minutes"
