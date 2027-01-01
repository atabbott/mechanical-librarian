"""The ledger's migrations (ADR-0108, "Ledger format and migrations").

The runner's tests register synthetic steps from this build's format inside
the test only (`tests.support.ledger_chain.chain`), never in the product
registry, and run the real command over a store the product's own writers
made, or over the frozen fixture of this format. The real chain's steps
(format 1 to 2, `reviewer-access-v7`; format 2 to 3, the question of an
owner's chosen description; and format 3 to 4, a cover's outcome) are proved
last, over the frozen v1, v2 and v3 fixtures. Format 4 to 5 changes no row;
the consent carry every run makes after the chain (#2184) is proved through
a synthetic earlier format whose destination set lacks `explicit`. Format 7
to 8 adds the empty table of values changed in Audiobookshelf (ADR-0085,
Amendment 7), proved over the frozen v7 fixture, and format 8 to 9 the empty
table of the library each write permission was given for (#2418), over the
frozen v8 fixture. Format 9 to 10 changes no row (#2373), over the frozen v9
fixture. Format 10 to 11 recreates the daily request count, which then counts
cover comparisons and description rewrites (#2773), over the frozen v10
fixture. Format 11 to 12 changes no row (#2876), over the frozen v11 fixture,
format 12 to 13 adds the empty tables of what each reviewer question costs
(#2278), over the frozen v12 fixture, format 13 to 14 the empty table of
each library's genre list changes (#1347), over the frozen v13 fixture, and
format 14 to 15 the empty monthly limit table (#2278), over the frozen v14
fixture.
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
    field_effect_activity,
    ledger_migrations,
    metadata_policy,
    question_check,
    regeneration,
    schema,
)
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
    consent_envelope_identity,
)
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    FIELD_EFFECT_CONSENT_STATE_SCHEMA,
)
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerMigration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application import regenerate_derived
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.field_effect import (
    SUPPORTED_DESTINATIONS,
    EffectConsent,
    canonical_json,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyError,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
)
from mechanical_librarian.domain.reviewer_access import REVIEWER_ACCESS_SCHEMA
from mechanical_librarian.domain.upgrade_notice import (
    RESET_WORD_CHARACTERS_MAX,
    RESET_WORDS_MAX,
)
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support import consent_upgrade
from tests.support.consent_upgrade import (
    consent_counts,
    earlier_consents,
    from_the_earlier_format,
)
from tests.support.ledger_chain import chain, identity
from tests.support.ledger_fixture import (
    _WRITTEN_BY_A_RUN,
    _copy,
    _fixture,
    _not_byte_for_byte,
    ledger_dump,
)
from tests.support.ledger_partition import opens, rewrite
from tests.support.owner_values import OwnerStore
from tests.support.regenerated_stores import (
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


def test_an_earlier_formats_objects_keep_this_builds_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Worked back from this build's list, each object a step altered is
    the earlier one in the same place, each it added is gone, and each it
    dropped comes after the rest, so a table still comes before its
    indexes when admission builds the earlier format."""
    table = ("table", "works", "works", "CREATE TABLE works(id,title)")
    index = (
        "index",
        "works_title",
        "works",
        "CREATE INDEX works_title ON works(title)",
    )
    added = ("table", "notes", "notes", "CREATE TABLE notes(id)")
    trigger = (
        "trigger",
        "works_kept",
        "works",
        "CREATE TRIGGER works_kept BEFORE DELETE ON works BEGIN SELECT 1; END",
    )
    earlier_table = ("table", "works", "works", "CREATE TABLE works(id)")
    earlier_index = (
        "index",
        "works_title",
        "works",
        "CREATE INDEX works_title ON works(id)",
    )
    dropped = ("index", "works_id", "works", "CREATE INDEX works_id ON works(id)")
    monkeypatch.setattr(
        ledger_migrations,
        "LEDGER_MIGRATIONS",
        (
            LedgerMigration(
                1,
                lambda _connection: None,
                replaced=(earlier_table, dropped, earlier_index),
                created=frozenset(
                    {("table", "works"), ("index", "works_title"), ("table", "notes")}
                ),
            ),
        ),
    )
    assert ledger_migrations.ledger_objects_at(
        1, 2, (table, index, added, trigger)
    ) == (earlier_table, earlier_index, trigger, dropped)


# --- Shared ------------------------------------------------------------------

# This build's ledger format: each synthetic step runs from it to the next.
_NOW = schema.LEDGER_FORMAT_VERSION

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


def _carried_rows(
    rows: list[tuple[Any, ...]], resolved_policy_id: str, epoch: int
) -> list[tuple[Any, ...]]:
    """`field_effect_consents` in stored order after a run at the test
    clock that carries each current row to this build's envelope over
    `resolved_policy_id`: each retired in place, then each carried under its
    own scope, in its predecessor's id order."""
    at = 1_700_000_000
    after: list[tuple[Any, ...]] = []
    carried_rows: list[tuple[Any, ...]] = []
    for consent_id, current, updated_at, document in rows:
        raw = json.loads(document)
        if not current:
            after.append((consent_id, current, updated_at, document))
            continue
        after.append(
            (
                consent_id,
                0,
                at,
                canonical_json({**raw, "current": False, "updated_at": at}),
            )
        )
        prior = raw["consent"]
        carried = EffectConsent.create(
            connection=prior["connection"],
            library=prior["library"],
            destination=prior["destination"],
            envelope_identity=consent_envelope_identity(
                prior["library"],
                resolved_policy_id,
                destinations=SUPPORTED_DESTINATIONS,
                schema_version=FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
            ),
            granted_at=at,
        )
        carried_rows.append(
            (
                consent_id,
                carried.consent_id,
                1,
                at,
                canonical_json(
                    {
                        "basis": {
                            "carried_from": consent_id,
                            "derived_epoch": epoch,
                            "kind": "upgrade",
                        },
                        "consent": carried.to_data(),
                        "current": True,
                        "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                        "updated_at": at,
                    }
                ),
            )
        )
    return after + [row[1:] for row in sorted(carried_rows)]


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


def _activity(path: Path) -> dict[str, Any]:
    repository = open_repository(path, create=False)
    try:
        return repository.field_effect_activity_summary()
    finally:
        repository.close()


def _query(
    path: Path, sql: str, parameters: tuple[object, ...] = ()
) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql, parameters).fetchall()
    finally:
        connection.close()


def _consents(path: Path) -> list[tuple[Any, ...]]:
    return _query(path, "SELECT * FROM field_effect_consents ORDER BY consent_id")


def _resolved_policy_ids(path: Path) -> list[str]:
    """The active generation's resolutions."""
    return [
        value
        for (value,) in _query(
            path,
            "SELECT resolution.resolved_policy_id "
            "FROM metadata_policy_resolutions resolution "
            "JOIN metadata_policy_state state "
            "ON state.generation=resolution.generation",
        )
    ]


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

    chain(monkeypatch, step(_NOW), step(_NOW + 1), current=_NOW + 2)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert seen == [
        (_NOW, _NOW, True, False, False),
        (_NOW + 1, _NOW + 1, True, False, False),
        (_NOW, _NOW, True, False, True),
        (_NOW + 1, _NOW + 1, True, False, True),
    ]
    assert _format(path) == _NOW + 2
    assert _audit(path) == [(_NOW, _NOW + 2)]
    assert opens(path)


