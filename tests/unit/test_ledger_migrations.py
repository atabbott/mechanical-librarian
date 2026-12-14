"""The ledger's migrations (ADR-0108, "Ledger format and migrations").

The runner's tests register synthetic steps from this build's format inside
the test only (`tests.support.ledger_chain.chain`), never in the product
registry, and run the real command over a store the product's own writers
made, or over the frozen fixture of this format. The real chain's steps
(format 1 to 2, `reviewer-access-v7`; format 2 to 3, the question of an
owner's chosen description; and format 3 to 4, a cover's outcome) are proved
last, over the frozen v1, v2 and v3 fixtures.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    ledger_migrations,
    question_check,
    regeneration,
    schema,
)
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerMigration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.metadata_policy import ResolvedMetadataPolicy
from mechanical_librarian.domain.reviewer_access import REVIEWER_ACCESS_SCHEMA
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support.ledger_chain import chain, identity
from tests.support.ledger_fixture import ledger_dump
from tests.support.ledger_partition import opens, rewrite
from tests.support.owner_values import OwnerStore
from tests.unit.test_ledger_fixture import (
    _WRITTEN_BY_A_RUN,
    _copy,
    _fixture,
    _not_byte_for_byte,
)
from tests.unit.test_regenerate_derived import (
    GENRES,
    _closed,
    _fresh,
    _no_scratch_left,
    _refuses_unchanged,
    _run,
    _scratch_entries,
    _sha,
    owner,  # noqa: F401  # reason: a fixture, used by name.
)

# --- The chain ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("sources", "version", "current", "expected"),
    [
        ((), 1, 1, None),
        ((1,), 1, 2, (1,)),
        ((1, 2), 1, 3, (1, 2)),
        ((1, 2), 2, 3, (2,)),
        ((2,), 1, 3, None),
        ((1,), 1, 3, None),
        ((1,), 2, 2, None),
        ((1,), 3, 2, None),
        ((1,), 0, 2, None),
    ],
    ids=[
        "empty",
        "one_step",
        "two_steps",
        "from_the_middle",
        "first_missing",
        "last_missing",
        "current",
        "newer",
        "before_the_first",
    ],
)
def test_steps_from_names_each_exact_predecessor_step_or_none(
    monkeypatch: pytest.MonkeyPatch,
    sources: tuple[int, ...],
    version: int,
    current: int,
    expected: tuple[int, ...] | None,
) -> None:
    monkeypatch.setattr(
        ledger_migrations,
        "LEDGER_MIGRATIONS",
        tuple(identity(source) for source in sources),
    )
    steps = ledger_migrations.steps_from(version, current)
    assert (None if steps is None else tuple(s.source for s in steps)) == expected


# --- Shared ------------------------------------------------------------------

_INCOMPATIBLE = "database is unavailable or incompatible"
# An index of the earlier format a synthetic step drops (S3, DP4).
_PLANTED = "CREATE INDEX planted_v2 ON human_decisions(occurred_at)"


def _audit(path: Path) -> list[tuple[int, int]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT ledger_format_version_before,ledger_format_version_after "
            "FROM derived_regenerations ORDER BY regeneration_id"
        ).fetchall()
    finally:
        connection.close()


def _format(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        (version,) = connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchone()
        return int(version)
    finally:
        connection.close()


def _exact(path: Path) -> None:
    """Bring the fixture copy's derived partition to this build's, so only
    a pending migration is left to do."""
    assert _run(path)[2].kind in {"nothing_to_do", "regenerated"}
    assert _run(path)[2].kind == "nothing_to_do"


def _calls(steps: list[int]) -> Callable[[sqlite3.Connection], int]:
    """Count a step's calls: the dry run's is the first, the transaction's
    the second."""

    def counted(_connection: sqlite3.Connection) -> int:
        steps.append(len(steps) + 1)
        return len(steps)

    return counted


def _rewrite_resolution(connection: sqlite3.Connection) -> None:
    """A self-consistent rewrite of the active generation's one resolution
    (DP2): one option changes, so its canonical document and its id change
    together."""
    ((generation, library, document),) = connection.execute(
        "SELECT generation,library_name,document FROM metadata_policy_resolutions "
        "WHERE generation=(SELECT generation FROM metadata_policy_state)"
    ).fetchall()
    connection.execute(
        "UPDATE metadata_policy_resolutions SET resolved_policy_id=?,document=? "
        "WHERE generation=? AND library_name=?",
        (*_rewritten(document), generation, library),
    )


def _rewritten(document: str) -> tuple[str, str]:
    resolved = ResolvedMetadataPolicy.from_data(json.loads(document))
    assert dict(resolved.options)["tags"] == "off"
    moved = dataclasses.replace(
        resolved,
        options=tuple(
            (name, "fill_empty" if name == "tags" else value)
            for name, value in resolved.options
        ),
    )
    return moved.resolved_id, moved.canonical_json


# --- The chain in the command ------------------------------------------------


def test_the_chain_runs_in_order_after_the_drop_and_the_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each step runs once on admission's scratch copy, then once inside the
    transaction, after the derived drop and the verified restore point, in
    order, each seeing its own source format."""
    path = _fresh(tmp_path / "data")
    backup = path.parent / "regeneration-backup" / "epoch-0.sqlite3"
    seen: list[tuple[int, int, bool, bool, bool]] = []

    def step(source: int) -> LedgerMigration:
        def migrate(connection: sqlite3.Connection) -> None:
            (version,) = connection.execute(
                "SELECT ledger_format_version FROM ledger_meta"
            ).fetchone()
            derived = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='review_cases'"
            ).fetchone()
            seen.append(
                (
                    source,
                    version,
                    connection.in_transaction,
                    derived is not None,
                    backup.exists(),
                )
            )

        return LedgerMigration(source, migrate)

    chain(monkeypatch, step(6), step(7), current=8)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert seen == [
        (6, 6, True, False, False),
        (7, 7, True, False, False),
        (6, 6, True, False, True),
        (7, 7, True, False, True),
    ]
    assert _format(path) == 8
    assert _audit(path) == [(6, 8)]
    assert opens(path)


