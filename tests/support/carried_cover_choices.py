"""A cover the owner chose, before and after a regeneration."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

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
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.cover_evidence import CoverArtifact, CoverSourceKind
from mechanical_librarian.domain.field_effect import FieldEffectOperation
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
from tests.support.cover_producers import _preview
from tests.support.cover_rule_changes import (
    _Prepared,
    _read_again,
    _selections,
    _service,
)
from tests.support.cover_rule_changes import _prepared as _cover_prepared
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.ledger_partition import rewrite
from tests.support.owner_field_record import assert_record_recomputes
from tests.support.owner_state_runs import _another_build, _run

_CHOSEN_AT = 11


def _choose(
    prepared: _Prepared,
    kind: str = "candidate",
    *,
    at: int = _CHOSEN_AT,
    key: str = "synthetic-owner-carried-cover-0001",
) -> tuple[HumanDecision, dict[str, Any]]:
    """The owner chooses the comparison's first selectable cover of `kind`
    over whatever the work's pointer names, through the real command."""
    repository = prepared.repository
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(prepared.review_case_id))["case"]
    )
    document = repository.current_cover_consideration_document(prepared.review_case_id)
    assert document is not None
    chosen = next(
        candidate
        for candidate in json.loads(document)["candidates"]
        if candidate["candidate_kind"] == kind
        and not candidate["incumbent"]
        and candidate["selectable"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    current = _selections(repository)
    decision = HumanDecision.from_json(
        repository.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=str(proposal["proposal_id"]),
                target_fingerprint=case.target_fingerprint,
                destination="cover",
                actor="owner",
                outcome="accept",
                selected_value={"kind": "cover", "value": chosen["artifact_id"]},
                idempotency_key=key,
                occurred_at=at,
            ),
            cover_consideration_id=json.loads(document)["consideration_id"],
            cover_confirmation={
                "expected_selection_id": current[0]["selection_id"]
                if current
                else None,
                "confirm_unverified_match": True,
            },
        )
    )
    return decision, chosen


@dataclasses.dataclass
class _Upgraded:
    later: _Prepared
    service: Any
    root: HumanDecision
    chosen: dict[str, Any]
    root_selection: dict[str, Any]
    lines: list[str]
    pointer_after_run: list[tuple[Any, ...]]


def _without(report: MetadataReport, artifact_id: str) -> MetadataReport:
    """The report as a later reading makes it when the source of
    `artifact_id` no longer offers it."""
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=tuple(
            source
            for source in report.cover_sources
            if source.artifact is None or source.artifact.artifact_id != artifact_id
        ),
    )


def _with_new_current_cover(
    root: Path, report: MetadataReport, *, moved: bool = False
) -> MetadataReport:
    """The report a later reading makes after the owner put another picture
    on the work as its cover in Audiobookshelf itself: other bytes in the
    same cover file, or (`moved`) in another file."""
    payload = _preview(9)
    original = b"owner-uploaded-in-audiobookshelf"
    artifact = CoverArtifact.create(original, payload, "image/png", 1600, 2400)
    CoverArtifactStore(root / "artifacts").stage(artifact, original, payload)
    target = report.target
    if moved:
        target = dataclasses.replace(
            target,
            fields=tuple(
                TargetField(TargetDestination.COVER, TargetFieldState.VALUE, "e" * 64)
                if field.destination is TargetDestination.COVER
                else field
                for field in target.fields
            ),
        )
    return MetadataReport.create(
        target=target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=tuple(
            dataclasses.replace(source, artifact=artifact)
            if source.kind is CoverSourceKind.ABS
            else source
            for source in report.cover_sources
        ),
    )


