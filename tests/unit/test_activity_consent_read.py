"""Library's write-ready notice reads Activity's consent inputs alone (#1236).

The notice needs the waiting reasons, the destination capabilities, the
configured libraries and the null backup readiness Activity reports. None is an
Activity fact, so the narrow read takes no catch-up. These oracles compare it,
state by state over one store, with the consent fields of Activity's own page,
and show it touches no history projection while Activity's page would.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence import field_effect_activity
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    ReviewWebConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.bootstrap.composition import (
    compose_field_effect_activity_projection,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from tests.unit.test_pending_field_effect_lookup import (  # noqa: F401
    _digest,
    _effect,
    store,
)

CONSENT_KEYS = (
    "backup_ready",
    "capabilities",
    "configured_libraries",
    "lapsed_consents",
    "paused",
    "waiting",
)
BASIS_KEYS = ("capabilities", "configured_libraries")


def _basis(view: dict[str, object]) -> object:
    """The browser's `consentBasis` over one view, less the policy it adds (#1279)."""
    libraries = cast("list[dict[str, str]]", view["configured_libraries"])
    capabilities = cast("list[dict[str, object]]", view["capabilities"])
    return (
        sorted((item["connection"], item["library"]) for item in libraries),
        sorted(
            (
                item["connection"],
                item["library"],
                item["state"],
                sorted(
                    (entry["destination"], entry["state"], entry["consented"])
                    for entry in cast("list[dict[str, object]]", item["destinations"])
                ),
            )
            for item in capabilities
        ),
    )


def _configuration() -> ApplicationConfiguration:
    return ApplicationConfiguration(
        (TargetConnectionConfiguration("primary", "http://127.0.0.1:1", None),),
        (LibraryConfiguration("books", "primary", "Books", "ebook", None, ()),),
        (),
        (),
        review=ReviewWebConfiguration("http://127.0.0.1:1", "/synthetic/owner.hash"),
    )


def _state(waiting: dict[str, int]) -> str:
    """The notice's state, as `readWriteConsent` reads it off the queue."""
    if waiting["applying"]:
        return "applying"
    if waiting["awaiting_permission"]:
        return "off"
    return "enabled" if waiting["scheduled"] else "complete"


class _Readers:
    """The generation's two readers over one store, composed as production does."""

    def __init__(self, path: Path) -> None:
        self.recovery: tuple[dict[str, int | str | list[str] | None], ...] = ()
        recovery = cast(
            "SQLiteProviderRecoveryStore",
            SimpleNamespace(activity_snapshot=lambda: self.recovery),
        )
        self.connections = [
            sqlite3.connect(path, check_same_thread=False) for _ in range(2)
        ]
        history = SQLiteMetadataReportRepository(self.connections[0])
        history.configure_activity_page_reader(
            ActivityFactStore(path.with_name("activity-facts.sqlite"))
        )
        permissions = SQLiteMetadataReportRepository(self.connections[1])
        permissions.configure_activity_page_reader()
        self.history_repository = history
        self.history = compose_field_effect_activity_projection(
            _configuration(), history, recovery
        )
        self.permissions = compose_field_effect_activity_projection(
            _configuration(), permissions, recovery
        )

    def close(self) -> None:
        for connection in self.connections:
            connection.close()


@pytest.fixture
def readers(
    store: tuple[sqlite3.Connection, list[str]],  # noqa: F811
) -> Iterator[tuple[sqlite3.Connection, list[str], _Readers]]:
    writer, pending = store
    value = _Readers(Path(writer.execute("PRAGMA database_list").fetchone()[2]))
    try:
        yield writer, pending, value
    finally:
        value.close()


def _assert_oracle(
    application: ContinuousGuardedApplication, history: ContinuousGuardedApplication
) -> dict[str, object]:
    consent = application.activity_consent()
    page = history.activity()
    assert set(consent) == set(CONSENT_KEYS)
    assert consent == {key: page[key] for key in CONSENT_KEYS}
    return consent


