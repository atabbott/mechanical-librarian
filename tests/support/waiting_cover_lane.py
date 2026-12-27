"""A chosen cover waiting to be written, over a real store."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeForwardReevaluation,
    FakePreclaimHook,
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import (
    PersistedEffectConsent,
    PersistedEffectDependencies,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.domain.field_effect import (
    FieldEffectOperation,
    FieldEffectPlan,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.selected_cover import _selected_cover


def _cleanup(
    repository: SQLiteMetadataReportRepository, plan_id: str
) -> list[tuple[object, ...]]:
    return repository._connection.execute(
        "SELECT state FROM field_effect_cleanups WHERE plan_id=?", (plan_id,)
    ).fetchall()


def _signals(repository: SQLiteMetadataReportRepository) -> list[tuple[object, ...]]:
    return [
        (value["kind"], value["cause"])
        for value in cast(
            "list[dict[str, object]]", repository.operational_snapshot()["signals"]
        )
    ]


@dataclass
class _CoverLane:
    """A real owner cover decision over the store, with persisted consent."""

    root: Path
    repository: SQLiteMetadataReportRepository
    application: GuardedFieldApplication
    capabilities: FakeCapabilityObserver
    preclaim: FakePreclaimHook
    recovery: PrivateCoverRecoveryStore
    connection: str
    library: str
    plan: Callable[[], FieldEffectOperation]
    decision: HumanDecision
    consideration_id: str

    def lose_connection_after_capture(self) -> None:
        def lose(_: FieldEffectPlan) -> None:
            self.capabilities.category = "connection_unavailable"

        self.preclaim.callback = lose

    def reopen(self) -> None:
        self.repository.close()
        self.repository = open_repository(
            self.root / "application.sqlite3", create=False
        )


@pytest.fixture
def cover() -> Iterator[_CoverLane]:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        setup = _selected_cover(root)
        repository = setup.repository
        repository.record_human_decision(
            setup.decision,
            cover_consideration_id=str(setup.consideration["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": False,
            },
        )
        authority = PersistedFieldEffectAuthority(repository)
        snapshot = authority.resolve(setup.decision)
        repository.grant_field_effect_consents(
            snapshot.connection, (snapshot.library,), ("cover",), 101
        )
        capabilities = FakeCapabilityObserver(CAPABILITY)
        preclaim = FakePreclaimHook()
        recovery = PrivateCoverRecoveryStore(
            root / "recovery", lambda _plan: b"incumbent-original"
        )
        target = FakeTargetService()
        application = GuardedFieldApplication(
            repository,
            target,
            FakeBackupReadiness(),
            capabilities,
            authority,
            PersistedEffectDependencies(repository),
            PersistedEffectConsent(repository),
            recovery,
            FakeForwardReevaluation(),
            Clock(),
            preclaim,
            FakePreclaimHook(),
            FakePreclaimHook(),
        )

        def plan() -> FieldEffectOperation:
            resolved = authority.resolve(setup.decision)
            operation = application.plan(
                setup.decision,
                connection=resolved.connection,
                library=resolved.library,
                work_id=resolved.work_id,
                destination=resolved.destination,
                pre_value=resolved.pre_value,
                desired_value=resolved.decision_value,
                target_fingerprint=resolved.target_fingerprint,
                target_version=resolved.target_version,
                dependency_digests=resolved.dependency_digests,
                capability_digest=CAPABILITY,
            )
            assert operation is not None
            target.seed(operation.plan)
            return operation

        lane = _CoverLane(
            root,
            repository,
            application,
            capabilities,
            preclaim,
            recovery,
            snapshot.connection,
            snapshot.library,
            plan,
            setup.decision,
            str(setup.consideration["consideration_id"]),
        )
        try:
            yield lane
        finally:
            lane.repository.close()


def _waiting_cover(cover: _CoverLane) -> str:
    waiting_id = cover.plan().plan.plan_id
    cover.lose_connection_after_capture()
    stale = cover.application.apply(waiting_id)
    assert (stale.state, stale.failure) == ("stale", "connection")
    assert cover.recovery.exists(waiting_id)
    assert _cleanup(cover.repository, waiting_id) == []
    return waiting_id