def test_a_pending_migration_beside_exact_derived_state_is_not_nothing_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An additive change leaves the derived digest where it was: the run
    still migrates, records the formats it went from and to, and only then
    has nothing to do."""
    path = _copy(tmp_path / "data")
    _exact(path)
    chain(monkeypatch, identity(_NOW), current=_NOW + 1)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == _NOW + 1
    assert _audit(path)[-1] == (_NOW, _NOW + 1)
    assert _run(path)[:2] == (0, [cli.NOTHING_TO_DO])


def test_the_frozen_fixture_migrates_a_format_on_and_matches_the_expected_dump(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The C6 proof, over this format's frozen fixture: the real command
    migrates it to a synthetic next format through a step that rewrites the
    one resolution, and the ledger after the run is the ledger before it
    with exactly that edit and the run's carry of each consent to the new
    resolution (#2184), every decision, its order, the record, its events
    and every document kept."""
    path = _copy(tmp_path / "data")
    expected = ledger_dump(path)
    # The active generation's resolution, the last; the fixture's policy
    # check left an earlier generation's beside it (#2155).
    *earlier, (generation, library, _, document) = expected[
        "metadata_policy_resolutions"
    ]
    rewritten = _rewritten(str(document))
    expected["metadata_policy_resolutions"] = [
        *earlier,
        (generation, library, *rewritten),
    ]
    expected["field_effect_consents"] = _carried_rows(
        expected["field_effect_consents"], rewritten[0], 2
    )
    chain(monkeypatch, LedgerMigration(_NOW, _rewrite_resolution), current=_NOW + 1)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in expected.items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert _audit(path)[-1] == (_NOW, _NOW + 1)
    assert opens(path)


