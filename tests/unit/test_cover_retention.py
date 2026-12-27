"""The original an automatic cover switch replaces is kept for Put back (#1363)."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import sqlite3
import stat
import sys
import threading
from pathlib import Path

import pytest

from mechanical_librarian.adapters.cover_artifacts import (
    CoverDecodeRejected,
    decode_cover,
)
from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import PrivateCoverRecoveryStore
from mechanical_librarian.adapters.field_effect_runtime import DurableBackupReadiness
from mechanical_librarian.adapters.persistence import retained_covers
from mechanical_librarian.adapters.persistence.metadata_reports import (
    MetadataReportError,
    open_repository,
)
from mechanical_librarian.adapters.retained_covers import (
    ContentAddressedOriginals,
    RetainedCoverFull,
    RetainedCoverStore,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.cover_retention import CoverRetention
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.application.operations import aggregate_incidents
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.cover_automatic_decision import (
    CoverAutomaticDecision,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    MEASURED_REPLACEMENT_IDENTITY,
)
from mechanical_librarian.domain.field_effect import (
    CLEANUP_RETRY_SECONDS,
    FieldEffectOperation,
)
from mechanical_librarian.domain.readable_activity import failure_reason
from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
from tests.support.field_effects import (
    CAPABILITY,
    DEPENDENCY,
    _authorize,
    _EffectEnvironment,
    _plan,
    envelope,
)
from tests.support.field_effects import (
    effects as effects,
)

OLD = b"old-cover"
OLD_DIGEST = hashlib.sha256(OLD).hexdigest()
NEW = "cover_" + "9" * 64


@pytest.fixture(autouse=True)
def _measured_record(monkeypatch: pytest.MonkeyPatch) -> None:
    # A switch of a populated cover is the measured rules' replacement, which
    # only a qualification record admits; this stands in for one (#1363).
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )


def _automatic_cover(suffix: str = "0") -> CoverAutomaticDecision:
    fixture = Path(__file__).parents[1] / "fixtures/cover-authority-v2.json"
    raw = json.loads(json.loads(fixture.read_text())["decisions"][0])
    arguments = {
        name: raw.get(name)
        for name in inspect.signature(CoverAutomaticDecision.create).parameters
    }
    arguments.update(
        rank_key=tuple(raw["rank_key"]),
        citation_ids=tuple(raw["citation_ids"]),
        policy_option="fixed_source_order:measured_replacement",
        qualification_identity=MEASURED_REPLACEMENT_IDENTITY,
        reason="below_floor",
        artifact_id=NEW,
        candidate_id="alternative_" + (suffix * 64)[:64],
    )
    return CoverAutomaticDecision.create(**arguments)


def _service(
    effects: _EffectEnvironment, store: RetainedCoverStore
) -> GuardedFieldApplication:
    return GuardedFieldApplication(
        effects.repository,
        effects.target,
        effects.backup,
        effects.capabilities,
        effects.authority,
        effects.dependencies,
        effects.consent,
        effects.recovery,
        effects.reevaluation,
        effects.clock,
        effects.preclaim,
        effects.claim_hook,
        effects.recovery_hook,
        cover_retention=CoverRetention(
            store, effects.repository, effects.recovery.read, effects.clock
        ),
    )


def _root(effects: _EffectEnvironment) -> Path:
    return Path(effects.temporary.name) / "retained-covers"


def _automatic_plan(
    effects: _EffectEnvironment,
    service: GuardedFieldApplication,
    *,
    pre: str | None = "cover_" + OLD_DIGEST,
    work_id: str = "book-1",
    suffix: str = "0",
) -> FieldEffectOperation:
    automatic = _automatic_cover(suffix)
    effects.authority.automatic_values[automatic.decision_id] = envelope("cover", NEW)
    _authorize(effects, automatic, work_id=work_id)
    result = service.plan(
        automatic,
        connection="primary",
        library="books",
        work_id=work_id,
        destination="cover",
        pre_value=pre,
        desired_value=envelope("cover", NEW),
        target_fingerprint=automatic.target_fingerprint,
        target_version="version-1",
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )
    assert result is not None
    assert result.plan.authority.origin == "automatic_policy"
    effects.target.seed(result.plan)
    return result


def _removals(effects: _EffectEnvironment) -> list[tuple[str, str, str, int]]:
    connection = sqlite3.connect(effects.database_path)
    try:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT plan_id,reason,state,attempt FROM retained_cover_removals"
            )
        ]
    finally:
        connection.close()


def test_a_verified_automatic_switch_keeps_the_original_privately(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)

    assert service.apply(planned.plan.plan_id).state == "verified"

    kept = _root(effects) / f"{OLD_DIGEST}.retained"
    assert kept.read_bytes() == OLD
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert stat.S_IMODE(_root(effects).stat().st_mode) == 0o700
    assert effects.repository.retained_cover_original("primary", "books", "book-1") == (
        OLD_DIGEST,
        planned.plan.plan_id,
        planned.plan.authority.decision_id,
    )
    assert _removals(effects) == []
    # The recovery copy is discharged as before; only the retained copy stays.
    assert not effects.recovery.exists(planned.plan.plan_id)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="only Linux binds the database file"
)
def test_keeping_the_original_costs_no_second_database_check(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The original is recorded between the two runs of the guards, by a save
    the kept check follows (#2654)."""
    checks: list[tuple[object, ...] | None] = []
    activity = effects.repository._field_effect_activity
    check = activity._fresh_database_quick_check

    def counted() -> tuple[object, ...] | None:
        checks.append(check())
        return checks[-1]

    monkeypatch.setattr(activity, "_fresh_database_quick_check", counted)
    service = _service(effects, RetainedCoverStore(_root(effects)))
    monkeypatch.setattr(service, "_backup", DurableBackupReadiness(effects.repository))
    planned = _automatic_plan(effects, service)

    assert service.apply(planned.plan.plan_id).state == "verified"

    assert (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    assert checks == [("ok",)]


def test_an_owner_cover_decision_and_an_automatic_fill_retain_nothing(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    owner = _plan(effects, "cover", "cover_" + OLD_DIGEST, NEW, "b")
    fill = _automatic_plan(effects, service, pre=None, work_id="book-2")

    assert service.apply(owner.plan.plan_id).state == "verified"
    assert service.apply(fill.plan.plan_id).state == "verified"
    assert list(_root(effects).iterdir()) == []
    assert (
        effects.repository.retained_cover_original("primary", "books", "book-1") is None
    )


def test_an_original_that_does_not_match_the_plan_refuses_the_write(
    effects: _EffectEnvironment,
) -> None:
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "other-recovery", lambda _: b"changed-cover"
    )
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    sent: list[str] = []
    effects.target.before_apply = lambda plan: sent.append(plan.plan_id)

    result = service.apply(planned.plan.plan_id)

    assert (result.state, result.failure) == ("stale", "cover_retention")
    assert sent == []
    assert list(_root(effects).iterdir()) == []
    assert (
        effects.repository.retained_cover_original("primary", "books", "book-1") is None
    )


def test_a_full_store_turns_the_switch_away_and_drops_nothing_older(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects), maximum_entries=1)
    older = b"an-older-original"
    store.keep(hashlib.sha256(older).hexdigest(), older)
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    sent: list[str] = []
    effects.target.before_apply = lambda plan: sent.append(plan.plan_id)

    result = service.apply(planned.plan.plan_id)

    assert (result.state, result.failure) == ("stale", "cover_retention")
    assert sent == []
    # The binding preceded the refusal, so the stale plan owes a removal; it
    # finds nothing of its own to remove and leaves the older original alone.
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "pending", 0)]
    service.run_pending_cleanups()
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "completed", 1)]
    assert [path.name for path in _root(effects).iterdir()] == [
        f"{hashlib.sha256(older).hexdigest()}.retained"
    ]


