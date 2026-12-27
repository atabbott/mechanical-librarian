"""Builders for the tests of writes that wait: the prepared library's write
lane with its sends counted, an owner's accepted value, and the plans one
decision has had."""

from __future__ import annotations

from pathlib import Path
from typing import cast

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeDependencyCurrentness,
    FakeForwardReevaluation,
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import PersistedEffectConsent
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    GuardedFieldApplication,
    TargetEffectResult,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectOperation,
    FieldEffectPlan,
)
from tests.support.prepared_library import Library, accept


def decision_plans(
    repository: SQLiteMetadataReportRepository, decision_id: str
) -> list[tuple[str, str, str | None]]:
    return [
        (operation.plan.plan_id, operation.state, operation.failure)
        for operation in (
            FieldEffectOperation.from_json(row[0])
            for row in repository._connection.execute(
                "SELECT document FROM field_effects WHERE decision_id=? ORDER BY rowid",
                (decision_id,),
            )
        )
    ]


class FieldLane:
    """The library fixture's applier, with its connection observable."""

    def __init__(self, library: Library, tmp_path: Path) -> None:
        repository = library.root
        self.target = FakeTargetService()
        self.capability = FakeCapabilityObserver("c" * 64)
        authority = PersistedFieldEffectAuthority(repository)
        service = GuardedFieldApplication(
            repository,
            self.target,
            FakeBackupReadiness(),
            self.capability,
            authority,
            FakeDependencyCurrentness(),
            PersistedEffectConsent(repository),
            PrivateCoverRecoveryStore(tmp_path / "recovery", lambda _: b"old"),
            FakeForwardReevaluation(),
            lambda: library.now[0],
        )
        self.scheduler = ContinuousGuardedApplication(
            repository,
            {("primary", "ebooks"): service},
            {("primary", "ebooks"): self.capability},
            authority,
            (("primary", "ebooks"),),
            lambda: library.now[0],
            lambda *_: None,
        )
        self.sent: list[str] = []
        apply = self.target.apply

        def counted(plan: FieldEffectPlan) -> TargetEffectResult:
            self.sent.append(plan.plan_id)
            return apply(plan)

        self.target.apply = counted  # type: ignore[method-assign]  # reason: the fake's write is the seam counted here, so a closed plan is proven to send nothing.

    def wait(self, library: Library, decision_id: str) -> str:
        """Plan the decision, then lose the connection before it is written."""
        self.scheduler.schedule()
        operation = next(
            value
            for value in (
                FieldEffectOperation.from_json(document)
                for (document,) in library.root._connection.execute(
                    "SELECT document FROM field_effects WHERE decision_id=?",
                    (decision_id,),
                ).fetchall()
            )
        )
        self.target.seed(operation.plan)
        self.capability.category = "connection_unavailable"
        self.scheduler._run_until_idle()
        assert decision_plans(library.root, decision_id) == [
            (operation.plan.plan_id, "stale", "connection")
        ]
        return operation.plan.plan_id

    def reconnect(self) -> None:
        self.capability.category = "allowed"
        for _ in range(4):
            self.scheduler.wake()
            self.scheduler._run_until_idle()

    def waiting_rows(self) -> list[tuple[object, object]]:
        """Activity's change rows, as the reviewer reads them."""
        activity = self.scheduler.activity(
            search=None, event_type="all", range_days=30, page=1, page_size=25
        )
        return [
            (event.get("change_id"), event.get("state"))
            for event in cast(list[dict[str, object]], activity["events"])
        ]


def owner_decision_id(library: Library) -> str:
    case = library.case()
    destination = next(
        str(value)
        for _, value in library.attention()
        if value in {proposal["destination"] for proposal in case.proposals}
    )
    decision = accept(case, destination, "waiting-owner-write", 11)
    library.root.record_human_decision(decision)
    library.root.grant_field_effect_consents("primary", ("ebooks",), (destination,), 12)
    return decision.decision_id