def test_a_rewritten_resolution_carries_that_librarys_consents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step never touches a consent; the run that follows it carries
    each one to the rewritten resolution (#2184): Activity shows the same
    consented destinations and no lapse, and each consent is retired and
    carried with an `upgrade` basis naming the run's epoch."""
    path = _copy(tmp_path / "data")
    _exact(path)
    before, rows = _activity(path), _consents(path)
    assert len(before["consented_destinations"]) == len(rows) == 4
    assert before["lapsed_consents"] == []
    chain(monkeypatch, LedgerMigration(_NOW, _rewrite_resolution), current=_NOW + 1)
    assert _run(path)[2].kind == "regenerated"
    after = _activity(path)
    assert after["consented_destinations"] == before["consented_destinations"]
    assert after["lapsed_consents"] == []
    (resolved_policy_id,) = _resolved_policy_ids(path)
    # The run's epoch, read back: `_exact` regenerates first wherever the
    # fixture's derived partition is from another build (its Unicode data).
    (epoch,) = _query(path, "SELECT derived_epoch FROM ledger_meta")[0]
    assert _consents(path) == sorted(_carried_rows(rows, resolved_policy_id, epoch))
    assert consent_counts(path)[-1][:2] == (4, 0)


# --- The upgrade carry (#2184) -------------------------------------------------


def _current_rows(path: Path) -> list[tuple[str, str, dict[str, Any]]]:
    return [
        (consent["library"], consent["destination"], raw["basis"])
        for (document,) in _query(
            path,
            "SELECT document FROM field_effect_consents WHERE current=1 "
            "ORDER BY json_extract(document,'$.consent.library'),"
            "json_extract(document,'$.consent.destination')",
        )
        for raw in (json.loads(document),)
        for consent in (raw["consent"],)
    ]


def test_an_upgrade_carries_current_consent_and_adds_the_new_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real command over a store an earlier build left: each consent
    current under the earlier format's envelope is carried with an `upgrade`
    basis, and `explicit`, which this build adds, is granted to that library
    alone, held by its lowest carried consent. A revoked library, one with
    none, an unresolved one and one lapsed by a policy change get nothing
    and keep their lapse; a consent bound to a set the earlier format never
    had is not carried (#2184)."""
    path = _fresh(tmp_path / "data")
    earlier_consents(path, monkeypatch)
    before = {
        (library, destination): basis
        for library, destination, basis in _current_rows(path)
    }
    assert sorted(before) == [
        ("again", "narrators"),
        ("again", "title"),
        ("audiobooks", "narrators"),
        ("audiobooks", "title"),
        ("fullset", "title"),
        ("gone", "narrators"),
        ("gone", "title"),
    ]
    from_the_earlier_format(monkeypatch)
    assert _run(path)[2].kind == "regenerated"
    (epoch,) = _query(path, "SELECT derived_epoch FROM ledger_meta")[0]
    after = _current_rows(path)
    carried = {
        (library, destination): basis
        for library, destination, basis in after
        if basis["kind"] == "upgrade"
    }
    assert carried == {
        key: {
            "carried_from": carried[key]["carried_from"],
            "derived_epoch": epoch,
            "kind": "upgrade",
        }
        for key in (("audiobooks", "narrators"), ("audiobooks", "title"))
    }
    retired = dict(
        _query(
            path,
            "SELECT consent_id,current FROM field_effect_consents WHERE consent_id IN "
            + str(tuple(basis["carried_from"] for basis in carried.values())),
        )
    )
    assert set(retired.values()) == {0}
    assert [
        (library, destination, basis)
        for library, destination, basis in after
        if basis["kind"] == "upgrade_added"
    ] == [
        (
            "audiobooks",
            "explicit",
            {"derived_epoch": epoch, "held_by": min(retired), "kind": "upgrade_added"},
        )
    ]
    assert {key: basis for key, basis in before.items() if key[0] != "audiobooks"} == {
        (library, destination): basis
        for library, destination, basis in after
        if library != "audiobooks"
    }
    activity = _activity(path)
    assert activity["consented_destinations"] == [
        {"connection": "primary", "library": "audiobooks", "destination": name}
        for name in ("explicit", "narrators", "title")
    ]
    assert activity["lapsed_consents"] == [
        {"connection": "primary", "library": "again", "reason": "policy_changed"},
        {"connection": "primary", "library": "fullset", "reason": "policy_changed"},
        {"connection": "primary", "library": "gone", "reason": "library_unresolved"},
    ]
    assert consent_counts(path)[-1] == (2, 1)
    assert opens(path)


def _tamper(path: Path, destination: str, change: Callable[[dict[str, Any]], None]):
    """Edit the basis of `audiobooks`' current `destination` consent."""
    ((consent_id, document),) = _query(
        path,
        "SELECT consent_id,document FROM field_effect_consents WHERE current=1 "
        "AND json_extract(document,'$.consent.library')='audiobooks' "
        f"AND json_extract(document,'$.consent.destination')='{destination}'",
    )
    raw = json.loads(document)
    change(raw)
    rewrite(
        path,
        "UPDATE field_effect_consents SET document="
        f"'{canonical_json(raw)}' WHERE consent_id='{consent_id}'",
    )
    return raw


def _make_current(path: Path) -> Callable[[dict[str, Any]], None]:
    def change(raw: dict[str, Any]) -> None:
        predecessor = raw["basis"]["held_by"]
        ((document,),) = _query(
            path,
            f"SELECT document FROM field_effect_consents WHERE consent_id='{predecessor}'",
        )
        rewrite(
            path,
            "UPDATE field_effect_consents SET current=1,document='"
            + canonical_json({**json.loads(document), "current": True})
            + f"' WHERE consent_id='{predecessor}'",
        )

    return change


def _held_by_another_library(path: Path) -> Callable[[dict[str, Any]], None]:
    ((other,),) = _query(
        path,
        "SELECT consent_id FROM field_effect_consents WHERE current=0 "
        "AND json_extract(document,'$.consent.library')='revoked' LIMIT 1",
    )
    return lambda raw: raw["basis"].update(held_by=other)


@pytest.mark.parametrize(
    ("destination", "fault"),
    [
        (
            "title",
            lambda _path: (
                lambda raw: raw["basis"].update(
                    carried_from="effect_consent_" + "f" * 64
                )
            ),
        ),
        (
            "explicit",
            lambda _path: (
                lambda raw: raw["basis"].update(held_by="effect_consent_" + "f" * 64)
            ),
        ),
        ("explicit", _make_current),
        ("title", lambda _path: lambda raw: raw["basis"].update(derived_epoch=99)),
        ("explicit", lambda _path: lambda raw: raw["basis"].update(derived_epoch=99)),
        ("explicit", _held_by_another_library),
        ("title", lambda _path: lambda raw: raw["basis"].update(kind="upgrade_added")),
        ("explicit", None),
    ],
    ids=[
        "carried_from_missing",
        "held_by_missing",
        "predecessor_current",
        "carried_by_no_run",
        "added_by_no_run",
        "held_by_another_library",
        "carried_as_added",
        "added_destination_the_earlier_format_had",
    ],
)
def test_an_upgrade_basis_that_does_not_hold_rejects_the_store(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    destination: str,
    fault: Callable[[Path], Callable[[dict[str, Any]], None]] | None,
) -> None:
    """A carried or added consent names a retired predecessor of its scope
    and the run that wrote it, and an added destination is one the format
    the run started from did not have; otherwise the store does not open
    (#2184)."""
    path = _fresh(tmp_path / "data")
    earlier_consents(path, monkeypatch)
    from_the_earlier_format(monkeypatch)
    assert _run(path)[2].kind == "regenerated"
    assert opens(path)
    if fault is None:
        # The earlier format had every destination this build has.
        monkeypatch.setitem(
            ledger_migrations.CONSENT_ENVELOPES,
            schema.LEDGER_FORMAT_VERSION - 1,
            (
                FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
                tuple(sorted(SUPPORTED_DESTINATIONS)),
            ),
        )
    else:
        _tamper(path, destination, fault(path))
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)


def test_a_derived_only_run_writes_no_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run with no migration finds every envelope where it was and writes
    no consent row."""
    path = _fresh(tmp_path / "data")
    earlier_consents(path, monkeypatch)
    rows = _consents(path)
    rewrite(
        path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
    )
    assert _run(path)[2].kind == "regenerated"
    assert _consents(path) == rows
    assert consent_counts(path) == [(0, 0)]


def _unresolve(connection: sqlite3.Connection) -> None:
    connection.execute("DELETE FROM metadata_policy_resolutions")


class _UnreadableProfile:
    @staticmethod
    def from_data(_value: object) -> MetadataPolicyProfile:
        raise MetadataPolicyError("policy document is invalid")


@pytest.mark.parametrize("fault", ["resolution_removed", "profile_unreadable"], ids=str)
def test_a_run_that_would_lapse_a_consent_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A library whose consent was current resolving no policy after the
    chain, or a first generation whose profile cannot be read before it,
    rolls the run back rather than lapse the consent (#2184): the database
    is unchanged and the restore point kept."""
    if fault == "resolution_removed":
        path = _copy(tmp_path / "data")
        calls: list[int] = []
        counted = _calls(calls)

        def migrate(connection: sqlite3.Connection) -> None:
            if counted(connection) == 2:
                _unresolve(connection)

        chain(monkeypatch, LedgerMigration(_NOW, migrate), current=_NOW + 1)
    else:
        path = _fresh(tmp_path / "data")
        repository = open_repository(path, create=False)
        try:
            repository.grant_field_effect_consents("primary", ("books",), ("title",), 1)
        finally:
            repository.close()
        chain(monkeypatch, identity(_NOW), current=_NOW + 1)
        monkeypatch.setattr(regeneration, "MetadataPolicyProfile", _UnreadableProfile)
    before = _sha(path)
    status, lines, outcome = _run(path)
    assert outcome.refusal is regeneration.Refusal.ROLLED_BACK, lines
    assert _sha(path) == before
    # One restore point, with its list of files beside it (#2187).
    assert {
        name.rsplit(".", 1)[1]
        for name in os.listdir(path.parent / "regeneration-backup")
    } == {"files", "sqlite3"}
    assert len(os.listdir(path.parent / "regeneration-backup")) == 2


def test_a_lapsed_consent_whose_library_resolves_nothing_after_the_chain_goes_ahead(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a consent the run would carry needs its library to resolve a
    policy after the chain: `again`'s, already lapsed under another policy,
    is not carried, so the run goes ahead when the chain leaves `again`
    resolving none, and its rows stay as they were (#2184)."""
    path = _fresh(tmp_path / "data")
    earlier_consents(path, monkeypatch)
    from_the_earlier_format(monkeypatch)
    earlier = schema.LEDGER_FORMAT_VERSION - 1

    def unresolve_again(connection: sqlite3.Connection) -> None:
        connection.execute(
            "DELETE FROM metadata_policy_resolutions WHERE library_name='again'"
        )

    chain(monkeypatch, LedgerMigration(earlier, unresolve_again), current=earlier + 1)
    again = (
        "SELECT * FROM field_effect_consents "
        "WHERE json_extract(document,'$.consent.library')='again' ORDER BY consent_id"
    )
    rows = _query(path, again)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _query(path, again) == rows
    assert consent_counts(path)[-1] == (2, 1)
    assert opens(path)


def _grant_at_the_first_generation(
    path: Path, monkeypatch: pytest.MonkeyPatch, resolved: Callable[[str], str]
) -> None:
    """`primary` grants narrators and title for `books` under the earlier
    format's set, at the unbound first generation, its resolution the one
    `resolved` makes of this build's."""
    real = metadata_policy.resolve_policy
    repository = open_repository(path, create=False)
    try:
        assert _query(path, "SELECT generation FROM metadata_policy_state") == [(1,)]
        with monkeypatch.context() as earlier:
            earlier.setattr(
                field_effect_activity, "SUPPORTED_DESTINATIONS", consent_upgrade.EARLIER
            )
            earlier.setattr(
                metadata_policy,
                "resolve_policy",
                lambda profile, library: SimpleNamespace(
                    resolved_id=resolved(real(profile, library).resolved_id)
                ),
            )
            repository.grant_field_effect_consents(
                "primary", ("books",), ("narrators", "title"), 2
            )
    finally:
        repository.close()


def test_an_upgrade_carries_the_consent_of_a_library_added_after_a_policy_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A library added since the policy was saved stores no resolution until
    its first book is proposed. Consent given to it before that is carried
    like any other, and `gone`'s, which the save lapsed, is not (#2941)."""
    path = _fresh(tmp_path / "data")
    earlier_consents(path, monkeypatch)
    repository = open_repository(path, create=False)
    try:
        with monkeypatch.context() as earlier:
            earlier.setattr(
                field_effect_activity, "SUPPORTED_DESTINATIONS", consent_upgrade.EARLIER
            )
            repository.grant_field_effect_consents("primary", ("added",), ("title",), 6)
    finally:
        repository.close()
    from_the_earlier_format(monkeypatch)
    assert _run(path)[2].kind == "regenerated"
    assert [
        (destination, basis["kind"])
        for library, destination, basis in _current_rows(path)
        if library == "added"
    ] == [("explicit", "upgrade_added"), ("title", "upgrade")]
    assert not any(
        basis["kind"] == "upgrade"
        for library, _, basis in _current_rows(path)
        if library == "gone"
    )
    assert opens(path)


@pytest.mark.parametrize(
    "resolved",
    [lambda identity: identity, lambda identity: identity[:-1] + "0"],
    ids=["this_builds_resolution", "an_earlier_builds_resolution"],
)
def test_an_upgrade_carries_every_consent_of_the_first_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resolved: Callable[[str], str]
) -> None:
    """At an unbound first generation, whose resolution is this build's
    code, every consent current for a resolved library carries, even one an
    earlier build's resolution bound, and the destination this build adds is
    granted to it; Activity shows no lapse (#2184)."""
    path = _fresh(tmp_path / "data")
    _grant_at_the_first_generation(path, monkeypatch, resolved)
    from_the_earlier_format(monkeypatch)
    assert _run(path)[2].kind == "regenerated"
    assert consent_counts(path)[-1] == (2, 1)
    activity = _activity(path)
    assert [
        destination["destination"] for destination in activity["consented_destinations"]
    ] == ["explicit", "narrators", "title"]
    assert activity["lapsed_consents"] == []
    assert [
        (library, destination, basis["kind"])
        for library, destination, basis in _current_rows(path)
    ] == [
        ("books", "explicit", "upgrade_added"),
        ("books", "narrators", "upgrade"),
        ("books", "title", "upgrade"),
    ]
    assert opens(path)


def test_a_bound_first_generation_carries_only_what_its_resolution_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first generation that stores its resolution resolves from it, as a
    later one does: consents granted before a resolution with other options
    was bound do not hold for it, and the upgrade leaves them as they were
    rather than carry them (#2184)."""
    path = _fresh(tmp_path / "data")
    _grant_at_the_first_generation(path, monkeypatch, lambda identity: identity)
    repository = open_repository(path, create=False)
    try:
        profile = MetadataPolicyProfile.from_data(
            json.loads(repository.active_metadata_policy())
        )
        _, document = _rewritten(
            metadata_policy.resolve_policy(profile, "books").canonical_json
        )
        repository.bind_metadata_policy_resolution(document)
    finally:
        repository.close()
    rows = _consents(path)
    from_the_earlier_format(monkeypatch)
    assert _run(path)[2].kind == "regenerated"
    assert _consents(path) == rows
    assert consent_counts(path)[-1] == (0, 0)
    assert _activity(path)["consented_destinations"] == []
    assert opens(path)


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
    chain(monkeypatch, LedgerMigration(_NOW, inconsistent), current=_NOW + 1)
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
            _NOW,
            _drop_planted,
            replaced=(("index", "planted_v2", "human_decisions", _PLANTED),),
        ),
        current=_NOW + 1,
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
            _NOW,
            migrate,
            replaced=(("index", "planted_v2", "human_decisions", _PLANTED),),
        ),
        current=_NOW + 1,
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

    chain(monkeypatch, LedgerMigration(_NOW, migrate), current=_NOW + 1)
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, lines) == ("failed", [cli.FAILED])
    assert calls == [1]
    assert not (path.parent / "regeneration-backup").exists()