def test_the_consent_read_states_what_activity_states_in_every_queue_state(
    readers: tuple[sqlite3.Connection, list[str], _Readers],
) -> None:
    writer, _, value = readers
    states: list[str] = []
    unavailable: list[str] = []
    bases: list[object] = []

    def step() -> dict[str, object]:
        consent = _assert_oracle(value.permissions, value.history)
        # The browser keeps a permission draft while its basis holds, and reads
        # it off readiness at check time but off this read at confirmation, so
        # the two must agree at rest (#1279).
        readiness = value.permissions.activity_permission_readiness()
        assert {key: readiness[key] for key in BASIS_KEYS} == {
            key: consent[key] for key in BASIS_KEYS
        }
        bases.append(_basis(consent))
        # The same projection answers on the history reader's own lock.
        assert value.history.activity_consent() == consent
        waiting = cast("dict[str, int]", consent["waiting"])
        states.append(_state(waiting))
        capabilities = cast("list[dict[str, object]]", consent["capabilities"])
        unavailable.append(str(capabilities[0]["state"]))
        return consent

    off = step()
    assert off["backup_ready"] is None
    # A connection that needs checking, and a provider recovery holding work.
    writer.execute(
        "INSERT INTO field_effect_suspensions VALUES('connection','primary','',"
        "'connection_unavailable',1,'{}')"
    )
    writer.commit()
    value.recovery = (
        {"state": "dormant", "affected_count": 3, "next_eligible_at": None},
    )
    held = step()
    assert cast("dict[str, int]", held["waiting"])["held_for_recovery"] == 4
    writer.execute("DELETE FROM field_effect_suspensions")
    writer.commit()
    value.recovery = ()
    # Permission granted, then the queue moves through each state it reports.
    SQLiteMetadataReportRepository(writer).grant_field_effect_consent_matrix(
        "primary", (("books", ("title", "authors")),), 5
    )
    step()
    # Effects whose decisions are gone leave the prepared counts alone, so
    # only the queue the reasons are read off moves.
    for label, state in (("planned", "planned"), ("applying", "applying")):
        decision = "human_decision_" + _digest(label)
        _effect(writer, label, decision, json.dumps({"plan": {}}), state)
        writer.commit()
        step()
    writer.execute("UPDATE field_effects SET state='verified'")
    writer.commit()
    step()
    assert states == ["off", "off", "complete", "enabled", "applying", "complete"]
    assert unavailable == ["allowed", "connection_unavailable", *["allowed"] * 4]
    # The queue moving leaves the basis alone; a connection condition and a
    # grant each change it.
    assert bases[0] != bases[1] and bases[0] != bases[2]
    assert bases[2:] == [bases[2]] * 4


def _every_state(writer: sqlite3.Connection) -> None:
    """Plant effects in every state, each state in a count of its own."""
    connection, library, item, case = writer.execute(
        "SELECT connection_name,library_name,item_id,review_case_id "
        "FROM current_review_case_lineages WHERE review_case_id IS NOT NULL LIMIT 1"
    ).fetchone()
    placed = 0

    def effect(
        state: str,
        target: str = "title",
        connection: str = connection,
        **document: object,
    ) -> str:
        nonlocal placed
        placed += 1
        decision = "human_decision_" + _digest(f"state-{placed}")
        _effect(
            writer,
            f"state-{placed}",
            decision,
            json.dumps(
                {
                    "plan": {"authority": {"origin": "owner", "review_case_id": case}},
                    **document,
                }
            ),
            state,
            # One effect a field: a busy target would defer the others on it.
            target=(connection, library, item if document else f"w{placed}", target),
        )
        writer.execute(
            "INSERT INTO field_effect_authorities VALUES(?,1,1,'{}')", (decision,)
        )
        return "effect_plan_" + _digest(f"state-{placed}")

    for state, count in (
        ("planned", 1),
        ("retryable", 2),
        ("claimed", 4),
        ("applying", 8),
        ("reconciling", 16),
        ("verified", 3),
        ("superseded", 3),
        ("abandoned", 3),
    ):
        for _ in range(count):
            effect(state)
    # Deferred: the field is held after an unexpected answer.
    writer.execute(
        "INSERT INTO field_effect_suspensions VALUES('destination',?,'genres',"
        "'unexpected_effect_behavior',1,'{}')",
        (connection,),
    )
    for state in ("planned", "retryable"):
        effect(state, "genres")
    # Read back once its lost connection returns.
    plan = effect("reconciling", connection="lost")
    writer.execute(
        "INSERT INTO field_effect_actions VALUES(?,?,'targeted_read','claimed',1,1,'{}')",
        ("effect_action_" + _digest("read-back"), plan),
    )
    writer.execute(
        "INSERT INTO field_effect_suspensions VALUES('connection','lost','',"
        "'connection_unavailable',1,'{}')"
    )
    # Stopped: tried again on its own, waiting for the owner, and neither.
    for failure in ("circuit_open", "target_changed", "readback", "consent"):
        effect("stale", failure=failure)
    effect("stale", "cover", failure="circuit_open")
    writer.commit()