def test_a_plan_that_ends_unverified_removes_its_original_through_the_obligation(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    # Audiobookshelf changes after the original was kept and before the claim.
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )

    result = service.apply(planned.plan.plan_id)

    assert (result.state, result.failure) == ("stale", "target_changed")
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "pending", 0)]
    assert (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    service.run_pending_cleanups()
    assert not (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "completed", 1)]
    assert (
        effects.repository.retained_cover_original("primary", "books", "book-1") is None
    )


def test_a_failed_removal_stays_pending_and_restart_recovery_retries_it(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )
    original_remove = store.remove

    def failing_remove(digest: str) -> None:
        raise OSError("synthetic removal failure")

    monkeypatch.setattr(store, "remove", failing_remove)
    assert service.apply(planned.plan.plan_id).state == "stale"
    service.run_pending_cleanups()
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "pending", 1)]
    assert (_root(effects) / f"{OLD_DIGEST}.retained").exists()

    monkeypatch.setattr(store, "remove", original_remove)
    restarted = _service(effects, store)
    restarted.recover_startup()
    assert not (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "completed", 2)]


class _PendingRemovals:
    """Two pending removals, in the order they are due."""

    def __init__(self) -> None:
        self.settled: list[tuple[str, str]] = []

    def record_retained_cover(
        self, plan_id: str, original_digest: str, byte_count: int, retained_at: int
    ) -> None:
        raise AssertionError("a removal pass keeps nothing")

    def pending_retained_cover_removals(
        self, limit: int, now: int
    ) -> tuple[tuple[str, str, bool], ...]:
        return ("first", "a" * 64, False), ("second", "b" * 64, False)

    def complete_retained_cover_removal(self, plan_id: str, changed_at: int) -> None:
        self.settled.append((plan_id, "completed"))

    def fail_retained_cover_removal(self, plan_id: str, changed_at: int) -> None:
        self.settled.append((plan_id, "failed"))


class _FirstStuck:
    """Kept files whose first original cannot be removed."""

    def __init__(self) -> None:
        self.removed: list[str] = []

    def keep(self, digest: str, original: bytes) -> None:
        raise AssertionError("a removal pass keeps nothing")

    def remove(self, digest: str) -> None:
        if digest == "a" * 64:
            raise OSError("synthetic removal failure")
        self.removed.append(digest)


def test_an_original_that_cannot_be_removed_does_not_hold_back_the_next() -> None:
    files, records = _FirstStuck(), _PendingRemovals()
    retention = CoverRetention(files, records, lambda _plan: None, lambda: 10)
    assert retention.run_removals() == 1
    assert files.removed == ["b" * 64]
    assert records.settled == [("first", "failed"), ("second", "completed")]


def test_one_cleanup_pass_counts_recovery_copies_and_kept_originals_together(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    # An owner's written cover whose recovery copy could not be removed.
    owner = _plan(effects, "cover", "cover_" + OLD_DIGEST, NEW, "b")
    effects.recovery.fail_remove_next = True
    assert service.apply(owner.plan.plan_id).state == "verified"
    # A switch that ended unverified leaves its kept original to remove.
    switch = _automatic_plan(effects, service, work_id="book-2")
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )
    assert service.apply(switch.plan.plan_id).state == "stale"

    assert service.run_pending_cleanups() == 2
    assert not effects.recovery.exists(owner.plan.plan_id)
    assert _removals(effects) == [(switch.plan.plan_id, "unverified", "completed", 1)]


