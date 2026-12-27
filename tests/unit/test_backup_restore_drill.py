"""The backup and restore drill's census, comparison and backup check.

The drill itself needs Docker and runs by hand at a release candidate
(``scripts/backup_restore_drill.py``); these cover what it decides with, on
synthetic stores: the frozen ledger fixture and a hand-built cover store.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import os
import shutil
import sqlite3
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from scripts import backup_restore_drill as drill

from mechanical_librarian.adapters.persistence.schema import (
    LEDGER_FORMAT_VERSION,
    LEDGER_TABLES,
)

ROOT = Path(__file__).parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "ledger" / f"v{LEDGER_FORMAT_VERSION}.sqlite3"


def _volume(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    (data / "artifacts").mkdir(parents=True)
    shutil.copyfile(FIXTURE, data / "application.sqlite3")
    return data


def _artifact(data: Path, content: bytes) -> str:
    digest = hashlib.sha256(content).hexdigest()
    (data / "artifacts" / digest).write_bytes(content)
    return digest


def test_census_counts_every_ledger_table_of_the_fixture(tmp_path: Path) -> None:
    data = _volume(tmp_path)
    _artifact(data, b"first")
    (data / "artifacts" / ("0" * 64)).write_bytes(b"not its digest")
    value = drill.census(data, frozenset(LEDGER_TABLES))
    connection = sqlite3.connect(FIXTURE)
    try:
        expected = {
            table: connection.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
            for table in LEDGER_TABLES
        }
    finally:
        connection.close()
    ledger = value["ledger"]
    assert isinstance(ledger, dict)
    assert {table: entry["rows"] for table, entry in ledger.items()} == expected
    # The fixture holds a row of every kind the brief names.
    assert drill.missing_required(value) == []
    assert value["artifacts"] == {
        "files": 2,
        "digest": hashlib.sha256(
            "".join(sorted(os.listdir(data / "artifacts"))).encode()
        ).hexdigest(),
        "mismatched": 1,
    }
    assert value["hot_journals"] == []
    # Nothing but counts and digests: no value of the fixture appears.
    assert "Ōwner" not in json.dumps(value, ensure_ascii=False)


def test_census_reports_a_hot_journal(tmp_path: Path) -> None:
    data = _volume(tmp_path)
    (data / "application.sqlite3-journal").write_bytes(b"x")
    assert drill.census(data, frozenset(LEDGER_TABLES))["hot_journals"] == ["-journal"]


def _census(**tables: list[str]) -> dict[str, object]:
    return {
        "ledger": {
            table: {
                "rows": len(rows),
                "digest": hashlib.sha256("".join(sorted(rows)).encode()).hexdigest(),
                "row_digests": sorted(rows),
            }
            for table, rows in tables.items()
        }
    }


def test_a_started_build_may_add_rows_but_not_lose_or_change_one() -> None:
    before = _census(human_decisions=["a", "b"], owner_settings=["s"])
    added = _census(human_decisions=["a", "b", "c"], owner_settings=["s"])
    changed = _census(human_decisions=["a", "B"], owner_settings=["s"])
    dropped = _census(human_decisions=["a", "b"])
    assert drill.ledger_kept(before, added) == []
    assert drill.ledger_equal(before, added) == ["human_decisions"]
    assert drill.ledger_kept(before, changed) == ["human_decisions"]
    assert drill.ledger_kept(before, dropped) == ["owner_settings"]
    assert drill.ledger_equal(before, before) == []


def test_an_answer_carried_to_a_later_case_is_kept(tmp_path: Path) -> None:
    data = _volume(tmp_path)
    tables = frozenset(LEDGER_TABLES)
    before = drill.census(data, tables)
    database = sqlite3.connect(data / "application.sqlite3")
    try:
        # The copy's triggers need the product's SQL functions; the census
        # reads only rows, so they go.
        for (trigger,) in database.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall():
            database.execute(f'DROP TRIGGER "{trigger}"')
        # A carry rewrites the answer's id, ordinal and case, and moves the
        # answer counter on; what the owner chose stays.
        database.execute(
            "UPDATE owner_field_answers SET answer_id=substr(answer_id,1,78)||"
            "CASE substr(answer_id,79) WHEN 'f' THEN 'e' ELSE 'f' END,"
            "ordinal=ordinal+100,previous_answer_id=answer_id"
        )
        database.execute("UPDATE owner_answer_ordinal SET ordinal=ordinal+100")
        database.commit()
        carried = drill.census(data, tables)
        database.execute(
            "UPDATE owner_field_answers SET value_document="
            '\'{"kind":"text","value":"Changed"}\' WHERE answer_id='
            "(SELECT min(answer_id) FROM owner_field_answers "
            "WHERE outcome='accept' AND value_document LIKE '%\"text\"%')"
        )
        database.commit()
        changed = drill.census(data, tables)
        database.execute(
            "DELETE FROM owner_field_answers WHERE answer_id="
            "(SELECT min(answer_id) FROM owner_field_answers)"
        )
        database.execute("UPDATE owner_answer_ordinal SET ordinal=1")
        database.commit()
        lost = drill.census(data, tables)
    finally:
        database.close()
    assert drill.ledger_equal(before, carried) == [
        "owner_answer_ordinal",
        "owner_field_answers",
    ]
    assert drill.ledger_kept(before, carried) == []
    assert drill.ledger_kept(carried, changed) == ["owner_field_answers"]
    # A lost answer, and an answer counter that went back.
    assert drill.ledger_kept(before, lost) == [
        "owner_answer_ordinal",
        "owner_field_answers",
    ]


def test_a_census_refuses_an_answer_table_without_a_compared_column(
    tmp_path: Path,
) -> None:
    data = _volume(tmp_path)
    database = sqlite3.connect(data / "application.sqlite3")
    try:
        for (trigger,) in database.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall():
            database.execute(f'DROP TRIGGER "{trigger}"')
        database.execute(
            "ALTER TABLE owner_field_answers RENAME COLUMN pin_fingerprint TO pin_digest"
        )
        database.commit()
    finally:
        database.close()
    with pytest.raises(drill.DrillError) as error:
        drill.census(data, frozenset(LEDGER_TABLES))
    assert error.value.code == "census_invalid"


def test_the_candidate_answer_is_found_by_its_own_rows() -> None:
    before = _census(human_decisions=["a"], human_decision_events=["x"])
    upgraded = _census(
        human_decisions=["a", "candidate", "carried-by-start"],
        human_decision_events=["x", "candidate-event", "carry-event"],
        ledger_meta=["regenerated"],
    )
    # Only the owner's own answer is "recorded"; a start's carry is not.
    upgraded["ledger"]["human_decisions"]["recorded_digests"] = ["a", "candidate"]
    upgraded["ledger"]["human_decision_events"]["recorded_digests"] = [
        "x",
        "candidate-event",
    ]
    gone = _census(human_decisions=["a", "carried"], human_decision_events=["x"])
    kept = _census(human_decisions=["a", "candidate"], human_decision_events=["x"])
    added = drill.rows_added(
        before, upgraded, drill.DECISION_TABLES, owner_recorded=True
    )
    assert set(added) == {
        ("human_decisions", "candidate"),
        ("human_decision_events", "candidate-event"),
    }
    assert not drill.rows_added(before, gone, drill.DECISION_TABLES) & added
    assert drill.rows_added(before, kept, drill.DECISION_TABLES) & added
    # A start that only carried answers records none of the owner's own.
    carried_only = _census(
        human_decisions=["a", "carried-by-start"],
        human_decision_events=["x", "carry-event"],
    )
    carried_only["ledger"]["human_decisions"]["recorded_digests"] = ["a"]
    carried_only["ledger"]["human_decision_events"]["recorded_digests"] = ["x"]
    assert not drill.rows_added(
        before, carried_only, drill.DECISION_TABLES, owner_recorded=True
    )


def test_the_census_separates_recorded_from_carried_decisions(tmp_path: Path) -> None:
    value = drill.census(_volume(tmp_path), frozenset(LEDGER_TABLES))
    connection = sqlite3.connect(FIXTURE)
    try:
        recorded, carried = (
            connection.execute(
                "SELECT count(*) FROM human_decision_events WHERE kind=?", (kind,)
            ).fetchone()[0]
            for kind in ("human_decision_recorded", "human_decision_carried")
        )
    finally:
        connection.close()
    events = value["ledger"]["human_decision_events"]
    assert carried > 0
    assert len(events["recorded_digests"]) == recorded
    assert set(events["recorded_digests"]) < set(events["row_digests"])


def test_a_duplicated_row_is_counted_as_a_row() -> None:
    before = _census(field_effect_events=["e", "e"])
    assert drill.ledger_kept(before, _census(field_effect_events=["e"])) == [
        "field_effect_events"
    ]


def test_every_brief_item_needs_a_row() -> None:
    tables = {
        table: ["row"]
        for tables in drill.REQUIRED_LEDGER_ROWS.values()
        for table in tables
    }
    assert drill.missing_required(_census(**tables)) == []
    tables["field_effect_consents"] = []
    del tables["owner_cover_pointers"]
    assert drill.missing_required(_census(**tables)) == ["consents", "written covers"]


def _cover_store(
    data: Path,
    references: list[tuple[str | None, str | None]],
    source: str = "openlibrary",
) -> None:
    connection = sqlite3.connect(data / "application.sqlite3")
    try:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS metadata_report_cover_references"
            "(source_id TEXT, artifact_id TEXT, preview_digest TEXT)"
        )
        connection.executemany(
            "INSERT INTO metadata_report_cover_references VALUES (?, ?, ?)",
            [(source, *reference) for reference in references],
        )
        connection.commit()
    finally:
        connection.close()


def test_backup_check_finds_each_missing_or_damaged_cover(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "artifacts").mkdir(parents=True)
    present = _artifact(data, b"original")
    preview = _artifact(data, b"preview")
    damaged = hashlib.sha256(b"damaged").hexdigest()
    (data / "artifacts" / damaged).write_bytes(b"something else")
    linked = hashlib.sha256(b"linked").hexdigest()
    (data / "artifacts" / linked).symlink_to(data / "artifacts" / present)
    absent = hashlib.sha256(b"absent").hexdigest()
    _cover_store(
        data,
        [
            ("cover_" + present, preview),
            ("cover_" + damaged, None),
            (None, linked),
            ("cover_" + absent, None),
        ],
    )
    # A kept original is in private/retained-covers, so the page's query
    # leaves its artifact out; only its preview must be in artifacts/.
    _cover_store(data, [("cover_" + absent, preview)], source="retained_openlibrary")
    retained = data / "private" / "retained-covers"
    retained.mkdir(parents=True)
    (retained / (hashlib.sha256(b"kept").hexdigest() + ".retained")).write_bytes(
        b"kept"
    )
    assert drill.verify_backup(data) == {
        "integrity_ok": True,
        "foreign_keys_ok": True,
        "cover_references": 5,
        "cover_references_missing": 3,
        "retained_covers_mismatched": 0,
    }
    (retained / (hashlib.sha256(b"other").hexdigest() + ".retained")).write_bytes(
        b"not its digest"
    )
    assert drill.verify_backup(data)["retained_covers_mismatched"] == 1
    assert drill.census(data, frozenset())["retained_covers"]["mismatched"] == 1


def test_an_empty_artifact_store_does_not_pass_for_a_store_with_covers(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    (data / "artifacts").mkdir(parents=True)
    _cover_store(data, [("cover_" + "a" * 64, "b" * 64)])
    assert drill.verify_backup(data)["cover_references_missing"] == 2


def test_backup_check_of_the_fixture_passes(tmp_path: Path) -> None:
    result = drill.verify_backup(_volume(tmp_path))
    assert result["integrity_ok"] and result["foreign_keys_ok"]
    assert result["cover_references_missing"] == 0


def test_inside_entry_prints_one_json_census(tmp_path: Path) -> None:
    data = _volume(tmp_path)
    output = io.StringIO()
    with redirect_stdout(output):
        assert drill.main(["--inside", "census", str(data)]) == 0
    value = json.loads(output.getvalue())
    assert value["schema"] == drill.CENSUS_SCHEMA
    assert set(value["ledger"]) <= LEDGER_TABLES
    assert drill.main(["--inside", "remove", str(data)]) == 2


def test_the_owner_state_is_read_once_a_scan_running_at_the_pause_is_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A running scan goes on after a restore and replaces the pinned case."""
    checked = iter([1, 2, 3])
    running = {"checked": 0}

    class Owner(drill._Owner):
        def request(
            self,
            method: str,
            path: str,
            payload: object | None = None,
            *,
            headers: dict[str, str] | None = None,
            mutation: bool = False,
        ) -> tuple[int, object]:
            if path == "/api/v1/review-preparation":
                running["checked"] = next(checked, 3)
                state = "completed" if running["checked"] == 3 else "processing"
                library = {"state": state, "total": 3, "blocked": 0, **running}
                return 200, {"paused": True, "libraries": [library]}
            if path == "/api/v1/activity":
                return 200, {"paused": True, "capabilities": []}
            if path.startswith("/api/v1/library"):
                return 200, {"items": [{"item": "one", "review_case_id": "case"}]}
            pin = {"state": "in_force"} if running["checked"] == 3 else None
            return 200, {"fields": [{"destination": "language", "pin": pin}]}

    monkeypatch.setattr(drill.time, "sleep", lambda seconds: None)
    held = drill._held_after_restore(Owner(1), drill._Use(pinned=("one", "language")))
    assert held == {
        "preparation_paused": True,
        "writes_paused": True,
        "write_permission_kept": True,
        "pin_in_force": True,
    }


