"""The measured cover rules decide automation through the real seams (#1363).

Each proof runs review preparation, the cover consideration service, the
SQLite admission and the guarded writer over one real store: a Current covers
change stales an admitted switch before it writes; a full retained store, an
owner choice, a hold and live fetching each leave the switch a suggestion; and
none of it reaches an event, a diagnostic or the support bundle. An unwritten
automatic fill is planned again when its cover is compared again (#2329).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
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
from mechanical_librarian.adapters.operational_evidence import SupportBundle
from mechanical_librarian.adapters.persistence import (
    cover_considerations,
    retained_covers,
)
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.retained_covers import RetainedCoverStore
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.cover_retention import CoverRetention
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operations import support_preparation_incidents
from mechanical_librarian.application.owner_settings import OwnerSettingsOperations
from mechanical_librarian.application.review_application import (
    compose_review_application,
)
from mechanical_librarian.application.review_covers import cover_page
from mechanical_librarian.application.review_pipeline import pipeline_scan_id
from mechanical_librarian.application.review_web import BrowseReviewLibrary
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverSourceState,
)
from mechanical_librarian.domain.cover_rules import (
    COLOUR_BINS,
    LAYOUT_VALUES,
    CoverMeasures,
)
from mechanical_librarian.domain.field_effect import FieldEffectOperation
from mechanical_librarian.domain.human_decision import HumanDecision, HumanDecisionError
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFieldState
from mechanical_librarian.domain.owner_link import OwnerLinkTarget
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.audiobook_covers import (
    SYNTHETIC_MEASURED_RECORD,
    SYNTHETIC_UNCONFIRMED_RECORD,
)
from tests.support.cover_pipeline import (
    _run_qualified_cover_pipeline,
    _test_reviewer_access,
)
from tests.support.cover_producers import _qualified_cover_report, incumbent_identity
from tests.support.cover_reviewer_results import _observer_result
from tests.support.cover_selections import ALL_COVER_POINTERS, ALL_COVER_SELECTIONS
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.owner_field_record import mark_cover_taken_over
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


def _stage(document: str) -> dict[str, Any]:
    policy = json.loads(json.loads(document)["policy_report_document"])
    return cast("dict[str, Any]", policy["stage"])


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
    prepared: _Prepared, reason: str | None = "below_floor"
) -> tuple[GuardedFieldApplication, FieldEffectOperation, FakeTargetService]:
    (selection,) = _selections(prepared.repository)
    automatic = CoverAutomaticDecision.from_json(selection["decision_document"])
    assert automatic.reason == reason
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


def _settings(revision: int, protection: str) -> OwnerSettingsDocument:
    return OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": revision,
            "connections": [
                {"name": "primary", "endpoint": "https://library.example.invalid"}
            ],
            "libraries": [
                {
                    "name": "ebooks",
                    "connection": "primary",
                    "library_id": "library-1",
                    "media_kind": "ebook",
                }
            ],
            "cover_preferences": {"current_protection": protection},
        }
    )


def _owner_settings_application(
    repository: SQLiteMetadataReportRepository, service: CoverConsiderationService
) -> Any:
    """Store protected Current covers settings and serve their owner writes."""
    initial = _settings(1, "protected")
    repository._connection.execute(
        "INSERT INTO owner_settings VALUES(1,?,?)",
        (initial.revision, _canonical_json(initial.model_dump())),
    )
    repository._connection.executemany(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        (
            ("connection.primary.key", "target-secret-1234"),
            ("owner.password.verifier", "$argon2id$synthetic"),
        ),
    )
    repository._connection.commit()
    return compose_review_application(
        state_owner=cast("Any", repository),
        session_store=cast("Any", repository),
        case_store=repository,
        decision_store=repository,
        library_store=repository,
        policy_store=repository,
        verify_password=lambda _: True,
        session_digest=lambda token: hashlib.sha256(token.encode()).hexdigest(),
        client_digest=lambda value: hashlib.sha256(value.encode()).hexdigest(),
        clock=lambda: 20,
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=30,
        settings=OwnerSettingsOperations(repository.owner_settings_store()),
        cover_considerations=service,
    )


def test_a_current_covers_change_stales_an_admitted_switch_before_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _prepared(tmp_path) as prepared:
        repository = prepared.repository
        application, operation, target = _planned(prepared)
        before = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert before is not None
        assert _stage(before) == {
            **_stage(before),
            "outcome": "replace",
            "reason": "below_floor",
        }
        service = _service(prepared)
        authority = PersistedFieldEffectAuthority(repository)
        assert authority.current(operation.plan.authority)
        review = _owner_settings_application(repository, service)

        review.write_owner_settings(_settings(2, "proposals_only"), 1, ())

        # The setting is in the cover policy document, so its reference moved
        # and the admitted switch no longer has current authority.
        assert service.current_authority()[0] == (
            CoverPolicy(current_protection="proposals_only").reference
        )
        assert not authority.current(operation.plan.authority)
        target.seed(operation.plan)
        stale = application.apply(operation.plan.plan_id)
        assert (stale.state, stale.failure) == ("stale", "authority")
        assert target.read(operation.plan).value != operation.plan.desired_value
        # Prepared again under the new setting, the fault is only suggested.
        after = _reprepare(service, prepared)
        assert json.loads(after)["policy_reference"] == (
            CoverPolicy(current_protection="proposals_only").reference
        )
        assert (
            json.loads(after)["consideration_id"]
            != json.loads(before)["consideration_id"]
        )
        assert (_stage(after)["outcome"], _stage(after)["reason"]) == (
            "suggest",
            "below_floor",
        )
        # Nothing new is admitted, and the staled switch is not planned again.
        assert repository._connection.execute(
            "SELECT count(*) FROM " + ALL_COVER_SELECTIONS
        ).fetchone() == (1,)
        assert not authority.current(operation.plan.authority)
        assert repository.pending_field_effect_decision_documents(1) == ()
        # The unwritten switch is revoked, so the book page and Library no
        # longer show the suggested cover as chosen.
        assert _selections(repository) == []
        assert (
            repository.read_current_review_case(
                prepared.review_case_id, None
            ).current_cover_selection
            is None
        )


def test_a_current_covers_save_prepares_each_cover_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The save asks for a scan, and the scan compares the cover again (#1363)."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    scan_sql = (
        "SELECT state,requested_at FROM review_preparation_scans "
        "WHERE connection_name='primary' AND library_name='ebooks'"
    )
    with _prepared(tmp_path) as prepared:
        repository = prepared.repository
        before = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert before is not None
        assert (_stage(before)["outcome"], _stage(before)["reason"]) == (
            "replace",
            "below_floor",
        )
        assert repository._connection.execute(scan_sql).fetchall() == [
            ("completed", 10)
        ]
        review = _owner_settings_application(repository, _service(prepared))

        review.write_owner_settings(_settings(2, "proposals_only"), 1, ())

        # The save itself queued a scan of the library with a prepared cover.
        assert repository._connection.execute(scan_sql).fetchall() == [("queued", 20)]
        # Preparation as composition builds it under the saved settings.
        configured = _pipeline_configuration()
        assert configured.review is not None
        configuration = replace(
            configured,
            review=replace(
                configured.review, cover_current_protection="proposals_only"
            ),
        )
        recovery = composition.SQLiteProviderRecoveryStore.open(
            tmp_path / "provider-recovery-2.sqlite"
        )
        supervisor = composition.create_review_pipeline(
            configuration,
            tmp_path / "reports.sqlite",
            tmp_path / "catalogue.sqlite",
            tmp_path / "artifacts",
            _test_reviewer_access(repository),
            database_authority=repository.authority,
            provider_recovery=recovery,
        )
        reference = CoverPolicy(current_protection="proposals_only").reference
        try:
            assert supervisor._pipeline._cover_policy_reference == reference
            with patch.object(composition, "OpenRouterReviewer"):
                pipeline = _run_qualified_cover_pipeline(
                    repository,
                    tmp_path,
                    prepared.report,
                    prepared.proposal,
                    supervisor,
                    cover_policy_reference=reference,
                )
                for _ in range(64):
                    if not pipeline.run_next(1):
                        break
                else:
                    pytest.fail("cover pipeline did not reach a terminal state")
        finally:
            supervisor.stop()
            recovery.close()
        after = repository.current_cover_consideration_document(prepared.review_case_id)
        assert after is not None
        assert json.loads(after)["policy_reference"] == reference
        assert (_stage(after)["outcome"], _stage(after)["reason"]) == (
            "suggest",
            "below_floor",
        )
        # The same catalogue facts, so the work was not read again.
        assert repository._connection.execute(
            "SELECT stage,state,review_case_id FROM review_preparation_work"
        ).fetchall() == [("complete", "complete", prepared.review_case_id)]


def test_a_current_covers_save_during_the_first_preparation_requests_the_scan(
    tmp_path: Path,
) -> None:
    """A library whose first scan ended is scanned now, not after the poll (#1816).

    Another library's first scan is still queued, so the first preparation
    runs on; the poll would leave ebooks alone until it finishes.
    """
    with _prepared(tmp_path, first_boot=True) as prepared:
        repository = prepared.repository
        connection = repository._connection
        first_ebooks = pipeline_scan_id("primary", "ebooks", first_boot=True)
        assert connection.execute(
            "SELECT scan_id,state FROM review_preparation_scans"
        ).fetchall() == [(first_ebooks, "completed")]
        repository.request_review_scan(
            "primary", "fiction", "lib-2", "f" * 64, 15, first_boot=True
        )
        scans_sql = "SELECT * FROM review_preparation_scans ORDER BY scan_id"
        before = tuple(connection.execute(scans_sql))
        repository.request_review_scan("primary", "ebooks", "lib-1", "f" * 64, 16)
        assert tuple(connection.execute(scans_sql)) == before
        review = _owner_settings_application(repository, _service(prepared))

        review.write_owner_settings(_settings(2, "proposals_only"), 1, ())

        after = {row[0]: row for row in connection.execute(scans_sql)}
        ordinary = pipeline_scan_id("primary", "ebooks")
        assert set(after) == {row[0] for row in before} | {ordinary}
        assert all(after[row[0]] == row for row in before)
        assert connection.execute(
            "SELECT state,requested_at FROM review_preparation_scans WHERE scan_id=?",
            (ordinary,),
        ).fetchone() == ("queued", 20)


@pytest.mark.parametrize("kind", ("covers", "scan", "exhausted"))
def test_a_current_covers_save_during_a_scan_with_a_failed_book_scans_the_library_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The scan a Current covers save asked for runs although a book failed.

    A failed book no longer ends its scan with failures (#2198), so a scan
    asked for during the run, by a Current covers save or by a scan request,
    rediscovers the library within the run's three rediscoveries (#2062), and
    the rediscovery compares the cover again (#2078). A run past its three
    rediscoveries completes instead.
    """
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    scan_sql = (
        "SELECT state,rescan_requested,refresh_count FROM review_preparation_scans "
        "WHERE connection_name='primary' AND library_name='ebooks'"
    )
    with _prepared(tmp_path) as prepared:
        repository = prepared.repository
        connection = repository._connection
        before = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert before is not None
        assert json.loads(before)["policy_reference"] == CoverPolicy().reference
        assert _stage(before)["outcome"] == "replace"
        review = _owner_settings_application(repository, _service(prepared))
        repository.request_review_scan("primary", "ebooks", "lib-1", "f" * 64, 11)
        discovery = repository.claim_review_pipeline_action(12)
        assert discovery is not None and discovery.stage == "discovery"
        item_1 = CatalogueEntry(
            "primary",
            "ebooks",
            "lib-1",
            "item-1",
            1,
            "Synthetic cover",
            (),
            True,
            False,
            "singular-supported",
            prepared.report.file.identity,
            "/item-1.epub",
            "epub",
            "books",
        )
        item_2 = replace(
            item_1,
            item_id="item-2",
            file_identity="2" * 64,
            service_path="/item-2.epub",
            source_fingerprint=None,
        )
        repository.complete_review_discovery(
            discovery,
            2,
            prepared.report.file.content_digest,
            (item_1, item_2),
            13,
            cover_policy_reference=CoverPolicy().reference,
        )
        assert connection.execute(
            "SELECT item_id,stage,state FROM review_preparation_work ORDER BY item_id"
        ).fetchall() == [
            ("item-1", "complete", "complete"),
            ("item-2", "extraction", "queued"),
        ]

        if kind == "scan":
            repository.request_review_scan("primary", "ebooks", "lib-1", "f" * 64, 20)
        else:
            review.write_owner_settings(_settings(2, "proposals_only"), 1, ())

        assert connection.execute(scan_sql).fetchall() == [("processing", 1, 1)]
        if kind == "exhausted":
            connection.execute(
                "UPDATE review_preparation_scans SET refresh_count=3 "
                "WHERE library_name='ebooks'"
            )
        action = repository.claim_review_pipeline_action(21)
        assert action is not None and action.item_id == "item-2"
        repository.fail_review_pipeline_action(action, "failed", False, 22)
        if kind != "covers":
            # Settling claims nothing; the scan is queued again or completes.
            assert repository.claim_review_pipeline_action(23) is None
            assert connection.execute(scan_sql).fetchone()[0] == (
                "completed" if kind == "exhausted" else "queued"
            )
        else:
            configured = _pipeline_configuration()
            assert configured.review is not None
            protection = "proposals_only"
            configuration = replace(
                configured,
                review=replace(configured.review, cover_current_protection=protection),
            )
            reference = CoverPolicy(current_protection=protection).reference
            recovery = composition.SQLiteProviderRecoveryStore.open(
                tmp_path / "provider-recovery-2.sqlite"
            )
            supervisor = composition.create_review_pipeline(
                configuration,
                tmp_path / "reports.sqlite",
                tmp_path / "catalogue.sqlite",
                tmp_path / "artifacts",
                _test_reviewer_access(repository),
                database_authority=repository.authority,
                provider_recovery=recovery,
            )
            try:
                with patch.object(composition, "OpenRouterReviewer"):
                    pipeline = _run_qualified_cover_pipeline(
                        repository,
                        tmp_path,
                        prepared.report,
                        prepared.proposal,
                        supervisor,
                        cover_policy_reference=reference,
                        clock=lambda: 30,
                    )
                    # Settling the scan claims nothing.
                    assert not pipeline.run_next(1)
                    assert connection.execute(scan_sql).fetchone()[0] == "queued"
                    (progress,), _paused = repository.review_pipeline_status(
                        (("primary", "ebooks"),)
                    )
                    assert progress is not None and progress.state == "queued"
                    for _ in range(64):
                        if not pipeline.run_next(1):
                            break
                    else:
                        pytest.fail("cover pipeline did not reach a terminal state")
            finally:
                supervisor.stop()
                recovery.close()
            assert connection.execute(scan_sql).fetchall() == [("completed", 0, 2)]
            after = repository.current_cover_consideration_document(
                prepared.review_case_id
            )
            assert after is not None
            assert json.loads(after)["policy_reference"] == reference
            assert _stage(after)["outcome"] == "suggest"
        open_repository(
            tmp_path / "reports.sqlite", create=False, authority=repository.authority
        ).close()


def _started(
    state: str,
    application: GuardedFieldApplication,
    operation: FieldEffectOperation,
    target: FakeTargetService,
    repository: SQLiteMetadataReportRepository,
) -> None:
    """Leave the switch's write in ``state``."""
    plan_id = operation.plan.plan_id
    target.seed(operation.plan)
    if state == "verified":
        assert application.apply(plan_id).state == "verified"
    elif state == "may_have_landed":
        # The request reached Audiobookshelf and changed the cover, but no
        # answer came back (#1402).
        def lost_answer(_plan: object) -> None:
            raise RuntimeError("synthetic lost answer")

        target.after_apply = lost_answer
        retried = application.apply(plan_id)
        assert (retried.state, retried.failure) == ("retryable", "target_failure")
        assert target.read(operation.plan).value == operation.plan.desired_value
    else:
        repository.claim_field_effect(plan_id, "planned", "c" * 64, 11)
        if state == "reconciling":
            repository.transition_field_effect(plan_id, "claimed", "applying", 12)
            repository.schedule_field_effect_reconciliation(plan_id, "applying", 13)
    assert repository.get_field_effect(plan_id).state == (
        "retryable" if state == "may_have_landed" else state
    )


@pytest.mark.parametrize(
    "state", ("claimed", "reconciling", "may_have_landed", "verified")
)
def test_a_started_write_keeps_its_selection_after_a_current_covers_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    # The control for the revocation above: a switch whose write started may
    # have happened, so preparing the work again under a changed setting keeps
    # its selection.
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _prepared(tmp_path) as prepared:
        application, operation, target = _planned(prepared)
        service = _service(prepared)
        _started(state, application, operation, target, prepared.repository)
        (written,) = _selections(prepared.repository)
        service.update_policy(CoverPolicy(current_protection="proposals_only"))
        after = _reprepare(service, prepared)
        assert json.loads(after)["policy_reference"] == (
            CoverPolicy(current_protection="proposals_only").reference
        )
        assert _selections(prepared.repository) == [written]


def test_a_write_that_landed_is_verified_not_staled_by_a_current_covers_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The live policy moved after a write that may have landed. Its retry
    # reads Audiobookshelf before refusing for authority: the cover changed,
    # so the switch is recorded as verified and its original stays kept for
    # Put back, instead of being staled and released (#1363, #1402).
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _prepared(tmp_path) as prepared:
        repository = prepared.repository
        application, operation, target = _planned(prepared)
        service = _service(prepared)
        _started("may_have_landed", application, operation, target, repository)
        service.update_policy(CoverPolicy(current_protection="proposals_only"))
        authority = PersistedFieldEffectAuthority(repository)
        assert not authority.current(operation.plan.authority)
        assert application.apply(operation.plan.plan_id).state == "verified"
        assert repository._connection.execute(
            "SELECT count(*) FROM retained_cover_removals WHERE plan_id=?",
            (operation.plan.plan_id,),
        ).fetchone() == (0,)
        assert repository._connection.execute(
            "SELECT count(*) FROM retained_cover_listings WHERE plan_id=?",
            (operation.plan.plan_id,),
        ).fetchone() == (1,)
        # A retry that did not land is still refused for authority.
        assert len(_selections(repository)) == 1


@pytest.mark.parametrize(
    ("bound", "room", "admitted"),
    # At either bound the original could not be kept, so the switch is only a
    # suggestion; with room for one more original it is admitted (#1363 Q7).
    # The store is empty: an entries bound of 0 is full and 1 has room, and a
    # byte bound one byte short of the largest original is full.
    (
        ("entries", 0, False),
        ("entries", 1, True),
        ("bytes", -1, False),
        ("bytes", 0, True),
    ),
)
def test_the_retained_store_bound_decides_whether_a_switch_is_admitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bound: str,
    room: int,
    admitted: bool,
) -> None:
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    if bound == "entries":
        monkeypatch.setattr(retained_covers, "MAXIMUM_RETAINED_ENTRIES", room)
    else:
        monkeypatch.setattr(
            retained_covers,
            "MAXIMUM_RETAINED_BYTES",
            retained_covers.MAXIMUM_ORIGINAL_BYTES + room,
        )
    with _prepared(tmp_path) as prepared:
        repository = prepared.repository
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        # The report still says why; only the admission differs.
        assert (_stage(document)["outcome"], _stage(document)["reason"]) == (
            "replace",
            "below_floor",
        )
        selections = _selections(repository)
        assert [row["kind"] for row in selections] == (
            ["automatic"] if admitted else []
        )
        assert len(repository.pending_field_effect_decision_documents(1)) == int(
            admitted
        )
        assert repository._connection.execute(
            "SELECT count(*) FROM field_effects"
        ).fetchone() == (0,)