def test_a_pending_migration_beside_exact_derived_state_is_not_nothing_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An additive change leaves the derived digest where it was: the run
    still migrates, records the formats it went from and to, and only then
    has nothing to do."""
    path = _copy(tmp_path / "data")
    _exact(path)
    chain(monkeypatch, identity(6), current=7)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == 7
    assert _audit(path)[-1] == (6, 7)
    assert _run(path)[:2] == (0, [cli.NOTHING_TO_DO])


def test_the_frozen_fixture_migrates_a_format_on_and_matches_the_expected_dump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The C6 proof, over this format's frozen fixture: the real command
    migrates it to a synthetic next format through a step that rewrites the
    one resolution, and the ledger after the run is
    the ledger before it with exactly that edit, every decision, its order,
    the record, its events and every document kept."""
    path = _copy(tmp_path / "data")
    expected = ledger_dump(path)
    # The active generation's resolution, the last; the fixture's policy
    # check left an earlier generation's beside it (#2155).
    *earlier, (generation, library, _, document) = expected[
        "metadata_policy_resolutions"
    ]
    expected["metadata_policy_resolutions"] = [
        *earlier,
        (generation, library, *_rewritten(str(document))),
    ]
    chain(monkeypatch, LedgerMigration(6, _rewrite_resolution), current=7)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in expected.items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert _audit(path)[-1] == (6, 7)
    assert opens(path)


def test_a_rewritten_resolution_lapses_that_librarys_consents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step never touches a consent: each binds the resolution it was
    granted under, so after the rewrite Activity reports the library's
    consents lapsed, and the consent rows are byte for byte as they were."""
    path = _copy(tmp_path / "data")
    _exact(path)

    def activity() -> dict[str, Any]:
        repository = open_repository(path, create=False)
        try:
            return repository.field_effect_activity_summary()
        finally:
            repository.close()

    def consents() -> list[tuple[object, ...]]:
        connection = sqlite3.connect(path)
        try:
            return connection.execute(
                "SELECT * FROM field_effect_consents ORDER BY consent_id"
            ).fetchall()
        finally:
            connection.close()

    before, rows = activity(), consents()
    assert len(before["consented_destinations"]) == len(rows) == 4
    assert before["lapsed_consents"] == []
    chain(monkeypatch, LedgerMigration(6, _rewrite_resolution), current=7)
    assert _run(path)[2].kind == "regenerated"
    after = activity()
    assert consents() == rows
    assert after["consented_destinations"] == []
    assert [
        (lapsed["connection"], lapsed["library"]) for lapsed in after["lapsed_consents"]
    ] == [("primary", "ebooks")]


def test_an_inconsistent_resolution_rewrite_is_refused_by_the_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: the same rewrite keeping the old id is refused on
    the scratch copy, before any restore point, and changes nothing."""

    def inconsistent(connection: sqlite3.Connection) -> None:
        (document,) = connection.execute(
            "SELECT document FROM metadata_policy_resolutions"
        ).fetchone()
        connection.execute(
            "UPDATE metadata_policy_resolutions SET document=?",
            (_rewritten(document)[1],),
        )

    path = _copy(tmp_path / "data")
    chain(monkeypatch, LedgerMigration(6, inconsistent), current=7)
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, lines) == ("failed", [cli.FAILED])
    assert not (path.parent / "regeneration-backup").exists()