def test_a_step_a_ledger_trigger_refuses_stops_before_the_restore_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run's copy has the ledger's triggers, so a step that updates
    an append-only table is refused there, with no restore point taken."""
    path = _copy(tmp_path / "data")
    calls: list[int] = []
    counted = _calls(calls)

    def migrate(connection: sqlite3.Connection) -> None:
        counted(connection)
        connection.execute("UPDATE derived_regenerations SET finished_at=finished_at")

    chain(monkeypatch, LedgerMigration(_NOW, migrate), current=_NOW + 1)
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

    chain(monkeypatch, LedgerMigration(_NOW, migrate), current=_NOW + 1)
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


def test_the_runner_refuses_a_ledger_that_does_not_name_the_steps_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked to migrate from a format the ledger does not name, the runner
    refuses before any step runs and leaves the ledger where it was."""
    path = _fresh(tmp_path / "data")
    stored = schema.LEDGER_FORMAT_VERSION
    ran: list[int] = []
    chain(
        monkeypatch,
        identity(stored),
        LedgerMigration(stored + 1, lambda _connection: ran.append(stored + 1)),
        current=stored + 2,
    )
    connection = sqlite3.connect(path)
    try:
        with pytest.raises(MetadataReportError, match=_INCOMPATIBLE):
            ledger_migrations.migrate_ledger(connection, stored + 1, stored + 2)
        assert connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchone() == (stored,)
    finally:
        connection.close()
    assert ran == []


def _fails_with_its_own_text(_connection: sqlite3.Connection) -> None:
    raise ValueError("a step's own detail")


@pytest.mark.parametrize(
    "refused",
    [
        lambda _connection, stored: ledger_migrations.ledger_objects_at(
            stored - 1, stored + 1, schema.build_partition().ledger_objects
        ),
        lambda connection, stored: ledger_migrations.migrate_ledger(
            connection, stored - 1, stored + 1
        ),
        lambda connection, stored: ledger_migrations.migrate_ledger(
            connection, stored, stored + 1
        ),
    ],
    ids=["objects_of_a_format_not_reached", "a_format_not_reached", "a_step_failed"],
)
def test_the_chain_refuses_with_its_one_value_free_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refused: Callable[[sqlite3.Connection, int], object],
) -> None:
    """A format the chain does not reach, for its objects or its run, and a
    step's own failure each refuse with exactly the line every other
    refusal of the chain carries, never the step's text."""
    path = _fresh(tmp_path / "data")
    stored = schema.LEDGER_FORMAT_VERSION
    chain(
        monkeypatch,
        LedgerMigration(stored, _fails_with_its_own_text),
        current=stored + 1,
    )
    connection = sqlite3.connect(path)
    try:
        with pytest.raises(MetadataReportError, match=f"^{_INCOMPATIBLE}$"):
            refused(connection, stored)
    finally:
        connection.close()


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
    chain(monkeypatch, identity(_NOW), current=_NOW + 1)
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
    assert _audit(path)[-1] == (_NOW, _NOW + 1)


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
    chain(monkeypatch, identity(_NOW), current=_NOW + 1)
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
    chain(monkeypatch, LedgerMigration(_NOW, migrate), current=_NOW + 1)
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


def _at_this_format(
    dump: dict[str, list[tuple[Any, ...]]],
) -> dict[str, list[tuple[Any, ...]]]:
    """An earlier format's dump as this build's format keeps it: each daily request row
    (#2773) with neither limit time, no genre list change (#1347) and no monthly
    limit (#2278)."""
    return {
        **dump,
        "reviewer_task_requests": [
            (*row, None, None) for row in dump["reviewer_task_requests"]
        ],
        "genre_list_changes": [],
        "reviewer_spending_limit": [],
    }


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
        t: r for t, r in _at_this_format(before).items() if t not in kept
    }
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (1, schema.LEDGER_FORMAT_VERSION)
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


