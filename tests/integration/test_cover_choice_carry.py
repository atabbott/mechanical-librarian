"""An owner's unwritten cover choice across an upgrade (#2154; ADR-0108
upgrade-on-start amendment, decision 7).

The owner chooses a cover through the real decision command and it is not
written. The real `regenerate-derived` command runs over the store as an
upgrade leaves it, with and without `--retire-pending` (the command and the
run on start share the same service, S12). The work is then read again
through the real publication and admission, and its cover compared through
the real cover consideration service, so the cover check runs at the
comparison's recording. Every proof ends with the record equal to the
ledger's fold.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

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
from mechanical_librarian.adapters.persistence import cover_question_check
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.cover_considerations import (
    SQLiteCoverConsiderationRepository,
)
from mechanical_librarian.adapters.persistence.cover_question_check import (
    check_cover_answer,
    cover_answer_owed,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_covers import cover_page
from mechanical_librarian.application.review_web import (
    InspectCurrentReviewCase,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverSourceKind,
    CoverSourceState,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectError,
    FieldEffectOperation,
)
from mechanical_librarian.domain.human_decision import HumanDecision, HumanDecisionError
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.owner_link import OwnerLinkTarget
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.integration.test_regenerate_derived_owner_state import (
    _another_build,
    _run,
)
from tests.support.activity_reading import activity_paths, regenerated_reading
from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
from tests.support.cover_pipeline import (
    _run_qualified_cover_pipeline,
    _test_reviewer_access,
)
from tests.support.cover_producers import _preview
from tests.support.cover_reviewer_results import _observer_result
from tests.support.cover_rule_changes import (
    _attention,
    _pending,
    _Prepared,
    _read_again,
    _reprepare,
    _selections,
    _service,
)
from tests.support.cover_rule_changes import (
    _prepared as _cover_prepared,
)
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.ledger_partition import copied_store, rewrite
from tests.support.owner_field_record import (
    assert_record_recomputes,
    request_resume,
    resume,
)
from tests.support.owner_links import OTHER_LINK, WORK_LINK, read_under, set_link
from tests.support.preparation_pipeline import _pipeline_configuration
from tests.support.prepared_library import current_proposal
from tests.unit.test_review_attention_facts import _derived, _facts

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


def _cover_field(upgraded: _Upgraded) -> dict[str, Any]:
    detail = InspectCurrentReviewCase(upgraded.later.repository, upgraded.service).run(
        upgraded.later.review_case_id
    )
    return next(
        row
        for row in cast("list[dict[str, Any]]", detail["fields"])
        if row["destination"] == "cover"
    )


def _cover_group(repository: SQLiteMetadataReportRepository) -> str:
    (item,) = cast("list[dict[str, Any]]", cover_page(repository, "all", None)["items"])
    return str(item["group"])


def _automatic_covers(repository: SQLiteMetadataReportRepository) -> list[Any]:
    return repository._connection.execute(
        "SELECT selection_id FROM automatic_cover_selections"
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


# --- AC1, AC4, AC6: the same picture is offered again -------------------------


@pytest.mark.parametrize("retire_pending", [False, True], ids=["command", "on_start"])
def test_an_unwritten_cover_stands_when_its_picture_is_offered_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire_pending: bool
) -> None:
    """The run keeps the owner's pointer and lists the cover. The work's
    first comparison offers the same picture, so the check carries the
    choice: a new owner decision on the new case, its selection on the new
    comparison, and the pointer moved to it. The field reads as the owner's
    and is not in Attention; Automatic holds no cover for the work, though
    its stage would switch it. Only the carried row is pending, and once
    consent is given it writes the chosen picture; the root never plans.

    Negative control (main at 0879a32): the run deletes the pointer (or the
    command stops for it without the flag), no outcome is written and
    nothing is pending."""
    with _upgraded(tmp_path, monkeypatch, retire_pending=retire_pending) as upgraded:
        repository = upgraded.later.repository
        work = upgraded.later.report.target.item
        assert upgraded.pointer_after_run == [
            (upgraded.root_selection["selection_id"],)
        ]
        assert "  " + cli.COVERS.format(n=1) in upgraded.lines
        assert f"    work {work}, Cover" in upgraded.lines
        ((answer, case, destination, outcome, carried),) = _outcomes(repository)
        assert (answer, case, destination, outcome) == (
            upgraded.root.decision_id,
            upgraded.later.review_case_id,
            "cover",
            "carried",
        )
        (selection,) = _selections(repository)
        assert (selection["kind"], selection["decision_id"]) == ("owner", carried)
        assert selection["candidate_artifact_id"] == upgraded.chosen["artifact_id"]
        decision = HumanDecision.from_json(selection["decision_document"])
        assert decision.carried_from == upgraded.root.decision_id
        assert decision.review_case_id == upgraded.later.review_case_id
        assert repository._connection.execute(
            "SELECT transport_sha256,cover_took_over FROM owner_cover_selections "
            "WHERE decision_id=?",
            (carried,),
        ).fetchone() == (upgraded.chosen["transport_sha256"], 1)
        assert not any(
            item["destination"] == "cover" for item in _attention(repository)
        )
        assert _facts(repository._connection) == _derived(repository._connection)
        # Covers reads the carried choice as the owner's, not To decide.
        assert _cover_group(repository) == "chosen"
        assert _cover_field(upgraded)["asked_again"] is None
        assert _automatic_covers(repository) == []
        assert _pending(repository) == [carried]
        verified = _write(upgraded.later, decision)
        assert verified.plan.authority.decision_id == carried
        assert verified.plan.desired_value == upgraded.chosen["artifact_id"]
        assert repository._connection.execute(
            "SELECT count(*) FROM field_effects WHERE decision_id=?",
            (upgraded.root.decision_id,),
        ).fetchone() == (0,)
        assert _automatic_covers(repository) == []


# --- The cover Audiobookshelf holds changed (#2332) ----------------------------


def test_a_chosen_cover_is_asked_again_when_the_current_cover_changed(
    tmp_path: Path,
) -> None:
    """The owner chooses a cover over the current one and it is not written,
    then puts another picture on the work in Audiobookshelf. The next
    reading offers the chosen picture again, but over a cover the owner did
    not choose it over, so the check asks again (`target_changed`), as every
    other field does: the cover is in Attention, and the earlier choice
    writes nothing over the owner's new cover.

    Negative control (main at 0b1290a): the choice was carried and its write
    replaced the cover the owner had just set."""
    with _cover_prepared(tmp_path, duplicate_size=(1200, 1800)) as prepared:
        repository = prepared.repository
        _service(prepared)
        decision, _chosen = _choose(prepared)
        chosen_over = json.loads(
            str(
                repository.current_cover_consideration_document(prepared.review_case_id)
            )
        )["incumbent_digest"]
        report = _with_new_current_cover(prepared.root, prepared.report)
        later, service = _read_again(prepared.root, repository, report, prepared.report)
        assert later.review_case_id != prepared.review_case_id
        document = repository.current_cover_consideration_document(later.review_case_id)
        assert document is not None
        (incumbent,) = (
            row for row in json.loads(document)["candidates"] if row["incumbent"]
        )
        assert incumbent["original_sha256"] != chosen_over

        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome, carried) == (
            decision.decision_id,
            later.review_case_id,
            "target_changed",
            None,
        )
        assert "cover" in [item["destination"] for item in _attention(repository)]
        detail = InspectCurrentReviewCase(repository, service).run(later.review_case_id)
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        assert cover["asked_again"] is not None
        assert cover["asked_again"]["earlier"]["outcome"] == "accept"
        with pytest.raises(FieldEffectError, match="authority"):
            PersistedFieldEffectAuthority(repository).resolve(decision)
        assert_record_recomputes(repository._connection)


def test_a_chosen_cover_is_asked_again_when_an_unread_cover_changed(
    tmp_path: Path,
) -> None:
    """The cover Audiobookshelf holds does not decode, so no comparison
    reads a picture for it. The owner chooses another cover over it, then
    other bytes that do not decode either are saved under the same file.
    The bytes it serves still differ, so the check asks again
    (`target_changed`) and the earlier choice writes nothing.

    Negative control (the branch before this test): with no picture read on
    either side and the same file, the choice was carried."""
    with _cover_prepared(
        tmp_path,
        duplicate_size=(1200, 1800),
        readable_current=False,
        abs_state=CoverSourceState.DECODE_FAILED,
        abs_digest=hashlib.sha256(b"first undecodable cover").hexdigest(),
    ) as prepared:
        repository = prepared.repository
        _service(prepared)
        decision, _chosen = _choose(prepared)
        report = MetadataReport.create(
            target=prepared.report.target,
            file=prepared.report.file,
            local_claims=prepared.report.local_claims,
            local_reasons=prepared.report.local_reasons,
            providers=prepared.report.providers,
            cover_sources=tuple(
                dataclasses.replace(
                    source,
                    original_digest=hashlib.sha256(
                        b"second undecodable cover"
                    ).hexdigest(),
                )
                if source.kind is CoverSourceKind.ABS
                else source
                for source in prepared.report.cover_sources
            ),
        )
        later, _ = _read_again(prepared.root, repository, report, prepared.report)
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome, carried) == (
            decision.decision_id,
            later.review_case_id,
            "target_changed",
            None,
        )
        assert "cover" in [item["destination"] for item in _attention(repository)]
        with pytest.raises(FieldEffectError, match="authority"):
            PersistedFieldEffectAuthority(repository).resolve(decision)
        assert_record_recomputes(repository._connection)


@pytest.mark.parametrize("retire_pending", [False, True], ids=["command", "on_start"])
def test_after_an_upgrade_a_cover_in_another_file_asks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire_pending: bool
) -> None:
    """`regenerate-derived` keeps the owner's choice but not the comparison
    it was made on, so the check compares the cover file Audiobookshelf
    names instead: another file asks again, and nothing writes the earlier
    choice. The same file is carried, as
    `test_an_unwritten_cover_stands_when_its_picture_is_offered_again`
    shows."""
    with _upgraded(
        tmp_path, monkeypatch, retire_pending=retire_pending, cover_moved=True
    ) as upgraded:
        repository = upgraded.later.repository
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome, carried) == (
            upgraded.root.decision_id,
            upgraded.later.review_case_id,
            "target_changed",
            None,
        )
        assert "cover" in [item["destination"] for item in _attention(repository)]
        assert _pending(repository) == []


# --- AC2, AC4, AC6: the picture is gone -------------------------------------------


@pytest.mark.parametrize("retire_pending", [False, True], ids=["command", "on_start"])
def test_a_cover_whose_picture_is_gone_is_asked_again_with_its_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire_pending: bool
) -> None:
    """The successor reading drops the chosen picture's source, so the check
    asks again (`question_changed`). The pointer stays as the run left it
    and settles nothing on the new case: the cover is in Attention and on
    the case page with the earlier answer and its day. Nothing is pending,
    and Automatic holds no cover for the work.

    Negative control (main at 0879a32): no outcome and nothing asked."""
    with _upgraded(
        tmp_path, monkeypatch, retire_pending=retire_pending, gone=True
    ) as upgraded:
        repository = upgraded.later.repository
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome, carried) == (
            upgraded.root.decision_id,
            upgraded.later.review_case_id,
            "question_changed",
            None,
        )
        assert (
            repository._connection.execute(
                "SELECT selection_id FROM owner_cover_pointers"
            ).fetchall()
            == upgraded.pointer_after_run
        )
        expected = {
            "reason": "question_changed",
            "earlier": {
                "outcome": "accept",
                "value": {"kind": "cover", "value": upgraded.chosen["artifact_id"]},
                "occurred_at": _CHOSEN_AT,
            },
        }
        (item,) = [
            item for item in _attention(repository) if item["destination"] == "cover"
        ]
        assert item["asked_again"] == expected
        # The maintained Attention fact is the derivation's: the owner's
        # pointer no longer clears a cover asked again (DERIVED_VERSION 9).
        facts = _facts(repository._connection)
        assert facts == _derived(repository._connection)
        assert [row for row in facts if row[4] == "cover"]
        # Covers lists it under To decide, though the owner's pointer stays.
        assert _cover_group(repository) in {"proposal", "choice"}
        assert [
            item["review_case_id"]
            for item in cover_page(repository, "decide", None)["items"]
        ] == [upgraded.later.review_case_id]
        field = _cover_field(upgraded)
        # The case page also names the earlier choice's picture by its case
        # (#2154, Q2 B); Attention does not show it.
        assert field["asked_again"] == {
            **expected,
            "picture_url": "/api/v1/covers/earlier-choice?case="
            + upgraded.later.review_case_id,
        }
        assert field["needs_attention"] is True
        assert _pending(repository) == []
        assert _automatic_covers(repository) == []
        assert repository._connection.execute(
            "SELECT count(*) FROM field_effects"
        ).fetchone() == (0,)


def test_a_larger_copy_choice_is_listed_apart_and_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A larger copy of the current cover names no transport digest, so the
    report lists it apart (C4) and the check asks it again even though the
    same copy is offered."""
    with _upgraded(
        tmp_path,
        monkeypatch,
        retire_pending=False,
        kind="larger_copy",
        candidate_size=(250, 375),
    ) as upgraded:
        repository = upgraded.later.repository
        assert "  " + cli.COVERS_ASKED.format(n=1) in upgraded.lines
        assert "  " + cli.COVERS.format(n=1) not in upgraded.lines
        ((_, _, _, outcome, _),) = _outcomes(repository)
        assert outcome == "asked_again"
        assert _cover_field(upgraded)["asked_again"]["reason"] == "other"
        assert _pending(repository) == []