LINKS, DECISIONS = "owner_links", drill.DECISION_TABLES[0]


def _rolled_back(
    monkeypatch: pytest.MonkeyPatch,
    *,
    upgraded: dict[str, set[str]],
    after: dict[str, set[str]],
    restore_point: bool,
    derived: tuple[int, int] = (1, 1),
) -> tuple[dict[str, object], list[str]]:
    """The rollback case over given ledgers, and the paths the owner posted.

    Docker and the product are stood in for; what the case decides is not.
    The previous build recorded the link ``a`` and the decision ``x``.
    """

    def census(rows: dict[str, set[str]], copies: int = 0) -> dict[str, object]:
        ledger = {
            table: {
                "rows": len(digests),
                "digest": "",
                "row_digests": sorted(digests),
            }
            for table, digests in rows.items()
        }
        ledger[DECISIONS]["recorded_digests"] = ledger[DECISIONS]["row_digests"]
        return {
            "ledger": ledger,
            "derived": 0,
            "restore_point_copies": copies,
            "hot_journals": [],
        }

    before = {LINKS: {"a"}, DECISIONS: {"x"}}
    censuses = iter(
        [census(before), census(upgraded, int(restore_point)), census(after)]
    )
    images = {"previous": derived[0], "candidate": derived[1]}
    posted: list[str] = []

    class Owner(drill._Owner):
        def login(self) -> None: ...

        def post(self, path: str, payload: object | None = None) -> tuple[int, object]:
            posted.append(path.rpartition("/")[2])
            return (202, {"scan_id": "new"}) if path.endswith("scan") else (200, {})

    def prepared(owner: object, scan_id: str | None = None) -> None:
        posted.append(f"waited for {scan_id or 'any'}")

    events = [{"event": "derived_regeneration", "outcome": "regenerated"}]
    field = {"destination": "language"}
    for name, stand_in in {
        "_Owner": Owner,
        "_prepared": prepared,
        "_image_versions": lambda image: {"derived": images[image], "ledger": 1},
        "_deployment": lambda *_: drill._Deployment("s", "n", "d", "f", "m"),
        "_set_up_and_use": lambda *_: (None, drill._Use()),
        "_inside_volume": lambda *_: next(censuses),
        "missing_required": lambda _: [],
        "_write_bootstrap": lambda *_: None,
        "_start_product": lambda *_: ("name", 1),
        "_stop_product": lambda *_: None,
        "_events": lambda _: events if restore_point else [],
        "_answerable": lambda _: [("case", "item", field)],
        "_decide": lambda *_: None,
        "_as_root": lambda *_: posted.append("restore point put back"),
        "_held_after_restore": lambda *_: {"pin_in_force": True},
    }.items():
        monkeypatch.setattr(drill, name, stand_in)
    return drill._rollback(drill._Resources("0" * 12), "previous", "candidate"), posted