@pytest.mark.parametrize("current", ("confirmed", "unconfirmed"))
@pytest.mark.parametrize("condition", ("none", "owner", "hold", "fetching"))
def test_owner_choice_hold_and_fetching_keep_the_measured_switch_a_suggestion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, condition: str, current: str
) -> None:
    # First prepared with no record, so nothing is admitted; the record then
    # arrives and the work is prepared again under a changed policy. An
    # unconfirmed current cover is switched only under its own identity, and
    # never over an owner choice or hold either (#1362 A8).
    unconfirmed = current == "unconfirmed"
    record = (
        "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256"
        if unconfirmed
        else "MEASURED_REPLACEMENT_QUALIFICATION_SHA256"
    )
    monkeypatch.setattr(cover_qualification_policy, record, None)
    identity = (
        incumbent_identity("plausible_match")
        if unconfirmed
        else contextlib.nullcontext()
    )
    with identity, _prepared(tmp_path) as prepared:
        repository = prepared.repository
        first = repository.current_cover_consideration_document(prepared.review_case_id)
        assert first is not None
        assert _selections(repository) == []
        if condition in {"owner", "hold"}:
            case = ReviewCase.create_from_data(
                json.loads(repository.get_review_case(prepared.review_case_id))["case"]
            )
            proposal = next(
                row for row in case.proposals if row["destination"] == "cover"
            )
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
                    idempotency_key="synthetic-owner-keeps-cover-0001",
                    occurred_at=11,
                ),
                cover_consideration_id=json.loads(first)["consideration_id"],
                cover_confirmation={
                    "expected_selection_id": None,
                    "confirm_unverified_match": False,
                },
            )
        if condition == "hold":
            # A held field: the record holds an owner's cover that took it
            # over from Automatic (ADR-0108, S9), with no owner pointer left.
            connection = repository._connection
            (selection,) = connection.execute(
                "SELECT selection_id FROM owner_cover_selections"
            ).fetchone()
            mark_cover_taken_over(connection, selection)
            connection.execute("DELETE FROM owner_cover_pointers")
            connection.commit()
        monkeypatch.setattr(
            cover_qualification_policy,
            record,
            SYNTHETIC_UNCONFIRMED_RECORD if unconfirmed else SYNTHETIC_MEASURED_RECORD,
        )
        service = _service(prepared, fetching=condition == "fetching")
        service.update_policy(CoverPolicy(prefer_edition=True))
        after = _reprepare(service, prepared)

        assert (
            json.loads(after)["consideration_id"]
            != json.loads(first)["consideration_id"]
        )
        assert json.loads(json.loads(after)["policy_report_document"])[
            "actual_target_state"
        ] == ("unknown" if unconfirmed else "confirmed")
        selections = _selections(repository)
        kinds = [row["kind"] for row in selections]
        if condition == "none":
            assert kinds == ["automatic"]
            assert _stage(after)["outcome"] == "replace"
            assert CoverAutomaticDecision.from_json(
                selections[0]["decision_document"]
            ).qualification_identity == (
                cover_qualification_policy.UNCONFIRMED_REPLACEMENT_IDENTITY
                if unconfirmed
                else cover_qualification_policy.MEASURED_REPLACEMENT_IDENTITY
            )
        elif condition == "owner":
            assert kinds == ["owner"]
        else:
            assert kinds == []