# --- Admission of an earlier ledger -------------------------------------------


def _drop_planted(connection: sqlite3.Connection) -> None:
    connection.execute("DROP INDEX planted_v2")


@pytest.mark.parametrize("planted", [True, False], ids=["planted", "absent"])
def test_an_earlier_ledger_is_checked_against_its_own_formats_objects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, planted: bool
) -> None:
    """The step drops an index only the earlier format declares: admission
    accepts the earlier ledger that holds it, and the step's drop succeeds;
    without it the earlier ledger is altered (R10), and nothing changes."""
    path = _fresh(tmp_path / "data")
    if planted:
        rewrite(path, _PLANTED)
    chain(
        monkeypatch,
        LedgerMigration(
            6,
            _drop_planted,
            replaced=(("index", "planted_v2", "human_decisions", _PLANTED),),
        ),
        current=7,
    )
    if not planted:
        _, lines, outcome = _refuses_unchanged(path)
        assert outcome.refusal is regeneration.Refusal.LEDGER_ALTERED
        assert lines == [cli.REFUSALS[regeneration.Refusal.LEDGER_ALTERED]]
        return
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    connection = sqlite3.connect(path)
    try:
        assert (
            connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='planted_v2'"
            ).fetchone()
            is None
        )
    finally:
        connection.close()
    assert opens(path)


def test_dropping_with_this_builds_ledger_list_would_lose_the_earlier_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DP4's negative control: a drop that kept only this build's ledger
    objects would drop the earlier format's index as derived, so the step
    meets no index and the transaction rolls back."""
    path = _fresh(tmp_path / "data")
    rewrite(path, _PLANTED)
    failures: list[str] = []

    def migrate(connection: sqlite3.Connection) -> None:
        try:
            connection.execute("DROP INDEX planted_v2")
        except sqlite3.OperationalError as error:
            failures.append(str(error))
            raise

    chain(
        monkeypatch,
        LedgerMigration(
            6,
            migrate,
            replaced=(("index", "planted_v2", "human_decisions", _PLANTED),),
        ),
        current=7,
    )
    real = regeneration._drop_derived
    monkeypatch.setattr(
        regeneration,
        "_drop_derived",
        lambda connection, _objects: real(
            connection, schema.build_partition().ledger_objects
        ),
    )
    before = _sha(path)
    status, lines, outcome = _run(path)
    assert outcome.refusal is regeneration.Refusal.ROLLED_BACK, lines
    assert failures == ["no such index: planted_v2"]
    assert _sha(path) == before


def test_a_step_the_guard_refuses_on_the_copy_stops_before_the_restore_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run runs before the backup: a step that changes the record
    on the scratch copy is refused there (R9), with no restore point."""
    path = _copy(tmp_path / "data")
    calls: list[int] = []
    counted = _calls(calls)

    def migrate(connection: sqlite3.Connection) -> None:
        if counted(connection) == 1:
            connection.execute(
                "UPDATE owner_field_answers SET recorded_at=recorded_at+1"
            )

    chain(monkeypatch, LedgerMigration(6, migrate), current=7)
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, lines) == ("failed", [cli.FAILED])
    assert calls == [1]
    assert not (path.parent / "regeneration-backup").exists()


# --- What the chain keeps ------------------------------------------------------


def _swap_two_ordinals(connection: sqlite3.Connection) -> None:
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' "
        "AND tbl_name='human_decisions'"
    ).fetchall():
        connection.execute(f'DROP TRIGGER "{name}"')
    first, second = (
        row[0]
        for row in connection.execute(
            "SELECT ordinal FROM human_decisions ORDER BY ordinal LIMIT 2"
        )
    )
    connection.execute(
        "UPDATE human_decisions SET ordinal=-1 WHERE ordinal=?", (first,)
    )
    connection.execute(
        "UPDATE human_decisions SET ordinal=? WHERE ordinal=?", (first, second)
    )
    connection.execute(
        "UPDATE human_decisions SET ordinal=? WHERE ordinal=-1", (second,)
    )


def _change_an_offer_digest(connection: sqlite3.Connection) -> None:
    assert (
        connection.execute(
            "UPDATE owner_field_answers SET offer_digest=? WHERE answer_id=("
            "SELECT min(answer_id) FROM owner_field_answers "
            "WHERE offer_digest IS NOT NULL)",
            ("0" * 64,),
        ).rowcount
        == 1
    )