# --- Invariant: Cover Resume is offered as before ------------------------------


@pytest.mark.parametrize("took_over", [True, False], ids=["took_over", "not"])
def test_cover_resume_is_offered_as_before_after_a_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, took_over: bool
) -> None:
    """The carried selection copies the root's `cover_took_over` exactly, so
    on the new case, whose stage would switch the cover but for the owner,
    Resume shows iff the owner's choice took the cover over from
    Automatic."""
    with _upgraded(
        tmp_path, monkeypatch, retire_pending=False, switching=took_over
    ) as upgraded:
        repository = upgraded.later.repository
        assert upgraded.root_selection["kind"] == "owner"
        ((_, _, _, outcome, carried),) = _outcomes(repository)
        assert outcome == "carried"
        assert repository._connection.execute(
            "SELECT cover_took_over FROM owner_cover_selections WHERE decision_id=?",
            (carried,),
        ).fetchone() == (int(took_over),)
        assert repository._connection.execute(
            "SELECT count(*) FROM cover_automatic_held"
        ).fetchone() == (1,)
        assert _cover_field(upgraded)["manual_hold"] is took_over


# --- Invariant: a written cover is untouched ----------------------------------


def test_a_written_cover_is_not_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cover the owner chose and had written is in no report list and is
    not checked at the next comparison: no outcome row, the pointer as it
    was."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        decision, _ = _choose(prepared)
        _write(prepared, decision)
        (selection,) = _selections(prepared.repository)
        report = prepared.report
        prepared.repository.close()
    path = tmp_path / "reports.sqlite"
    _another_build(path)
    status, lines, _ = _run(path)
    assert (status, lines[-1]) == (0, cli.REGENERATED), lines
    repository = open_repository(path, create=False)
    try:
        _read_again(tmp_path, repository, report)
        assert _outcomes(repository) == []
        assert repository._connection.execute(
            "SELECT selection_id FROM owner_cover_pointers"
        ).fetchall() == [(selection["selection_id"],)]
        assert_record_recomputes(repository._connection)
    finally:
        repository.close()