def test_a_rollback_without_a_restore_point_keeps_every_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    later = {LINKS: {"a"}, DECISIONS: {"x", "y"}}
    verdict, posted = _rolled_back(
        monkeypatch, upgraded=later, after=later, restore_point=False
    )
    assert verdict["passed"], verdict
    assert verdict["restore_point"] is False
    # The volume still held the previous build's scan: the candidate must do its
    # own, and the owner's pause is set again since nothing brings it back.
    assert posted == ["resume", "scan", "waited for new", "pause"]


def test_a_rollback_through_a_restore_point_undoes_the_candidates_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = {LINKS: {"a"}, DECISIONS: {"x"}}
    later = {LINKS: {"a"}, DECISIONS: {"x", "y"}}
    verdict, posted = _rolled_back(
        monkeypatch, upgraded=later, after=before, restore_point=True, derived=(1, 2)
    )
    assert verdict["passed"], verdict
    assert verdict["restore_point"] is True
    assert posted == ["resume", "waited for any", "restore point put back"]


def test_a_candidates_answer_that_survives_a_restore_point_fails_the_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    later = {LINKS: {"a"}, DECISIONS: {"x", "y"}}
    verdict, _ = _rolled_back(
        monkeypatch, upgraded=later, after=later, restore_point=True, derived=(1, 2)
    )
    assert verdict["failure"] == "candidate_answer_survived_rollback"