def _support_export(repository: SQLiteMetadataReportRepository) -> str:
    """The support bundle as composition builds it over this store."""
    return (
        SupportBundle(
            (
                (
                    "operational_incidents",
                    lambda: support_preparation_incidents(
                        repository.operational_snapshot()
                    ),
                ),
                (
                    "browse_failures",
                    lambda: {
                        "exception_classes": (
                            repository.browse_unavailable_exception_classes()
                        )
                    },
                ),
            )
        )
        .export()
        .decode()
    )


# Bytes the decoder refuses: a PNG signature over nothing decodable (#1362).
_UNDECODABLE = b"\x89PNG\r\n\x1a\n" + b"Private undecodable cover bytes"


@pytest.mark.parametrize(
    ("case", "outcome", "reason"),
    (
        ("below_floor", "replace", "below_floor"),
        ("undecodable", "replace", "unreadable"),
        ("contradicted", "hold", "current_contradicted"),
    ),
    ids=("below_floor", "undecodable", "contradicted"),
)
def test_a_stage_outcome_and_a_store_full_suggestion_leak_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    case: str,
    outcome: str,
    reason: str,
) -> None:
    """No title, path, URL or cover bytes reach an event, diagnostic or bundle (A15).

    Neither do the bytes of an undecodable current cover or their digest, nor
    does a contradiction hold add anything but its closed reason (#1362 S18).
    """
    for record, value in (
        ("MEASURED_REPLACEMENT_QUALIFICATION_SHA256", SYNTHETIC_MEASURED_RECORD),
        ("UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256", SYNTHETIC_UNCONFIRMED_RECORD),
    ):
        monkeypatch.setattr(cover_qualification_policy, record, value)
    monkeypatch.setattr(retained_covers, "MAXIMUM_RETAINED_ENTRIES", 0)
    digest = hashlib.sha256(_UNDECODABLE).hexdigest()
    current: dict[str, Any] = (
        {
            "readable_current": False,
            "abs_state": CoverSourceState.DECODE_FAILED,
            "abs_digest": digest,
        }
        if case == "undecodable"
        else {}
    )
    identity = (
        incumbent_identity("conflict", ("edition_work_contradiction",))
        if case == "contradicted"
        else contextlib.nullcontext()
    )
    with identity, _prepared(tmp_path, **current) as prepared:
        repository = prepared.repository
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        assert (_stage(document)["outcome"], _stage(document)["reason"]) == (
            outcome,
            reason,
        )
        assert _selections(repository) == []
        # Control: the private values are in the store these surfaces read.
        assert "Synthetic title" in document
        diagnostics = [
            str(row[0])
            for row in repository._connection.execute(
                "SELECT coalesce(failure_code,'') FROM review_preparation_work"
            )
        ]
        bundle = _support_export(repository)
        images = [
            path.read_bytes()
            for path in (tmp_path / "artifacts").rglob("*")
            if path.is_file()
        ]
    written = capsys.readouterr()
    logged = "\n".join(record.getMessage() for record in caplog.records)
    surfaces = "\n".join((written.out, written.err, logged, bundle, *diagnostics))
    assert diagnostics == [""]
    for leaked in (
        "Synthetic title",
        str(tmp_path),
        "http://",
        "https://",
        digest,
        _UNDECODABLE.hex(),
        _UNDECODABLE.decode("latin-1"),
    ):
        assert leaked not in surfaces
    assert images
    for image in images:
        assert image[:16].hex() not in surfaces
        assert image[:16].decode("latin-1") not in surfaces