def _add_an_owner_field_event(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO owner_field_events(event_id,connection_name,library_name,"
        "item_id,destination,kind,request_id,over_ordinal,scan_id,answer_id,"
        "occurred_at) VALUES(?,'primary','ebooks','item-1','title',"
        "'resume_requested',NULL,0,'scan',NULL,1)",
        ("owner_field_event_" + "a" * 64,),
    )


def _add_an_authority(connection: sqlite3.Connection) -> None:
    connection.execute(
        "INSERT INTO field_effect_authorities(decision_id,current,updated_at,"
        "document) VALUES(?,0,1,'{}')",
        ("human_decision_" + "f" * 64,),
    )


def _make_an_authority_current(connection: sqlite3.Connection) -> None:
    assert (
        connection.execute(
            "UPDATE field_effect_authorities SET current=1 WHERE rowid=("
            "SELECT min(rowid) FROM field_effect_authorities WHERE current=0)"
        ).rowcount
        == 1
    )


@pytest.mark.parametrize(
    "violation",
    [
        _swap_two_ordinals,
        _change_an_offer_digest,
        _add_an_owner_field_event,
        _add_an_authority,
        _make_an_authority_current,
    ],
    ids=[
        "ordinals_swapped",
        "question_half_changed",
        "event_added",
        "authority_added",
        "authority_made_current",
    ],
)
def test_a_step_that_changes_what_the_chain_keeps_rolls_the_run_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    violation: Callable[[sqlite3.Connection], None],
) -> None:
    """Each change, made only by the transaction's call so the dry run
    admits the ledger, completes, and then the chain's guard refuses it:
    the run rolls back (R7), the database is unchanged and the restore
    point is kept."""
    path = _copy(tmp_path / "data")
    done: list[int] = []
    counted = _calls([])

    def migrate(connection: sqlite3.Connection) -> None:
        if counted(connection) == 2:
            violation(connection)
            done.append(2)

    chain(monkeypatch, LedgerMigration(6, migrate), current=7)
    refused: list[str] = []
    real = regeneration.migrate_ledger

    def spied(connection: sqlite3.Connection, version: int, current: int) -> None:
        try:
            real(connection, version, current)
        except MetadataReportError as error:
            refused.append(str(error))
            raise

    monkeypatch.setattr(regeneration, "migrate_ledger", spied)
    before = _sha(path)
    status, lines, outcome = _run(path)
    assert outcome.refusal is regeneration.Refusal.ROLLED_BACK, lines
    assert lines == [cli.REFUSALS[regeneration.Refusal.ROLLED_BACK]]
    assert (done, refused) == ([2], [_INCOMPATIBLE])
    assert _sha(path) == before
    assert sorted(os.listdir(path.parent / "regeneration-backup")) == [
        "epoch-1.files",
        "epoch-1.sqlite3",
    ]


def test_invalidated_authority_stays_as_history_and_is_not_current(
    owner: OwnerStore,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A migrating run keeps every authority row, and the revocation that
    follows the chain leaves none current, each with its revoked document."""
    owner.write(owner.decide("accept", GENRES, destination="genres"))
    path = _closed(owner)
    connection = sqlite3.connect(path)
    try:
        before = connection.execute(
            "SELECT decision_id,current FROM field_effect_authorities ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()
    assert any(current for _, current in before)
    chain(monkeypatch, identity(6), current=7)
    assert _run(path)[2].kind == "regenerated"
    connection = sqlite3.connect(path)
    try:
        after = connection.execute(
            "SELECT decision_id,current,document FROM field_effect_authorities "
            "ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()
    assert [decision for decision, _, _ in after] == [d for d, _ in before]
    assert all(
        current == 0 and json.loads(document)["current"] is False
        for _, current, document in after
    )
    assert _audit(path)[-1] == (6, 7)


# --- The dry run's scratch copy (design ruling on Q1) ---------------------------


def test_the_reserve_counts_the_dry_runs_scratch_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The scratch copy the dry run writes fits the one database size the
    reserve holds for it, so a volume short by the copy's size is refused
    at the gate, before the copy and the restore point, with nothing
    changed."""
    measured = _fresh(tmp_path / "measured")
    path = _fresh(tmp_path / "data")
    chain(monkeypatch, identity(6), current=7)
    sizes: list[int] = []
    real_scratch = regeneration._scratch

    @contextmanager
    def scratch(binding: Any) -> Iterator[tuple[int, Path]]:
        with real_scratch(binding) as (directory, path):
            yield directory, path
            sizes.append(
                sum(
                    os.stat(name, dir_fd=directory).st_size
                    for name in os.listdir(directory)
                )
            )

    with monkeypatch.context() as measuring_patch:
        measuring_patch.setattr(regeneration, "_scratch", scratch)
        assert _run(measured)[2].kind == "regenerated"
    size = path.stat().st_size
    # The dry run's copy, then the restore point's.
    copy, _ = sizes
    assert 0 < copy <= size
    needed = regeneration._RESERVE_FILE_SIZES * size
    monkeypatch.setattr(
        regeneration.os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(f_bavail=needed - copy, f_frsize=1),
    )
    entered = _scratch_entries(monkeypatch)
    status, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, outcome.free, outcome.needed) == (
        "no_space",
        needed - copy,
        needed,
    )
    assert entered == []
    assert not (path.parent / "regeneration-backup").exists()