@pytest.mark.parametrize(
    ("version", "statement"),
    [
        (
            1,
            "UPDATE reviewer_access SET document=replace(document,"
            "'\"cover_metadata\":null','\"cover_metadata\":-1')",
        ),
        (6, "UPDATE reviewer_access SET revision=revision+1"),
        (7, "DELETE FROM reviewer_access"),
    ],
    ids=["v1_metadata_not_an_object", "v6_revision_disagrees", "v7_key_without_a_row"],
)
def test_reviewer_access_the_open_refuses_stops_the_whole_run(
    tmp_path: Path, version: int, statement: str
) -> None:
    """Admission's dry run ends in "the open's content validation", and the
    open reads reviewer access: a row it refuses stops the run with nothing
    changed at every format, as an unknown v6 shape does, so the command
    never says it regenerated a database the server then refuses."""
    path = _copy(tmp_path / "data", _fixture(version))
    assert rewrite(path, statement) == 1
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
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (2, schema.LEDGER_FORMAT_VERSION)
    assert _rows(path, "SELECT * FROM owner_authored_description_questions") == []
    assert _rows(path, "SELECT * FROM owner_authored_descriptions") == authored
    assert _rows(path, "SELECT * FROM owner_field_answers ORDER BY 1,2,3,4") == record
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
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
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (3, schema.LEDGER_FORMAT_VERSION)
    assert _rows(path, "SELECT * FROM carry_outcomes ORDER BY 1,2,3") == outcomes
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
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
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (4, schema.LEDGER_FORMAT_VERSION)
    assert _rows(path, "SELECT * FROM regeneration_set_aside") == []
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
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
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (5, schema.LEDGER_FORMAT_VERSION)
    assert _rows(path, "SELECT * FROM field_effect_hold_steps") == []
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
    } | {"field_effect_hold_steps": []}
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 6 to 7, an upgrade run carries consent (#2184) ---

_V6 = _fixture(6)


def test_the_frozen_v6_fixture_migrates_to_format_7_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The step changes nothing, and with the same envelope inputs the run's
    carry finds every consent already current under this build's envelope:
    the real command over the frozen v6 ledger changes no ledger row."""
    step = ledger_migrations.LEDGER_MIGRATIONS[5]
    assert (step.source, step.replaced, step.created) == (6, (), frozenset())
    path = _copy(tmp_path / "data", _V6)
    before = ledger_dump(path)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (6, schema.LEDGER_FORMAT_VERSION)
    assert consent_counts(path)[-1] == (0, 0)
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 7 to 8, values changed in Audiobookshelf ---------
# (ADR-0085, Amendment 7)

_V7 = _fixture(7)


def test_the_frozen_v7_fixture_migrates_to_format_8_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The step adds the empty table of values changed in Audiobookshelf, its
    key index and its append-only triggers, and changes no other ledger row:
    a store from before the change has noticed none."""
    step = ledger_migrations.LEDGER_MIGRATIONS[6]
    assert (step.source, step.replaced) == (7, ())
    assert ("table", "owner_library_edits") in step.created
    assert ("index", "field_effect_no_changes_key") in step.created
    path = _copy(tmp_path / "data", _V7)
    before = ledger_dump(path)
    assert "owner_library_edits" not in {
        name for (name,) in _query(path, "SELECT name FROM sqlite_master")
    }
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (7, schema.LEDGER_FORMAT_VERSION)
    assert _query(path, "SELECT count(*) FROM owner_library_edits") == [(0,)]
    # The basis lookup's index, whose plan test_library_edit_plans.py pins on
    # a fresh store, which open requires this one to match (#2394 review).
    assert _query(
        path,
        "SELECT sql FROM sqlite_master WHERE name='field_effect_no_changes_key'",
    ) == [(ledger_migrations.V8_FIELD_EFFECT_NO_CHANGES_KEY_INDEX_SQL,)]
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 8 to 9, the library a permission was given for ---
# (ADR-0039, "Consent across a changed library", #2418)

_V8 = _fixture(8)


def test_the_frozen_v8_fixture_migrates_to_format_9_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The step adds the empty table of the Audiobookshelf library each write
    permission was given for, and changes no other ledger row: a store from
    before the change has bound none, and the next start binds them."""
    step = ledger_migrations.LEDGER_MIGRATIONS[7]
    assert (step.source, step.replaced, step.created) == (
        8,
        (),
        frozenset({("table", "field_effect_consent_libraries")}),
    )
    path = _copy(tmp_path / "data", _V8)
    before = ledger_dump(path)
    assert "field_effect_consent_libraries" not in {
        name for (name,) in _query(path, "SELECT name FROM sqlite_master")
    }
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (8, schema.LEDGER_FORMAT_VERSION)
    after = ledger_dump(path)
    assert after["field_effect_consent_libraries"] == []
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 9 to 10, a shorter default interval (#2373) -------

_V9 = _fixture(9)


def test_the_frozen_v9_fixture_migrates_to_format_10_keeping_its_saved_interval(
    tmp_path: Path,
) -> None:
    """The step changes nothing: format 10's settings schema names a 300
    second default, and the frozen v9 owner settings, which name 900, keep
    900, as every other ledger row stays."""
    (step,) = (
        value for value in ledger_migrations.LEDGER_MIGRATIONS if value.source == 9
    )
    assert (step.replaced, step.created) == ((), frozenset())
    path = _copy(tmp_path / "data", _V9)
    before = ledger_dump(path)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (9, schema.LEDGER_FORMAT_VERSION)
    assert consent_counts(path)[-1] == (0, 0)
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _query(
        path,
        "SELECT json_extract(document,'$.server.library_polling_interval_seconds')"
        " FROM owner_settings",
    ) == [(900,)]
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 10 to 11, daily limits (#2773) -------------------

_V10 = _fixture(10)


def test_the_frozen_ddl_of_format_11_is_this_builds() -> None:
    """The step's v10 literal is what the v10 fixture stores, and its v11
    literal is this build's DDL: the step never reads either from the
    build, so a later DDL change cannot move what it recreates."""
    (step,) = (
        value for value in ledger_migrations.LEDGER_MIGRATIONS if value.source == 10
    )
    stored = _query(
        _V10,
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE name='reviewer_task_requests'",
    )
    assert [tuple(value) for value in step.replaced] == stored
    build = {name: sql for _, name, _, sql in schema.build_partition().ledger_objects}
    assert (
        ledger_migrations.V11_REVIEWER_TASK_REQUESTS_SQL
        == build["reviewer_task_requests"]
    )
    assert step.created == frozenset({("table", "reviewer_task_requests")})


def test_the_frozen_v10_fixture_migrates_to_format_11_keeping_every_request_count(
    tmp_path: Path,
) -> None:
    """The real command over the frozen v10 ledger recreates the daily
    request count with every row and neither limit time, and changes no
    other ledger row; a cover comparison's count then inserts, and a limit
    time on a taste task is still refused."""
    path = _copy(tmp_path / "data", _V10)
    before = ledger_dump(path)
    counts = _query(path, "SELECT * FROM reviewer_task_requests ORDER BY task,day")
    assert counts
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (10, schema.LEDGER_FORMAT_VERSION)
    assert _query(path, "SELECT * FROM reviewer_task_requests ORDER BY task,day") == [
        (*row, None, None) for row in counts
    ]
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in _at_this_format(before).items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)
    rewrite(
        path,
        "INSERT INTO reviewer_task_requests VALUES"
        "('cover_observation',1,5000,NULL,86400,NULL)",
    )
    with pytest.raises(sqlite3.IntegrityError):
        rewrite(
            path,
            "INSERT INTO reviewer_task_requests VALUES"
            "('cover_taste_judge',1,1,NULL,86400,NULL)",
        )


# --- A step that resets what it cannot keep (#2156) ---------------------------

_COVER_TASTE = ("cover_taste_profile_versions", "cover_taste_builds")
_DECISIONS = (
    "owner_field_answers",
    "owner_cover_pointers",
    "owner_cover_selections",
    "human_decision_events",
    "human_decisions",
    "owner_field_events",
)


# Reset steps go from this build's ledger format to the next.
_SOURCE = schema.LEDGER_FORMAT_VERSION


def _resetting(
    tables: tuple[str, ...],
    migrate: Callable[[sqlite3.Connection], None] = lambda _connection: None,
    words: tuple[str, ...] = ("the test shelf and its labels",),
) -> LedgerMigration:
    return LedgerMigration(_SOURCE, migrate, resets=tables, reset_words=words)


@contextmanager
def _migrating(
    path: Path, monkeypatch: pytest.MonkeyPatch, step: LedgerMigration
) -> Iterator[sqlite3.Connection]:
    """The fixture copy in one transaction, with foreign keys enforced and
    `step` registered from this build's format to the next; rolled back afterwards."""
    chain(monkeypatch, *ledger_migrations.LEDGER_MIGRATIONS, step, current=_SOURCE + 1)
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        regeneration._prepare(connection)
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN")
        yield connection
        connection.execute("ROLLBACK")
    finally:
        connection.close()


def _dump(connection: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    return {
        name: sorted(connection.execute(f'SELECT * FROM "{name}"').fetchall(), key=repr)
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    }


def _triggers(connection: sqlite3.Connection) -> list[tuple[Any, ...]]:
    return connection.execute(
        "SELECT name,tbl_name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name"
    ).fetchall()


def test_a_reset_empties_its_tables_before_its_step_and_keeps_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the step's own place in the chain its tables are emptied first,
    their triggers dropped and made again from their stored SQL; every other
    row, the kept tables' included, is as it was."""
    path = _copy(tmp_path / "data")
    seen: list[list[tuple[Any, ...]]] = []

    def migrate(connection: sqlite3.Connection) -> None:
        seen.append(
            [
                connection.execute(f"SELECT count(*) FROM {table}").fetchone()
                for table in _COVER_TASTE
            ]
        )

    with _migrating(path, monkeypatch, _resetting(_COVER_TASTE, migrate)) as connection:
        before, triggers = _dump(connection), _triggers(connection)
        assert all(before[table] for table in _COVER_TASTE)
        assert [t for t in triggers if t[1] in _COVER_TASTE]
        ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)
        after = _dump(connection)
        assert seen == [[(0,), (0,)]]
        assert _triggers(connection) == triggers
        assert all(after[table] == [] for table in _COVER_TASTE)
        assert {
            table: rows
            for table, rows in after.items()
            if table not in {*_COVER_TASTE, "ledger_meta"}
        } == {
            table: rows
            for table, rows in before.items()
            if table not in {*_COVER_TASTE, "ledger_meta"}
        }
        assert all(before[table] for table in ledger_migrations.RESET_KEPT)
        assert connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchone() == (_SOURCE + 1,)


@pytest.mark.parametrize(
    "tables",
    [
        ("ledger_meta",),
        *((table,) for table in ledger_migrations.RESET_KEPT),
        ("field_effect_consents",),
        ("metadata_policy_resolutions",),
        ("field_effect_suspensions",),
        ("field_effect_hold_steps",),
        ("field_effect_authorities",),
        ("field_effect_no_changes",),
        ("field_effect_cleanups", "field_effect_actions"),
        ("retained_cover_listings",),
        ("planted",),
        ("carry_outcomes", "carry_outcomes"),
    ],
    ids=[
        "ledger_meta",
        *ledger_migrations.RESET_KEPT,
        "consents",
        "policy_resolutions",
        "safety_holds",
        "hold_steps",
        "authorities",
        "no_changes",
        "write_history",
        "write_history_by_reference",
        "absent",
        "twice",
    ],
)
def test_the_runner_refuses_a_reset_no_step_may_make(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tables: tuple[str, ...]
) -> None:
    """The runtime guard, before anything is emptied."""
    path = _copy(tmp_path / "data")
    with _migrating(path, monkeypatch, _resetting(tables)) as connection:
        before = _dump(connection)
        with pytest.raises(MetadataReportError, match=_INCOMPATIBLE):
            ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)
        assert _dump(connection) == before