def test_automatic_can_take_no_cover_the_owner_is_asked_again_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC4 past the comparison: the pointer the run kept still names the
    owner's choice while the cover is asked again, so the store refuses an
    automatic cover pointer on the work outright, and with it any automatic
    cover plan the apply-time record refusal would otherwise have to stop
    (as `test_an_owner_cover_keep_revokes_automatics_switch_until_resume`
    reads it)."""
    with _upgraded(tmp_path, monkeypatch, retire_pending=False, gone=True) as upgraded:
        repository = upgraded.later.repository
        target = upgraded.later.report.target
        with pytest.raises(sqlite3.IntegrityError, match="the owner's"):
            repository._connection.execute(
                "INSERT INTO automatic_cover_pointers(connection_name,library_name,"
                "item_id,selection_id) VALUES(?,?,?,?)",
                (
                    target.connection,
                    target.library,
                    target.item,
                    "cover_selection_" + "0" * 64,
                ),
            )
        repository._connection.rollback()


# --- Through the production pipeline (CodeRabbit R0, finding 1) ---------------


@dataclasses.dataclass
class _Piped:
    repository: SQLiteMetadataReportRepository
    root: HumanDecision
    chosen: dict[str, Any]
    earlier_case: str


@contextmanager
def _read_through_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_Piped]:
    """Choose a cover and leave it unwritten, run `regenerate-derived`, then
    read the work again with the same picture offered, through the review
    pipeline with the composed supervisor's projection-stage hooks and the
    repository's own stage completion (the other stages are the harness's,
    `_run_qualified_cover_pipeline`)."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _cover_prepared(tmp_path, duplicate_size=(1200, 1800)) as prepared:
        _service(prepared)
        decision, chosen = _choose(prepared)
        report = prepared.report
        earlier_case = prepared.review_case_id
        prepared.repository.close()
    path = tmp_path / "reports.sqlite"
    _another_build(path)
    status, lines, outcome = _run(path, retire_pending=False)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    repository = open_repository(path, create=False, cross_thread=True)
    # The proposal the first scan after the run evaluates for the report.
    proposal = current_proposal(repository, report)
    recovery = composition.SQLiteProviderRecoveryStore.open(
        tmp_path / "provider-recovery.sqlite"
    )
    supervisor = composition.create_review_pipeline(
        _pipeline_configuration(),
        path,
        tmp_path / "catalogue.sqlite",
        tmp_path / "artifacts",
        _test_reviewer_access(repository),
        database_authority=repository.authority,
        provider_recovery=recovery,
    )
    try:
        with patch.object(composition, "OpenRouterReviewer") as dispatch:
            pipeline = _run_qualified_cover_pipeline(
                repository, tmp_path, report, proposal, supervisor
            )
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("cover pipeline did not reach a terminal state")
        dispatch.assert_not_called()
        yield _Piped(repository, decision, chosen, earlier_case)
    finally:
        supervisor.stop()
        repository.close()


def _published_case(piped: _Piped) -> str:
    """The work's current case, published, its preparation complete."""
    connection = piped.repository._connection
    (case,) = connection.execute(
        "SELECT review_case_id FROM current_review_case_lineages"
    ).fetchone()
    assert case != piped.earlier_case
    assert connection.execute(
        "SELECT review_case_id FROM current_review_packages"
    ).fetchone() == (case,)
    assert connection.execute(
        "SELECT stage,state FROM review_preparation_work WHERE item_id='item-1'"
    ).fetchone() == ("complete", "complete")
    return str(case)


def test_the_first_pipeline_comparison_after_the_run_carries_the_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work is read again through the review pipeline: the composed
    supervisor's projection stage prepares the cover comparison, which runs
    the cover check, before the projection publishes the new case's package.
    The one read after the run carries the choice.

    Negative control (2e2fec9): the check at the comparison's recording is
    the only one, the carried row's recorder refuses it `stale` for want of
    the published package, and no outcome is written."""
    with _read_through_the_pipeline(tmp_path, monkeypatch) as piped:
        repository = piped.repository
        case = _published_case(piped)
        ((answer, carried_case, destination, carried_outcome, carried),) = _outcomes(
            repository
        )
        assert (answer, carried_case, destination, carried_outcome) == (
            piped.root.decision_id,
            case,
            "cover",
            "carried",
        )
        (selection,) = _selections(repository)
        assert (selection["kind"], selection["decision_id"]) == ("owner", carried)
        assert selection["candidate_artifact_id"] == piped.chosen["artifact_id"]
        assert (
            HumanDecision.from_json(selection["decision_document"]).carried_from
            == piped.root.decision_id
        )
        # As through the direct harness: the owner's carried choice alone is
        # pending, Automatic holds no cover and Attention does not ask.
        assert _pending(repository) == [carried]
        assert _automatic_covers(repository) == []
        assert not any(
            item["destination"] == "cover" for item in _attention(repository)
        )
        assert_record_recomputes(repository._connection)


@pytest.mark.parametrize(
    ("refusal", "row_refused"),
    [
        (MetadataReportError("cover consideration is unavailable"), False),
        (ValueError(), False),
        (ValueError(), True),
    ],
    ids=["evidence_unreadable", "check_refused", "row_refused"],
)
def test_a_publish_time_check_that_fails_still_publishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception,
    row_refused: bool,
) -> None:
    """The publish-time check's comparison cannot be read (or the check
    refuses): the projection still publishes the case's package and
    completes, and the answer stays owed, so its outcome is still to come
    and the upgrade notice still counts it as not yet checked. The check is
    put off, so the schedule's retry carries the choice once it can be read,
    with no scan or new comparison (#2246). Where even that row cannot be
    written, the package is published without one.

    The first check, where the comparison is recorded, is refused for want of
    the package; it puts nothing off.

    Negative controls: at 45beb6329 no row was written, so nothing checked
    the cover again; at a233b26 the expansion ran outside any savepoint,
    the error failed the projection, and no package was published; at
    e020e44 the completed scan dropped the owed cover from the notice's
    count."""

    before_publishing: list[object] = []

    def unreadable(self: SQLiteCoverConsiderationRepository, _case: str) -> object:
        before_publishing.append(
            self._connection.execute("SELECT count(*) FROM carry_outcomes").fetchone()
        )
        raise refusal

    def refused(*_: object, **__: object) -> bool:
        raise sqlite3.OperationalError

    published = SQLiteCoverConsiderationRepository._published_consideration
    monkeypatch.setattr(
        SQLiteCoverConsiderationRepository, "_published_consideration", unreadable
    )
    if row_refused:
        monkeypatch.setattr(cover_question_check, "record_carry_outcome", refused)
    with _read_through_the_pipeline(tmp_path, monkeypatch) as piped:
        case = _published_case(piped)
        assert before_publishing == [(0,)]
        assert _outcomes(piped.repository) == (
            []
            if row_refused
            else [(piped.root.decision_id, case, "cover", "deferred", None)]
        )
        assert cover_answer_owed(piped.repository._connection, case)
        notice = piped.repository.regeneration_notice_store().read_regeneration_notice(
            frozenset({("primary", "ebooks")})
        )
        # The library's scan completed, yet the check is still owed, so the
        # upgrade notice still counts it as not yet checked (CodeRabbit R1).
        assert piped.repository._connection.execute(
            "SELECT state FROM review_preparation_scans"
        ).fetchall() == [("completed",)]
        assert notice is not None
        assert (notice.kept, notice.asked_again, notice.not_yet_checked) == (0, 0, 1)
        assert_record_recomputes(piped.repository._connection)

        monkeypatch.setattr(
            SQLiteCoverConsiderationRepository, "_published_consideration", published
        )
        # The server's own store, whose retry this is, can read a cover.
        _service(
            cast(
                "_Prepared",
                SimpleNamespace(repository=piped.repository, root=tmp_path),
            )
        )
        retried = piped.repository.retry_question_checks(
            None, 2_000_000_000, provisional_only=True
        )
        assert retried == (0 if row_refused else 1)
        if not row_refused:
            ((_, _, _, outcome, carried),) = _outcomes(piped.repository)
            assert outcome == "carried"
            assert _pending(piped.repository) == [carried]


def test_a_projection_owing_no_cover_reads_no_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no cover answer owed, the publish-time check reads only keyed
    rows (`cover_answer_owed`), the case's current comparison pointer among
    them (#2289), and never the comparison or report."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _cover_prepared(tmp_path, duplicate_size=(1200, 1800)) as prepared:
        repository = prepared.repository
        connection = repository._connection
        assert repository.current_cover_consideration_document(prepared.review_case_id)
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        try:
            repository._cover_considerations.check_published_cover_answer(
                prepared.review_case_id, 20
            )
        finally:
            connection.set_trace_callback(None)
        assert statements
        assert not [
            sql
            for sql in statements
            if re.search(r"\bcover_considerations\b", sql)
            or "metadata_reports" in sql
            or "human_decisions" in sql
        ], statements
        assert not cover_answer_owed(connection, prepared.review_case_id)


def test_a_cover_check_that_cannot_read_its_evidence_is_put_off_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The carried row's evidence cannot be read at a published case's
    comparison (the cover validation reports `unavailable`, as a failed
    artifact read or provider-fetching probe does): the check is put off and
    the field is not asked. The next check, as the projection publishing the
    case's package runs it, reads it and carries.

    Negative control (2e2fec9): `unavailable` was a final refusal, so the
    first check wrote `invalid` and the owner was asked again."""
    with _upgraded(
        tmp_path, monkeypatch, retire_pending=False, read_again=False
    ) as upgraded:
        repository = upgraded.later.repository
        report = upgraded.later.report
        repository.publish(report, lambda: True, None)
        proposal = current_proposal(repository, report)
        repository.publish_proposal(proposal)
        admitted = json.loads(repository.admit_review_case(proposal))
        later = _Prepared(
            tmp_path, repository, report, admitted["review_case_id"], proposal
        )
        service = _service(later)
        store = repository._cover_considerations
        validate = store.require_owner_cover

        def unreadable(_document: str, _artifact_id: str | None) -> None:
            raise HumanDecisionError("unavailable")

        store.require_owner_cover = unreadable
        _reprepare(service, later)
        assert [row[3] for row in _outcomes(repository)] == ["deferred"]
        assert _selections(repository) == [upgraded.root_selection]
        assert not any(
            item["destination"] == "cover" for item in _attention(repository)
        )

        # The check again, as the projection that publishes the case's
        # package runs it.
        store.require_owner_cover = validate
        store.check_published_cover_answer(later.review_case_id, 30)
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome) == (
            upgraded.root.decision_id,
            later.review_case_id,
            "carried",
        )
        (selection,) = _selections(repository)
        assert (selection["kind"], selection["decision_id"]) == ("owner", carried)