def _raises_in_the_dry_run(_connection: sqlite3.Connection) -> None:
    raise ValueError("a step failed")


def _changes_the_record(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE owner_field_answers SET recorded_at=recorded_at+1")


@pytest.mark.parametrize(
    ("migrate", "kind"),
    [
        (lambda _connection: None, "regenerated"),
        (_changes_the_record, "failed"),
        (_raises_in_the_dry_run, "failed"),
    ],
    ids=["success", "refused", "exception"],
)
def test_the_scratch_copy_is_removed_on_every_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    migrate: Callable[[sqlite3.Connection], None],
    kind: str,
) -> None:
    path = _copy(tmp_path / "data")
    chain(monkeypatch, LedgerMigration(6, migrate), current=7)
    entered = _scratch_entries(monkeypatch)
    before = _sha(path)
    assert _run(path)[2].kind == kind
    if kind == "failed":
        assert _sha(path) == before
    # The dry run's copy; a run that goes ahead takes its restore point
    # through a second one.
    assert entered == ["scratch"] * (2 if kind == "regenerated" else 1)
    assert _no_scratch_left(path)


# --- The real chain: format 1 to 2, reviewer-access-v7 (ADR-0109 s7) ----------

_V1 = _fixture(1)
# The frozen v1 fixture's one reviewer-access row, as v7 keeps it: both
# OpenRouter choices and the taste prices kept, the Codex description off,
# the next revision.
_V7_FROM_V1 = (
    5,
    '{"cover_metadata":null,"cover_observation":{"engine":"openrouter",'
    '"model":"provider/model"},"cover_taste_build":{"engine":"openrouter",'
    '"model":"example/vision"},"cover_taste_judge":null,"description_metadata":'
    'null,"description_rewrite":null,"judge_metadata":null,"revision":5,'
    f'"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":{{"completion_price":'
    '"0.000015","image_price":"0.0048","model":"example/vision","observed_at":1,'
    '"prompt_price":"0.000003","request_price":null}}',
)


def _rows(path: Path, sql: str) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def test_the_frozen_ddl_is_each_formats_stored_sql() -> None:
    """The step's v1 literals are what the v1 fixture stores, and its v2
    literals are this build's DDL: the step never reads either from the
    build, so a later DDL change cannot move what it recreates."""
    stored = {
        name: sql
        for name, sql in _rows(
            _V1,
            "SELECT name,sql FROM sqlite_master WHERE name IN "
            "('reviewer_access','reviewer_access_secrets')",
        )
    }
    assert stored == {
        "reviewer_access": ledger_migrations._V1_REVIEWER_ACCESS_SQL,
        "reviewer_access_secrets": ledger_migrations._V1_REVIEWER_ACCESS_SECRETS_SQL,
    }
    assert (
        ledger_migrations.V2_REVIEWER_ACCESS_SQL,
        ledger_migrations.V2_REVIEWER_ACCESS_SECRETS_SQL,
    ) == (schema._REVIEWER_ACCESS_SQL, schema._REVIEWER_ACCESS_SECRETS_SQL)
    step = ledger_migrations.LEDGER_MIGRATIONS[0]
    assert [value[3] for value in step.replaced] == list(stored.values())


def test_the_frozen_v1_fixture_migrates_to_reviewer_access_v7(tmp_path: Path) -> None:
    """Acceptance 2: the real command over the frozen v1 ledger keeps both
    OpenRouter choices, their taste prices and the key, turns the Codex
    description off at the next revision, and changes no other ledger row;
    the Codex advice the owner chose stays in history byte for byte."""
    path = _copy(tmp_path / "data", _V1)
    before = ledger_dump(path)
    keys = _rows(path, "SELECT field_id,value FROM reviewer_access_secrets")
    assert keys == [("openrouter.api_key", "synthetic-openrouter-key-0000")]
    authored = _rows(path, "SELECT * FROM owner_authored_descriptions")
    assert '"engine":"codex"' in str(authored[0][8])
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _rows(path, "SELECT revision,document FROM reviewer_access") == [_V7_FROM_V1]
    assert _rows(path, "SELECT field_id,value FROM reviewer_access_secrets") == keys
    assert _rows(path, "SELECT * FROM owner_authored_descriptions") == authored
    after = ledger_dump(path)
    kept = _WRITTEN_BY_A_RUN | {"reviewer_access"}
    assert {t: r for t, r in after.items() if t not in kept} == {
        t: r for t, r in before.items() if t not in kept
    }
    assert _format(path) == schema.LEDGER_FORMAT_VERSION == 6
    assert _audit(path)[-1] == (1, 6)
    assert _not_byte_for_byte(path) == []
    assert opens(path)