def test_the_consent_read_counts_every_waiting_state(
    readers: tuple[sqlite3.Connection, list[str], _Readers],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its narrow counts equal Activity's with every state in the store (#2517)."""
    writer, _, value = readers
    _every_state(writer)
    consent = _assert_oracle(value.permissions, value.history)
    waiting = cast("dict[str, int]", consent["waiting"])
    # The deferred and read-back effects are in none; one stopped write retries.
    assert waiting["scheduled"] == 1
    assert waiting["retrying"] == 2 + 1
    assert waiting["applying"] == 4 + 8 + 16
    repository = cast("SQLiteMetadataReportRepository", value.permissions._repository)
    whole = repository.field_effect_activity_summary()
    narrow = repository.field_effect_consent_summary()
    # The two that wait for the owner, and the stopped cover.
    assert whole.pop("owner_action_required") == 3
    counts = cast("dict[str, int]", whole.pop("counts"))
    assert narrow.pop("counts") == {
        state: count
        for state, count in counts.items()
        if state not in {"stale", "verified", "superseded", "abandoned"}
    }
    assert narrow == whole
    # A read that left one waiting state out would not equal Activity's.
    states = field_effect_activity._FIELD_EFFECT_WAITING_STATES_SQL
    names = states[1:-1].split(",")
    assert len(names) == 5
    for name in names:
        with monkeypatch.context() as patched:
            # The reader keeps its status per stamp (#2440): read it afresh.
            patched.setattr(repository._field_effect_activity, "_pending_reads", {})
            patched.setattr(
                field_effect_activity,
                "_FIELD_EFFECT_WAITING_STATES_SQL",
                "(" + ",".join(other for other in names if other != name) + ")",
            )
            assert value.permissions.activity_consent() != consent, name


@pytest.mark.parametrize("subtitle", ("none", "current", "replaced", "unrecorded"))
@pytest.mark.parametrize("case_current", (True, False))
@pytest.mark.parametrize("decision_current", (True, False))
def test_a_damaged_stopped_write_refuses_activity_and_the_consent_read(
    readers: tuple[sqlite3.Connection, list[str], _Readers],
    subtitle: str,
    case_current: bool,
    decision_current: bool,
) -> None:
    """Activity's owner-action count reads the rounds of every write stopped on
    a retried failure, current or not. The consent read never states that count,
    but refuses the same damaged history (#2517)."""
    writer, _, value = readers
    connection, library, item, case = writer.execute(
        "SELECT connection_name,library_name,item_id,review_case_id "
        "FROM current_review_case_lineages WHERE review_case_id IS NOT NULL LIMIT 1"
    ).fetchone()
    title, companion = (
        "human_decision_" + _digest(f"damaged-{field}") for field in ("title", "sub")
    )
    plan: dict[str, object] = {
        "authority": {
            "origin": "owner",
            "review_case_id": case if case_current else "replaced",
        }
    }
    if subtitle != "none":
        plan["subtitle_companion"] = {"authority": {"decision_id": companion}}
    _effect(
        writer,
        "damaged",
        title,
        json.dumps({"failure": "circuit_open", "plan": plan}),
        "stale",
        target=(connection, library, item, "title"),
    )
    authorities = [(title, int(decision_current))]
    if subtitle in ("current", "replaced"):
        authorities.append((companion, int(subtitle == "current")))
    writer.executemany(
        "INSERT INTO field_effect_authorities VALUES(?,?,1,'{}')", authorities
    )

    def event(sequence: int, kind: str, document: str) -> None:
        # No constraint refuses these documents: only damage to the file leaves
        # a malformed one.
        writer.execute(
            "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,"
            "occurred_at,document) VALUES(?,?,?,?,1,?)",
            (
                "effect_event_" + _digest(f"damaged-{sequence}"),
                "effect_plan_" + _digest("damaged"),
                sequence,
                kind,
                document,
            ),
        )
        writer.commit()

    repository = cast("SQLiteMetadataReportRepository", value.permissions._repository)
    # Neither reads what is no stop, so its damage refuses neither.
    event(1, "planned", "{not json")
    expected = value.permissions.activity_consent()
    whole = repository.field_effect_activity_summary()
    retries = case_current and decision_current and subtitle in ("none", "current")
    assert whole["retry_waiting"] == int(retries)
    assert cast("dict[str, int]", expected["waiting"])["retrying"] == int(retries)
    event(2, "stale", "{not json")
    for application in (value.permissions, value.history):
        with pytest.raises(FieldEffectError, match="persistence"):
            application.activity_consent()
    with pytest.raises(FieldEffectError, match="persistence"):
        value.history.activity()
    for read in (
        repository.field_effect_activity_summary,
        repository.field_effect_consent_summary,
    ):
        with pytest.raises(FieldEffectError, match="persistence"):
            read()
    # A write that no longer stands stopped is read by neither.
    writer.execute("UPDATE field_effects SET state='superseded'")
    writer.commit()
    value.permissions.activity_consent()
    repository.field_effect_activity_summary()


def test_the_consent_read_takes_no_activity_history_step(
    readers: tuple[sqlite3.Connection, list[str], _Readers],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even on the history reader, nothing builds or catches up its facts."""
    _, _, value = readers
    expected = value.permissions.activity_consent()

    def touched(*_arguments: object, **_options: object) -> None:
        raise AssertionError("the consent read touched Activity history")

    activity = field_effect_activity.SQLiteFieldEffectActivityRepository
    for name in ("_caught_up", "_activity_fact_page", "_activity_fact_step"):
        monkeypatch.setattr(activity, name, touched)
    monkeypatch.setattr(ActivityFactStore, "refresh", touched)
    facts = value.history_repository._field_effect_activity._activity_facts
    # The fact file is opened at the first refresh, which never comes.
    assert facts is not None and facts.contents() is None
    assert value.history.activity_consent() == expected
    assert facts.contents() is None
    # The same guard stops Activity's own page, so it is not vacuous.
    with pytest.raises(AssertionError, match="touched Activity history"):
        value.history.activity()


def test_the_consent_read_is_one_snapshot(
    readers: tuple[sqlite3.Connection, list[str], _Readers],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its summary and prepared counts are read inside one read transaction."""
    _, _, value = readers
    repository = cast("SQLiteMetadataReportRepository", value.permissions._repository)
    connection = repository._connection
    seen: list[bool] = []
    for name in (
        "field_effect_consent_summary",
        "pending_field_effect_decision_counts",
    ):
        read = getattr(repository, name)

        def observed(*args: object, read: Callable[..., object] = read) -> object:
            seen.append(connection.in_transaction)
            return read(*args)

        monkeypatch.setattr(repository, name, observed)
    value.permissions.activity_consent()
    assert seen == [True, True]
    assert not connection.in_transaction