@pytest.mark.parametrize(
    ("gone", "note"),
    [(True, "asked_again_choices"), (False, None)],
    ids=["asked_again", "carried"],
)
def test_history_says_why_a_cover_choice_is_asked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool, note: str | None
) -> None:
    """The ledger's row for the owner's cover choice says why the field asks
    again, in the existing sentence for changed choices, while the check's
    `question_changed` stands; a carried choice is not asked, so its row has
    no note (#2154; review-experience, The ledger).

    Negative control (2e2fec9): Activity's lookup left covers out, so the
    row had no note."""
    with _upgraded(tmp_path, monkeypatch, retire_pending=False, gone=gone) as upgraded:
        repository = upgraded.later.repository
        (event_id,) = repository._connection.execute(
            "SELECT event_id FROM human_decision_events WHERE decision_id=?",
            (upgraded.root.decision_id,),
        ).fetchone()
        page = repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=100
        )
        assert event_id in {
            event["event_id"] for event in cast("list[dict[str, Any]]", page["events"])
        }
        assert cast("dict[str, str]", page["notes"]).get(event_id) == note


def test_a_case_with_its_outcome_recorded_is_not_checked_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the case has the answer's outcome, a comparison recorded or
    admitted again runs the check's keyed gate only: no statement reads
    the decision history the written test walks (CodeRabbit R1).

    Negative control (e020e44): the comparison-time check ran `_OWED_SQL`,
    whose written test reads `human_decisions`, on every such comparison."""
    with _upgraded(tmp_path, monkeypatch, retire_pending=False) as upgraded:
        repository = upgraded.later.repository
        connection = repository._connection
        ((_, case, _, outcome, _),) = _outcomes(repository)
        assert (case, outcome) == (upgraded.later.review_case_id, "carried")
        document = repository.current_cover_consideration_document(case)
        assert document is not None
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        try:
            check_cover_answer(
                connection,
                json.loads(document),
                lambda *_carried: pytest.fail("nothing is owed"),
                40,
            )
        finally:
            connection.set_trace_callback(None)
        assert any("owner_field_answers" in sql for sql in statements), statements
        assert not [sql for sql in statements if "human_decisions" in sql], statements
        assert len(_outcomes(repository)) == 1


# --- #2240: the choice is checked at every new reading, not only an upgrade's --


@contextmanager
def _chosen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    link: OwnerLinkTarget | None = WORK_LINK,
) -> Iterator[_Prepared]:
    """A work read under the owner's book link, or under none, whose cover
    the owner chose, over a switch Automatic would make, with nothing
    written."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _cover_prepared(tmp_path, duplicate_size=(1200, 1800), link=link) as prepared:
        _service(prepared)
        yield prepared
        assert_record_recomputes(prepared.repository._connection)


def _relinked(
    prepared: _Prepared, link: OwnerLinkTarget | None, without: str | None = None
) -> tuple[_Prepared, Any]:
    """Change the work's book link to `link`, or withdraw it, and read the
    work again, its source offering no picture `without`."""
    set_link(prepared.repository._connection, prepared.report, link)
    report = prepared.report if without is None else _without(prepared.report, without)
    return _read_again(
        prepared.root,
        prepared.repository,
        read_under(report, link),
        prepared.report,
    )


@pytest.mark.parametrize(
    ("link", "gone"),
    [(None, False), (OTHER_LINK, False), (None, True), (OTHER_LINK, True)],
    ids=["withdrawn", "changed", "withdrawn_and_gone", "changed_and_gone"],
)
def test_a_changed_book_link_keeps_the_chosen_cover_or_asks_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    link: OwnerLinkTarget | None,
    gone: bool,
) -> None:
    """The work's next reading after its book link changes carries the cover
    the owner chose where the same picture is offered, so the page, Covers
    and the write agree on it; where it is not, the cover is asked again with
    the earlier choice kept.

    Negative control (main at ffa529c): with no regeneration the choice was
    never checked, so no outcome was recorded, nothing marked the chosen
    cover and nothing was left to write."""
    with _chosen(tmp_path, monkeypatch) as prepared:
        repository = prepared.repository
        decision, chosen = _choose(prepared)
        switches = _automatic_covers(repository)
        later, service = _relinked(
            prepared, link, chosen["artifact_id"] if gone else None
        )
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case) == (decision.decision_id, later.review_case_id)
        asked = [item["destination"] for item in _attention(repository)]
        detail = InspectCurrentReviewCase(repository, service).run(case)
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        # Automatic decides no cover on the new case in either.
        assert _automatic_covers(repository) == switches
        if gone:
            assert (outcome, carried) == ("question_changed", None)
            assert "cover" in asked
            assert cover["asked_again"] is not None
            assert _cover_group(repository) in {"proposal", "choice"}
            with pytest.raises(FieldEffectError, match="authority"):
                PersistedFieldEffectAuthority(repository).resolve(decision)
            return
        assert outcome == "carried"
        assert "cover" not in asked
        assert cover["asked_again"] is None
        assert _cover_group(repository) == "chosen"
        (selection,) = _selections(repository)
        assert selection["decision_id"] == carried
        assert selection["candidate_artifact_id"] == chosen["artifact_id"]
        assert _pending(repository) == [carried]