def _larger_copy_case(
    tmp_path: Path,
    duplicate_size: tuple[int, int],
    *,
    candidate_size: tuple[int, int] = (250, 375),
    shared_measures: CoverMeasures | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], str]:
    """The stage, the candidates and the selections over a 200x300 current cover.

    Beside it the EPUB shows the same picture from another original at
    ``duplicate_size``; the one reviewed alternative is under the floor too,
    so only a larger copy can cure the current cover.
    """
    with _prepared(
        tmp_path,
        duplicate_size=duplicate_size,
        candidate_size=candidate_size,
        shared_measures=shared_measures,
    ) as prepared:
        document = prepared.repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        duplicate = next(
            source
            for source in prepared.report.cover_sources
            if source.kind.value == "epub"
        )
        assert duplicate.artifact is not None
        return (
            _stage(document),
            json.loads(document)["candidates"],
            _selections(prepared.repository),
            duplicate.artifact.artifact_id,
        )


def test_a_larger_copy_of_the_current_picture_replaces_an_undersized_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Codex P2: the packet keeps one image per picture, so the 1200x1800 EPUB
    # copy of the 200x300 current cover was bound to it and never a candidate.
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    stage, candidates, selections, artifact_id = _larger_copy_case(
        tmp_path, (1200, 1800)
    )
    larger = [row for row in candidates if row["candidate_kind"] == "larger_copy"]
    assert [
        (row["artifact_id"], row["width"], row["height"], row["state"])
        for row in larger
    ] == [(artifact_id, 1200, 1800, "recommended")]
    assert larger[0]["selectable"] is True
    assert larger[0]["ordinal"] == len(candidates) - 1
    assert (stage["outcome"], stage["reason"], stage["choice"]) == (
        "replace",
        "below_floor",
        larger[0]["reference"],
    )
    assert [row["kind"] for row in selections] == ["automatic"]
    decision = CoverAutomaticDecision.from_json(selections[0]["decision_document"])
    assert decision.artifact_id == artifact_id