def test_a_v1_ledger_with_no_reviewer_access_row_is_only_recreated(
    tmp_path: Path,
) -> None:
    path = _copy(tmp_path / "data", _V1)
    rewrite(path, "DELETE FROM reviewer_access_secrets")
    rewrite(path, "DELETE FROM reviewer_access")
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _rows(path, "SELECT * FROM reviewer_access") == []
    assert _rows(path, "SELECT * FROM reviewer_access_secrets") == []
    assert _rows(
        path,
        "SELECT sql FROM sqlite_master WHERE name IN "
        "('reviewer_access','reviewer_access_secrets') ORDER BY name",
    ) == [
        (ledger_migrations.V2_REVIEWER_ACCESS_SQL,),
        (ledger_migrations.V2_REVIEWER_ACCESS_SECRETS_SQL,),
    ]
    assert opens(path)


def _v6(**changes: object) -> str:
    value = json.loads(str(_rows(_V1, "SELECT document FROM reviewer_access")[0][0]))
    value.update(changes)
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@pytest.mark.parametrize(
    "document",
    [
        _v6(cover_taste_judge={"engine": "anthropic", "family": "claude_sonnet"}),
        _v6(description_rewrite={"engine": "codex", "model": "gpt-5.6-sol"}),
        _v6(cover_taste_judge={"engine": "openrouter"}),
        _v6(cover_taste_suggest=None),
        _v6(revision=3),
        _v6().replace('{"cover_metadata"', '{ "cover_metadata"'),
        '{"schema_version":"reviewer-access-v6"}',
        "[]",
    ],
    ids=[
        "lab_engine",
        "codex_with_model",
        "openrouter_without_model",
        "unknown_task",
        "revision_disagrees",
        "not_canonical",
        "missing_keys",
        "not_an_object",
    ],
)
def test_any_other_v6_shape_is_refused_value_free(document: str) -> None:
    with pytest.raises(ValueError, match="^not a reviewer-access-v6 row$"):
        ledger_migrations._reviewer_access_v7(4, document)


def test_an_unknown_v6_shape_refuses_the_whole_run(tmp_path: Path) -> None:
    path = _copy(tmp_path / "data", _V1)
    rewrite(
        path,
        "UPDATE reviewer_access SET document=?",
        (_v6(cover_taste_judge={"engine": "other", "model": "a/b"}),),
    )
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, lines) == ("failed", [cli.FAILED])


def test_a_step_that_leaves_the_v6_label_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: v2's DDL admits only a v7 document, so a step that
    upgrades everything but the label fails on admission's dry run."""
    real = ledger_migrations._reviewer_access_v7

    def keeps_label(revision: object, document: object) -> tuple[int, str]:
        upgraded, text = real(revision, document)
        return upgraded, text.replace(REVIEWER_ACCESS_SCHEMA, "reviewer-access-v6")

    monkeypatch.setattr(ledger_migrations, "_reviewer_access_v7", keeps_label)
    path = _copy(tmp_path / "data", _V1)
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, lines) == ("failed", [cli.FAILED])


def _recreate_by_rename(connection: sqlite3.Connection) -> None:
    rows = connection.execute("SELECT * FROM reviewer_access").fetchall()
    secrets = connection.execute("SELECT * FROM reviewer_access_secrets").fetchall()
    for name, sql in (
        ("reviewer_access", ledger_migrations.V2_REVIEWER_ACCESS_SQL),
        ("reviewer_access_secrets", ledger_migrations.V2_REVIEWER_ACCESS_SECRETS_SQL),
    ):
        connection.execute(sql.replace(f"TABLE {name} ", f"TABLE {name}_next "))
    for name in ("reviewer_access_secrets", "reviewer_access"):
        connection.execute(f"DROP TABLE {name}")
        connection.execute(f"ALTER TABLE {name}_next RENAME TO {name}")
    connection.executemany(
        "INSERT INTO reviewer_access VALUES(?,?,?)",
        [(s, *ledger_migrations._reviewer_access_v7(r, d)) for s, r, d in rows],
    )
    connection.executemany("INSERT INTO reviewer_access_secrets VALUES(?,?)", secrets)