@pytest.mark.parametrize(
    ("upgraded", "after"),
    [
        # The candidate itself lost the owner's link.
        ({LINKS: set(), DECISIONS: {"x", "y"}}, {LINKS: set(), DECISIONS: {"x", "y"}}),
        # Going back lost the answer given on the candidate.
        ({LINKS: {"a"}, DECISIONS: {"x", "y"}}, {LINKS: {"a"}, DECISIONS: {"x"}}),
    ],
    ids=["by-the-candidate", "by-going-back"],
)
def test_a_row_lost_without_a_restore_point_fails_the_rollback(
    monkeypatch: pytest.MonkeyPatch,
    upgraded: dict[str, set[str]],
    after: dict[str, set[str]],
) -> None:
    verdict, _ = _rolled_back(
        monkeypatch, upgraded=upgraded, after=after, restore_point=False
    )
    assert verdict["failure"] == "ledger_rows_lost_after_rollback"


def test_an_upgrade_that_must_regenerate_and_does_not_fails_the_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = {LINKS: {"a"}, DECISIONS: {"x"}}
    verdict, _ = _rolled_back(
        monkeypatch, upgraded=rows, after=rows, restore_point=False, derived=(1, 2)
    )
    assert verdict["failure"] == "upgrade_did_not_regenerate"