def test_an_original_another_binding_still_needs_is_not_removed(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    kept = _automatic_plan(effects, service, work_id="book-1", suffix="1")
    assert service.apply(kept.plan.plan_id).state == "verified"
    ended = _automatic_plan(effects, service, work_id="book-2", suffix="2")
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )

    assert service.apply(ended.plan.plan_id).state == "stale"
    service.run_pending_cleanups()

    assert (_root(effects) / f"{OLD_DIGEST}.retained").read_bytes() == OLD
    assert _removals(effects) == [(ended.plan.plan_id, "unverified", "completed", 1)]
    assert effects.repository.retained_cover_original("primary", "books", "book-1") == (
        OLD_DIGEST,
        kept.plan.plan_id,
        kept.plan.authority.decision_id,
    )


def test_bindings_are_append_only_and_their_removals_are_reconciled_on_open(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )
    assert service.apply(planned.plan.plan_id).state == "stale"
    effects.repository.close()

    connection = sqlite3.connect(effects.database_path)
    try:
        for statement in (
            "UPDATE retained_cover_bindings SET byte_count=1",
            "DELETE FROM retained_cover_bindings",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(statement)
        # A stale plan whose removal obligation vanished is refused on open.
        connection.execute("DELETE FROM retained_cover_removals")
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(MetadataReportError):
        open_repository(effects.database_path, cross_thread=True)


def test_retention_failures_write_nothing_to_the_operational_streams(
    effects: _EffectEnvironment, capfd: pytest.CaptureFixture[str]
) -> None:
    store = RetainedCoverStore(_root(effects), maximum_entries=1)
    store.keep(hashlib.sha256(b"x").hexdigest(), b"x")
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)

    assert service.apply(planned.plan.plan_id).failure == "cover_retention"
    service.run_pending_cleanups()

    captured = capfd.readouterr()
    assert captured.out == captured.err == ""


def test_a_switch_stopped_by_retention_says_why_in_activity(
    effects: _EffectEnvironment,
) -> None:
    """The owner can see why a stopped automatic switch did not happen."""
    store = RetainedCoverStore(_root(effects), maximum_entries=1)
    older = b"an-older-original"
    store.keep(hashlib.sha256(older).hexdigest(), older)
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    assert service.apply(planned.plan.plan_id).failure == "cover_retention"

    activity = ContinuousGuardedApplication(
        effects.repository,
        {},
        {},
        PersistedFieldEffectAuthority(effects.repository),
        (("primary", "books"),),
        lambda: 2_000,
        lambda *_: None,
        activity_only=True,
    ).activity()
    events = activity["events"]
    assert isinstance(events, list)
    (event,) = [
        event
        for event in events
        if event["destination"] == "cover" and event["state"] == "stale"
    ]
    facts = {str(item["label"]): str(item["value"]) for item in event["evidence"]}
    assert "Why it stopped" not in facts
    assert facts["What happened"] == (
        "Mechanical Librarian could not save a copy of the current cover, "
        "so it left the cover unchanged"
    )


def test_the_retention_failure_reads_as_a_plain_reason() -> None:
    assert failure_reason("cover_retention") == (
        "Mechanical Librarian could not save a copy of the current cover, "
        "so it left the cover unchanged"
    )


def test_the_store_refuses_bytes_that_do_not_match_their_digest(tmp_path: Path) -> None:
    root = tmp_path / "retained"
    store = RetainedCoverStore(root)
    with pytest.raises(ValueError):
        store.keep("0" * 64, OLD)
    with pytest.raises(ValueError):
        store.keep("not-a-digest", OLD)
    assert list(root.iterdir()) == []