@pytest.mark.parametrize(
    ("gone", "planned"),
    [(False, False), (True, False), (False, True), (True, True)],
    ids=["offered", "gone", "offered_planned", "gone_planned"],
)
def test_a_new_reading_within_a_release_keeps_the_chosen_cover_or_asks_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool, planned: bool
) -> None:
    """With no upgrade and no book link, the work's next reading carries the
    cover the owner chose where the same picture is offered, and asks again
    where it is not. A choice already planned is checked once that change
    ends unsent (#2176).

    Negative control: with the check bounded to answers before the latest
    upgrade again (main before 90f2781, #2265), no outcome is recorded, the
    pointer still names the old choice and nothing is written or asked."""
    with _chosen(tmp_path, monkeypatch, link=None) as prepared:
        repository = prepared.repository
        decision, chosen = _choose(prepared)
        switches = _automatic_covers(repository)
        offered = {
            row["artifact_id"]
            for row in cast(
                "list[dict[str, Any]]",
                json.loads(
                    repository.current_cover_consideration_document(
                        prepared.review_case_id
                    )
                    or "{}"
                ).get("candidates", []),
            )
        }
        # The next reading loses the chosen picture, or differs only in one
        # no comparison offered.
        other = next(
            source.artifact.artifact_id
            for source in prepared.report.cover_sources
            if source.artifact is not None
            and source.artifact.artifact_id not in offered | {chosen["artifact_id"]}
        )
        report = _without(prepared.report, chosen["artifact_id"] if gone else other)
        assert report.report_id != prepared.report.report_id
        if planned:
            application, target, operation = _planned_write(prepared, decision)
        later, service = _read_again(prepared.root, repository, report, prepared.report)
        assert later.review_case_id != prepared.review_case_id
        if planned:
            ((_, case, _, outcome, _),) = _outcomes(repository)
            assert (case, outcome) == (later.review_case_id, "deferred")
            closed = application.apply(operation.plan.plan_id)
            assert (closed.state, closed.failure) == ("stale", "authority")
            assert target.read(operation.plan).value == operation.plan.pre_value
            assert (
                repository.retry_question_checks(None, 60, provisional_only=True) == 1
            )
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case) == (decision.decision_id, later.review_case_id)
        asked = [item["destination"] for item in _attention(repository)]
        detail = InspectCurrentReviewCase(repository, service).run(case)
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        assert _automatic_covers(repository) == switches
        if gone:
            assert (outcome, carried) == ("question_changed", None)
            assert "cover" in asked
            assert cover["asked_again"] is not None
            assert _cover_group(repository) in {"proposal", "choice"}
            with pytest.raises(FieldEffectError, match="authority"):
                PersistedFieldEffectAuthority(repository).resolve(decision)
            return
        assert outcome == "carried"
        assert "cover" not in asked
        assert cover["asked_again"] is None
        assert _cover_group(repository) == "chosen"
        (selection,) = _selections(repository)
        assert selection["decision_id"] == carried
        assert selection["candidate_artifact_id"] == chosen["artifact_id"]
        assert _pending(repository) == [carried]


def test_a_cover_compared_again_after_a_reviewer_change_keeps_the_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chosen, unwritten cover on a case compared again because the cover
    reviewer changed is carried on that same case and episode: the new
    comparison offers the same picture, so the choice stands, the write
    plans under the carried decision and the owner is not asked again
    (#2289). A further comparison carries it once more, as its own row.

    Negative control: with `_OWED_SQL` skipping every answer given on the
    case and episode (main before #2289), no outcome is recorded."""
    with _chosen(tmp_path, monkeypatch, link=None) as prepared:
        repository = prepared.repository
        decision, chosen = _choose(prepared)
        before = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert before is not None
        review = _pipeline_configuration().review
        assert review is not None

        def compare(model: str) -> Any:
            service = composition._compose_cover_considerations(
                repository,
                prepared.root / "artifacts",
                review,
                _test_reviewer_access(repository, _observer_result, model),
            )
            _reprepare(service, prepared)
            return service

        service = compare("synthetic/cover-reviewer-1")
        after = repository.current_cover_consideration_document(prepared.review_case_id)
        assert after is not None
        assert (
            json.loads(after)["replay_reference"]
            != (json.loads(before)["replay_reference"])
        )
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome) == (
            decision.decision_id,
            prepared.review_case_id,
            "carried",
        )
        assert "cover" not in [item["destination"] for item in _attention(repository)]
        detail = InspectCurrentReviewCase(repository, service).run(case)
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        assert cover["asked_again"] is None
        (selection,) = _selections(repository)
        assert selection["decision_id"] == carried
        assert selection["candidate_artifact_id"] == chosen["artifact_id"]
        assert _pending(repository) == [carried]

        compare("synthetic/cover-reviewer-2")
        first, (again, case_again, _, outcome_again, carried_again) = sorted(
            _outcomes(repository), key=lambda row: row[0] != decision.decision_id
        )
        assert first[4] == carried
        assert (again, case_again, outcome_again) == (
            carried,
            prepared.review_case_id,
            "carried",
        )
        assert carried_again not in {carried, decision.decision_id}
        assert _pending(repository) == [carried_again]
        (document,) = repository._connection.execute(
            "SELECT document FROM human_decisions WHERE decision_id=?",
            (carried_again,),
        ).fetchone()
        assert _write(prepared, HumanDecision.from_json(document)).state == "verified"


def test_a_carried_cover_starts_from_the_cover_its_case_wrote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's first cover is written and Resume hands the cover back,
    then the owner chooses another on the same case. When a reviewer change
    compares the case again, the carried choice follows the first write, as
    the choice did, so its own write replaces the cover that one left."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _cover_prepared(
        tmp_path, duplicate_size=(1200, 1800), candidate_size=(250, 375), link=None
    ) as prepared:
        _service(prepared)
        repository = prepared.repository
        first, larger = _choose(prepared, "larger_copy")
        _write(prepared, first)
        assert resume(repository, prepared.review_case_id, "cover", 45)
        second, chosen = _choose(
            prepared, at=60, key="synthetic-owner-carried-cover-0002"
        )
        assert second.follows == first.decision_id

        review = _pipeline_configuration().review
        assert review is not None
        _reprepare(
            composition._compose_cover_considerations(
                repository,
                prepared.root / "artifacts",
                review,
                _test_reviewer_access(
                    repository, _observer_result, "synthetic/cover-reviewer-1"
                ),
            ),
            prepared,
        )
        ((answer, _, _, outcome, carried_id),) = _outcomes(repository)
        assert (answer, outcome) == (second.decision_id, "carried")
        (document,) = repository._connection.execute(
            "SELECT document FROM human_decisions WHERE decision_id=?", (carried_id,)
        ).fetchone()
        carried = HumanDecision.from_json(document)
        assert carried.follows == first.decision_id
        written = _write(prepared, carried).plan
        assert (written.pre_value, written.desired_value) == (
            larger["artifact_id"],
            chosen["artifact_id"],
        )
        assert_record_recomputes(repository._connection)