def test_without_the_larger_copy_the_undersized_cover_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Negative control: with no larger copy offered, the same case keeps the
    # undersized cover, as before the fix.
    from mechanical_librarian.application import cover_consideration, cover_policy

    monkeypatch.setattr(cover_policy, "larger_copy_source", lambda *_args: None)
    monkeypatch.setattr(cover_consideration, "larger_copy_source", lambda *_args: None)
    stage, candidates, selections, _artifact = _larger_copy_case(tmp_path, (1200, 1800))
    assert (stage["outcome"], stage["reason"], stage["choice"]) == (
        "keep",
        "below_floor",
        None,
    )
    assert all(row["candidate_kind"] != "larger_copy" for row in candidates)
    assert selections == []


@pytest.mark.parametrize("duplicate_size", ((200, 300), (150, 225)))
def test_a_copy_no_larger_than_the_current_cover_is_not_offered(
    tmp_path: Path, duplicate_size: tuple[int, int]
) -> None:
    stage, candidates, selections, _artifact = _larger_copy_case(
        tmp_path, duplicate_size
    )
    assert (stage["outcome"], stage["choice"]) == ("keep", None)
    assert all(row["candidate_kind"] != "larger_copy" for row in candidates)
    assert selections == []


@pytest.mark.parametrize(
    ("candidate_size", "larger_offered"),
    (((1200, 1800), False), ((1500, 2250), False), ((1000, 1500), True)),
)
def test_no_larger_copy_beside_a_reviewed_copy_at_least_as_large(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    candidate_size: tuple[int, int],
    larger_offered: bool,
) -> None:
    # Every image has the same measures, so the reviewed candidate is another
    # copy of the current cover's picture. At least as large as the EPUB copy,
    # it is the sharper copy itself and no larger copy is added; smaller, the
    # larger copy is still offered and is the sharper one.
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    stage, candidates, _selections, artifact_id = _larger_copy_case(
        tmp_path,
        (1200, 1800),
        candidate_size=candidate_size,
        shared_measures=CoverMeasures(
            "0" * 16, "0" * 16, (1,) * COLOUR_BINS, (0,) * LAYOUT_VALUES
        ),
    )
    larger = [row for row in candidates if row["candidate_kind"] == "larger_copy"]
    chosen = next(row for row in candidates if row["reference"] == stage["choice"])
    assert (stage["outcome"], stage["reason"]) == ("replace", "below_floor")
    assert stage["issues"] == ["below_floor", "sharper_copy"]
    assert (chosen["width"], chosen["height"]) == (
        (1200, 1800) if larger_offered else candidate_size
    )
    assert [row["artifact_id"] for row in larger] == (
        [artifact_id] if larger_offered else []
    )


def _larger_copy_artifact(prepared: _Prepared) -> str:
    duplicate = next(
        source
        for source in prepared.report.cover_sources
        if source.kind.value == "epub"
    )
    assert duplicate.artifact is not None
    return duplicate.artifact.artifact_id


def test_a_larger_copy_switch_is_planned_and_applied_to_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The larger copy goes past selection: under the test qualification record
    # its automatic decision plans and writes through the guarded path.
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with _prepared(
        tmp_path, duplicate_size=(1200, 1800), candidate_size=(250, 375)
    ) as prepared:
        application, operation, target = _planned(prepared)
        _service(prepared)
        artifact_id = _larger_copy_artifact(prepared)
        assert operation.plan.desired_value == artifact_id
        target.seed(operation.plan)
        assert application.apply(operation.plan.plan_id).state == "verified"
        assert target.read(operation.plan).value == artifact_id


def test_the_owner_can_choose_a_larger_copy_without_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With no qualification record nothing is automatic, and the larger copy
    # is the owner's choice like any other proposed cover.
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _prepared(
        tmp_path, duplicate_size=(1200, 1800), candidate_size=(250, 375)
    ) as prepared:
        repository = prepared.repository
        assert _selections(repository) == []
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        artifact_id = _larger_copy_artifact(prepared)
        (larger,) = [
            row
            for row in json.loads(document)["candidates"]
            if row["candidate_kind"] == "larger_copy"
        ]
        assert (larger["artifact_id"], larger["selectable"]) == (artifact_id, True)
        assert (_stage(document)["outcome"], _stage(document)["choice"]) == (
            "replace",
            larger["reference"],
        )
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
                outcome="accept",
                selected_value={"kind": "cover", "value": artifact_id},
                idempotency_key="synthetic-owner-takes-larger-copy-0001",
                occurred_at=11,
            ),
            cover_consideration_id=json.loads(document)["consideration_id"],
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": False,
            },
        )
        (selection,) = _selections(repository)
        assert selection["kind"] == "owner"
        assert selection["candidate_reference"] == larger["reference"]