def test_keeping_again_refuses_a_pipe_swapped_in_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The open file is checked again: a pipe put under the name after the
    check by name is refused instead of blocking the keep."""
    root = tmp_path / "retained"
    store = RetainedCoverStore(root)
    digest = hashlib.sha256(OLD).hexdigest()
    store.keep(digest, OLD)
    path = root / f"{digest}.retained"
    checked_by_name = store._require_private_file

    def swap_after_the_check(information: os.stat_result) -> None:
        checked_by_name(information)
        if not stat.S_ISFIFO(path.lstat().st_mode):
            path.unlink()
            os.mkfifo(path, 0o600)

    monkeypatch.setattr(store, "_require_private_file", swap_after_the_check)
    refused: list[ValueError] = []

    def keep() -> None:
        try:
            store.keep(digest, OLD)
        except ValueError as error:
            refused.append(error)

    keeper = threading.Thread(target=keep, daemon=True)
    keeper.start()
    keeper.join(5)
    waiting = keeper.is_alive()
    if waiting:
        # A writer that comes and goes ends the keep this test left waiting.
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        keeper.join()
    assert not waiting
    assert 1 == len(refused)


def test_the_store_refuses_a_pipe_under_an_original_name_without_waiting(
    tmp_path: Path,
) -> None:
    """Only a private regular file is an original; a pipe has no writer to wait for."""
    root = tmp_path / "retained"
    store = RetainedCoverStore(root)
    digest = hashlib.sha256(OLD).hexdigest()
    os.mkfifo(root / f"{digest}.retained", 0o600)
    refused: list[ValueError] = []

    def read() -> None:
        try:
            store.read(digest)
        except ValueError as error:
            refused.append(error)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(5)
    waiting = reader.is_alive()
    if waiting:
        # A writer that comes and goes ends the read this test left waiting.
        os.close(os.open(root / f"{digest}.retained", os.O_WRONLY | os.O_NONBLOCK))
        reader.join()
    assert not waiting
    assert 1 == len(refused)


def test_the_store_bounds_total_bytes_and_keeping_again_is_a_no_op(
    tmp_path: Path,
) -> None:
    store = RetainedCoverStore(tmp_path / "retained", maximum_bytes=len(OLD) + 1)
    store.keep(OLD_DIGEST, OLD)
    store.keep(OLD_DIGEST, OLD)
    with pytest.raises(RetainedCoverFull):
        store.keep(hashlib.sha256(b"another").hexdigest(), b"another")
    store.remove(OLD_DIGEST)
    store.remove(OLD_DIGEST)
    assert list((tmp_path / "retained").iterdir()) == []


def test_the_store_refuses_a_shared_directory(tmp_path: Path) -> None:
    root = tmp_path / "retained"
    root.mkdir(mode=0o755)
    os.chmod(root, 0o755)
    with pytest.raises(ValueError):
        RetainedCoverStore(root)


def _activity(effects: _EffectEnvironment) -> dict[str, object]:
    return ContinuousGuardedApplication(
        effects.repository,
        {},
        {},
        PersistedFieldEffectAuthority(effects.repository),
        (("primary", "books"),),
        lambda: 2_000,
        lambda *_: None,
        activity_only=True,
    ).activity()


def test_a_removal_that_runs_out_of_attempts_counts_as_stuck_cleanup(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )

    def failing_remove(digest: str) -> None:
        raise OSError("synthetic removal failure")

    monkeypatch.setattr(store, "remove", failing_remove)
    assert service.apply(planned.plan.plan_id).state == "stale"
    for _ in range(4):
        service.run_pending_cleanups()

    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "pending", 3)]
    # Counted with the recovery cleanups, where exhausted ones are counted.
    cleanup = effects.repository.field_effect_activity_data(1, include_events=False)[
        "cleanup"
    ]
    assert cleanup == {"pending": 1, "exhausted": 1}
    # The stuck original still holds its place under the store's bound.
    assert (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    with pytest.raises(RetainedCoverFull):
        RetainedCoverStore(_root(effects), maximum_entries=1).keep(
            hashlib.sha256(b"another").hexdigest(), b"another"
        )


def test_a_retried_apply_keeps_the_same_binding_and_switches(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.claim_hook.callback = lambda plan: (_ for _ in ()).throw(
        RuntimeError("synthetic claim failure")
    )
    with pytest.raises(RuntimeError):
        service.apply(planned.plan.plan_id)
    effects.claim_hook.callback = None
    first = effects.repository.get_field_effect(planned.plan.plan_id)
    assert first.state in {"planned", "retryable"}
    assert (_root(effects) / f"{OLD_DIGEST}.retained").read_bytes() == OLD

    assert service.apply(planned.plan.plan_id).state == "verified"
    assert _removals(effects) == []
    assert effects.repository.retained_cover_original("primary", "books", "book-1") == (
        OLD_DIGEST,
        planned.plan.plan_id,
        planned.plan.authority.decision_id,
    )


def test_a_switch_stopped_when_the_cover_changed_reads_as_item_changed(
    effects: _EffectEnvironment,
) -> None:
    def changed_on_read(plan: object) -> bytes:
        effects.target.drift(plan, "cover_" + "8" * 64)  # type: ignore[arg-type]
        return b"changed-cover"

    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "other-recovery", changed_on_read
    )
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)

    result = service.apply(planned.plan.plan_id)

    assert (result.state, result.failure) == ("stale", "target_changed")
    assert list(_root(effects).iterdir()) == []


@pytest.mark.parametrize("switches", [250])
def test_continuous_switching_settles_below_the_bound(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch, switches: int
) -> None:
    """Leaving the bounded list releases each original, so the store settles."""
    monkeypatch.setattr(retained_covers, "MAXIMUM_LISTED_SWITCHES", 5)
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "many-recovery",
        lambda plan: f"original-{plan.work_id}".encode(),
    )
    store = RetainedCoverStore(_root(effects), maximum_entries=10)
    service = _service(effects, store)
    plans = []
    for index in range(switches):
        work_id = f"book-{index}"
        original = f"original-{work_id}".encode()
        planned = _automatic_plan(
            effects,
            service,
            pre="cover_" + hashlib.sha256(original).hexdigest(),
            work_id=work_id,
            suffix=hashlib.sha256(work_id.encode()).hexdigest(),
        )
        assert service.apply(planned.plan.plan_id).state == "verified"
        plans.append(planned.plan.plan_id)
        service.run_pending_cleanups()
        assert len(list(_root(effects).glob("*.retained"))) <= 5

    kept = {
        plan_id
        for plan_id in plans
        if plan_id not in {row[0] for row in _removals(effects)}
    }
    assert kept == set(plans[-5:])
    assert all(
        (reason, state) == ("released", "completed")
        for _, reason, state, _ in _removals(effects)
    )
    assert len(_removals(effects)) == switches - 5


def test_a_switch_leaving_the_list_queues_its_removal(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(retained_covers, "MAXIMUM_LISTED_SWITCHES", 1)
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "two-recovery",
        lambda plan: f"original-{plan.work_id}".encode(),
    )
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)

    def switch(work_id: str, suffix: str) -> str:
        original = f"original-{work_id}".encode()
        planned = _automatic_plan(
            effects,
            service,
            pre="cover_" + hashlib.sha256(original).hexdigest(),
            work_id=work_id,
            suffix=suffix,
        )
        assert service.apply(planned.plan.plan_id).state == "verified"
        return planned.plan.plan_id

    older = switch("book-1", "1")
    assert _removals(effects) == []
    newer = switch("book-2", "2")

    # Queued in the transaction that verified the newer switch.
    assert _removals(effects) == [(older, "released", "pending", 0)]
    # The open-time validator accepts a released row behind a verified switch.
    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )
    service = _service(effects, store)
    assert (
        effects.repository.retained_cover_original("primary", "books", "book-1") is None
    )
    assert (
        effects.repository.retained_cover_original("primary", "books", "book-2")[1]
        == newer
    )
    service.run_pending_cleanups()
    assert _removals(effects) == [(older, "released", "completed", 1)]
    assert [path.name for path in _root(effects).iterdir()] == [
        hashlib.sha256(b"original-book-2").hexdigest() + ".retained"
    ]


def test_a_plan_revived_after_its_removal_completed_stays_consistent(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.claim_hook.callback = lambda plan: (_ for _ in ()).throw(
        RuntimeError("synthetic claim failure")
    )
    with pytest.raises(RuntimeError):
        service.apply(planned.plan.plan_id)
    assert (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    # Withdrawn consent supersedes the bound plan and obliges the removal.
    assert service.revoke_consent(planned.plan.consent.consent_id) == 1
    effects.consent.revoked.add(planned.plan.consent.consent_id)
    service.run_pending_cleanups()
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "completed", 1)]
    assert not (_root(effects) / f"{OLD_DIGEST}.retained").exists()

    # The re-plan retires the discharged obligation with the terminal state,
    # and the database still opens with the binding and no removal.
    assert effects.repository.record_field_effect(planned).state == "planned"
    assert _removals(effects) == []
    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )
    service = _service(effects, store)
    sent: list[str] = []
    effects.target.before_apply = lambda plan: sent.append(plan.plan_id)

    # Applying it again is refused by its withdrawn consent, which obliges the
    # removal afresh; nothing is sent and nothing is left behind.
    assert service.apply(planned.plan.plan_id).state in {"stale", "superseded"}
    service.run_pending_cleanups()
    assert sent == []
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "completed", 1)]
    assert list(_root(effects).glob("*.retained")) == []
    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )


def test_composition_wires_retention_into_every_guarded_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    from mechanical_librarian.adapters.field_effect_fakes import (
        FakeCapabilityObserver,
        FakeTargetService,
    )
    from mechanical_librarian.bootstrap import composition
    from tests.unit.test_shadow_outcome_persistence import _pipeline_configuration

    monkeypatch.setattr(
        composition,
        "compose_audiobookshelf_field_effect_target",
        lambda *_args, **_kwargs: FakeTargetService(),
    )
    monkeypatch.setattr(
        composition,
        "compose_audiobookshelf_field_effect_capabilities",
        lambda *_args, **_kwargs: FakeCapabilityObserver(CAPABILITY),
    )
    (tmp_path / "private").mkdir(mode=0o700)
    repository = open_repository(tmp_path / "reports.sqlite")
    recovery = composition.SQLiteProviderRecoveryStore.open(
        tmp_path / "guarded-provider-recovery.sqlite"
    )
    try:
        composed = composition.compose_continuous_guarded_application(
            _pipeline_configuration(),
            repository,
            tmp_path / "reports.sqlite",
            tmp_path / "guarded-artifacts",
            Mock(),
            private_root=tmp_path / "private",
            provider_recovery=recovery,
        )
        applications = composed._applications.values()
        assert applications
        for application in applications:
            retention = application._cover_retention
            # Dropping the wiring would silently switch covers with no copy.
            assert isinstance(retention, CoverRetention)
            assert retention._records is repository
            assert retention._read_recovery.__self__ is application._cover_recovery
        root = tmp_path / "private" / "retained-covers"
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
    finally:
        recovery.close()
        repository.close()


def test_switches_verified_in_the_same_second_leave_the_list_oldest_first(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list order is the order of verification, never the plan identity."""
    monkeypatch.setattr(retained_covers, "MAXIMUM_LISTED_SWITCHES", 2)
    monkeypatch.setattr(effects, "clock", lambda: 100)
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "tied-recovery",
        lambda plan: f"original-{plan.work_id}".encode(),
    )
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    plans = []
    for index in range(6):
        work_id = f"book-{index}"
        original = f"original-{work_id}".encode()
        planned = _automatic_plan(
            effects,
            service,
            pre="cover_" + hashlib.sha256(original).hexdigest(),
            work_id=work_id,
            suffix=hashlib.sha256(work_id.encode()).hexdigest(),
        )
        assert service.apply(planned.plan.plan_id).state == "verified"
        plans.append(planned.plan.plan_id)

    released = {row[0] for row in _removals(effects)}
    assert released == set(plans[:-2])
    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )


def test_a_corrupt_kept_file_is_replaced_with_the_verified_original(
    effects: _EffectEnvironment,
) -> None:
    store = RetainedCoverStore(_root(effects))
    kept = _root(effects) / f"{OLD_DIGEST}.retained"
    descriptor = os.open(kept, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.write(descriptor, b"x" * len(OLD))
    os.close(descriptor)
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)

    assert service.apply(planned.plan.plan_id).state == "verified"

    # The switch verified only behind bytes that are the original.
    assert kept.read_bytes() == OLD
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert not effects.recovery.exists(planned.plan.plan_id)
    assert list(_root(effects).glob("*.tmp")) == []


def test_the_newest_original_is_the_last_verified_switch_in_the_same_second(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A work's newest original follows verification order, not plan identity."""
    monkeypatch.setattr(effects, "clock", lambda: 100)
    originals: dict[str, bytes] = {}
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "same-work-recovery",
        lambda plan: originals[plan.plan_id],
    )
    service = _service(effects, RetainedCoverStore(_root(effects)))
    plans = []
    for index in range(4):
        original = f"original-{index}".encode()
        planned = _automatic_plan(
            effects,
            service,
            pre="cover_" + hashlib.sha256(original).hexdigest(),
            suffix=hashlib.sha256(f"same-work-{index}".encode()).hexdigest(),
        )
        originals[planned.plan.plan_id] = original
        assert service.apply(planned.plan.plan_id).state == "verified"
        plans.append(planned.plan.plan_id)
    # The plan identities sort in another order than the switches verified.
    assert max(plans) != plans[-1]

    newest = effects.repository.retained_cover_original("primary", "books", "book-1")
    assert newest is not None and newest[1] == plans[-1]