def test_a_step_that_recreates_by_rename_is_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: a rename stores the table's SQL as SQLite rewrites
    it, not as the DDL, so the run's own validation refuses the result and
    nothing changes."""
    step, *later = ledger_migrations.LEDGER_MIGRATIONS
    monkeypatch.setattr(
        ledger_migrations,
        "LEDGER_MIGRATIONS",
        (dataclasses.replace(step, migrate=_recreate_by_rename), *later),
    )
    path = _copy(tmp_path / "data", _V1)
    before = _sha(path)
    status, lines, outcome = _run(path)
    assert status == 1 and outcome.refusal is regeneration.Refusal.ROLLED_BACK, lines
    assert _sha(path) == before


# --- The real chain: format 2 to 3, chosen descriptions' questions (#2153) ----

_V2 = _fixture(2)


def test_the_frozen_ddl_of_format_3_is_this_builds() -> None:
    """The step's frozen literals are this build's DDL for the table and its
    triggers, so a later DDL change cannot move what it creates."""
    build = {name: sql for _, name, _, sql in schema.build_partition().ledger_objects}
    step = ledger_migrations.LEDGER_MIGRATIONS[1]
    assert step.source == 2 and step.replaced == ()
    assert {name: build[name] for _, name in step.created} == {
        "owner_authored_description_questions": (
            ledger_migrations.V3_AUTHORED_DESCRIPTION_QUESTIONS_SQL
        ),
        **ledger_migrations.V3_AUTHORED_DESCRIPTION_QUESTION_TRIGGERS,
    }


def test_the_frozen_v2_fixture_migrates_to_format_3_keeping_every_description(
    tmp_path: Path,
) -> None:
    """AC5: the real command over the frozen v2 ledger creates the question
    table empty and changes no other ledger row: every chosen description
    and the record, whose description has no question halves, are kept byte
    for byte, so the next reading asks that description again once. The
    fixture's description was written, so the report counts it written."""
    path = _copy(tmp_path / "data", _V2)
    before = ledger_dump(path)
    authored = _rows(path, "SELECT * FROM owner_authored_descriptions")
    record = _rows(path, "SELECT * FROM owner_field_answers ORDER BY 1,2,3,4")
    assert authored and _rows(
        path,
        "SELECT offer_digest,seen_target_digest FROM owner_field_answers "
        "WHERE source='authored_description'",
    ) == [(None, None)]
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION == 6
    assert _audit(path)[-1] == (2, 6)
    assert _rows(path, "SELECT * FROM owner_authored_description_questions") == []
    assert _rows(path, "SELECT * FROM owner_authored_descriptions") == authored
    assert _rows(path, "SELECT * FROM owner_field_answers ORDER BY 1,2,3,4") == record
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in before.items() if t not in _WRITTEN_BY_A_RUN
    }
    assert [
        (report.authored, report.authored_earlier) for report in outcome.reports
    ] == [((), ())]
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 3 to 4, a cover's outcome (#2154) ----------------

_V3 = _fixture(3)


def test_the_frozen_ddl_of_format_4_is_this_builds() -> None:
    """The step's v3 literals are what the v3 fixture stores, and its v4
    literals are this build's DDL: the step never reads either from the
    build, so a later DDL change cannot move what it recreates."""
    stored: dict[object, object] = {
        row[0]: row[1]
        for row in _rows(
            _V3,
            "SELECT name,sql FROM sqlite_master WHERE name IN ('carry_outcomes',"
            "'carry_outcomes_no_delete','carry_outcomes_final')",
        )
    }
    step = ledger_migrations.LEDGER_MIGRATIONS[2]
    assert step.source == 3
    assert {value[1]: value[3] for value in step.replaced} == stored
    assert stored["carry_outcomes"] == ledger_migrations._V3_CARRY_OUTCOMES_SQL
    assert "destination<>'cover'" in stored["carry_outcomes"]
    assert ledger_migrations.V4_CARRY_OUTCOMES_SQL == question_check.CARRY_OUTCOMES_SQL
    assert "destination<>'cover'" not in ledger_migrations.V4_CARRY_OUTCOMES_SQL
    assert {
        name: stored[name] for name in ledger_migrations.V4_CARRY_OUTCOME_TRIGGERS
    } == ledger_migrations.V4_CARRY_OUTCOME_TRIGGERS
    assert step.created == frozenset(
        {("table", "carry_outcomes")}
        | {("trigger", name) for name in ledger_migrations.V4_CARRY_OUTCOME_TRIGGERS}
    )