@pytest.mark.parametrize(
    ("tables", "words"),
    [(("carry_outcomes",), ()), ((), ("Carry outcomes",))],
    ids=["no_words", "no_tables"],
)
def test_the_runner_refuses_a_reset_without_tables_and_words(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tables: tuple[str, ...],
    words: tuple[str, ...],
) -> None:
    path = _copy(tmp_path / "data")
    step = _resetting(tables, words=words)
    with _migrating(path, monkeypatch, step) as connection:
        with pytest.raises(MetadataReportError, match=_INCOMPATIBLE):
            ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)


_MOST_WORDS = tuple(f"word {number}" for number in range(RESET_WORDS_MAX))


@pytest.mark.parametrize(
    "words",
    [
        ("",),
        (" \t\n",),
        ("the test shelf and its labels", " "),
        (1,),
        ("x" * (RESET_WORD_CHARACTERS_MAX + 1),),
        (*_MOST_WORDS, "one word too many"),
    ],
    ids=["empty", "blank", "one_blank", "not_text", "overlong", "too_many"],
)
def test_the_runner_refuses_a_reset_word_the_owner_could_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...]
) -> None:
    """A blank word would list nothing on the page and in the notice; one
    over 200 characters, or more than 16 in the chain, is past what they
    list. Refused before anything is emptied."""
    path = _copy(tmp_path / "data")
    with _migrating(
        path, monkeypatch, _resetting(_COVER_TASTE, words=words)
    ) as connection:
        before = _dump(connection)
        with pytest.raises(MetadataReportError, match=_INCOMPATIBLE):
            ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)
        assert _dump(connection) == before


@pytest.mark.parametrize(
    "words",
    [("x" * RESET_WORD_CHARACTERS_MAX,), _MOST_WORDS],
    ids=["longest", "most"],
)
def test_the_runner_resets_with_the_longest_word_and_the_most_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, words: tuple[str, ...]
) -> None:
    """Negative control: the bounds themselves are allowed."""
    path = _copy(tmp_path / "data")
    with _migrating(
        path, monkeypatch, _resetting(_COVER_TASTE, words=words)
    ) as connection:
        ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)
        assert [
            connection.execute(f"SELECT count(*) FROM {table}").fetchone()
            for table in _COVER_TASTE
        ] == [(0,), (0,)]


@pytest.mark.parametrize(
    "violation",
    [_add_an_authority, _make_an_authority_current],
    ids=["authority_added", "authority_made_current"],
)
def test_a_reset_step_is_held_to_the_authority_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    violation: Callable[[sqlite3.Connection], None],
) -> None:
    """No reset may name an authority table, so the check that no authority
    appears or becomes current runs over every chain, one that resets
    included."""
    path = _copy(tmp_path / "data")
    with _migrating(
        path, monkeypatch, _resetting(_COVER_TASTE, violation)
    ) as connection:
        with pytest.raises(MetadataReportError, match=_INCOMPATIBLE):
            ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)


