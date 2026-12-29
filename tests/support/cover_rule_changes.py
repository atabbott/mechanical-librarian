"""A prepared library whose cover rules change, and the covers it then selects."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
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
from mechanical_librarian.adapters.retained_covers import RetainedCoverStore
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_retention import CoverRetention
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.application.review_web import BrowseReviewLibrary
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.cover_evidence import CoverDesignation
from mechanical_librarian.domain.cover_rules import CoverMeasures
from mechanical_librarian.domain.field_effect import FieldEffectOperation
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.owner_link import OwnerLinkTarget
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_pipeline import (
    _run_qualified_cover_pipeline,
    _test_reviewer_access,
)
from tests.support.cover_producers import _qualified_cover_report
from tests.support.cover_selections import ALL_COVER_POINTERS, ALL_COVER_SELECTIONS
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.owner_links import read_under, set_link
from tests.support.preparation_pipeline import _pipeline_configuration
from tests.support.prepared_library import current_proposal


@dataclass
class _Prepared:
    root: Path
    repository: SQLiteMetadataReportRepository
    report: MetadataReport
    review_case_id: str
    proposal: ProposalSet


def _selections(repository: SQLiteMetadataReportRepository) -> list[dict[str, Any]]:
    return [
        json.loads(row[0])
        for row in repository._connection.execute(
            "SELECT selection.document FROM " + ALL_COVER_POINTERS + " "
            "current JOIN " + ALL_COVER_SELECTIONS + " selection "
            "ON selection.selection_id=current.selection_id"
        )
    ]


@contextmanager
def _prepared(
    root: Path,
    *,
    duplicate_size: tuple[int, int] | None = None,
    candidate_size: tuple[int, int] = (3000, 4500),
    shared_measures: CoverMeasures | None = None,
    first_boot: bool = False,
    link: OwnerLinkTarget | None = None,
    **current: Any,
) -> Iterator[_Prepared]:
    """Prepare one ebook whose 200x300 current cover is under the floor.

    ``duplicate_size`` adds an EPUB copy of the current cover's own picture
    from another original at that size. ``current`` passes how the current
    cover was read (``readable_current``, ``abs_state``, ``abs_digest``) to
    the report (#1362). ``first_boot`` prepares it in the first preparation,
    and ``link`` under the owner's book link (#2246).
    """
    os.chmod(root, 0o700)
    database = root / "reports.sqlite"
    repository = open_repository(database)
    report, _ = _qualified_cover_report(
        root,
        incumbent_size=(200, 300),
        incumbent_duplicate_size=duplicate_size,
        candidate_size=candidate_size,
        candidate_designation=CoverDesignation.EXACT_EDITION,
        typed_timeout=True,
        shared_measures=shared_measures,
        **current,
    )
    if link is not None:
        report = read_under(report, link)
        set_link(repository._connection, report, link)
    options = dict(DEFAULT_OPTIONS)
    options["cover_order"] = "fixed_source_order"
    destinations = {
        category: "unsupported" if category == "explicit" else "ask"
        for category in OPTION_CATALOGUE
    }
    destinations["cover_order"] = "automatic"
    profile = MetadataPolicyProfile.create(
        "Deterministic confirmed covers", options, destinations
    )
    resolved = resolve_policy(profile, report.target.library)
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    repository.activate_qualified_automatic(3)
    recovery = composition.SQLiteProviderRecoveryStore.open(
        root / "provider-recovery.sqlite"
    )
    supervisor = composition.create_review_pipeline(
        _pipeline_configuration(),
        database,
        root / "catalogue.sqlite",
        root / "artifacts",
        _test_reviewer_access(repository),
        database_authority=repository.authority,
        provider_recovery=recovery,
    )
    try:
        with patch.object(composition, "OpenRouterReviewer") as dispatch:
            pipeline = _run_qualified_cover_pipeline(
                repository, root, report, proposal, supervisor, first_boot=first_boot
            )
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("cover pipeline did not reach a terminal state")
        dispatch.assert_not_called()
        case_id = repository._connection.execute(
            "SELECT review_case_id FROM review_preparation_work WHERE item_id='item-1'"
        ).fetchone()[0]
        yield _Prepared(root, repository, report, case_id, proposal)
    finally:
        supervisor.stop()
        repository.close()


def _service(
    prepared: _Prepared, *, fetching: bool = False
) -> CoverConsiderationService:
    recovery = (
        SimpleNamespace(cover_fetching=lambda **_identity: True) if fetching else None
    )
    review = _pipeline_configuration().review
    assert review is not None
    return composition._compose_cover_considerations(
        prepared.repository,
        prepared.root / "artifacts",
        review,
        _test_reviewer_access(prepared.repository),
        cast("Any", recovery),
        retained_root=prepared.root / "retained-covers",
    )


def _reprepare(service: CoverConsiderationService, prepared: _Prepared) -> str:
    """Prepare the work's cover again, as its next preparation would."""
    case = ReviewCase.create_from_data(
        json.loads(prepared.repository.get_review_case(prepared.review_case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    service.ensure(prepared.review_case_id, prepared.report.to_json(), proposal)
    document = prepared.repository.current_cover_consideration_document(
        prepared.review_case_id
    )
    assert document is not None
    return document


def _read_again(
    root: Path,
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    replaces: MetadataReport | None = None,
) -> tuple[_Prepared, Any]:
    """Read the work again as the first scan after the run does, or as a
    later scan over the report it `replaces`: publish its report, propose,
    admit a new case and compare its cover."""
    repository.publish(
        report, lambda: True, None if replaces is None else replaces.report_id
    )
    proposal = current_proposal(repository, report)
    repository.publish_proposal(proposal)
    admitted = json.loads(repository.admit_review_case(proposal))
    assert "review_case_id" in admitted, admitted
    later = _Prepared(root, repository, report, admitted["review_case_id"], proposal)
    service = _service(later)
    _reprepare(service, later)
    return later, service


def _pending(repository: SQLiteMetadataReportRepository) -> list[str]:
    return [
        json.loads(document)["decision_id"]
        for document in repository.pending_field_effect_decision_documents(100)
    ]


def _attention(repository: SQLiteMetadataReportRepository) -> list[dict[str, Any]]:
    return cast(
        "list[dict[str, Any]]",
        BrowseReviewLibrary(repository).attention(search=None, limit=50, cursor=None)[
            "items"
        ],
    )


def _planned(
    prepared: _Prepared,
    reason: str | None = "below_floor",
    owner: HumanDecision | None = None,
) -> tuple[GuardedFieldApplication, FieldEffectOperation, FakeTargetService]:
    """Plan the write of the work's automatic switch, or of the `owner`'s
    decision, with the guarded writer."""
    if owner is None:
        (selection,) = _selections(prepared.repository)
        automatic: CoverAutomaticDecision | HumanDecision = (
            CoverAutomaticDecision.from_json(selection["decision_document"])
        )
        assert cast(CoverAutomaticDecision, automatic).reason == reason
    else:
        automatic = owner
    authority = PersistedFieldEffectAuthority(prepared.repository)
    snapshot = authority.resolve(automatic)
    prepared.repository.grant_field_effect_consents(
        snapshot.connection, (snapshot.library,), (snapshot.destination,), 10
    )
    target = FakeTargetService()
    # The recovery copy is the current cover's own original, which the switch
    # keeps for Put back as composition does; a 404 cover reads as nothing.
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
    clock = Clock()
    application = GuardedFieldApplication(
        prepared.repository,
        target,
        FakeBackupReadiness(),
        FakeCapabilityObserver(CAPABILITY),
        authority,
        FakeDependencyCurrentness(),
        PersistedEffectConsent(prepared.repository),
        recovery,
        FakeForwardReevaluation(),
        clock,
        FakePreclaimHook(),
        FakePreclaimHook(),
        FakePreclaimHook(),
        cover_retention=CoverRetention(
            RetainedCoverStore(prepared.root / "retained-covers"),
            prepared.repository,
            recovery.read,
            clock,
        ),
    )
    operation = application.plan(
        automatic,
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
    return application, operation, target


# Bytes the decoder refuses: a PNG signature over nothing decodable (#1362).
_UNDECODABLE = b"\x89PNG\r\n\x1a\n" + b"Private undecodable cover bytes"


def _keep_current(
    prepared: _Prepared, document: str, key: str, expected: str | None = None
) -> None:
    """Record the owner's keep of the current cover over this comparison."""
    repository = prepared.repository
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(prepared.review_case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    _service(prepared)
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key=key,
            occurred_at=11,
        ),
        cover_consideration_id=json.loads(document)["consideration_id"],
        cover_confirmation={
            "expected_selection_id": expected,
            "confirm_unverified_match": False,
        },
    )