def test_failure_codes_are_closed() -> None:
    assert drill.DrillError("backup_copy_failed").code == "backup_copy_failed"
    with pytest.raises(ValueError):
        drill.DrillError("a message with /a/path")


def test_drill_writes_against_the_oldest_qualified_audiobookshelf() -> None:
    """The pin is the field-effect qualifier's 2.26.0, read without importing it."""
    tree = ast.parse(
        (ROOT / "scripts" / "qualify_audiobookshelf_field_effect.py").read_text(
            encoding="utf-8"
        )
    )
    images = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "IMAGES" for t in node.targets)
    )
    assert drill.AUDIOBOOKSHELF_IMAGE == images["2.26.0"]


def test_the_synthetic_epub_carries_its_cover(tmp_path: Path) -> None:
    import zipfile

    path = tmp_path / "book.epub"
    cover = drill._cover(0, 60)
    drill._epub(path, "Synthetic", "Author Synthetic", "en", cover)
    with zipfile.ZipFile(path) as archive:
        assert archive.read("mimetype") == b"application/epub+zip"
        assert archive.read("OEBPS/cover.png") == cover
        assert b"properties='cover-image'" in archive.read("OEBPS/content.opf")
    assert cover.startswith(b"\x89PNG\r\n\x1a\n")


def test_a_scan_that_completes_with_blocked_work_does_not_count_as_prepared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    library = {
        "scan_id": "scan-1",
        "state": "completed",
        "total": len(drill.BOOKS),
        "checked": len(drill.BOOKS),
        "blocked": len(drill.BOOKS),
    }
    monkeypatch.setattr(drill, "_preparation", lambda owner: {"libraries": [library]})
    with pytest.raises(drill.DrillError) as error:
        drill._prepared(None, "scan-1")  # type: ignore[arg-type]
    assert error.value.code == "preparation_blocked"
    library["blocked"] = 0
    drill._prepared(None, "scan-1")  # type: ignore[arg-type]