def test_an_automatic_switch_over_a_404_cover_is_written_as_a_fill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A6 (#1362 S5): nothing is kept, no room is needed, and Switched says so.

    Audiobookshelf answered 404 for a declared cover, so the switch is
    admitted under the unconfirmed identity with a full retained store, writes
    over a known-empty pre-value and lists as a fill.
    """
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    monkeypatch.setattr(
        cover_qualification_policy,
        "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_UNCONFIRMED_RECORD,
    )
    monkeypatch.setattr(retained_covers, "MAXIMUM_RETAINED_ENTRIES", 0)
    with _prepared(
        tmp_path, readable_current=False, abs_state=CoverSourceState.ABSENT
    ) as prepared:
        repository = prepared.repository
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        assert (_stage(document)["outcome"], _stage(document)["reason"]) == (
            "replace",
            "unreadable",
        )
        (selection,) = _selections(repository)
        automatic = CoverAutomaticDecision.from_json(selection["decision_document"])
        assert automatic.qualification_identity == (
            cover_qualification_policy.UNCONFIRMED_REPLACEMENT_IDENTITY
        )
        # This process binds the live cover policy, as composition does.
        _service(prepared)
        application, operation, target = _planned(prepared, "unreadable")
        assert operation.plan.pre_value is None
        target.seed(operation.plan)
        verified = application.apply(operation.plan.plan_id)
        assert (verified.state, verified.failure) == ("verified", None)
        assert target.read(operation.plan).value == automatic.artifact_id
        assert repository._connection.execute(
            "SELECT count(*) FROM retained_cover_bindings"
        ).fetchone() == (0,)
        switched = cast(
            "dict[str, Any]", cover_page(repository, "switched", None, None)
        )
        (item,) = switched["items"]
        assert item["review_case_id"] == prepared.review_case_id
        assert item["switched"]["filled"] is True
        assert item["switched"]["reason"] == "unreadable"


def test_an_unconfirmed_switch_needs_its_own_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A10 (#1362 S9): the measured record never admits an unconfirmed switch."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    monkeypatch.setattr(
        cover_qualification_policy, "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _prepared(
        tmp_path,
        readable_current=False,
        abs_state=CoverSourceState.DECODE_FAILED,
        abs_digest=hashlib.sha256(_UNDECODABLE).hexdigest(),
    ) as prepared:
        document = prepared.repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        assert _stage(document)["outcome"] == "replace"
        assert _selections(prepared.repository) == []
        assert prepared.repository.pending_field_effect_decision_documents(1) == ()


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


_UNREAD_CURRENT = (
    pytest.param({"abs_state": CoverSourceState.TIMEOUT}, id="transient"),
    pytest.param({"abs_state": CoverSourceState.ABSENT}, id="404"),
    pytest.param(
        {
            "abs_state": CoverSourceState.DECODE_FAILED,
            "abs_digest": hashlib.sha256(_UNDECODABLE).hexdigest(),
        },
        id="decoder_refused",
    ),
)


@pytest.mark.parametrize("unread", _UNREAD_CURRENT)
def test_keeping_a_current_cover_that_could_not_be_read_is_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unread: dict[str, Any]
) -> None:
    """#1865 (a): the keep names no candidate and binds the comparison.

    Before, the keep of a current cover Mechanical Librarian could not read
    was refused as an invalid choice, though the page offered it.
    """
    for record in (
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256",
    ):
        monkeypatch.setattr(cover_qualification_policy, record, None)
    with _prepared(tmp_path, readable_current=False, **unread) as prepared:
        repository = prepared.repository
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        value = json.loads(document)
        assert value["incumbent"]["state"] == "unavailable"
        assert not any(row["incumbent"] for row in value["candidates"])
        _keep_current(prepared, document, "synthetic-owner-keeps-unread-0001")

        (selection,) = _selections(repository)
        assert selection["kind"] == "owner"
        assert {
            key: selection[key]
            for key in (
                "candidate_artifact_id",
                "candidate_kind",
                "rank_key",
                "observed_identity",
                "candidate_reference",
                "original_sha256",
                "preview_sha256",
                "retained_plan_id",
            )
        } == dict.fromkeys(
            (
                "candidate_artifact_id",
                "candidate_kind",
                "rank_key",
                "observed_identity",
                "candidate_reference",
                "original_sha256",
                "preview_sha256",
                "retained_plan_id",
            )
        )
        assert selection["consideration_id"] == value["consideration_id"]
        assert HumanDecision.from_json(selection["decision_document"]).outcome == (
            "keep_current"
        )
        assert repository._connection.execute(
            "SELECT kind FROM cover_consideration_events "
            "WHERE consideration_id=? AND kind IN "
            "('selected','kept_incumbent','no_action')",
            (value["consideration_id"],),
        ).fetchall() == [("kept_incumbent",)]
        kept = cast("dict[str, Any]", cover_page(repository, "kept", None, None))
        assert [item["review_case_id"] for item in kept["items"]] == [
            prepared.review_case_id
        ]
    # Reopening runs the startup validation over the new row form (S3).
    reopened = open_repository(tmp_path / "reports.sqlite")
    try:
        assert [row["kind"] for row in _selections(reopened)] == ["owner"]
    finally:
        reopened.close()


@pytest.mark.parametrize("kept", (True, False), ids=("kept", "control"))
def test_a_kept_unread_cover_is_never_switched_automatically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kept: bool
) -> None:
    """#1865 (a): the keep stops the switch a decoder refusal would admit.

    The control, with no keep, shows the unconfirmed record admits the switch
    when the work is prepared again (ADR-0094 S4).
    """
    for record in (
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256",
    ):
        monkeypatch.setattr(cover_qualification_policy, record, None)
    with _prepared(
        tmp_path,
        readable_current=False,
        abs_state=CoverSourceState.DECODE_FAILED,
        abs_digest=hashlib.sha256(_UNDECODABLE).hexdigest(),
    ) as prepared:
        repository = prepared.repository
        first = repository.current_cover_consideration_document(prepared.review_case_id)
        assert first is not None
        assert _selections(repository) == []
        if kept:
            _keep_current(prepared, first, "synthetic-owner-keeps-unread-0002")
        monkeypatch.setattr(
            cover_qualification_policy,
            "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256",
            SYNTHETIC_UNCONFIRMED_RECORD,
        )
        service = _service(prepared)
        service.update_policy(CoverPolicy(prefer_edition=True))
        after = _reprepare(service, prepared)

        assert (
            json.loads(after)["consideration_id"]
            != json.loads(first)["consideration_id"]
        )
        assert _stage(after)["outcome"] == "replace"
        kinds = [row["kind"] for row in _selections(repository)]
        assert kinds == (["owner"] if kept else ["automatic"])


def test_a_keep_naming_no_cover_is_refused_unless_the_current_cover_was_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1865 S2: the wider row form holds only over an unread current cover.

    A keep over an empty cover is refused when recorded; a stored keep that
    names no candidate over a comparison holding the current cover is refused
    at startup.
    """
    for record in (
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256",
    ):
        monkeypatch.setattr(cover_qualification_policy, record, None)
    empty = tmp_path / "empty"
    empty.mkdir()
    with _prepared(
        empty, readable_current=False, target_state=TargetFieldState.EMPTY
    ) as prepared:
        document = prepared.repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        assert json.loads(document)["incumbent"]["state"] == "absent"
        # The empty cover was filled automatically; the keep answers that.
        (filled,) = _selections(prepared.repository)
        assert filled["kind"] == "automatic"
        with pytest.raises(HumanDecisionError, match="^invalid_choice$"):
            _keep_current(
                prepared,
                document,
                "synthetic-owner-keeps-empty-0001",
                filled["selection_id"],
            )
        assert _selections(prepared.repository) == [filled]
    readable = tmp_path / "readable"
    readable.mkdir()
    with _prepared(readable) as prepared:
        document = prepared.repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        value = json.loads(document)
        assert value["incumbent"]["state"] == "available"
        _keep_current(prepared, document, "synthetic-owner-keeps-read-0001")
        (selection,) = _selections(prepared.repository)
        assert selection["candidate_reference"] is not None
    database = readable / "reports.sqlite"
    hostile = sqlite3.connect(database)
    # Lift the no-update trigger only for the tamper and put it back, so the
    # open reaches the document check rather than the missing trigger.
    (trigger_sql,) = hostile.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' "
        "AND name='owner_cover_selections_no_update'"
    ).fetchone()
    hostile.execute("DROP TRIGGER owner_cover_selections_no_update")
    for key in (
        "candidate_artifact_id",
        "rank_key",
        "observed_identity",
        "candidate_reference",
        "original_sha256",
        "preview_sha256",
    ):
        selection[key] = None
    hostile.execute(
        "UPDATE owner_cover_selections SET document=? WHERE selection_id=?",
        (_canonical_json(selection), selection["selection_id"]),
    )
    hostile.execute(trigger_sql)
    hostile.commit()
    hostile.close()
    with pytest.raises(
        MetadataReportError, match="^database is unavailable or incompatible$"
    ) as raised:
        open_repository(database)
    assert type(raised.value) is MetadataReportError