def test_the_store_reads_back_only_an_intact_private_original(tmp_path: Path) -> None:
    """Put back reads the kept bytes, verified, and refuses anything else (#1363)."""
    root = tmp_path / "retained"
    store = RetainedCoverStore(root)
    store.keep(OLD_DIGEST, OLD)

    assert store.read(OLD_DIGEST) == OLD
    store.require(OLD_DIGEST)
    kept = root / f"{OLD_DIGEST}.retained"
    with pytest.raises(ValueError):
        store.read(hashlib.sha256(b"never kept").hexdigest())
    os.chmod(kept, 0o644)
    with pytest.raises(ValueError):
        store.require(OLD_DIGEST)
    os.chmod(kept, 0o600)
    kept.write_bytes(b"altered")
    with pytest.raises(ValueError):
        store.read(OLD_DIGEST)
    kept.unlink()
    other = tmp_path / "elsewhere"
    other.write_bytes(OLD)
    os.chmod(other, 0o600)
    kept.symlink_to(other)
    with pytest.raises(ValueError):
        store.read(OLD_DIGEST)


def test_the_writer_reads_an_original_from_either_store(tmp_path: Path) -> None:
    class _Artifacts:
        def read_original_digest(self, digest: str) -> bytes:
            if digest == "a" * 64:
                return b"from the artifact store"
            raise MetadataReportError("artifact is unavailable")

    root = tmp_path / "retained"
    RetainedCoverStore(root).keep(OLD_DIGEST, OLD)
    reader = ContentAddressedOriginals(_Artifacts(), root)

    assert reader.read_original_digest("a" * 64) == b"from the artifact store"
    assert reader.read_original_digest(OLD_DIGEST) == OLD
    with pytest.raises(MetadataReportError, match="artifact is unavailable"):
        reader.read_original_digest("b" * 64)


def test_an_original_the_decoder_refuses_is_kept_byte_for_byte(
    effects: _EffectEnvironment,
) -> None:
    """Retention never decodes: it keeps exactly the bytes the write replaces,
    whether or not they decode (#1362, A5)."""
    undecodable = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    with pytest.raises(CoverDecodeRejected):
        decode_cover(undecodable)
    digest = hashlib.sha256(undecodable).hexdigest()
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "undecodable-recovery", lambda _: undecodable
    )
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service, pre="cover_" + digest)

    assert service.apply(planned.plan.plan_id).state == "verified"

    assert (_root(effects) / f"{digest}.retained").read_bytes() == undecodable
    assert store.read(digest) == undecodable
    assert effects.repository.retained_cover_original("primary", "books", "book-1") == (
        digest,
        planned.plan.plan_id,
        planned.plan.authority.decision_id,
    )


def _switch_many(
    effects: _EffectEnvironment,
    service: GuardedFieldApplication,
    works: range,
) -> list[str]:
    """Verify one automatic switch per work, each keeping its own original."""
    plans = []
    for index in works:
        work_id = f"book-{index}"
        original = f"original-{work_id}".encode()
        planned = _automatic_plan(
            effects,
            service,
            pre="cover_" + hashlib.sha256(original).hexdigest(),
            work_id=work_id,
            suffix=hashlib.sha256(work_id.encode()).hexdigest(),
        )
        assert service.apply(planned.plan.plan_id).state == "verified"
        plans.append(planned.plan.plan_id)
        service.run_pending_cleanups()
    return plans


def _digest_of(index: int) -> str:
    return hashlib.sha256(f"original-book-{index}".encode()).hexdigest()