def test_a_parent_emptied_before_its_child_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Child before parent is the declared order: the other way round the
    enforced foreign keys refuse the first delete."""
    path = _copy(tmp_path / "data")
    step = _resetting(("identifier_imports", "identifier_import_events", "owner_links"))
    with _migrating(path, monkeypatch, step) as connection:
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)
    step = _resetting(("owner_links", "identifier_import_events", "identifier_imports"))
    with _migrating(path, monkeypatch, step) as connection:
        ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)


def _bump_reviewer_access(connection: sqlite3.Connection) -> None:
    connection.execute("UPDATE reviewer_access SET revision=revision+1")


def test_a_reset_step_that_changes_a_kept_table_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _copy(tmp_path / "data")
    step = _resetting(("carry_outcomes",), _bump_reviewer_access)
    with _migrating(path, monkeypatch, step) as connection:
        with pytest.raises(MetadataReportError, match=_INCOMPATIBLE):
            ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)
    # Negative control: the same change in a step that resets nothing is not
    # what the kept check looks at.
    with _migrating(
        path, monkeypatch, LedgerMigration(_SOURCE, _bump_reviewer_access)
    ) as connection:
        ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)


def test_a_reset_step_that_fills_its_table_again_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _copy(tmp_path / "data")
    # The taste build's day, the first the fixture counted.
    row, *_ = _rows(path, "SELECT * FROM reviewer_task_requests ORDER BY rowid")

    def refill(connection: sqlite3.Connection) -> None:
        connection.execute(
            f"INSERT INTO reviewer_task_requests VALUES({','.join('?' * len(row))})",
            row,
        )

    step = _resetting(("reviewer_task_requests",), refill)
    with _migrating(path, monkeypatch, step) as connection:
        with pytest.raises(MetadataReportError, match=_INCOMPATIBLE):
            ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)


def test_a_reset_of_the_record_passes_the_chain_but_the_start_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The chain's own checks skip exactly the tables a step empties, so
    emptying the owner's decisions passes it; admission's dry run then
    refuses the ledger it leaves (a write's no-change row names a decision
    that is gone), so a start stops before it offers a confirmation, with
    nothing changed and no restore point."""
    path = _copy(tmp_path / "data")
    step = _resetting(_DECISIONS)
    with _migrating(path, monkeypatch, step) as connection:
        ledger_migrations.migrate_ledger(connection, _SOURCE, _SOURCE + 1)
        assert all(
            connection.execute(f"SELECT 1 FROM {table}").fetchone() is None
            for table in _DECISIONS
        )
    before = _sha(path)
    capsys.readouterr()
    waiting = regenerate_derived.upgrade_on_start(
        regeneration.SQLiteRegenerationStore(path, lambda: 1_800_000_000),
        configuration=_no_file,
        grace_seconds=0,
    )
    assert waiting is regenerate_derived.Waiting.STOPPED
    assert _sha(path) == before
    assert not (path.parent / "regeneration-backup").exists()
    assert json.loads(capsys.readouterr().err.splitlines()[-1]) == {
        "event": "upgrade_waiting",
        "reason": "stopped",
    }


def _no_file() -> Any:
    raise FileNotFoundError


# --- The real chain: format 11 to 12, a browser address (#2876) --------------

_V11 = _fixture(11)


def test_the_frozen_v11_fixture_migrates_to_format_12_keeping_its_settings(
    tmp_path: Path,
) -> None:
    """The step changes nothing: format 12's settings schema admits an
    optional browser address, and the frozen v11 owner settings, which name
    none, stay byte for byte, as every other ledger row does. The later
    steps add only the empty genre list and monthly limit tables."""
    (step,) = (
        value for value in ledger_migrations.LEDGER_MIGRATIONS if value.source == 11
    )
    assert (step.replaced, step.created) == ((), frozenset())
    path = _copy(tmp_path / "data", _V11)
    before = ledger_dump(path)
    assert before["owner_settings"]
    assert "browser_address" not in str(before["owner_settings"])
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (11, schema.LEDGER_FORMAT_VERSION)
    assert consent_counts(path)[-1] == (0, 0)
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r
        for t, r in {**before, "genre_list_changes": []}.items()
        if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)


# --- The real chain: format 12 to 13, what each question costs (#2278) ------

_V12 = _fixture(12)
_CHARGE_TABLES = {"reviewer_open_charges", "reviewer_spending"}


def test_the_frozen_ddl_of_format_13_is_this_builds() -> None:
    """The step's v13 literals are this build's DDL, and it creates only the
    two charge tables: no earlier object is dropped or altered."""
    (step,) = (
        value for value in ledger_migrations.LEDGER_MIGRATIONS if value.source == 12
    )
    build = {name: sql for _, name, _, sql in schema.build_partition().ledger_objects}
    assert (
        ledger_migrations.V13_REVIEWER_OPEN_CHARGES_SQL
        == (build["reviewer_open_charges"])
    )
    assert ledger_migrations.V13_REVIEWER_SPENDING_SQL == build["reviewer_spending"]
    assert step.replaced == ()
    assert step.created == frozenset(("table", name) for name in _CHARGE_TABLES)
    assert not _query(
        _V12,
        "SELECT name FROM sqlite_master WHERE name IN "
        "('reviewer_open_charges','reviewer_spending')",
    )