@contextmanager
def _upgraded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    retire_pending: bool,
    kind: str = "candidate",
    gone: bool = False,
    switching: bool = True,
    candidate_size: tuple[int, int] = (3000, 4500),
    epoch_never_increments: bool = False,
    read_again: bool = True,
    cover_moved: bool = False,
) -> Iterator[_Upgraded]:
    """Choose a cover of `kind` and leave it unwritten, upgrade, then read
    the work again with the chosen picture still offered or (`gone`) not.
    The work's EPUB holds a larger copy of its current cover, so its field
    still offers a choice when the chosen picture is gone. With `switching`,
    the stage would switch the cover throughout, so the owner's choice takes
    it over from Automatic. `epoch_never_increments` is the epoch negative
    control (contract S9): a test-side rewrite puts the epoch back after the
    run, so every real reader addresses derived rows as before it. Without
    `read_again` the work is not read after the run, and `later` is the
    work as chosen, its repository the reopened one. With `cover_moved`,
    the owner has put another picture in another file as the work's cover
    in Audiobookshelf before that reading."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD if switching else None,
    )
    with _cover_prepared(
        tmp_path, duplicate_size=(1200, 1800), candidate_size=candidate_size
    ) as prepared:
        _service(prepared)
        decision, chosen = _choose(prepared, kind)
        (selection,) = _selections(prepared.repository)
        report = prepared.report
        prepared.repository.close()
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    path = tmp_path / "reports.sqlite"
    _another_build(path)
    status, lines, outcome = _run(path, retire_pending=retire_pending)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    if epoch_never_increments:
        assert (
            rewrite(path, "UPDATE ledger_meta SET derived_epoch=derived_epoch-1") == 1
        )
    pointer = _rows(path, "SELECT selection_id FROM owner_cover_pointers")
    # Cross-thread, so a served client can read it as the product does.
    repository = open_repository(path, create=False, cross_thread=True)
    try:
        if read_again:
            if gone:
                report = _without(report, chosen["artifact_id"])
            elif cover_moved:
                report = _with_new_current_cover(tmp_path, report, moved=True)
            later, service = _read_again(tmp_path, repository, report)
        else:
            later = dataclasses.replace(prepared, repository=repository)
            service = None
        yield _Upgraded(later, service, decision, chosen, selection, lines, pointer)
        assert_record_recomputes(repository._connection)
    finally:
        repository.close()


def _rows(path: Path, sql: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def _outcomes(repository: SQLiteMetadataReportRepository) -> list[tuple[Any, ...]]:
    return repository._connection.execute(
        "SELECT answer_id,review_case_id,destination,outcome,carried_decision_id "
        "FROM carry_outcomes"
    ).fetchall()


def _planned_write(
    prepared: _Prepared, decision: HumanDecision
) -> tuple[GuardedFieldApplication, FakeTargetService, FieldEffectOperation]:
    """Plan `decision` once consent is given, for the guarded writer over the
    fake library."""
    repository = prepared.repository
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    repository.grant_field_effect_consents(
        snapshot.connection, (snapshot.library,), (snapshot.destination,), 40
    )
    originals = CoverArtifactStore(prepared.root / "artifacts")
    recovery = PrivateCoverRecoveryStore(
        prepared.root / "recovery",
        lambda plan: (
            None
            if plan.pre_value is None
            else originals.read_original_digest(
                str(plan.pre_value).removeprefix("cover_")
            )
        ),
    )
    target = FakeTargetService()
    application = GuardedFieldApplication(
        repository,
        target,
        FakeBackupReadiness(),
        FakeCapabilityObserver(CAPABILITY),
        authority,
        FakeDependencyCurrentness(),
        PersistedEffectConsent(repository),
        recovery,
        FakeForwardReevaluation(),
        Clock(),
    )
    operation = application.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination=snapshot.destination,
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    target.seed(operation.plan)
    return application, target, operation


def _write(prepared: _Prepared, decision: HumanDecision) -> Any:
    """Plan and write `decision`; returns the verified plan."""
    application, _, operation = _planned_write(prepared, decision)
    verified = application.apply(operation.plan.plan_id)
    assert verified.state == "verified"
    return verified