# An unwritten automatic fill is planned again on a new comparison (#2329): the
# same picture supersedes the earlier selection and withdraws its waiting write.
# A fill whose write has started is left as it is, and so is one admitted again
# on its own comparison.


def _empty_cover(root: Path) -> AbstractContextManager[_Prepared]:
    return _prepared(root, readable_current=False, target_state=TargetFieldState.EMPTY)


def _fill(
    repository: SQLiteMetadataReportRepository, review_case_id: str
) -> dict[str, Any]:
    """The work's one current selection, checked to be Automatic's pending
    fill on the case's current comparison, with the cover out of Attention."""
    document = repository.current_cover_consideration_document(review_case_id)
    assert document is not None
    assert _stage(document)["outcome"] == "fill"
    (selection,) = _selections(repository)
    assert selection["kind"] == "automatic"
    assert selection["consideration_id"] == json.loads(document)["consideration_id"]
    assert _pending(repository) == [selection["decision_id"]]
    assert "cover" not in {row["destination"] for row in _attention(repository)}
    return selection


def _replaced(before: dict[str, Any], after: dict[str, Any]) -> None:
    """The new comparison's fill is the same picture and supersedes the
    earlier selection, so the history reads as a replacement."""
    assert after["selection_id"] != before["selection_id"]
    assert after["candidate_artifact_id"] == before["candidate_artifact_id"]
    assert after["supersedes_selection_id"] == before["selection_id"]
    decision = CoverAutomaticDecision.from_json(after["decision_document"])
    assert decision.supersedes_decision_id == before["decision_id"]


def _reviewer_changed(prepared: _Prepared) -> str:
    """Save another cover reviewer model and compare the cover again on the
    same case, as the comparison a reviewer save queues does (#2291)."""
    review = _pipeline_configuration().review
    assert review is not None
    service = composition._compose_cover_considerations(
        prepared.repository,
        prepared.root / "artifacts",
        review,
        _test_reviewer_access(prepared.repository, _observer_result, "synthetic/other"),
    )
    return _reprepare(service, prepared)


def test_a_fill_is_planned_again_after_a_cover_reviewer_change(
    tmp_path: Path,
) -> None:
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        before = _fill(repository, prepared.review_case_id)
        after = _reviewer_changed(prepared)
        assert json.loads(after)["consideration_id"] != before["consideration_id"]
        _replaced(before, _fill(repository, prepared.review_case_id))


def _waiting(repository: SQLiteMetadataReportRepository) -> list[str]:
    """The decisions of the work's cover writes that still wait to run."""
    return [
        row[0]
        for row in repository._connection.execute(
            "SELECT decision_id FROM field_effects WHERE state IN "
            "('planned','claimed','applying','reconciling','retryable')"
        )
    ]


def test_a_fill_planned_again_withdraws_its_earlier_waiting_plan(
    tmp_path: Path,
) -> None:
    # The earlier fill's write is planned but has not run, so planning the
    # fill again withdraws that plan: one work never has two cover writes
    # waiting, and the earlier plan cannot write once its choice is gone.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        _, operation, _ = _planned(prepared, None)
        # The service sets the live cover policy the write is checked against.
        _service(prepared)
        (before,) = _selections(repository)
        plan_id = operation.plan.plan_id
        assert repository.get_field_effect(plan_id).state == "planned"
        authority = PersistedFieldEffectAuthority(repository)
        assert authority.current(operation.plan.authority)
        assert _waiting(repository) == [before["decision_id"]]

        _reviewer_changed(prepared)

        after = _fill(repository, prepared.review_case_id)
        _replaced(before, after)
        superseded = repository.get_field_effect(plan_id)
        assert (superseded.state, superseded.failure) == (
            "superseded",
            "authority_superseded",
        )
        assert not authority.current(operation.plan.authority)
        assert repository._connection.execute(
            "SELECT current FROM field_effect_authorities WHERE decision_id=?",
            (before["decision_id"],),
        ).fetchone() == (0,)
        assert _waiting(repository) == []
        # Planned in its turn, the new fill's write is the only one waiting.
        _, replanned, _ = _planned(prepared, None)
        assert replanned.plan.authority.decision_id == after["decision_id"]
        assert _waiting(repository) == [after["decision_id"]]


def test_a_fill_is_planned_again_once_a_lookup_has_finished(tmp_path: Path) -> None:
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        before = _fill(repository, prepared.review_case_id)
        # While a lookup for the report runs, the fill waits.
        _reprepare(_service(prepared, fetching=True), prepared)
        assert _pending(repository) == []
        _reprepare(_service(prepared), prepared)
        _replaced(before, _fill(repository, prepared.review_case_id))


def test_a_fill_is_planned_again_after_another_policy_setting_is_saved(
    tmp_path: Path,
) -> None:
    # The save retires the case, and its successor is compared again under
    # the same cover setting.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        before = _fill(repository, prepared.review_case_id)
        library = prepared.report.target.library
        active = MetadataPolicyProfile.from_data(
            json.loads(repository.active_metadata_policy())
        )
        saved = MetadataPolicyProfile.create(
            "ISBN ignored",
            dict(active.options),
            dict(active.destinations) | {"isbn_form": "ignore"},
        )
        resolved = resolve_policy(saved, library)
        repository.create_metadata_policy_draft(saved.canonical_json)
        repository.activate_metadata_policy(
            saved.policy_id,
            active.policy_id,
            ((library, resolved.resolved_id, resolved.canonical_json),),
            50,
            expected_active_generation=2,
        )
        proposal = current_proposal(repository, prepared.report)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        assert case_id != prepared.review_case_id

        later = replace(prepared, review_case_id=case_id, proposal=proposal)
        _reprepare(_service(later), later)

        _replaced(before, _fill(repository, case_id))