def test_the_frozen_v12_fixture_migrates_to_format_13_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The real command over the frozen v12 ledger keeps every earlier row
    and creates both charge tables empty; their checks then hold."""
    path = _copy(tmp_path / "data", _V12)
    before = ledger_dump(path)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (12, schema.LEDGER_FORMAT_VERSION)
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in before.items() if t not in _WRITTEN_BY_A_RUN
    }
    assert after["reviewer_open_charges"] == after["reviewer_spending"] == []
    assert _not_byte_for_byte(path) == []
    assert opens(path)
    rewrite(
        path,
        "INSERT INTO reviewer_open_charges(month,task,engine,model,worst_case,"
        "opened_at) VALUES('2026-12','cover_taste_judge','openai','gpt-6-luna',"
        "NULL,1)",
    )
    for refused in (
        "INSERT INTO reviewer_open_charges(month,task,engine,model,worst_case,"
        "opened_at) VALUES('2026-12','cover_taste_judge','codex','m',1,1)",
        "INSERT INTO reviewer_open_charges(month,task,engine,model,worst_case,"
        "opened_at) VALUES('Dec 2026','cover_observation','openai','m',1,1)",
        "INSERT INTO reviewer_open_charges(month,task,engine,model,worst_case,"
        "opened_at) VALUES('2026-12','cover_observation','openai','m',-1,1)",
        "INSERT INTO reviewer_spending VALUES"
        "('2026-12','cover_observation','openai','m',1,0,1,5,1)",
        "INSERT INTO reviewer_spending VALUES"
        "('2026-12','cover_observation','openai','m',1,1.5,0,0,0)",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            rewrite(path, refused)


def test_the_oldest_fixture_reaches_this_format_with_the_charge_tables_empty(
    tmp_path: Path,
) -> None:
    """The whole chain from the frozen v1 ledger ends with both charge tables
    and the limit table created empty, as the steps from formats 12 and 14
    make them."""
    path = _copy(tmp_path / "data", _fixture(1))
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _audit(path)[-1] == (1, schema.LEDGER_FORMAT_VERSION)
    after = ledger_dump(path)
    assert after["reviewer_open_charges"] == after["reviewer_spending"] == []
    assert after["reviewer_spending_limit"] == []
    assert opens(path)


# --- The real chain: format 13 to 14, each library's genre list (#1347) -------

_V13 = _fixture(13)
_GENRE_STEP = 13


def test_the_frozen_ddl_of_the_genre_list_step_is_this_builds() -> None:
    """The step's literals are this build's DDL and triggers: the step never
    reads either from the build, so a later DDL change cannot move what it
    creates."""
    (step,) = (
        value
        for value in ledger_migrations.LEDGER_MIGRATIONS
        if value.source == _GENRE_STEP
    )
    build = {name: sql for _, name, _, sql in schema.build_partition().ledger_objects}
    assert ledger_migrations.V14_GENRE_LIST_CHANGES_SQL == build["genre_list_changes"]
    assert all(
        build[name] == sql
        for name, sql in ledger_migrations.V14_GENRE_LIST_CHANGE_TRIGGERS.items()
    )
    assert (step.replaced, step.created) == (
        (),
        frozenset(
            {
                ("table", "genre_list_changes"),
                ("trigger", "genre_list_changes_no_update"),
                ("trigger", "genre_list_changes_no_delete"),
            }
        ),
    )


def test_the_frozen_v13_fixture_migrates_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The step adds the empty, append-only table of each library's genre
    list changes and changes no other ledger row: every library's list is
    the shipped one until the owner changes it."""
    path = _copy(tmp_path / "data", _V13)
    before = ledger_dump(path)
    assert "genre_list_changes" not in {
        name for (name,) in _query(path, "SELECT name FROM sqlite_master")
    }
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (_GENRE_STEP, schema.LEDGER_FORMAT_VERSION)
    after = ledger_dump(path)
    assert after["genre_list_changes"] == []
    created = {"genre_list_changes": [], **_GENRE_ANSWER_TABLES}
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in {**before, **created}.items() if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
    assert opens(path)
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(
                "INSERT INTO genre_list_changes VALUES('ebooks',1,'leave_out',"
                "'Werewolves','werewolves',NULL,NULL,?,?,1)",
                ("a" * 64, "b" * 64),
            )
        for statement in (
            "UPDATE genre_list_changes SET created_at=2",
            "DELETE FROM genre_list_changes",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(statement)
    finally:
        connection.close()


# --- The real chain: format 14 to 15, the monthly spending limit (#2278) -----

_V14 = _fixture(14)


def test_the_frozen_ddl_of_format_15_is_this_builds() -> None:
    """The step's v15 literal is this build's DDL, and it creates only the
    limit table: no earlier object is dropped or altered."""
    (step,) = (
        value for value in ledger_migrations.LEDGER_MIGRATIONS if value.source == 14
    )
    build = {name: sql for _, name, _, sql in schema.build_partition().ledger_objects}
    assert (
        ledger_migrations.V15_REVIEWER_SPENDING_LIMIT_SQL
        == build["reviewer_spending_limit"]
    )
    assert step.replaced == ()
    assert step.created == frozenset({("table", "reviewer_spending_limit")})
    assert not _query(
        _V14,
        "SELECT name FROM sqlite_master WHERE name='reviewer_spending_limit'",
    )


def test_the_frozen_v14_fixture_migrates_to_format_15_with_no_limit(
    tmp_path: Path,
) -> None:
    """The real command over the frozen v14 ledger keeps every earlier row,
    the charges and taste builds included, and creates the limit table with
    no row: no limit after the upgrade. Its checks then hold."""
    path = _copy(tmp_path / "data", _V14)
    before = ledger_dump(path)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION
    assert _audit(path)[-1] == (14, schema.LEDGER_FORMAT_VERSION)
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r for t, r in before.items() if t not in _WRITTEN_BY_A_RUN
    } | {"reviewer_spending_limit": [], **_GENRE_ANSWER_TABLES}
    assert after["reviewer_spending"] and after["cover_taste_builds"]
    assert _not_byte_for_byte(path) == []
    assert opens(path)
    rewrite(
        path,
        "INSERT INTO reviewer_spending_limit(singleton,limit_dollars,revision,"
        "changed_at) VALUES(1,10000,1,0)",
    )
    rewrite(
        path,
        "UPDATE reviewer_spending_limit SET limit_dollars=NULL,revision=2,"
        "answer='without',answer_month='2026-12',answer_revision=2,"
        "answered_at=5",
    )
    for refused in (
        "UPDATE reviewer_spending_limit SET limit_dollars=0",
        "UPDATE reviewer_spending_limit SET limit_dollars=10001",
        "UPDATE reviewer_spending_limit SET limit_dollars=1.5",
        "UPDATE reviewer_spending_limit SET limit_dollars='thirty'",
        "UPDATE reviewer_spending_limit SET revision=0",
        "UPDATE reviewer_spending_limit SET answer='maybe'",
        "UPDATE reviewer_spending_limit SET answer_month='Dec 2026'",
        "UPDATE reviewer_spending_limit SET answer_revision=NULL",
        "UPDATE reviewer_spending_limit SET pressed=2",
        "UPDATE reviewer_spending_limit SET answer=NULL,answer_month=NULL,"
        "answer_revision=NULL,answered_at=NULL,pressed=1",
        "INSERT INTO reviewer_spending_limit(singleton,revision,changed_at) "
        "VALUES(2,1,0)",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            rewrite(path, refused)


# --- The real chain: format 15 to 16, an applied genre answer (#1347) ---------

_V15 = _fixture(15)
_GENRE_ANSWER_STEP = 15
_GENRE_ANSWER_TABLES: dict[str, list[tuple[object, ...]]] = {
    "genre_answer_applications": [],
    "genre_answer_application_works": [],
}


def test_the_frozen_ddl_of_the_genre_answer_step_is_this_builds() -> None:
    """The step's literals are this build's DDL, index and triggers."""
    (step,) = (
        value
        for value in ledger_migrations.LEDGER_MIGRATIONS
        if value.source == _GENRE_ANSWER_STEP
    )
    build = {name: sql for _, name, _, sql in schema.build_partition().ledger_objects}
    assert (
        ledger_migrations.V16_GENRE_ANSWER_APPLICATIONS_SQL
        == build["genre_answer_applications"]
    )
    assert (
        ledger_migrations.V16_GENRE_ANSWER_APPLICATION_WORKS_SQL
        == build["genre_answer_application_works"]
    )
    assert (
        ledger_migrations.V16_GENRE_ANSWER_APPLICATION_WORKS_ITEM_INDEX_SQL
        == build["genre_answer_application_works_item"]
    )
    assert all(
        build[name] == sql
        for name, sql in ledger_migrations.V16_GENRE_ANSWER_TRIGGERS.items()
    )
    assert (step.replaced, step.resets) == ((), ())
    assert step.created == frozenset(
        {
            ("table", "genre_answer_applications"),
            ("table", "genre_answer_application_works"),
            ("index", "genre_answer_application_works_item"),
            *(
                ("trigger", name)
                for name in ledger_migrations.V16_GENRE_ANSWER_TRIGGERS
            ),
        }
    )
    # An audit record and the binding of unwritten applied decisions: no
    # reset may empty them.
    assert {
        "genre_answer_applications",
        "genre_answer_application_works",
    } <= ledger_migrations._NEVER_RESET


def test_the_frozen_v15_fixture_migrates_keeping_every_ledger_row(
    tmp_path: Path,
) -> None:
    """The step adds the two empty, append-only tables and changes no other
    ledger row: no answer was applied before format 16."""
    path = _copy(tmp_path / "data", _V15)
    before = ledger_dump(path)
    assert not {"genre_answer_applications", "genre_answer_application_works"} & {
        name for (name,) in _query(path, "SELECT name FROM sqlite_master")
    }
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert _format(path) == schema.LEDGER_FORMAT_VERSION == _GENRE_ANSWER_STEP + 1
    assert _audit(path)[-1] == (_GENRE_ANSWER_STEP, _GENRE_ANSWER_STEP + 1)
    after = ledger_dump(path)
    assert {t: r for t, r in after.items() if t not in _WRITTEN_BY_A_RUN} == {
        t: r
        for t, r in {**before, **_GENRE_ANSWER_TABLES}.items()
        if t not in _WRITTEN_BY_A_RUN
    }
    assert _not_byte_for_byte(path) == []
