"""What the upgrade rehearsal decides with, and its recorder.

The rehearsal itself needs Docker and runs by hand at a release candidate
(``scripts/upgrade_rehearsal.py``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

import pytest
from scripts import upgrade_rehearsal as rehearsal

OWNER = rehearsal.value_digest("English")
OTHER = rehearsal.value_digest("French")
EXPECTED = {("one", "language"): OWNER}
FORBIDDEN = frozenset({("two", "language")})


@pytest.mark.parametrize(
    ("writes", "failure"),
    [
        ([("one", "language", OWNER)], None),
        # Automatic may write its own fields beside the owner's.
        ([("one", "language", OWNER), ("three", "publisher", OTHER)], None),
        ([], "waiting_answer_not_written"),
        ([("one", "language", OTHER)], "waiting_answer_written_with_another_value"),
        ([("one", "language", OWNER)] * 2, "field_written_twice"),
        (
            [("one", "language", OWNER), ("two", "language", OTHER)],
            "field_written_that_must_not_be",
        ),
        (
            [("one", "language", OWNER), ("", "/api/libraries", OTHER)],
            "unexpected_request",
        ),
    ],
)
def test_write_failure_names_what_an_upgrade_did_wrong(
    writes: Sequence[rehearsal.Write], failure: str | None
) -> None:
    assert rehearsal.write_failure(writes, EXPECTED, FORBIDDEN) == failure


def test_recorder_reads_each_field_of_a_metadata_write() -> None:
    body = json.dumps(
        {"metadata": {"language": "English", "publisher": None}, "tags": ["a"]}
    )
    assert rehearsal.write_fields(
        "/api/items/one/media", "application/json", body.encode()
    ) == [
        ("one", "language", OWNER),
        ("one", "publisher", rehearsal.value_digest(None)),
        ("one", "tags", rehearsal.value_digest(["a"])),
    ]


def test_recorder_reads_the_picture_a_cover_write_uploads() -> None:
    picture = b"\x89PNG\r\n\x1a\n--not a boundary\r\n"
    body = (
        b'--edge\r\nContent-Disposition: form-data; name="cover"; '
        b'filename="cover.png"\r\nContent-Type: image/png\r\n\r\n'
        + picture
        + b"\r\n--edge--\r\n"
    )
    assert rehearsal.write_fields(
        "/api/items/one/cover", "multipart/form-data; boundary=edge", body
    ) == [("one", "cover", hashlib.sha256(picture).hexdigest())]


def test_recorder_reports_a_change_that_is_not_to_an_item() -> None:
    ((item, name, _),) = rehearsal.write_fields("/api/libraries/x", "", b"")
    assert (item, name) == ("", "/api/libraries/x")


def test_lost_rows_counts_every_table_and_compares_history_by_content() -> None:
    def census(**tables: str) -> dict[str, object]:
        """Each table with one row per letter."""
        return {
            "ledger": {
                table: {"rows": len(rows), "digest": rows, "row_digests": list(rows)}
                for table, rows in tables.items()
            }
        }

    before = census(field_effect_events="ab", owner_links="a")
    assert rehearsal.lost_rows(before, census(field_effect_events="abc"), True) == [
        "owner_links"
    ]
    replaced = census(field_effect_events="acd", owner_links="b")
    assert rehearsal.lost_rows(before, replaced, True) == ["field_effect_events"]
    # A ledger migration changes every row's digest, so only counts are left.
    assert rehearsal.lost_rows(before, replaced, False) == []
    lifted = census(field_effect_suspensions="a")
    assert rehearsal.lost_rows(lifted, census(field_effect_suspensions=""), True) == []


def test_upgrade_events_keeps_regenerations_and_index_updates() -> None:
    assert rehearsal.upgrade_events(
        [
            {"event": "derived_regeneration", "outcome": "checking"},
            {"event": "derived_regeneration", "outcome": "refused"},
            {"event": "derived_regeneration", "outcome": "started"},
            {"event": "field_application_walk", "cause": "start"},
            {"event": "derived_index_update", "outcome": "updated"},
        ]
    ) == ["refused", "started", "updated"]
