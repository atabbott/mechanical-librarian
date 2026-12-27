"""Bring a work's write to a chosen stage, then change the owner's link."""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeDependencyCurrentness,
    FakeForwardReevaluation,
    FakePreclaimHook,
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import PersistedEffectConsent
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    GuardedFieldApplication,
)
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.field_effect import FieldEffectPlan
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.owner_link import OwnerLinkTarget
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
from tests.support.author_evidence import author_report
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.carried_cover_choices import _choose
from tests.support.cover_rule_changes import _prepared as _cover_prepared
from tests.support.cover_rule_changes import _service
from tests.support.description_advice import _prepared as _description_prepared
from tests.support.description_advice import _preserved_description_report
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.owner_links import read_under, set_link
from tests.support.prepared_library import accept

# Where the write stands when the link changes: not planned; planned; past the
# first guard, while the capability is observed; past every guard, before the
# claim; claimed, before anything is sent; sent, with no answer and nothing
# written; and read back as not written, to be tried again.
STAGES = (
    "unplanned",
    "planned",
    "observing",
    "claiming",
    "claimed",
    "sent",
    "retryable",
)


class _Library(FakeTargetService):
    """A library that holds each field as its plan read it and counts writes."""

    def __init__(self) -> None:
        super().__init__()
        self.writes: list[str] = []

    def read(self, plan: FieldEffectPlan) -> Any:
        if self._key(plan) not in self._values:
            self.seed(plan)
        return super().read(plan)

    def _write(self, plan: FieldEffectPlan, value: object) -> None:
        self.writes.append(plan.authority.decision_id)
        super()._write(plan, value)


class _Capability(FakeCapabilityObserver):
    """An allowed capability whose next observation may run `callback`."""

    callback: Callable[[], None] | None = None

    def observe(self, plan: FieldEffectPlan) -> CapabilityObservation:
        if self.callback is not None:
            callback, self.callback = self.callback, None
            callback()
        return super().observe(plan)


@dataclass
class _Work:
    """One read work, its one decision, and the writer over it."""

    repository: SQLiteMetadataReportRepository
    report: MetadataReport
    review_case_id: str
    root: Path
    originals: CoverArtifactStore | None = None
    library: _Library = field(default_factory=_Library)
    capability: _Capability = field(default_factory=lambda: _Capability(CAPABILITY))

    def __post_init__(self) -> None:
        target = self.report.target
        self.repository.grant_field_effect_consents(
            target.connection,
            (target.library,),
            ("authors", "cover", "description"),
            12,
        )
        self.before_claim = FakePreclaimHook()
        self.clock = Clock()
        authority = PersistedFieldEffectAuthority(self.repository)
        self.service = GuardedFieldApplication(
            self.repository,
            self.library,
            FakeBackupReadiness(),
            self.capability,
            authority,
            FakeDependencyCurrentness(),
            PersistedEffectConsent(self.repository),
            PrivateCoverRecoveryStore(self.root / "recovery", self._original),
            FakeForwardReevaluation(),
            self.clock,
            claim_hook=self.before_claim,
        )
        key = (target.connection, target.library)
        self.application = ContinuousGuardedApplication(
            self.repository,
            {key: self.service},
            {key: self.capability},
            authority,
            (key,),
            self.clock,
            lambda *_: None,
            scan_progress=lambda *_: None,
        )

    def _original(self, plan: FieldEffectPlan) -> bytes | None:
        if self.originals is None:
            return b"synthetic"
        return self.originals.read_original_digest(
            str(plan.pre_value).removeprefix("cover_")
        )

    def link(self, link: OwnerLinkTarget | None) -> None:
        set_link(self.repository._connection, self.report, link)

    def run(self) -> None:
        """Walk every decision again and run the writer until it is idle."""
        self.application.wake()
        for _ in range(40):
            if not self.application.run_cycle():
                return
        pytest.fail("the writer did not come to rest")

    def effects(self) -> list[tuple[str, str | None]]:
        return self.repository._connection.execute(
            "SELECT state,json_extract(document,'$.failure') FROM field_effects "
            "ORDER BY rowid"
        ).fetchall()

    def awaiting_preparation(self) -> object:
        """The changes Activity's status counts as waiting only for their
        works to be prepared again (#2260)."""
        page = self.application.activity()
        reasons = cast("dict[str, object]", page["waiting"])
        return reasons["awaiting_preparation"]

    def notes(self) -> set[object]:
        """The notes on the rows of changes not yet sent."""
        page = self.application.activity()
        return {
            event["note"]
            for event in cast("list[dict[str, object]]", page["events"])
            if event["state"] in {"planned", "retryable"}
        }