def _hold_restore_point(effects: _EffectEnvironment, digests: list[str]) -> None:
    """A kept restore point beside the database whose list names `digests`."""
    backup = effects.database_path.parent / "regeneration-backup"
    backup.mkdir(mode=0o700)
    (backup / "epoch-0.sqlite3").write_bytes(b"restore point")
    (backup / "epoch-0.sqlite3").chmod(0o600)
    (backup / "epoch-0.files").write_text(
        json.dumps(
            {
                "artifacts": [],
                "format": "restore-point-files-v1",
                "retained": sorted(digests),
                "taken_at": 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    (backup / "epoch-0.files").chmod(0o600)


def test_originals_a_restore_point_holds_leave_room_to_keep_switching(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Released originals a kept restore point's list still names wait for
    it, but no longer take the room a new switch needs, and the next copy
    would not name them (#1418)."""
    monkeypatch.setattr(retained_covers, "MAXIMUM_LISTED_SWITCHES", 2)
    monkeypatch.setattr(retained_covers, "MAXIMUM_RETAINED_ENTRIES", 4)
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "held-recovery",
        lambda plan: f"original-{plan.work_id}".encode(),
    )
    store = RetainedCoverStore(_root(effects), maximum_entries=8)
    service = _service(effects, store)
    _switch_many(effects, service, range(2))
    # An upgrade takes its restore point while the first two are listed.
    _hold_restore_point(effects, [_digest_of(0), _digest_of(1)])
    _switch_many(effects, service, range(2, 4))

    # The first two are released, and held on disk for the restore point.
    assert sorted(path.name for path in _root(effects).glob("*.retained")) == sorted(
        f"{_digest_of(index)}.retained" for index in range(4)
    )
    connection = sqlite3.connect(effects.database_path)
    try:
        assert retained_covers.retained_covers_in_use(connection) == {
            _digest_of(2),
            _digest_of(3),
        }
        # Four files under a bound of four in-use originals, and room still.
        assert retained_covers.retained_cover_store_has_room(connection)
    finally:
        connection.close()
    # Switching goes on past the bound; the list keeps its two newest.
    _switch_many(effects, service, range(4, 6))
    connection = sqlite3.connect(effects.database_path)
    try:
        assert retained_covers.retained_covers_in_use(connection) == {
            _digest_of(4),
            _digest_of(5),
        }
        assert retained_covers.retained_cover_store_has_room(connection)
    finally:
        connection.close()
    # Only what the list names waits; the rest went as usual.
    assert sorted(path.name for path in _root(effects).glob("*.retained")) == sorted(
        f"{_digest_of(index)}.retained" for index in (0, 1, 4, 5)
    )


def test_a_removal_out_of_attempts_still_takes_its_place(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stuck removal holds its file, so it takes room (#1418)."""
    monkeypatch.setattr(retained_covers, "MAXIMUM_RETAINED_ENTRIES", 1)
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )

    def failing_remove(digest: str) -> None:
        raise OSError("synthetic removal failure")

    monkeypatch.setattr(store, "remove", failing_remove)
    assert service.apply(planned.plan.plan_id).state == "stale"
    connection = sqlite3.connect(effects.database_path)
    try:
        # Pending with attempts left: it leaves on the next pass.
        assert retained_covers.retained_covers_in_use(connection) == frozenset()
        for _ in range(4):
            service.run_pending_cleanups()
        assert _removals(effects) == [
            (planned.plan.plan_id, "unverified", "pending", 3)
        ]
        # Not named by a restore point's list, so its daily retry can reach
        # it while one is held, but it still takes its place.
        assert retained_covers.retained_covers_in_use(connection) == frozenset()
        assert not retained_covers.retained_cover_store_has_room(connection)
    finally:
        connection.close()


def test_the_list_also_keeps_within_its_byte_budget(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However large the covers, the listed originals stay within the byte
    budget, newest first, so the bound is not reached by size (#1418)."""
    size = len(b"original-book-0")
    monkeypatch.setattr(retained_covers, "MAXIMUM_LISTED_BYTES", 3 * size - 1)
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "large-recovery",
        lambda plan: f"original-{plan.work_id}".encode(),
    )
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    plans = _switch_many(effects, service, range(5))
    released = {row[0] for row in _removals(effects)}
    assert [plan for plan in plans if plan not in released] == plans[-2:]
    assert sorted(path.name for path in _root(effects).glob("*.retained")) == sorted(
        f"{_digest_of(index)}.retained" for index in (3, 4)
    )


def test_a_removal_out_of_attempts_is_tried_again_a_day_later(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three failures in a row no longer hold the place for good: a day
    after the last one, the removal is tried again; one more failure waits
    another day (#1418, #2211)."""
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )
    real_remove = store.remove
    failing = [True]

    def remove(digest: str) -> None:
        if failing[0]:
            raise OSError("synthetic removal failure")
        real_remove(digest)

    monkeypatch.setattr(store, "remove", remove)
    assert service.apply(planned.plan.plan_id).state == "stale"
    for _ in range(4):
        service.run_pending_cleanups()
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "pending", 3)]
    day = CLEANUP_RETRY_SECONDS
    # Still failing a day later: tried once, then waits another day.
    effects.clock.value += day
    tried_from = effects.clock.value
    assert service.run_pending_cleanups() == 0
    assert service.run_pending_cleanups() == 0
    # Due again exactly a day after that failure, not a second sooner.
    connection = sqlite3.connect(effects.database_path)
    try:
        (failed_at,) = connection.execute(
            "SELECT updated_at FROM retained_cover_removals"
        ).fetchone()
    finally:
        connection.close()
    # The daily try ran and its failure moved the time.
    assert failed_at > tried_from
    assert (
        effects.repository.pending_retained_cover_removals(10, failed_at + day - 1)
        == ()
    )
    assert [
        plan_id
        for plan_id, _, _ in effects.repository.pending_retained_cover_removals(
            10, failed_at + day
        )
    ] == [planned.plan.plan_id]
    # The fault has passed by the next day: the file goes and so does its place.
    failing[0] = False
    effects.clock.value += day
    assert service.run_pending_cleanups() == 1
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "completed", 3)]
    assert not (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    connection = sqlite3.connect(effects.database_path)
    try:
        assert retained_covers.retained_covers_in_use(connection) == frozenset()
    finally:
        connection.close()


def _cleanup_retries(effects: _EffectEnvironment) -> int:
    """The count of status's `cleanup_retry` incident, or 0 without one."""
    incidents = [
        value
        for value in aggregate_incidents(
            effects.repository.operational_snapshot()["signals"]
        )
        if value.cause == "cleanup_retry"
    ]
    assert [(value.kind, value.scope) for value in incidents] in (
        [],
        [("automatic_recovery", "runtime")],
    )
    return sum(value.count for value in incidents)


def test_status_lists_an_exhausted_removal_with_the_cleanups_even_while_held(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2211: a retained original's removal out of attempts is counted in
    the same `cleanup_retry` incident as a write's own cleanup. While a held
    restore point with no readable list keeps it waiting it is not tried,
    but it is still owed, so it stays listed."""
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )
    tried: list[str] = []

    def failing_remove(digest: str) -> None:
        tried.append(digest)
        raise OSError("synthetic removal failure")

    monkeypatch.setattr(store, "remove", failing_remove)
    assert service.apply(planned.plan.plan_id).state == "stale"
    for _ in range(3):
        service.run_pending_cleanups()
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "pending", 3)]
    assert len(tried) == 3
    assert _cleanup_retries(effects) == 1

    # A write's own cleanup out of attempts sums with it.
    cover = _plan(effects, "cover", None, "cover_" + "5" * 64, "5")
    effects.recovery.fail_remove_next = True
    assert service.apply(cover.plan.plan_id).state == "verified"
    assert _cleanup_retries(effects) == 1
    for _ in range(2):
        effects.recovery.fail_remove_next = True
        service.run_pending_cleanups()
    assert effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)
    assert len(tried) == 3
    assert _cleanup_retries(effects) == 2

    # A held restore point with no readable list keeps the removal waiting.
    backup = effects.database_path.parent / "regeneration-backup"
    backup.mkdir(mode=0o700)
    (backup / "epoch-0.sqlite3").write_bytes(b"restore point")
    (backup / "epoch-0.sqlite3").chmod(0o600)
    effects.clock.value += 2 * CLEANUP_RETRY_SECONDS
    service.run_pending_cleanups()
    # The write's cleanup was due and went; the held removal was not tried.
    assert not effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)
    assert len(tried) == 3
    assert _removals(effects) == [(planned.plan.plan_id, "unverified", "pending", 3)]
    assert (_root(effects) / f"{OLD_DIGEST}.retained").exists()
    assert _cleanup_retries(effects) == 1


def test_a_restore_point_without_a_list_still_turns_switches_into_suggestions(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy with no readable list keeps every released original, so once
    those reach the folder's own guard, a switch is suggested rather than
    admitted and then refused at the write (#1418)."""
    monkeypatch.setattr(retained_covers, "MAXIMUM_LISTED_SWITCHES", 2)
    monkeypatch.setattr(retained_covers, "MAXIMUM_STORED_ENTRIES", 4)
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "unlisted-recovery",
        lambda plan: f"original-{plan.work_id}".encode(),
    )
    store = RetainedCoverStore(_root(effects), maximum_entries=4)
    service = _service(effects, store)
    _switch_many(effects, service, range(2))
    backup = effects.database_path.parent / "regeneration-backup"
    backup.mkdir(mode=0o700)
    (backup / "epoch-0.sqlite3").write_bytes(b"restore point")
    (backup / "epoch-0.sqlite3").chmod(0o600)
    connection = sqlite3.connect(effects.database_path)
    try:
        _switch_many(effects, service, range(2, 3))
        # Three files kept, two in use: room for one more.
        assert retained_covers.retained_cover_store_has_room(connection)
        _switch_many(effects, service, range(3, 4))
        assert len(list(_root(effects).glob("*.retained"))) == 4
        assert len(retained_covers.retained_covers_in_use(connection)) == 2
        assert not retained_covers.retained_cover_store_has_room(connection)
    finally:
        connection.close()


def test_a_stuck_removal_is_retried_while_a_restore_point_is_held(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A removal out of attempts is not named by the list a copy takes then,
    so its daily retry removes it while that copy is still held (#1418)."""
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    planned = _automatic_plan(effects, service)
    effects.preclaim.callback = lambda plan: effects.target.drift(
        plan, "cover_" + "8" * 64
    )
    real_remove = store.remove
    failing = [True]

    def remove(digest: str) -> None:
        if failing[0]:
            raise OSError("synthetic removal failure")
        real_remove(digest)

    monkeypatch.setattr(store, "remove", remove)
    assert service.apply(planned.plan.plan_id).state == "stale"
    for _ in range(4):
        service.run_pending_cleanups()
    connection = sqlite3.connect(effects.database_path)
    try:
        listed = sorted(retained_covers.retained_covers_in_use(connection))
    finally:
        connection.close()
    # The list an upgrade would take now.
    _hold_restore_point(effects, listed)
    failing[0] = False
    effects.clock.value += CLEANUP_RETRY_SECONDS
    assert service.run_pending_cleanups() == 1
    assert not (_root(effects) / f"{OLD_DIGEST}.retained").exists()


def test_the_folder_guard_also_bounds_bytes_at_admission(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Held originals' bytes count against the folder's own byte guard, as
    their number does against its entries (#1418)."""
    size = len(b"original-book-0")
    monkeypatch.setattr(retained_covers, "MAXIMUM_LISTED_SWITCHES", 1)
    monkeypatch.setattr(
        retained_covers,
        "MAXIMUM_STORED_BYTES",
        retained_covers.MAXIMUM_ORIGINAL_BYTES + 3 * size,
    )
    effects.recovery = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "bytes-recovery",
        lambda plan: f"original-{plan.work_id}".encode(),
    )
    store = RetainedCoverStore(_root(effects))
    service = _service(effects, store)
    _switch_many(effects, service, range(1))
    backup = effects.database_path.parent / "regeneration-backup"
    backup.mkdir(mode=0o700)
    (backup / "epoch-0.sqlite3").write_bytes(b"restore point")
    (backup / "epoch-0.sqlite3").chmod(0o600)
    connection = sqlite3.connect(effects.database_path)
    try:
        _switch_many(effects, service, range(1, 3))
        # Three held or kept originals: exactly at the byte guard's room.
        assert len(retained_covers.retained_covers_in_use(connection)) == 1
        assert retained_covers.retained_cover_store_has_room(connection)
        _switch_many(effects, service, range(3, 4))
        assert not retained_covers.retained_cover_store_has_room(connection)
    finally:
        connection.close()