def test_a_larger_copy_chosen_on_the_case_is_asked_again_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A larger copy of the current cover, chosen on the case and not
    written, names no transport digest, so when a reviewer change compares
    the case again the check cannot keep it and asks it again there (#2289).
    The case page and Attention ask it, though the answer was given on the
    case itself.

    Negative control: with the case's own choice settling the field, as
    before, the outcome is recorded but nothing asks."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _cover_prepared(
        tmp_path, duplicate_size=(1200, 1800), candidate_size=(250, 375), link=None
    ) as prepared:
        _service(prepared)
        repository = prepared.repository
        decision, _chosen_copy = _choose(prepared, "larger_copy")
        review = _pipeline_configuration().review
        assert review is not None
        service = composition._compose_cover_considerations(
            repository,
            prepared.root / "artifacts",
            review,
            _test_reviewer_access(
                repository, _observer_result, "synthetic/cover-reviewer-1"
            ),
        )
        _reprepare(service, prepared)

        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome, carried) == (
            decision.decision_id,
            prepared.review_case_id,
            "asked_again",
            None,
        )
        assert "cover" in [item["destination"] for item in _attention(repository)]
        assert _cover_group(repository) == "choice"
        detail = InspectCurrentReviewCase(repository, service).run(
            prepared.review_case_id
        )
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        assert cover["needs_attention"] is True
        assert cover["asked_again"]["reason"] == "other"
        assert cover["asked_again"]["earlier"]["outcome"] == "accept"
        # The earlier choice is not the field's decision, so the card selects
        # nothing and the owner can choose the same picture again; the
        # earlier answer reads only in the asked-again line.
        assert cover["human_decision"] is None

        again, _ = _choose(
            prepared,
            "larger_copy",
            at=_CHOSEN_AT + 60,
            key="synthetic-owner-carried-cover-0002",
        )
        detail = InspectCurrentReviewCase(repository, service).run(
            prepared.review_case_id
        )
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        assert cover["human_decision"]["decision_id"] == again.decision_id
        assert cover["needs_attention"] is False
        assert "cover" not in [item["destination"] for item in _attention(repository)]


def test_a_put_off_check_of_a_cover_chosen_on_the_case_is_retried_there(
    tmp_path: Path,
) -> None:
    """A cover chosen on the case, checked there when a reviewer change
    replaces its comparison (#2289), whose check is put off because the
    carried row's evidence cannot be read, is retried by the schedule like
    one from another case, and carries.

    Negative control: with the retry leaving out answers given on the case
    for every field, as before, nothing is retried and the check stays
    deferred."""
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        repository = prepared.repository
        decision, _chosen = _choose(prepared)
        review = _pipeline_configuration().review
        assert review is not None
        service = composition._compose_cover_considerations(
            repository,
            prepared.root / "artifacts",
            review,
            _test_reviewer_access(
                repository, _observer_result, "synthetic/cover-reviewer-1"
            ),
        )
        store = repository._cover_considerations
        validate = store.require_owner_cover

        def unreadable(_document: str, _artifact_id: str | None) -> None:
            raise HumanDecisionError("unavailable")

        store.require_owner_cover = unreadable
        _reprepare(service, prepared)
        ((answer, case, _, outcome, _),) = _outcomes(repository)
        assert (answer, case, outcome) == (
            decision.decision_id,
            prepared.review_case_id,
            "deferred",
        )

        store.require_owner_cover = validate
        assert repository.retry_question_checks(None, 60, provisional_only=True) == 1
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome) == (
            decision.decision_id,
            prepared.review_case_id,
            "carried",
        )
        (selection,) = _selections(repository)
        assert (selection["kind"], selection["decision_id"]) == ("owner", carried)
        assert repository.retry_question_checks(None, 90, provisional_only=True) == 0


@pytest.mark.parametrize("outcome", ["keep_current", "reject"])
@pytest.mark.parametrize("change", ["reviewer", "policy"])
def test_a_kept_or_left_cover_stands_when_it_is_compared_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str, change: str
) -> None:
    """A cover the owner kept, or chose to leave, is compared again after a
    cover reviewer change (#2289), as after a Policy change, and the owner's
    decision stands: it is not asked again, stays in Kept and plans
    nothing."""
    with _chosen(tmp_path, monkeypatch, link=None) as prepared:
        repository = prepared.repository
        case = ReviewCase.create_from_data(
            json.loads(repository.get_review_case(prepared.review_case_id))["case"]
        )
        proposal = next(row for row in case.proposals if row["destination"] == "cover")
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        current = _selections(repository)
        repository.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=str(proposal["proposal_id"]),
                target_fingerprint=case.target_fingerprint,
                destination="cover",
                actor="owner",
                outcome=outcome,
                selected_value=None,
                idempotency_key="synthetic-owner-decides-cover-0001",
                occurred_at=_CHOSEN_AT,
            ),
            cover_consideration_id=json.loads(document)["consideration_id"],
            cover_confirmation={
                "expected_selection_id": current[0]["selection_id"]
                if current
                else None,
                "confirm_unverified_match": False,
            },
        )
        review = _pipeline_configuration().review
        assert review is not None
        service = composition._compose_cover_considerations(
            repository,
            prepared.root / "artifacts",
            dataclasses.replace(review, cover_current_protection="proposals_only")
            if change == "policy"
            else review,
            _test_reviewer_access(repository, _observer_result, "synthetic/other")
            if change == "reviewer"
            else _test_reviewer_access(repository),
        )
        _reprepare(service, prepared)

        assert repository._connection.execute(
            "SELECT count(*) FROM cover_considerations WHERE review_case_id=?",
            (prepared.review_case_id,),
        ).fetchone() == (2,)
        (selection,) = _selections(repository)
        assert selection["kind"] == "owner"
        assert (
            HumanDecision.from_json(selection["decision_document"]).outcome == outcome
        )
        assert "cover" not in [item["destination"] for item in _attention(repository)]
        detail = InspectCurrentReviewCase(repository, service).run(
            prepared.review_case_id
        )
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        assert (cover["needs_attention"], cover["asked_again"]) == (False, None)
        assert _cover_group(repository) == "kept"
        assert _outcomes(repository) == []
        assert _pending(repository) == []