@contextmanager
def _work(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    link: OwnerLinkTarget | None = None,
) -> Iterator[_Work]:
    """Read one work under `link` and leave its one decision to be written."""
    os.chmod(root, 0o700)
    if kind.endswith("cover"):
        monkeypatch.setattr(
            cover_qualification_policy,
            "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
            SYNTHETIC_MEASURED_RECORD,
        )
        with _cover_prepared(root, duplicate_size=(1200, 1800), link=link) as prepared:
            _service(prepared)
            if kind == "owner_cover":
                _choose(prepared)
            yield _Work(
                prepared.repository,
                prepared.report,
                prepared.review_case_id,
                root,
                CoverArtifactStore(root / "artifacts"),
            )
        return
    if kind.endswith("description"):
        report = read_under(_preserved_description_report(), link)
        repository, store, binding, candidate, _ = _description_prepared(
            root,
            report_override=report,
            pipeline_probe=lambda repository, *_: (
                None if link is None else set_link(repository._connection, report, link)
            ),
        )
        store.admit(
            candidate.candidate_id,
            binding,
            "human" if kind.startswith("owner") else "automatic_policy",
            "b" * 64,
            11,
        )
        case_id = binding.review_case_id
    else:
        report = read_under(author_report(root / "media"), link)
        repository = open_repository(root / "reports.sqlite", cross_thread=True)
        if link is not None:
            set_link(repository._connection, report, link)
        (decision,) = _automatic_decisions(
            SimpleNamespace(repository=repository),
            report,
            "contributor_names",
            "canonical",
            qualified=True,
        )
        case_id = decision.review_case_id
        if kind.startswith("owner"):
            repository.record_human_decision(
                accept(_case(repository, case_id), "authors", "owner-authors-0001", 9)
            )
    try:
        yield _Work(repository, report, case_id, root)
    finally:
        repository.close()


def _case(repository: SQLiteMetadataReportRepository, case_id: str) -> ReviewCase:
    return ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )


def _reach(
    work: _Work,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    change: Callable[[], None],
) -> None:
    """Change the link while the write stands at `stage`."""
    if stage == "unplanned":
        change()
        return
    assert work.application.schedule() == 1
    if stage == "observing":
        work.capability.callback = change
    elif stage == "claiming":
        work.before_claim.callback = lambda _: change()
    elif stage == "claimed":
        transition = work.repository.transition_field_effect

        def started(plan_id: str, expected: str, *rest: Any) -> Any:
            if (expected, rest[0]) == ("claimed", "applying"):
                change()
            return transition(plan_id, expected, *rest)

        monkeypatch.setattr(work.repository, "transition_field_effect", started)
    else:
        if stage != "planned":
            work.library.ambiguous_next = "pre"
        if stage == "sent":
            work.library.before_apply = lambda _: change()
            return
        if stage == "retryable":
            assert work.application.run_cycle()
            assert work.effects() == [("retryable", "not_applied")]
        change()


def _stopped(work: _Work) -> tuple[str, int, set[object]]:
    """The one write's state, its rounds, and the notes on its stopped rows."""
    connection = work.repository._connection
    ((plan_id, state),) = connection.execute(
        "SELECT plan_id,state FROM field_effects"
    ).fetchall()
    (rounds,) = connection.execute(
        "SELECT count(*) FROM field_effect_events WHERE plan_id=? AND kind='stale'",
        (plan_id,),
    ).fetchone()
    page = work.application.activity()
    notes = {
        event["note"]
        for event in cast("list[dict[str, object]]", page["events"])
        if event["state"] in {"stale", "retryable"}
    }
    return state, rounds, notes