def test_the_frozen_v3_fixture_migrates_to_format_4_keeping_every_carry_outcome(
    tmp_path: Path,
) -> None:
    """The real command over the frozen v3 ledger recreates `carry_outcomes`
    with every row byte for byte and changes no other ledger row; a cover's
    outcome, which format 3 refused, then inserts."""
    path = _copy(tmp_path / "data", _V3)
    before = ledger_dump(path)
    outcomes = _rows(path, "SELECT * FROM carry_outcomes ORDER BY 1,2,3")
    assert outcomes
    cover = (
        outcomes[0][0],
        "review_case_" + "0" * 64,
        0,
        "primary",
        "ebooks",
        "item-1",
        "cover",
        "question_changed",
        None,
        1,
        1,
    )
    insert = f"INSERT INTO carry_outcomes VALUES({','.join('?' * len(cover))})"
    # Format 3 refuses it, on a scratch copy: a refused edit leaves the copy
    # without its triggers.
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        rewrite(_copy(tmp_path / "scratch", _V3), insert, cover)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION == 6
    assert _audit(path)[-1] == (3, 6)
    assert _rows(path, "SELECT * FROM carry_outcomes ORDER BY 1,2,3") == outcomes
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in before.items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)
    # The table's CHECKs now admit it; the derived Attention triggers, which
    # need the server's functions, are set aside for this one insert.
    assert rewrite(path, insert, cover) == 1
    assert _rows(
        path, "SELECT outcome FROM carry_outcomes WHERE destination='cover'"
    ) == [("question_changed",)]


# --- The real chain: format 4 to 5, what a run set aside (#2155) ---------------

_V4 = _fixture(4)


def test_the_frozen_ddl_of_format_5_is_this_builds() -> None:
    """The step creates only the set-aside table and its two triggers, from
    frozen literals that equal this build's DDL, so a later DDL change cannot
    move what it creates; the v4 fixture has none of them."""
    step = ledger_migrations.LEDGER_MIGRATIONS[3]
    assert step.source == 4
    assert step.replaced == ()
    assert (
        ledger_migrations.V5_REGENERATION_SET_ASIDE_SQL
        == schema.REGENERATION_SET_ASIDE_SQL
    )
    names = {
        "regeneration_set_aside",
        *ledger_migrations.V5_REGENERATION_SET_ASIDE_TRIGGERS,
    }
    assert not names & {
        name for (name,) in _rows(_V4, "SELECT name FROM sqlite_master")
    }
    assert step.created == frozenset(
        {("table", "regeneration_set_aside")}
        | {
            ("trigger", name)
            for name in ledger_migrations.V5_REGENERATION_SET_ASIDE_TRIGGERS
        }
    )


def test_the_frozen_v4_fixture_migrates_on_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The real command over the frozen v4 ledger creates the set-aside table
    and changes no other ledger row; the run lists nothing, since the fixture
    has nothing open."""
    path = _copy(tmp_path / "data", _V4)
    before = ledger_dump(path)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION == 6
    assert _audit(path)[-1] == (4, 6)
    assert _rows(path, "SELECT * FROM regeneration_set_aside") == []
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in before.items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 5 to 6, how far along its holds a field is (#2188)

_V5 = _fixture(5)


def test_the_frozen_ddl_of_format_6_is_this_builds() -> None:
    """The step creates only the hold-step table, from a frozen literal that
    equals this build's DDL; the v5 fixture has no such table."""
    step = ledger_migrations.LEDGER_MIGRATIONS[4]
    assert step.source == 5
    assert step.replaced == ()
    assert (
        ledger_migrations.V6_FIELD_EFFECT_HOLD_STEPS_SQL
        == schema.FIELD_EFFECT_HOLD_STEPS_SQL
    )
    assert "field_effect_hold_steps" not in {
        name for (name,) in _rows(_V5, "SELECT name FROM sqlite_master")
    }
    assert step.created == frozenset({("table", "field_effect_hold_steps")})


def test_the_frozen_v5_fixture_migrates_to_format_6_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The real command over the frozen v5 ledger creates the empty hold-step
    table and changes no other ledger row: a hold already there reads as its
    field's first step."""
    path = _copy(tmp_path / "data", _V5)
    before = ledger_dump(path)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION == 6
    assert _audit(path)[-1] == (5, 6)
    assert _rows(path, "SELECT * FROM field_effect_hold_steps") == []
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in before.items() if t not in _WRITTEN_BY_A_RUN
    } | {"field_effect_hold_steps": []}
    assert _not_byte_for_byte(path) == []
    assert opens(path)