def test_a_cover_whose_change_is_waiting_is_checked_once_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chosen cover already planned when the work is read again is not
    asked about while that change stands: the check is put off, and the
    schedule's retry runs it once the old case's change has closed, unsent.
    It is then settled, so the retry lists it no more."""
    with _chosen(tmp_path, monkeypatch) as prepared:
        repository = prepared.repository
        decision, _ = _choose(prepared)
        application, target, operation = _planned_write(prepared, decision)
        later, _ = _relinked(prepared, None)

        def settle() -> int:
            return repository.retry_question_checks(None, 60, provisional_only=True)

        ((_, case, _, outcome, _),) = _outcomes(repository)
        assert (case, outcome) == (later.review_case_id, "deferred")
        assert "cover" not in {i["destination"] for i in _attention(repository)}
        revision = repository.field_effect_revision()
        settle()
        assert [row[3] for row in _outcomes(repository)] == ["deferred"]
        # A check that says the same again writes nothing the schedule reads
        # as a change.
        assert repository.field_effect_revision() == revision
        closed = application.apply(operation.plan.plan_id)
        assert (closed.state, closed.failure) == ("stale", "authority")
        assert target.read(operation.plan).value == operation.plan.pre_value
        assert settle() == 1
        ((_, _, _, outcome, carried),) = _outcomes(repository)
        assert outcome == "carried"
        assert _pending(repository) == [carried]
        assert settle() == 0


def test_a_put_off_cover_still_reads_as_the_owners_until_it_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2264: while the check of a chosen cover is put off over its change in
    flight, the new case shows the owner's choice, as the earlier case did,
    not No change with why Automatic withheld one. Once the old change ends
    unsent, the carried row is the case's own and is written.

    Negative control (main at 2a5b817): the new case's cover shows no human
    decision and reads No change."""
    with _chosen(tmp_path, monkeypatch) as prepared:
        repository = prepared.repository
        decision, chosen = _choose(prepared)
        application, _, operation = _planned_write(prepared, decision)
        later, service = _relinked(prepared, None)
        assert [row[3] for row in _outcomes(repository)] == ["deferred"]

        def cover() -> dict[str, Any]:
            detail = InspectCurrentReviewCase(repository, service).run(
                later.review_case_id
            )
            return next(
                row
                for row in cast("list[dict[str, Any]]", detail["fields"])
                if row["destination"] == "cover"
            )

        field = cover()
        human = cast("dict[str, Any]", field["human_decision"])
        assert (human["decision_id"], human["selected_value"]) == (
            decision.decision_id,
            {"kind": "cover", "value": chosen["artifact_id"]},
        )
        assert field["classification"] != "unsupported"
        assert (field["needs_attention"], field["automatic_withheld_reason"]) == (
            False,
            None,
        )
        assert field["no_change_required"] is False
        assert "cover" not in {i["destination"] for i in _attention(repository)}

        closed = application.apply(operation.plan.plan_id)
        assert (closed.state, closed.failure) == ("stale", "authority")
        assert repository.retry_question_checks(None, 60, provisional_only=True) == 1
        ((_, _, _, outcome, carried),) = _outcomes(repository)
        assert outcome == "carried"
        assert cast("dict[str, Any]", cover()["human_decision"])["decision_id"] == (
            carried
        )
        _write(later, _carried_decision(repository, carried))
        assert cast("dict[str, Any]", cover()["human_decision"])["decision_id"] == (
            carried
        )
        assert "cover" not in {i["destination"] for i in _attention(repository)}


def _carried_decision(
    repository: SQLiteMetadataReportRepository, decision_id: str
) -> HumanDecision:
    (document,) = repository._connection.execute(
        "SELECT document FROM human_decisions WHERE decision_id=?", (decision_id,)
    ).fetchone()
    return HumanDecision.from_json(document)


def test_a_cover_written_while_its_work_was_read_again_is_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chosen cover that was already being sent when the work was read
    again lands: its check was put off, and the retry leaves a written cover
    alone rather than list it for ever."""
    with _chosen(tmp_path, monkeypatch) as prepared:
        repository = prepared.repository
        decision, _ = _choose(prepared)
        application, target, operation = _planned_write(prepared, decision)
        target.before_apply = lambda _: _relinked(prepared, None)
        assert application.apply(operation.plan.plan_id).state == "verified"
        assert [row[3] for row in _outcomes(repository)] == ["deferred"]
        assert repository.retry_question_checks(None, 60, provisional_only=True) == 0
        assert "cover" not in {i["destination"] for i in _attention(repository)}
        # Written, it is no choice waiting to be written on the new case
        # (#2264).
        (later,) = repository._connection.execute(
            "SELECT review_case_id FROM carry_outcomes"
        ).fetchone()
        detail = InspectCurrentReviewCase(repository, _service(prepared)).run(later)
        cover = next(
            row
            for row in cast("list[dict[str, Any]]", detail["fields"])
            if row["destination"] == "cover"
        )
        assert cover["human_decision"] is None


def test_a_cover_resume_under_way_puts_the_check_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While the owner's Resume over the chosen cover is open the new
    reading neither carries nor asks; once it fails, the cover is asked
    again, as any field is."""
    with _chosen(tmp_path, monkeypatch) as prepared:
        repository = prepared.repository
        _choose(prepared)
        request = request_resume(repository, prepared.review_case_id, "cover", 40)
        assert request is not None
        _relinked(prepared, None)
        assert [row[3] for row in _outcomes(repository)] == ["resume_pending"]
        assert "cover" not in {i["destination"] for i in _attention(repository)}
        (scan_id,) = repository._connection.execute(
            "SELECT scan_id FROM owner_field_events WHERE event_id=?", (request,)
        ).fetchone()
        assert repository._fail_open_resumes_for_scan(scan_id, 50) == 1
        assert repository.retry_question_checks(None, 60, provisional_only=True) == 1
        assert [row[3] for row in _outcomes(repository)] == ["asked_again"]
        assert "cover" in {i["destination"] for i in _attention(repository)}


def _admitted_again(
    prepared: _Prepared, report: MetadataReport, replaces: MetadataReport
) -> _Prepared:
    """Read the work again as `_read_again` does, but leave its cover
    uncompared, as preparation leaves a case that takes no comparison: one
    kept for a recent write or a changed pin asks no advice (ADR-0105,
    `prepare_advice`)."""
    repository = prepared.repository
    repository.publish(report, lambda: True, replaces.report_id)
    proposal = current_proposal(repository, report)
    repository.publish_proposal(proposal)
    admitted = json.loads(repository.admit_review_case(proposal))
    assert "review_case_id" in admitted, admitted
    return _Prepared(
        prepared.root, repository, report, admitted["review_case_id"], proposal
    )


def _other_source(prepared: _Prepared, *besides: str) -> str:
    """A picture of the work's report that its comparison does not offer,
    from a source other than Audiobookshelf, and none of `besides`: a later
    reading without it changes the report and nothing the comparison or the
    check reads."""
    document = prepared.repository.current_cover_consideration_document(
        prepared.review_case_id
    )
    offered = {
        row["artifact_id"]
        for row in cast(
            "list[dict[str, Any]]", json.loads(document or "{}").get("candidates", [])
        )
    }
    return next(
        source.artifact.artifact_id
        for source in prepared.report.cover_sources
        if source.artifact is not None
        and source.kind is not CoverSourceKind.ABS
        and source.artifact.artifact_id not in offered | set(besides)
    )