def test_a_fill_is_planned_again_after_book_matching_is_widened(
    tmp_path: Path,
) -> None:
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        before = _fill(repository, prepared.review_case_id)
        service = _service(prepared)
        with service.policy_update(CoverPolicy(), WorkIdentityLevel.TITLE_AND_CREATOR):
            pass
        _reprepare(service, prepared)
        _replaced(before, _fill(repository, prepared.review_case_id))


def _later_reading(report: MetadataReport, number: int) -> MetadataReport:
    """A later reading of the same work, whose file changed, that still offers
    the same pictures."""
    return MetadataReport.create(
        target=report.target,
        file=replace(
            report.file,
            content_digest=hashlib.sha256(f"reading {number}".encode()).hexdigest(),
        ),
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
    )


def test_a_fill_is_planned_again_at_each_later_reading(tmp_path: Path) -> None:
    # On a new case only the candidate's opaque reference differs in its
    # rank, so before #2329 the fill returned only when that reference
    # sorted first. The reference is a digest, so the work is read until
    # both orders have come up.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        before = _fill(repository, prepared.review_case_id)
        previous = prepared.report
        orders: set[bool] = set()
        for number in range(12):
            report = _later_reading(prepared.report, number)
            later, _ = _read_again(prepared.root, repository, report, previous)
            previous = report
            assert later.review_case_id != prepared.review_case_id
            after = _fill(repository, later.review_case_id)
            _replaced(before, after)
            assert after["rank_key"][:6] == before["rank_key"][:6]
            orders.add(after["rank_key"][6] < before["rank_key"][6])
            before = after
            if len(orders) == 2:
                break
        assert orders == {True, False}


@pytest.mark.parametrize("state", ("applying", "may_have_landed"))
def test_a_fill_whose_write_started_is_left_as_it_is(
    tmp_path: Path, state: str
) -> None:
    # The control: a write that started may have happened, so the new
    # comparison does not decide again and the selection stays.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        application, operation, target = _planned(prepared, None)
        # The service sets the live cover policy the write is checked against.
        _service(prepared)
        plan_id = operation.plan.plan_id
        if state == "applying":
            target.seed(operation.plan)
            repository.claim_field_effect(plan_id, "planned", "c" * 64, 11)
            repository.transition_field_effect(plan_id, "claimed", "applying", 12)
            assert repository.get_field_effect(plan_id).state == "applying"
        else:
            # A retry whose request may have reached Audiobookshelf.
            _started(state, application, operation, target, repository)
            assert repository._connection.execute(
                "SELECT count(*) FROM field_effect_events "
                "WHERE plan_id=? AND kind='applying'",
                (plan_id,),
            ).fetchone() == (1,)
        (written,) = _selections(repository)
        started = repository.get_field_effect(plan_id)
        after = _reviewer_changed(prepared)
        assert json.loads(after)["consideration_id"] != written["consideration_id"]
        assert _selections(repository) == [written]
        assert repository._connection.execute(
            "SELECT count(*) FROM automatic_cover_selections"
        ).fetchone() == (1,)
        assert repository.get_field_effect(plan_id) == started


@pytest.mark.parametrize("landed", (True, False))
def test_a_sent_fill_that_lost_its_connection_is_read_back_first(
    tmp_path: Path, landed: bool
) -> None:
    # The request may have reached Audiobookshelf before the connection was
    # lost. The new comparison chooses again, the earlier write is read back
    # and never sent again, and the new one waits for that read.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        application, operation, target = _planned(prepared, None)
        _service(prepared)
        plan = operation.plan
        _started("may_have_landed", application, operation, target, repository)
        if not landed:
            target.seed(plan)
        target.after_apply = None
        waiting = repository.get_field_effect(plan.plan_id)
        repository.transition_field_effect(
            plan.plan_id, "retryable", "stale", waiting.updated_at + 1, "connection"
        )
        (before,) = _selections(repository)

        _reviewer_changed(prepared)

        after = _fill(repository, prepared.review_case_id)
        _replaced(before, after)
        kept = repository.get_field_effect(plan.plan_id)
        assert (kept.state, kept.failure) == ("reconciling", "restart_readback")
        lineage = (plan.connection, plan.library, plan.work_id, "cover")
        assert repository.field_effect_readback_pending(*lineage)

        settled = application.reconcile(plan.plan_id)

        assert (settled.state, settled.failure) == (
            ("verified", None) if landed else ("stale", "not_applied")
        )
        # Sent once, before the connection was lost, and never again.
        assert repository._connection.execute(
            "SELECT count(*) FROM field_effect_events "
            "WHERE plan_id=? AND kind='applying'",
            (plan.plan_id,),
        ).fetchone() == (1,)
        assert not repository.field_effect_readback_pending(*lineage)
        if not landed:
            # Nothing was written, so the new choice's write goes ahead.
            again, replanned, empty = _planned(prepared, None)
            empty.seed(replanned.plan)
            assert replanned.plan.authority.decision_id == after["decision_id"]
            assert again.apply(replanned.plan.plan_id).state == "verified"


def test_a_better_cover_reads_back_a_sent_fill_before_it_replaces_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A strictly better cover replaces a choice whatever its write is doing,
    # so a retry that may already have been sent is read back, not closed.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        application, operation, target = _planned(prepared, None)
        _service(prepared)
        _started("may_have_landed", application, operation, target, repository)
        (before,) = _selections(repository)
        monkeypatch.setattr(
            cover_considerations, "strictly_better_cover_rank", lambda *_: True
        )

        _reviewer_changed(prepared)

        _replaced(before, _fill(repository, prepared.review_case_id))
        kept = repository.get_field_effect(operation.plan.plan_id)
        assert (kept.state, kept.failure) == ("reconciling", "restart_readback")


def test_a_fill_admitted_again_on_its_own_comparison_is_kept(tmp_path: Path) -> None:
    # The comparison the fill was chosen on is admitted again later, as a
    # recording that finds it stored does: it still decides by the strictly
    # better rank, so the same picture keeps the selection it has.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        before = _fill(repository, prepared.review_case_id)
        document = repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        value = json.loads(document)
        repository.record_cover_consideration(
            document,
            review_case_id=prepared.review_case_id,
            report_id=value["report_id"],
            replay_digest=value["replay_digest"],
            supersedes_id=value["supersedes_id"],
            occurred_at=CoverAutomaticDecision.from_json(
                before["decision_document"]
            ).occurred_at
            + 3600,
        )
        assert _fill(repository, prepared.review_case_id) == before