def test_a_chosen_cover_on_a_case_that_takes_no_comparison_waits_for_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A case that takes no cover comparison carries no chosen cover and asks
    nothing: the publish-time check writes no row, and the choice and its
    pointer stay. Covers does not show it as the owner's choice there, since
    nothing will be written; the next reading that offers covers carries it
    and Covers shows it as their choice again (ADR-0108, #2268).

    Negative control: with `_CHOSEN_SQL` reading the pointer alone (main
    before #2268), Covers lists the work as chosen on the uncompared case."""
    with _chosen(tmp_path, monkeypatch, link=None) as prepared:
        repository = prepared.repository
        decision, chosen = _choose(prepared)
        assert _cover_group(repository) == "chosen"
        # The file was rewritten since, as a recent write leaves it.
        first = prepared.report
        kept_report = MetadataReport.create(
            target=first.target,
            file=dataclasses.replace(first.file, content_digest="d" * 64),
            local_claims=first.local_claims,
            local_reasons=first.local_reasons,
            providers=first.providers,
            cover_sources=first.cover_sources,
        )
        kept = _admitted_again(prepared, kept_report, prepared.report)
        assert kept.review_case_id != prepared.review_case_id
        assert (
            repository.current_cover_consideration_document(kept.review_case_id) is None
        )
        assert cover_answer_owed(repository._connection, kept.review_case_id)
        repository._cover_considerations.check_published_cover_answer(
            kept.review_case_id, 50
        )
        assert _outcomes(repository) == []
        # Listed as a work with no comparison is, by whether its case offers
        # a choice (this one, admitted without being kept, does).
        assert _cover_group(repository) == "kept"
        assert "cover" not in {item["destination"] for item in _attention(repository)}
        (selection,) = _selections(repository)
        assert selection["decision_id"] == decision.decision_id
        assert selection["candidate_artifact_id"] == chosen["artifact_id"]

        # The next reading, the first with covers since the choice, differs
        # only in a picture no comparison offered.
        later, _ = _read_again(
            prepared.root,
            repository,
            _without(kept_report, _other_source(prepared, chosen["artifact_id"])),
            kept_report,
        )
        assert later.review_case_id not in {
            prepared.review_case_id,
            kept.review_case_id,
        }
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome) == (
            decision.decision_id,
            later.review_case_id,
            "carried",
        )
        assert _cover_group(repository) == "chosen"
        assert _pending(repository) == [carried]


def _settled_stage(
    later: _Prepared, document: str, replay: str | None
) -> tuple[str, str, str | None, str | None]:
    """Where discovery leaves the work's finished preparation, unchanged
    since it was read, under the live `replay` reference: complete, or
    queued for projection, which compares its cover again."""
    report = later.report
    return cast(Any, later.repository)._review_preparation._settled_work_stage(
        SimpleNamespace(
            connection=report.target.connection, library=report.target.library
        ),
        report.target.item,
        (later.proposal.proposal_set_id, report.report_id, later.review_case_id),
        (json.loads(document)["policy_reference"], replay, None, None),
        100,
    )


def test_a_chosen_cover_compared_while_a_source_answered_is_compared_once_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new case compared while a source was still answering leaves its
    chosen cover unchecked, and a source that then fails makes no new
    report. Once no source is answering, discovery projects the work again,
    whose comparison runs the check, and then leaves it complete: one
    comparison more, not one at every scan. While the source is still
    answering, or with no live replay reference, discovery leaves it
    (#2268).

    Negative control: without `_cover_check_waits` (main before #2268),
    discovery leaves the work complete, no outcome is recorded and Covers
    lists the work as chosen with nothing to write."""
    with _chosen(tmp_path, monkeypatch, link=None) as prepared:
        repository = prepared.repository
        decision, chosen = _choose(prepared)
        report = _without(
            prepared.report, _other_source(prepared, chosen["artifact_id"])
        )
        later = _admitted_again(prepared, report, prepared.report)
        answering = _service(later, fetching=True)
        document = _reprepare(answering, later)
        assert json.loads(document)["provider_fetching"] is True
        assert _outcomes(repository) == []
        replay = answering.replay_reference
        # The source is still answering: the comparison is not due.
        assert _settled_stage(later, document, replay)[:2] == ("complete", "complete")
        # The source has ended, by failing: binding the live test again reads
        # no source answering, as discovery's composition does.
        ended = _service(later)
        assert ended.replay_reference == replay
        assert _settled_stage(later, document, None)[:2] == ("complete", "complete")
        assert _settled_stage(later, document, replay) == (
            "projection",
            "queued",
            None,
            later.review_case_id,
        )
        again = _reprepare(ended, later)
        assert json.loads(again)["provider_fetching"] is False
        ((answer, case, _, outcome, carried),) = _outcomes(repository)
        assert (answer, case, outcome) == (
            decision.decision_id,
            later.review_case_id,
            "carried",
        )
        assert _settled_stage(later, again, replay)[:2] == ("complete", "complete")
        assert _cover_group(repository) == "chosen"
        assert _pending(repository) == [carried]


def test_a_cover_compared_while_a_source_answered_owing_no_choice_is_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no chosen cover owed the check, a comparison made while a source
    was answering is not compared again once the source ends: only a check
    that waited on it costs the extra comparison (#2268).

    Negative control: with `cover_answer_owed` left out of
    `_cover_check_waits`, discovery projects the work again."""
    with _chosen(tmp_path, monkeypatch, link=None) as prepared:
        report = _without(prepared.report, _other_source(prepared))
        later = _admitted_again(prepared, report, prepared.report)
        answering = _service(later, fetching=True)
        document = _reprepare(answering, later)
        assert json.loads(document)["provider_fetching"] is True
        assert not cover_answer_owed(
            prepared.repository._connection, later.review_case_id
        )
        _service(later)
        assert _settled_stage(later, document, answering.replay_reference)[:2] == (
            "complete",
            "complete",
        )


# --- Activity keeps the owner's cover choices (#2649) ---------------------------


def _decide(prepared: _Prepared, outcome: str) -> None:
    """The owner keeps the current cover or leaves the work's as it is."""
    repository = prepared.repository
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(prepared.review_case_id))["case"]
    )
    document = repository.current_cover_consideration_document(prepared.review_case_id)
    assert document is not None
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome=outcome,
            selected_value=None,
            idempotency_key="synthetic-owner-cover-activity-0001",
            occurred_at=11,
        ),
        cover_consideration_id=json.loads(document)["consideration_id"],
        cover_confirmation={
            "expected_selection_id": None,
            "confirm_unverified_match": False,
        },
    )


@pytest.mark.parametrize(
    ("outcome", "state", "change"),
    [
        ("accept", "selected", "Chose a different cover"),
        ("keep_current", "kept_incumbent", "Kept the current cover"),
        ("reject", "no_action", "Left the cover unchanged"),
    ],
)
def test_an_owner_cover_choice_keeps_its_row_across_an_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    state: str,
    change: str,
) -> None:
    """A cover chosen and written, kept or left reads the same before and
    after the regeneration that takes its comparison, and has one row."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        if outcome == "accept":
            decision, _ = _choose(prepared)
            _write(prepared, decision)
        else:
            _decide(prepared, outcome)
        (selection,) = _selections(prepared.repository)
        path = copied_store(prepared.repository, tmp_path / "store")
    assert activity_paths(path)[selection["selection_id"]]["change"] == change
    owner, _ = regenerated_reading(path)
    assert selection["selection_id"] in owner
    states = [event["state"] for event in activity_paths(path).values()]
    assert states.count(state) == 1


def test_a_carried_cover_choice_has_one_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A choice the first comparison after the upgrade carried to its new case
    is still the one the owner made, on the day they made it."""
    with _upgraded(tmp_path, monkeypatch, retire_pending=True) as upgraded:
        repository = upgraded.later.repository
        assert (
            len(
                repository._connection.execute(
                    "SELECT 1 FROM owner_cover_selections"
                ).fetchall()
            )
            == 2
        )
        path = copied_store(repository, tmp_path / "store")
        chosen = [
            (row, event["occurred_at"])
            for row, event in activity_paths(path).items()
            if event["state"] == "selected"
        ]
        assert chosen == [
            (upgraded.root_selection["selection_id"], upgraded.root.occurred_at)
        ]


def test_a_closed_cover_choice_shows_the_choice_and_its_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row that says a chosen cover was closed before its write names the
    same decision as the choice; each has its own row."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        decision, _ = _choose(prepared)
        assert prepared.repository.retire_stale_cover_decision(decision.decision_id, 12)
        path = copied_store(prepared.repository, tmp_path / "store")
    changes = [
        event["change"]
        for event in activity_paths(path).values()
        if event["state"] in {"selected", "stale"}
    ]
    assert changes == ["Prepared cover closed", "Chose a different cover"]


def test_a_cover_choice_reaches_an_activity_already_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact file Activity filled before the choice gains the choice's row,
    as the canonical reading does."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        path = copied_store(prepared.repository, tmp_path / "store")
        before = activity_paths(path)
        _choose(prepared)
        (selection,) = _selections(prepared.repository)
        later = copied_store(prepared.repository, tmp_path / "later")
    with (
        closing(sqlite3.connect(later)) as source,
        closing(sqlite3.connect(path)) as store,
    ):
        source.backup(store)
    after = activity_paths(path)
    assert selection["selection_id"] in set(after) - set(before)
