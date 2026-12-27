from __future__ import annotations

import hashlib
import inspect
import json
import os
import tempfile
from collections import Counter
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple, cast
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    FakeBackupReadiness,
    FakeCapabilityObserver,
    FakeConsentCurrentness,
    FakeDependencyCurrentness,
    FakeForwardReevaluation,
    FakePreclaimHook,
    FakeTargetService,
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import (
    PersistedEffectConsent,
    PersistedEffectDependencies,
)
from mechanical_librarian.adapters.persistence import schema as persistence_schema
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    MetadataReportError,
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.cover_retention import retention_required
from mechanical_librarian.application.field_effects import (
    GuardedApplicationError,
    GuardedFieldApplication,
)
from mechanical_librarian.application.review_covers import history_choice_preview
from mechanical_librarian.application.review_web import (
    InspectCurrentReviewCase,
    ReviewWebError,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    MEASURED_REPLACEMENT_IDENTITY,
    UNCONFIRMED_REPLACEMENT_IDENTITY,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectError,
    FieldEffectOperation,
    field_value_version,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_producers import adapter_cover_value
from tests.support.cover_selections import ALL_COVER_POINTERS, ALL_COVER_SELECTIONS
from tests.support.field_effects import CAPABILITY, Clock
from tests.support.ledger_copies import assert_ledger_copies
from tests.support.ledger_partition import reopen_without_derived_rows
from tests.support.pending_case_reads import assert_case_reads_partition
from tests.unit.test_cover_packets import _preview, _report, _source
from tests.unit.test_shadow_outcome_persistence import (
    _measured_record,
    _pipeline_configuration,
    _qualified_cover_report,
    _run_qualified_cover_pipeline,
    _test_reviewer_access,
)


@pytest.mark.parametrize(
    "scenario",
    ("known_empty", "upgrade", "downgrade", "unconfirmed", "unconfirmed_no_record"),
)
def test_real_automatic_cover_admission_controls_guarded_fake_service_effect(
    scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An empty cover is filled; an undersized one is replaced by the measured
    # rules, whose record a synthetic digest stands in for; a cover with no
    # fault is kept (#1363). A cover the decoder refused is not confirmed, so
    # its switch is admitted only under the unconfirmed identity's own record,
    # and without one it stays a suggestion (#1362 A10).
    _measured_record(monkeypatch)
    from tests.support.audiobook_covers import SYNTHETIC_UNCONFIRMED_RECORD

    monkeypatch.setattr(
        cover_qualification_policy,
        "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256",
        None if scenario == "unconfirmed_no_record" else SYNTHETIC_UNCONFIRMED_RECORD,
    )
    unconfirmed = scenario.startswith("unconfirmed")
    option = "fixed_source_order"
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        database = root / "reports.sqlite"
        repository = open_repository(database)
        if scenario == "known_empty":
            preview = _preview(3)
            candidate = _source(3, preview, embedded=True)
            timeout = replace(
                _source(103, preview),
                state=CoverSourceState.TIMEOUT,
                artifact=None,
                timeout_scope="attempted",
            )
            base = _report((candidate, timeout))
            report = MetadataReport.create(
                target=TargetFacts("primary", "ebooks", "item-1", base.target.fields),
                file=base.file,
                local_claims=base.local_claims,
                local_reasons=base.local_reasons,
                providers=base.providers,
                cover_sources=base.cover_sources,
            )
            artifacts = CoverArtifactStore(root / "artifacts")
            assert candidate.artifact is not None
            artifacts.stage(candidate.artifact, b"original-3", preview)
        else:
            report, _ = _qualified_cover_report(
                root,
                incumbent_size=(3000, 4500) if scenario == "downgrade" else (200, 300),
                candidate_size=(300, 450) if scenario == "downgrade" else (3000, 4500),
                candidate_designation=(
                    CoverDesignation.WORK
                    if scenario == "downgrade"
                    else CoverDesignation.EXACT_EDITION
                ),
                typed_timeout=True,
                readable_current=not unconfirmed,
                abs_state=CoverSourceState.DECODE_FAILED if unconfirmed else None,
                abs_digest=hashlib.sha256(b"incumbent-original").hexdigest()
                if unconfirmed
                else None,
            )

        options = dict(DEFAULT_OPTIONS)
        options["cover_order"] = option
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
        with patch.object(composition, "OpenRouterReviewer") as dispatch:
            pipeline = _run_qualified_cover_pipeline(
                repository, root, report, proposal, supervisor
            )
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("cover pipeline did not reach a terminal state")
        dispatch.assert_not_called()

        terminal = repository._connection.execute(
            "SELECT stage,state,report_id,proposal_set_id,review_case_id,failure_code "
            "FROM review_preparation_work WHERE item_id='item-1'"
        ).fetchone()
        assert terminal is not None
        assert terminal[:4] == (
            "complete",
            "complete",
            report.report_id,
            proposal.proposal_set_id,
        )
        assert terminal[4] is not None
        assert terminal[5] is None

        selection_rows = repository._connection.execute(
            "SELECT selection.document FROM " + ALL_COVER_POINTERS + " current "
            "JOIN " + ALL_COVER_SELECTIONS + " selection "
            "ON selection.selection_id=current.selection_id"
        ).fetchall()
        if scenario in {"downgrade", "unconfirmed_no_record"}:
            assert selection_rows == []
            assert repository.pending_field_effect_decision_documents(1) == ()
            assert repository._connection.execute(
                "SELECT count(*) FROM field_effects"
            ).fetchone() == (0,)
            supervisor.stop()
            repository.close()
            return

        assert len(selection_rows) == 1
        automatic = CoverAutomaticDecision.from_json(
            json.loads(selection_rows[0][0])["decision_document"]
        )
        measured = scenario in {"upgrade", "unconfirmed"}
        identity = (
            UNCONFIRMED_REPLACEMENT_IDENTITY
            if unconfirmed
            else MEASURED_REPLACEMENT_IDENTITY
            if measured
            else None
        )
        assert automatic.policy_option == (
            option if identity is None else identity.split(":", 1)[1]
        )
        assert automatic.qualification_identity == identity
        assert automatic.reason == (
            "unreadable" if unconfirmed else "below_floor" if measured else None
        )
        assert (
            json.loads(automatic.to_json())["schema_version"]
            == COVER_AUTOMATIC_DECISION_SCHEMA
        )
        assert CoverAutomaticDecision.from_json(automatic.to_json()) == automatic
        other = CoverAutomaticDecision.create(
            **(
                automatic._core()
                | {
                    "rank_key": automatic.rank_key,
                    "citation_ids": automatic.citation_ids,
                }
                # The other kind of automatic cover authority, over the same
                # comparison, binds nothing.
                | (
                    {
                        "policy_option": "fixed_source_order",
                        "qualification_identity": None,
                        "reason": None,
                    }
                    if measured
                    else {
                        "policy_option": "fixed_source_order:measured_replacement",
                        "qualification_identity": MEASURED_REPLACEMENT_IDENTITY,
                        "reason": "below_floor",
                    }
                )
            ),
            occurred_at=automatic.occurred_at,
        )
        assert (other.decision_id, other.idempotency_digest, other.rule_id) != (
            automatic.decision_id,
            automatic.idempotency_digest,
            automatic.rule_id,
        )
        from mechanical_librarian.adapters.persistence.field_effect_validation import (
            _cover_automatic_decision_value,
        )

        consideration = repository.current_cover_consideration_document(
            automatic.review_case_id
        )
        assert consideration is not None
        case_document = repository._connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?",
            (automatic.review_case_id,),
        ).fetchone()[0]
        with pytest.raises(FieldEffectError, match="authority_binding"):
            _cover_automatic_decision_value(
                repository._connection,
                other,
                ReviewCase.from_json(case_document),
                report,
                proposal,
                consideration,
            )
        if measured:
            # Each replacement identity binds only its own actual target
            # state: the measured one a confirmed cover, the unconfirmed one
            # any other (#1362 S9).
            swapped = (
                MEASURED_REPLACEMENT_IDENTITY
                if unconfirmed
                else UNCONFIRMED_REPLACEMENT_IDENTITY
            )
            reverse = CoverAutomaticDecision.create(
                **(
                    automatic._core()
                    | {
                        "rank_key": automatic.rank_key,
                        "citation_ids": automatic.citation_ids,
                        "policy_option": swapped.split(":", 1)[1],
                        "qualification_identity": swapped,
                    }
                ),
                occurred_at=automatic.occurred_at,
            )
            with pytest.raises(FieldEffectError, match="authority_binding"):
                _cover_automatic_decision_value(
                    repository._connection,
                    reverse,
                    ReviewCase.from_json(case_document),
                    report,
                    proposal,
                    consideration,
                )
        # The pipeline wrote under the default Current covers; this process
        # binds the same live cover policy, as composition does (#1363).
        repository.bind_current_cover_policy(CoverPolicy().reference)
        authority = PersistedFieldEffectAuthority(repository)
        snapshot = authority.resolve(automatic)
        repository.grant_field_effect_consents(
            snapshot.connection,
            (snapshot.library,),
            (snapshot.destination,),
            10,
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
            PrivateCoverRecoveryStore(
                root / "recovery", lambda _plan: b"incumbent-original"
            ),
            FakeForwardReevaluation(),
            Clock(),
            FakePreclaimHook(),
            FakePreclaimHook(),
            FakePreclaimHook(),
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

        def closed_reason() -> str:
            detail = InspectCurrentReviewCase(repository).run(automatic.review_case_id)
            cover = next(
                field for field in detail["fields"] if field["destination"] == "cover"
            )
            assert cover["classification"] == "automatic_recorded"
            assert cover["editable"] is False
            return cover["classification_reason"]

        # Nothing is in flight: with no comparison ready the cover waits for
        # one, and once written it was checked (#2611).
        assert closed_reason() == (
            "Automatic decided this field. You can change it once a cover "
            "comparison is ready."
        )
        target.seed(operation.plan)
        verified = application.apply(operation.plan.plan_id)
        assert verified.state == "verified"
        assert closed_reason() == (
            "Automatic\u2019s change was written and checked. It cannot be changed "
            "here."
        )
        assert target.read(operation.plan).value == automatic.artifact_id
        assert repository.field_effect_activity_page(
            search=None,
            event_type="metadata",
            occurred_after=0,
            page=1,
            page_size=25,
        )["events"]
        # Current selected-value authority does not rewrite retained selection
        # history or the verified effect through the same automatic decision.
        from mechanical_librarian.adapters.persistence import activity_facts
        from mechanical_librarian.adapters.persistence.activity_facts import (
            ActivityFactStore,
        )
        from mechanical_librarian.application.continuous_field_effects import (
            ContinuousGuardedApplication,
        )

        # Counted projections are a change's; an unchanged read's sweep
        # renders stored facts again by design (ADR-0117).
        monkeypatch.setattr(activity_facts, "_RERENDER_FACTS", 0)
        facts = ActivityFactStore(database.with_name("activity-facts.sqlite"))
        reader = open_repository(database, create=False, authority=repository.authority)
        reader.configure_activity_page_reader(facts)
        reader.initialize_activity_facts()
        try:
            actual, canonical = (
                ContinuousGuardedApplication(
                    source,
                    {},
                    {},
                    PersistedFieldEffectAuthority(source),
                    ((report.target.connection, report.target.library),),
                    lambda: 2000,
                    lambda *_: None,
                    activity_only=True,
                )
                for source in (reader, repository)
            )
            before = actual.activity(range_days=90)
            assert before == canonical.activity(range_days=90)
            assert any(event["state"] == "verified" for event in before["events"])
            pointer = repository._connection.execute(
                "SELECT * FROM current_cover_considerations WHERE review_case_id=?",
                (automatic.review_case_id,),
            ).fetchone()
            assert pointer is not None
            for change, parameters, restore, restore_parameters in (
                (
                    "DELETE FROM current_cover_considerations WHERE review_case_id=?",
                    (automatic.review_case_id,),
                    "INSERT INTO current_cover_considerations VALUES ("
                    + ",".join("?" for _ in pointer)
                    + ")",
                    pointer,
                ),
                (
                    "UPDATE metadata_policy_resolutions SET generation=generation+1 "
                    "WHERE library_name=?",
                    (report.target.library,),
                    "UPDATE metadata_policy_resolutions SET generation=generation-1 "
                    "WHERE library_name=?",
                    (report.target.library,),
                ),
            ):
                with patch.object(
                    reader._field_effect_activity,
                    "_project_activity_facts",
                    wraps=reader._field_effect_activity._project_activity_facts,
                ) as project:
                    repository._connection.execute(change, parameters)
                    repository._connection.commit()
                    after = actual.activity(range_days=90)
                    assert after == canonical.activity(range_days=90)
                    project.assert_called_once()
                    assert project.call_args.args[0] == {
                        ("automatic_decision", automatic.decision_id)
                    }
                    assert [
                        event
                        for event in before["events"]
                        if event["event_id"] != automatic.decision_id
                    ] == [
                        event
                        for event in after["events"]
                        if event["event_id"] != automatic.decision_id
                    ]
                repository._connection.execute(restore, restore_parameters)
                repository._connection.commit()
                assert actual.activity(range_days=90) == before
            with patch.object(
                reader._field_effect_activity,
                "_project_activity_facts",
                wraps=reader._field_effect_activity._project_activity_facts,
            ) as project:
                with repository._connection:
                    repository._cover_considerations._record_cover_consideration_event(
                        automatic.consideration_id,
                        automatic.review_case_id,
                        "owner_retry_prepared",
                        15,
                    )
                added = repository._connection.execute(
                    "SELECT event_id FROM cover_consideration_events "
                    "WHERE consideration_id=? AND kind='owner_retry_prepared'",
                    (automatic.consideration_id,),
                ).fetchone()[0]
                refreshed = actual.activity(range_days=90)
                assert refreshed == canonical.activity(range_days=90)
                project.assert_called_once()
                assert project.call_args.args[0] == {("cover_safeguard", added)}
                with repository._connection:
                    repository._cover_considerations._record_cover_consideration_event(
                        automatic.consideration_id,
                        automatic.review_case_id,
                        "owner_retry_prepared",
                        15,
                    )
                assert actual.activity(range_days=90) == refreshed
                project.assert_called_once()
        finally:
            reader.close()
        # Activity takes a cover case's proposal set from the case, and only for
        # that case's exact bytes (#1231).
        proposal_set_id, proposal_document = repository._connection.execute(
            "SELECT proposal.proposal_set_id,proposal.document FROM review_cases "
            "review JOIN proposal_sets proposal USING(proposal_set_id) "
            "WHERE review.review_case_id=?",
            (automatic.review_case_id,),
        ).fetchone()
        parse = ProposalSet.from_json
        parsed: Counter[str] = Counter()

        def counted(value: str) -> ProposalSet:
            parsed[value] += 1
            return parse(value)

        for document in (proposal_document + " ", proposal_document):
            repository._connection.execute("DROP TRIGGER proposal_sets_no_update")
            repository._connection.execute(
                "UPDATE proposal_sets SET document=? WHERE proposal_set_id=?",
                (document, proposal_set_id),
            )
            repository._connection.execute(persistence_schema._PROPOSAL_NO_UPDATE_SQL)
            repository._connection.commit()
            parsed.clear()
            fresh = open_repository(
                database, create=False, authority=repository.authority
            )
            try:
                fresh.configure_activity_page_reader(
                    ActivityFactStore(database.with_name("fresh-facts.sqlite"))
                )
                with patch.object(ProposalSet, "from_json", counted):
                    try:
                        result: object = fresh.field_effect_activity_page(
                            search=None,
                            event_type="all",
                            occurred_after=0,
                            page=1,
                            page_size=25,
                        )
                    except Exception as error:  # noqa: BLE001
                        result = error
            finally:
                fresh.close()
            if document == proposal_document:
                assert type(result) is dict and result["events"]
                assert parsed[document] == 1
            else:
                assert type(result) is FieldEffectError
                assert result.code == "persistence"
                assert parsed[document]
        digest = repository._connection.execute(
            "SELECT document_digest FROM cover_considerations WHERE consideration_id=?",
            (automatic.consideration_id,),
        ).fetchone()[0]
        repository._connection.execute("DROP TRIGGER cover_considerations_no_update")
        repository._connection.execute(
            "UPDATE cover_considerations SET document_digest=? WHERE consideration_id=?",
            ("0" * 64, automatic.consideration_id),
        )
        with pytest.raises(FieldEffectError, match="^authority_binding$"):
            repository.field_effect_authority_source(automatic)
        assert not repository.field_effect_dependencies_current(
            snapshot.dependency_digests
        )
        repository._connection.execute(
            "UPDATE cover_considerations SET document_digest=? WHERE consideration_id=?",
            (digest, automatic.consideration_id),
        )
        repository._connection.execute(
            persistence_schema._COVER_CONSIDERATION_NO_UPDATE_SQL
        )
        repository._connection.commit()
        supervisor.stop()
        repository.close()
        reopened = open_repository(database)
        try:
            retained = reopened._connection.execute(
                "SELECT document FROM " + ALL_COVER_SELECTIONS + " WHERE decision_id=?",
                (automatic.decision_id,),
            ).fetchone()[0]
            assert (
                CoverAutomaticDecision.from_json(
                    json.loads(retained)["decision_document"]
                ).policy_option
                == automatic.policy_option
            )
            assert reopened.get_field_effect(operation.plan.plan_id).state == "verified"
            events = reopened.field_effect_activity_page(
                search=None, event_type="all", occurred_after=0, page=1, page_size=25
            )["events"]
            assert any(
                event.get("record", {}).get("policy_option") == automatic.policy_option
                for event in events
            )
            # Its write's copy is the title Activity shows for it (ADR-0108).
            assert (
                assert_ledger_copies(reopened)["activity_field_effect_automatic_cover"]
                > 0
            )
            assert reopen_without_derived_rows(reopened, root / "regenerated")[
                "field_effects.display_title"
            ]
        finally:
            reopened.close()


@pytest.mark.parametrize("waiting", [False, True])
def test_an_automatic_cover_selection_writes_only_in_the_automatic_posture(
    waiting: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaving Automatic leaves the selection unwritten until Automatic (#1568).

    A store whose only automatic record is the cover still reactivates the
    unchanged policy on leaving, and Automatic waits for it (#1574).

    A selection waiting for its connection is not closed by a reactivation of
    the unchanged policy: its case is due back, and only a field automatic
    decision belongs to the earlier generation for good (#1599).
    """
    # The undersized cover is the measured rules' replacement (#1363).
    _measured_record(monkeypatch)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        database = root / "reports.sqlite"
        repository = open_repository(database)
        report, _ = _qualified_cover_report(
            root,
            incumbent_size=(200, 300),
            candidate_size=(3000, 4500),
            candidate_designation=CoverDesignation.EXACT_EDITION,
            typed_timeout=True,
        )
        options = dict(DEFAULT_OPTIONS)
        options["cover_order"] = "fixed_source_order"
        destinations = {
            category: "unsupported" if category == "explicit" else "ask"
            for category in OPTION_CATALOGUE
        }
        destinations["cover_order"] = "automatic"
        profile = MetadataPolicyProfile.create(
            "Covers only automatic", options, destinations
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
        supervisor = composition.create_review_pipeline(
            _pipeline_configuration(),
            database,
            root / "catalogue.sqlite",
            root / "artifacts",
            _test_reviewer_access(repository),
            database_authority=repository.authority,
            provider_recovery=composition.SQLiteProviderRecoveryStore.open(
                root / "provider-recovery.sqlite"
            ),
        )
        try:
            with patch.object(composition, "OpenRouterReviewer"):
                pipeline = _run_qualified_cover_pipeline(
                    repository, root, report, proposal, supervisor
                )
                for _ in range(64):
                    if not pipeline.run_next(1):
                        break
                else:
                    pytest.fail("cover pipeline did not reach a terminal state")
            # Confirming Automatic requeues the prepared work (#1573), so the
            # posture changes follow the scan the pipeline requested on its
            # own clock.
            (later,) = repository._connection.execute(
                "SELECT max(requested_at) FROM review_preparation_scans"
            ).fetchone()
            ((document,),) = repository._connection.execute(
                "SELECT json_extract(selection.document,'$.decision_document') "
                "FROM " + ALL_COVER_POINTERS + " current "
                "JOIN " + ALL_COVER_SELECTIONS + " selection "
                "ON selection.selection_id=current.selection_id "
                "WHERE selection.kind='automatic'"
            ).fetchall()
            automatic = CoverAutomaticDecision.from_json(document)

            def pending() -> tuple[str, ...]:
                return repository.pending_field_effect_decision_documents(100)

            def counted() -> list[str]:
                return [
                    str(row["origin"])
                    for row in repository.pending_field_effect_decision_counts()
                ]

            assert (pending(), counted()) == ((automatic.to_json(),), ["automatic"])
            # The reconcile touches the scans the pipeline requested on its own
            # fixed clock, so Preview is entered at that clock (#1574).
            now = later

            def policy_state() -> tuple[str, int]:
                return repository._connection.execute(
                    "SELECT active_policy_id,generation FROM metadata_policy_state"
                ).fetchone()

            def current_cases() -> int:
                return repository._connection.execute(
                    "SELECT count(*) FROM current_review_case_lineages "
                    "WHERE review_case_id IS NOT NULL"
                ).fetchone()[0]

            def leave_automatic() -> None:
                before = policy_state()
                assert repository.enter_shadow_preview(now, ("ebooks",)) == "preview"
                # A store whose only automatic records are covers reactivates
                # the unchanged policy like any other automatic store (#1574).
                assert policy_state() == (before[0], before[1] + 1)
                assert current_cases() == 0
                transition = repository.metadata_policy_transition()
                assert transition is not None
                assert (
                    transition.from_policy_id,
                    transition.to_policy_id,
                    transition.generation,
                ) == (before[0], before[0], before[1] + 1)
                assert transition.state != "completed"
                with pytest.raises(MetadataReportError):
                    repository.activate_qualified_automatic(now)
                with patch.object(composition, "OpenRouterReviewer"):
                    for _ in range(64):
                        if not pipeline.run_next(1):
                            break
                    else:
                        pytest.fail("re-preparation did not reach a terminal state")
                # The same case returns: the episode continues (#1568).
                assert repository._connection.execute(
                    "SELECT review_case_id FROM current_review_case_lineages"
                ).fetchall() == [(automatic.review_case_id,)]
                transition = repository.metadata_policy_transition()
                assert transition is not None
                assert (transition.state, transition.completed, transition.total) == (
                    "completed",
                    1,
                    1,
                )

            leave_automatic()
            assert repository.current_cover_consideration_document(
                automatic.review_case_id
            )
            # Posture alone keeps the selection, keyed by work, unwritten.
            assert (pending(), counted()) == ((), [])
            repository.activate_qualified_automatic(now)
            assert (pending(), counted()) == ((automatic.to_json(),), ["automatic"])
            # The case read finds the cover through its work's pointer, which
            # the selection's writer keys by the case's own item (#2115): a
            # pointer on another item than its case's lineage is not found.
            assert_case_reads_partition(repository)
            repository._connection.execute("SAVEPOINT elsewhere")
            repository._connection.execute(
                "UPDATE current_review_case_lineages SET item_id='another-item'"
            )
            with pytest.raises(AssertionError):
                assert_case_reads_partition(repository)
            repository._connection.execute("ROLLBACK TO elsewhere")
            repository._connection.execute("RELEASE elsewhere")
            assert_case_reads_partition(repository)

            # The pipeline wrote under the default Current covers; this process
            # binds the same live cover policy, as composition does (#1363).
            repository.bind_current_cover_policy(CoverPolicy().reference)
            authority = PersistedFieldEffectAuthority(repository)
            snapshot = authority.resolve(automatic)
            repository.grant_field_effect_consents(
                snapshot.connection,
                (snapshot.library,),
                (snapshot.destination,),
                later + 6,
            )
            target = FakeTargetService()
            capabilities = FakeCapabilityObserver(CAPABILITY)
            preclaim = FakePreclaimHook()
            recovery = PrivateCoverRecoveryStore(
                root / "recovery", lambda _plan: b"incumbent-original"
            )
            application = GuardedFieldApplication(
                repository,
                target,
                FakeBackupReadiness(),
                capabilities,
                authority,
                FakeDependencyCurrentness(),
                PersistedEffectConsent(repository),
                recovery,
                FakeForwardReevaluation(),
                Clock(),
                preclaim,
                FakePreclaimHook(),
                FakePreclaimHook(),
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
            assert authority.current(operation.plan.authority)
            if waiting:
                plan_id = operation.plan.plan_id
                target.seed(operation.plan)
                preclaim.callback = lambda _plan: setattr(
                    capabilities, "category", "connection_unavailable"
                )
                stale = application.apply(plan_id)
                assert (stale.state, stale.failure) == ("stale", "connection")
                state = repository._connection.execute(
                    "SELECT active_policy_id,generation FROM metadata_policy_state"
                ).fetchone()
                repository.activate_metadata_policy(
                    state[0],
                    state[0],
                    (
                        (
                            report.target.library,
                            resolved.resolved_id,
                            resolved.canonical_json,
                        ),
                    ),
                    later + 7,
                    expected_active_generation=state[1],
                    reconcile_current=True,
                )
                assert repository._connection.execute(
                    "SELECT count(*) FROM current_review_case_lineages "
                    "WHERE review_case_id IS NOT NULL"
                ).fetchone() == (0,)
                left = repository.get_field_effect(plan_id)
                assert (left.state, left.failure) == ("stale", "connection")
                assert recovery.exists(plan_id)
                assert repository._connection.execute(
                    "SELECT count(*) FROM field_effect_cleanups"
                ).fetchone() == (0,)
                return
            leave_automatic()
            assert not authority.current(operation.plan.authority)
            # Outside Automatic the planned cover waits: it is not selected,
            # and applying it directly defers without consuming it.
            target.seed(operation.plan)

            def ready() -> int:
                counts = cast(
                    "dict[str, int]",
                    repository.field_effect_activity_summary()["counts"],
                )
                return counts.get("planned", 0)

            assert ready() == 0
            assert repository.next_field_effect_plan_id(None) is None
            with pytest.raises(GuardedApplicationError, match="deferred"):
                application.apply(operation.plan.plan_id)
            assert (
                repository.get_field_effect(operation.plan.plan_id).state == "planned"
            )
            repository.activate_qualified_automatic(now)
            assert authority.current(operation.plan.authority)
            assert ready() == 1
            # Paused, it waits the same way, so it holds no other write back.
            repository.pause_automatic_safety(True, now)
            assert (ready(), repository.next_field_effect_plan_id(None)) == (0, None)
            with pytest.raises(GuardedApplicationError, match="deferred"):
                application.apply(operation.plan.plan_id)
            repository.pause_automatic_safety(False, now)
            assert repository.next_field_effect_plan_id(None) == (
                operation.plan.plan_id,
                operation.plan.library,
            )
            assert application.apply(operation.plan.plan_id).state == "verified"
            assert target.read(operation.plan).value == automatic.artifact_id
        finally:
            supervisor.stop()
            repository.close()


class _SelectedCover(NamedTuple):
    """A real current consideration, its selected candidate and the owner
    decision choosing it, over a fresh store; nothing is recorded yet."""

    sources: tuple[CoverSource, CoverSource]
    report: MetadataReport
    repository: SQLiteMetadataReportRepository
    artifacts: CoverArtifactStore
    case: ReviewCase
    proposal: dict[str, object]
    policy: CoverPolicy
    consideration_now: list[int]
    consideration_service: CoverConsiderationService
    consideration: dict[str, object]
    selected: Any
    selected_value: dict[str, Any]
    decision: HumanDecision
    review_case_id: str


def _selected_cover(
    root: Path, *, current_404: bool = False, current_refused: str | None = None
) -> _SelectedCover:
    """With ``current_404`` Audiobookshelf answers 404 for the declared cover;
    with ``current_refused`` the decoder refused the bytes it served, whose
    digest that is."""
    incumbent_preview = _preview(1)
    alternative_preview = _preview(2)
    sources = (
        _source(1, incumbent_preview, incumbent=True),
        _source(2, alternative_preview, embedded=True),
    )
    base = _report(
        (
            CoverSource(
                sources[0].source_id, CoverSourceKind.ABS, CoverSourceState.ABSENT
            ),
            sources[1],
        )
        if current_404
        else (
            CoverSource(
                sources[0].source_id,
                CoverSourceKind.ABS,
                CoverSourceState.DECODE_FAILED,
                original_digest=current_refused,
            ),
            sources[1],
        )
        if current_refused is not None
        else sources
    )
    fields = tuple(
        TargetField(
            field.destination,
            TargetFieldState.VALUE,
            adapter_cover_value(),
        )
        if field.destination is TargetDestination.COVER
        else field
        for field in base.target.fields
    )
    report = MetadataReport.create(
        target=TargetFacts(
            base.target.connection,
            base.target.library,
            base.target.item,
            fields,
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        cover_sources=base.cover_sources,
    )

    repository = open_repository(root / "application.sqlite3")
    artifacts = CoverArtifactStore(root / "artifacts")
    for index, (source, preview) in enumerate(
        zip(
            sources,
            (incumbent_preview, alternative_preview),
            strict=True,
        ),
        1,
    ):
        assert source.artifact is not None
        artifacts.stage(source.artifact, f"original-{index}".encode(), preview)

    repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    repository.publish_proposal(proposal_set)
    review_case_id = json.loads(repository.admit_review_case(proposal_set))[
        "review_case_id"
    ]
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(review_case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "cover"
    )
    policy = CoverPolicy()
    repository.bind_current_cover_policy(policy.reference)
    consideration_now = [100]
    consideration_service = CoverConsiderationService(
        repository,
        read_preview=lambda artifact_id, _variant: artifacts.read_preview_digest(
            next(
                source.artifact.preview_digest
                for source in sources
                if source.artifact is not None
                and source.artifact.artifact_id == artifact_id
            )
        ),
        read_preview_digest=artifacts.read_preview_digest,
        require_artifact=artifacts.require_artifact,
        clock=lambda: consideration_now[0],
        policy=policy,
    )
    repository.bind_current_cover_replay(consideration_service.replay_reference)
    repository.bind_owner_cover_validation(consideration_service.require_owner_cover)

    repository.bind_cover_consideration_currentness(lambda *_: False)
    consideration = consideration_service.ensure(
        review_case_id, report.to_json(), proposal
    )
    selected = next(
        candidate
        for candidate in consideration["candidates"]
        if not candidate["incumbent"] and candidate["selectable"]
    )
    selected_value = {
        "kind": "cover",
        "value": selected["artifact_id"],
    }
    decision = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination="cover",
        actor="owner",
        outcome="accept",
        selected_value=selected_value,
        idempotency_key="cover-activation-0001",
        occurred_at=101,
    )
    return _SelectedCover(
        sources,
        report,
        repository,
        artifacts,
        case,
        proposal,
        policy,
        consideration_now,
        consideration_service,
        consideration,
        selected,
        selected_value,
        decision,
        review_case_id,
    )


def test_selected_original_reaches_verified_guarded_fake_service_application() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        (
            sources,
            report,
            repository,
            artifacts,
            case,
            proposal,
            policy,
            consideration_now,
            consideration_service,
            consideration,
            selected,
            selected_value,
            decision,
            review_case_id,
        ) = _selected_cover(root)
        repository._connection.execute(
            "CREATE TEMP TRIGGER synthetic_cover_outcome_failure "
            "BEFORE INSERT ON cover_consideration_events "
            "WHEN NEW.kind='selected' "
            "BEGIN SELECT RAISE(ABORT,'synthetic'); END"
        )
        with pytest.raises(MetadataReportError):
            repository.record_human_decision(
                decision,
                cover_consideration_id=str(consideration["consideration_id"]),
                cover_confirmation={
                    "expected_selection_id": None,
                    "confirm_unverified_match": False,
                },
            )
        assert repository._connection.execute(
            "SELECT count(*) FROM human_decisions"
        ).fetchone() == (0,)
        repository._connection.execute("DROP TRIGGER synthetic_cover_outcome_failure")
        repository.record_human_decision(
            decision,
            cover_consideration_id=str(consideration["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": False,
            },
        )

        authority = PersistedFieldEffectAuthority(repository)
        changed_profile = CoverConsiderationService(
            repository,
            read_preview=lambda artifact_id, _variant: artifacts.read_preview_digest(
                next(
                    source.artifact.preview_digest
                    for source in sources
                    if source.artifact is not None
                    and source.artifact.artifact_id == artifact_id
                )
            ),
            read_preview_digest=artifacts.read_preview_digest,
            require_artifact=artifacts.require_artifact,
            clock=lambda: consideration_now[0],
            policy=policy,
            reviewer_profile=b"changed-profile",
        )
        repository.bind_current_cover_replay(changed_profile.replay_reference)
        with pytest.raises(FieldEffectError, match="authority_binding"):
            authority.resolve(decision)
        repository.bind_current_cover_replay(consideration_service.replay_reference)
        repository.bind_owner_cover_validation(
            consideration_service.require_owner_cover
        )
        repository.bind_cover_consideration_currentness(lambda *_: False)
        snapshot = authority.resolve(decision)
        # The target value is the adapter's path digest; the choice binds the
        # current cover's bytes (#1853).
        incumbent = sources[0].artifact
        assert incumbent is not None
        assert snapshot.pre_value == "cover_" + incumbent.original_digest
        dependencies = PersistedEffectDependencies(repository)
        consent = FakeConsentCurrentness(
            repository.field_effect_consent_envelope_identity
        )
        consent.allow(
            connection=snapshot.connection,
            library=snapshot.library,
            destination=snapshot.destination,
        )
        target = FakeTargetService()
        application = GuardedFieldApplication(
            repository,
            target,
            FakeBackupReadiness(),
            FakeCapabilityObserver(CAPABILITY),
            authority,
            dependencies,
            consent,
            PrivateCoverRecoveryStore(
                root / "recovery", lambda _plan: b"incumbent-original"
            ),
            FakeForwardReevaluation(),
            Clock(),
            FakePreclaimHook(),
            FakePreclaimHook(),
            FakePreclaimHook(),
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
        stale = repository.transition_field_effect(
            operation.plan.plan_id,
            "planned",
            "stale",
            102,
            "authority",
        )
        assert "stale" == stale.state
        assert repository.current_cover_consideration_document(review_case_id) is None
        stale_detail = InspectCurrentReviewCase(repository, consideration_service).run(
            review_case_id
        )
        stale_cover = next(
            field for field in stale_detail["fields"] if field["destination"] == "cover"
        )
        assert stale_cover["human_decision"] is None
        assert stale_cover["cover_consideration"] is None
        # The current cover is still the readable one, so it is kept without
        # asking. It stays choosable: with no current comparison, the work's
        # page offers to prepare one (#1310).
        assert not stale_cover["needs_attention"]
        assert stale_cover["classification"] == "owner_choosable"
        assert stale_cover["classification_reason"] == (
            "Your current cover is kept, so there is nothing to decide. You "
            "can still choose another cover."
        )

        consideration_now[0] = 103
        successor = consideration_service.ensure(
            review_case_id, report.to_json(), proposal
        )
        assert consideration["consideration_id"] == successor["supersedes_id"]
        replacement = HumanDecision.create(
            case,
            proposal_id=proposal["proposal_id"],
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome="accept",
            selected_value=selected_value,
            idempotency_key="cover-activation-0002",
            occurred_at=104,
        )
        repository.record_human_decision(
            replacement,
            cover_consideration_id=str(successor["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": repository._connection.execute(
                    "SELECT selection_id FROM " + ALL_COVER_POINTERS
                ).fetchone()[0],
                "confirm_unverified_match": False,
            },
        )
        snapshot = authority.resolve(replacement)
        operation = application.plan(
            replacement,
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

        verified = application.apply(operation.plan.plan_id)

        assert "verified" == verified.state
        assert selected["artifact_id"] == target.read(operation.plan).value
        events = consideration_service.history(review_case_id)
        assert Counter(
            {"selected": 3, "automatic_prepared": 2, "superseded": 1, "stale": 1}
        ) == Counter(event["kind"] for event in events)
        # The first choice was never written, so the successor comparison on
        # the same case carries it (#2289) before the owner chooses again.
        (carried,) = (
            event
            for event in events
            if event["kind"] == "selected"
            and event["decision_id"]
            not in {decision.decision_id, replacement.decision_id}
        )
        assert carried["consideration_id"] == successor["consideration_id"]
        carried_document = repository._connection.execute(
            "SELECT document FROM human_decisions WHERE decision_id=?",
            (carried["decision_id"],),
        ).fetchone()[0]
        assert (
            HumanDecision.from_json(carried_document).carried_from
            == decision.decision_id
        )
        occurred_at = [cast(int, event["occurred_at"]) for event in events]
        assert sorted(occurred_at, reverse=True) == occurred_at
        history = InspectCurrentReviewCase(repository, consideration_service).history(
            review_case_id
        )
        selected_history = next(
            item
            for item in history["items"]
            if item["kind"] == "selected" and not item["consideration"]["current"]
        )
        assert not selected_history["consideration"]["current"]
        assert selected_value == selected_history["decision"]["selected_value"]
        # The chosen cover's picture, named by this entry's own ids (#2276).
        assert selected_history["picture_url"] == (
            "/api/v1/covers/history-choice?case="
            + review_case_id
            + "&consideration="
            + selected_history["consideration_id"]
            + "&decision="
            + selected_history["decision_id"]
        )
        assert all(
            item["picture_url"] is None
            for item in history["items"]
            if "consideration" in item and item["kind"] not in {"selected"}
        )
        # The route's binder serves exactly the ids History names a picture
        # by. The stale write's event names the same comparison and decision
        # as that decision's chosen entry, so those ids are served (#2276).
        named = {
            (item["consideration_id"], item["decision_id"])
            for item in history["items"]
            if item.get("picture_url") is not None
        }
        for item in history["items"]:
            if "consideration" not in item or item["decision_id"] is None:
                continue
            ids = (item["consideration_id"], item["decision_id"])
            if ids not in named:
                with pytest.raises(ReviewWebError) as refused:
                    history_choice_preview(repository, review_case_id, *ids)
                assert refused.value.code == "missing"
                continue
            digest = history_choice_preview(repository, review_case_id, *ids)
            assert digest == selected["preview_sha256"]
            assert consideration_service.retained_preview(digest)
        assert {"stale", "selected"} <= {
            item["kind"] for item in history["items"] if item.get("decision_id")
        }
        assert {
            "actor",
            "application",
            "application_reason",
            "decision_id",
            "destination",
            "occurred_at",
            "outcome",
            "proposal_id",
            "review_case_id",
            "selected_value",
            "target_fingerprint",
        } == set(selected_history["decision"])
        assert (
            successor["candidates"] == selected_history["consideration"]["candidates"]
        )
        assert successor["policy"] == selected_history["consideration"]["policy"]
        assert repository.field_effect_dependencies_current(snapshot.dependency_digests)
        digest = repository._connection.execute(
            "SELECT document_digest FROM cover_considerations WHERE consideration_id=?",
            (successor["consideration_id"],),
        ).fetchone()[0]
        repository._connection.execute("DROP TRIGGER cover_considerations_no_update")
        repository._connection.execute(
            "UPDATE cover_considerations SET document_digest=? WHERE consideration_id=?",
            ("0" * 64, successor["consideration_id"]),
        )
        with pytest.raises(FieldEffectError, match="^authority_binding$"):
            repository.field_effect_authority_source(replacement)
        assert not repository.field_effect_dependencies_current(
            snapshot.dependency_digests
        )
        repository._connection.execute(
            "UPDATE cover_considerations SET document_digest=? WHERE consideration_id=?",
            (digest, successor["consideration_id"]),
        )
        repository._connection.execute(
            persistence_schema._COVER_CONSIDERATION_NO_UPDATE_SQL
        )
        repository._connection.commit()
        # The owner's cover choice and its write carry what Activity and
        # history show for them now (ADR-0108).
        checked = assert_ledger_copies(repository)
        assert checked["activity_field_effect_human"] > 0
        assert checked["activity_human_decision"] > 0
        assert checked["taste_owner_selection"] > 0
        assert reopen_without_derived_rows(repository, root / "regenerated")[
            "owner_cover_selections"
        ]
        repository.close()


def test_a_choice_over_a_cover_audiobookshelf_cannot_find_is_a_fill(
    tmp_path: Path,
) -> None:
    # A declared cover Audiobookshelf answers 404 for has nothing to replace
    # or keep: the write is bound as empty, as the target read sees it.
    os.chmod(tmp_path, 0o700)
    selected = _selected_cover(tmp_path, current_404=True)
    repository = selected.repository
    try:
        repository.record_human_decision(
            selected.decision,
            cover_consideration_id=str(selected.consideration["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": False,
            },
        )
        authority = PersistedFieldEffectAuthority(repository)
        snapshot = authority.resolve(selected.decision)
        assert (snapshot.pre_value, snapshot.target_version) == (
            None,
            field_value_version("cover", None),
        )
        consent = FakeConsentCurrentness(
            repository.field_effect_consent_envelope_identity
        )
        consent.allow(
            connection=snapshot.connection,
            library=snapshot.library,
            destination=snapshot.destination,
        )
        application = GuardedFieldApplication(
            repository,
            FakeTargetService(),
            FakeBackupReadiness(),
            FakeCapabilityObserver(CAPABILITY),
            authority,
            PersistedEffectDependencies(repository),
            consent,
            PrivateCoverRecoveryStore(tmp_path / "recovery", lambda _plan: None),
            FakeForwardReevaluation(),
            Clock(),
            FakePreclaimHook(),
            FakePreclaimHook(),
            FakePreclaimHook(),
        )
        operation = application.plan(
            selected.decision,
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
        assert operation.plan.pre_value is None
        assert not retention_required(operation.plan)
        assert repository._connection.execute(
            "SELECT count(*) FROM retained_cover_bindings"
        ).fetchone() == (0,)
    finally:
        repository.close()


def test_a_choice_over_a_cover_the_decoder_refused_binds_its_bytes(
    tmp_path: Path,
) -> None:
    # An owner choice over a current cover the decoder refused goes through
    # the persisted authority to a plan bound to the refused bytes' digest,
    # which is what the write keeps for Put back (#1362, PR 1 review finding 4).
    os.chmod(tmp_path, 0o700)
    refused = "7" * 64
    selected = _selected_cover(tmp_path, current_refused=refused)
    repository = selected.repository
    try:
        assert selected.consideration["incumbent"]["state"] == "unavailable"
        repository.record_human_decision(
            selected.decision,
            cover_consideration_id=str(selected.consideration["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": False,
            },
        )
        authority = PersistedFieldEffectAuthority(repository)
        snapshot = authority.resolve(selected.decision)
        assert (snapshot.pre_value, snapshot.target_version) == (
            "cover_" + refused,
            field_value_version("cover", "cover_" + refused),
        )
        consent = FakeConsentCurrentness(
            repository.field_effect_consent_envelope_identity
        )
        consent.allow(
            connection=snapshot.connection,
            library=snapshot.library,
            destination=snapshot.destination,
        )
        application = GuardedFieldApplication(
            repository,
            FakeTargetService(),
            FakeBackupReadiness(),
            FakeCapabilityObserver(CAPABILITY),
            authority,
            PersistedEffectDependencies(repository),
            consent,
            PrivateCoverRecoveryStore(tmp_path / "recovery", lambda _plan: None),
            FakeForwardReevaluation(),
            Clock(),
            FakePreclaimHook(),
            FakePreclaimHook(),
            FakePreclaimHook(),
        )
        operation = application.plan(
            selected.decision,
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
        assert operation.plan.pre_value == "cover_" + refused
        assert operation.plan.desired_value == selected.selected_value["value"]
    finally:
        repository.close()


def test_a_lost_connection_keeps_the_selected_cover_consideration() -> None:
    """A cover waiting for its connection keeps the owner's selection; only
    the stale that ends it retires the selection (#1415)."""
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
        consent = FakeConsentCurrentness(
            repository.field_effect_consent_envelope_identity
        )
        consent.allow(
            connection=snapshot.connection,
            library=snapshot.library,
            destination=snapshot.destination,
        )
        application = GuardedFieldApplication(
            repository,
            FakeTargetService(),
            FakeBackupReadiness(),
            FakeCapabilityObserver(CAPABILITY),
            authority,
            PersistedEffectDependencies(repository),
            consent,
            PrivateCoverRecoveryStore(
                root / "recovery", lambda _plan: b"incumbent-original"
            ),
            FakeForwardReevaluation(),
            Clock(),
            FakePreclaimHook(),
            FakePreclaimHook(),
            FakePreclaimHook(),
        )

        def plan() -> FieldEffectOperation:
            operation = application.plan(
                setup.decision,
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
            return operation

        plan_id = plan().plan.plan_id
        current = repository.current_cover_consideration_document(setup.review_case_id)
        assert current is not None
        repository.transition_field_effect(
            plan_id, "planned", "stale", 102, "connection"
        )
        assert (
            repository.current_cover_consideration_document(setup.review_case_id)
            == current
        )
        assert plan().state == "planned"
        repository.transition_field_effect(
            plan_id, "planned", "stale", 103, "connection_exhausted"
        )
        assert (
            repository.current_cover_consideration_document(setup.review_case_id)
            is None
        )
        assert [
            event["kind"]
            for event in setup.consideration_service.history(setup.review_case_id)
        ].count("stale") == 1
        repository.close()


def test_artifact_recovery_borrower_shares_admission_without_holding_it_for_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from mechanical_librarian.application.operation_admission import OperationAdmission
    from mechanical_librarian.application.review_pipeline_stages import (
        ReviewPipelineStages,
    )

    admission = OperationAdmission()
    repository = open_repository(
        tmp_path / "reports.sqlite", cross_thread=True, admission=admission
    )
    _qualified_cover_report(tmp_path)
    recovery = composition.SQLiteProviderRecoveryStore.open(
        tmp_path / "recovery.sqlite"
    )
    stages: list[ReviewPipelineStages] = []
    make_pipeline = ReviewPipelineStages.pipeline

    def capture(self, *args, **kwargs):
        stages.append(self)
        return make_pipeline(self, *args, **kwargs)

    monkeypatch.setattr(ReviewPipelineStages, "pipeline", capture)
    supervisor = composition.create_review_pipeline(
        _pipeline_configuration(),
        tmp_path / "reports.sqlite",
        tmp_path / "catalogue.sqlite",
        tmp_path / "artifacts",
        _test_reviewer_access(repository),
        database_authority=repository.authority,
        provider_recovery=recovery,
        admission=admission,
    )
    entered_files = threading.Event()
    release_files = threading.Event()
    failures: list[BaseException] = []
    borrowers = []
    open_real = composition.open_repository
    recover_real = CoverArtifactStore.recover_unreferenced

    def open_borrower(*args, **kwargs):
        borrower = open_real(*args, **kwargs)
        borrowers.append(borrower)
        return borrower

    def recover_files(self, referenced):
        assert not admission.held
        entered_files.set()
        assert release_files.wait(5)
        return recover_real(self, referenced)

    def run() -> None:
        try:
            with admission.classify("background"):
                stages[0]._recover_artifacts()
        except BaseException as error:
            failures.append(error)

    monkeypatch.setattr(composition, "open_repository", open_borrower)
    monkeypatch.setattr(CoverArtifactStore, "recover_unreferenced", recover_files)
    thread = threading.Thread(target=run)
    try:
        admission.acquire()
        try:
            thread.start()
            with admission._condition:
                assert admission._condition.wait_for(
                    lambda: bool(admission._waiting), 5
                )
                assert admission._waiting[0].work_class == "background"
            assert not entered_files.is_set()
        finally:
            admission.release()
        assert entered_files.wait(5)
        assert borrowers and all(
            item.operation_admission is admission for item in borrowers
        )
        admission.acquire()
        admission.release()
    finally:
        release_files.set()
        thread.join(5)
        assert not thread.is_alive()
        supervisor.stop()
        repository.close()
    assert failures == []


def test_cover_decision_v4_binds_option_and_reason_and_rejects_tampering():
    from mechanical_librarian.domain.automatic_decision import AutomaticDecisionError
    from mechanical_librarian.domain.cover_automatic_decision import (
        parse_automatic_authority,
    )

    fixture = json.loads(
        (Path(__file__).parents[1] / "fixtures/cover-authority-v2.json").read_text()
    )
    prior = fixture["decisions"][0]
    with pytest.raises(AutomaticDecisionError):
        parse_automatic_authority(prior)
    raw = json.loads(prior)
    arguments = {
        name: raw.get(name)
        for name in inspect.signature(CoverAutomaticDecision.create).parameters
    }
    arguments.update(
        rank_key=tuple(raw["rank_key"]),
        citation_ids=tuple(raw["citation_ids"]),
        policy_option="fixed_source_order",
    )
    current = CoverAutomaticDecision.create(**arguments)
    assert "qualification_manifest_sha256" not in arguments
    from mechanical_librarian.domain.cover_qualification_policy import (
        COVER_ELECTION_QUALIFICATION_MANIFEST_SHA256,
    )

    assert (
        current.qualification_manifest_sha256
        == COVER_ELECTION_QUALIFICATION_MANIFEST_SHA256
    )
    assert parse_automatic_authority(current.to_json()) == current
    # Only the exact document it wrote decodes: another origin or an added
    # key is refused even when the rest is canonical.
    for tampered in (
        current.to_json().replace(
            '"origin":"automatic_cover_policy"', '"origin":"automatic_policy"'
        ),
        json.dumps(
            {**json.loads(current.to_json()), "extra": 1},
            sort_keys=True,
            separators=(",", ":"),
        ),
    ):
        with pytest.raises(AutomaticDecisionError):
            parse_automatic_authority(tampered)
    # The ADR-0073 replacement option is retired (#1363 Q11).
    for bad in (
        None,
        "unknown",
        "replace_if_strictly_better",
        "replace_if_strictly_better:audiobook_cover_fill",
    ):
        with pytest.raises(AutomaticDecisionError):
            CoverAutomaticDecision.create(**(arguments | {"policy_option": bad}))
    # Only a measured replacement records a reason, and a fill never does.
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(**(arguments | {"reason": "below_floor"}))
    altered = json.loads(current.to_json())
    altered["reason"] = "below_floor"
    with pytest.raises(AutomaticDecisionError):
        parse_automatic_authority(
            json.dumps(altered, sort_keys=True, separators=(",", ":"))
        )
    for bad in (None, "unknown", "replace_if_strictly_better"):
        altered = json.loads(current.to_json())
        altered["policy_option"] = bad
        with pytest.raises(AutomaticDecisionError):
            parse_automatic_authority(
                json.dumps(altered, sort_keys=True, separators=(",", ":"))
            )
    altered.pop("policy_option")
    with pytest.raises(AutomaticDecisionError):
        parse_automatic_authority(
            json.dumps(altered, sort_keys=True, separators=(",", ":"))
        )
    from mechanical_librarian.domain.audiobook_decision_qualification import (
        F46_IDENTITIES_BY_DESTINATION,
    )

    identity = next(iter(F46_IDENTITIES_BY_DESTINATION["cover"]))
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(
            **(arguments | {"qualification_identity": identity})
        )


def test_an_audiobook_cover_fill_decodes_only_while_its_record_is_current(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mechanical_librarian.domain import audiobook_decision_qualification
    from mechanical_librarian.domain.automatic_decision import AutomaticDecisionError
    from mechanical_librarian.domain.cover_automatic_decision import (
        parse_automatic_authority,
    )

    identity = audiobook_decision_qualification.F46_COVER_FILL_IDENTITY
    raw = json.loads(
        json.loads(
            (Path(__file__).parents[1] / "fixtures/cover-authority-v2.json").read_text()
        )["decisions"][0]
    )
    arguments = {
        name: raw.get(name)
        for name in inspect.signature(CoverAutomaticDecision.create).parameters
    } | {
        "rank_key": tuple(raw["rank_key"]),
        "citation_ids": tuple(raw["citation_ids"]),
        "policy_option": identity.split(":", 1)[1],
        "qualification_identity": identity,
    }
    passing = audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        passing | {identity},
    )
    document = CoverAutomaticDecision.create(**arguments).to_json()
    assert parse_automatic_authority(document).to_json() == document
    # A record that no longer passes the identity refuses the persisted
    # decision, exactly as a rotated record does (ADR-0087).
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        passing - {identity},
    )
    with pytest.raises(AutomaticDecisionError):
        parse_automatic_authority(document)


@pytest.mark.parametrize(
    "nested",
    (
        None,
        "{}",
        '{"schema_version":null}',
        '{"schema_version":"cover-automatic-decision-v2"}',
        "broken",
    ),
)
def test_cover_selection_sql_requires_explicit_current_automatic_document(nested):
    import sqlite3

    from mechanical_librarian.adapters.persistence.schema import (
        _AUTOMATIC_COVER_SELECTIONS_SQL,
    )

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(_AUTOMATIC_COVER_SELECTIONS_SQL)
        document = {} if nested is None else {"decision_document": nested}
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO automatic_cover_selections VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    "cover_selection_" + "a" * 64,
                    "primary",
                    "ebooks",
                    "item",
                    "automatic_decision_" + "b" * 64,
                    "consideration",
                    None,
                    1,
                    json.dumps(document),
                ),
            )
    finally:
        connection.close()


def _taste_arguments() -> dict[str, Any]:
    """The arguments of the v2 fixture's fill, as a taste switch (#1372 PR 5)."""
    raw = json.loads(
        json.loads(
            (Path(__file__).parents[1] / "fixtures/cover-authority-v2.json").read_text()
        )["decisions"][0]
    )
    arguments = {
        name: raw.get(name)
        for name in inspect.signature(CoverAutomaticDecision.create).parameters
    }
    return arguments | {
        "rank_key": tuple(raw["rank_key"]),
        "citation_ids": tuple(raw["citation_ids"]),
        "policy_option": "fixed_source_order:taste_replacement",
        "qualification_identity": "cover_order:fixed_source_order:taste_replacement",
        "verdict_id": "taste_verdict_" + "a" * 32,
        "taste_version": 2,
        "reason": None,
    }


def test_cover_decision_v6_binds_the_taste_verdict_and_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mechanical_librarian.domain.automatic_decision import AutomaticDecisionError
    from mechanical_librarian.domain.cover_automatic_decision import (
        parse_automatic_authority,
    )
    from tests.support.audiobook_covers import SYNTHETIC_TASTE_RECORD

    arguments = _taste_arguments()
    # No record: a taste switch cannot be created at all.
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(**arguments)
    monkeypatch.setattr(
        cover_qualification_policy,
        "TASTE_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_TASTE_RECORD,
    )
    # A fault-free switch (branch a) records no reason; a cure records its fault.
    fault_free = CoverAutomaticDecision.create(**arguments)
    assert fault_free.qualification_manifest_sha256 == SYNTHETIC_TASTE_RECORD
    assert parse_automatic_authority(fault_free.to_json()) == fault_free
    cure = CoverAutomaticDecision.create(**(arguments | {"reason": "wrong_shape"}))
    assert parse_automatic_authority(cure.to_json()) == cure
    # The verdict and version are members of the idempotency digest.
    assert (
        len(
            {
                CoverAutomaticDecision.create(**(arguments | change)).idempotency_digest
                for change in (
                    {},
                    {"taste_version": 3},
                    {"verdict_id": "taste_verdict_" + "b" * 32},
                )
            }
        )
        == 3
    )
    # A taste switch names both; no other identity names either.
    for bad in (
        {"verdict_id": None},
        {"taste_version": None},
        {"taste_version": 0},
        {"taste_version": True},
        {"verdict_id": "cover_taste_verdict_" + "a" * 32},
        {"reason": "not_a_reason"},
    ):
        with pytest.raises(AutomaticDecisionError):
            CoverAutomaticDecision.create(**(arguments | bad))
    fill = arguments | {
        "policy_option": "fixed_source_order",
        "qualification_identity": None,
    }
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(**fill)
    assert (
        CoverAutomaticDecision.create(
            **(fill | {"verdict_id": None, "taste_version": None})
        ).verdict_id
        is None
    )
    # A measured replacement keeps v5's rule: a reason is required.
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        "5" * 64,
    )
    measured = arguments | {
        "policy_option": "fixed_source_order:measured_replacement",
        "qualification_identity": "cover_order:fixed_source_order:measured_replacement",
        "verdict_id": None,
        "taste_version": None,
    }
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(**measured)
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(
            **(measured | {"reason": "below_floor", "taste_version": 2})
        )
    # A v5 document is refused, and a taste document whose record is gone too.
    v5 = json.loads(cure.to_json())
    v5["schema_version"] = "cover-automatic-decision-v5"
    del v5["verdict_id"], v5["taste_version"]
    with pytest.raises(AutomaticDecisionError):
        parse_automatic_authority(json.dumps(v5, sort_keys=True, separators=(",", ":")))
    monkeypatch.setattr(
        cover_qualification_policy, "TASTE_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with pytest.raises(AutomaticDecisionError):
        parse_automatic_authority(cure.to_json())


@pytest.mark.parametrize(
    ("written", "reason"),
    [
        (True, "Your choice was written and checked. It cannot be changed here."),
        (False, "Your choice is being written and cannot be changed yet."),
    ],
)
def test_a_written_cover_choice_does_not_read_as_still_being_written(
    written: bool, reason: str
) -> None:
    """Once the owner's cover write is verified nothing is in flight, yet the
    cover stays closed on this review by design, so the case says it was
    written and checked (#2611). While its write is under way, it is still
    being written."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        os.chmod(root, 0o700)
        selected = _selected_cover(root)
        repository = selected.repository
        decision = selected.decision
        repository.record_human_decision(
            decision,
            cover_consideration_id=str(selected.consideration["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": False,
            },
        )
        authority = PersistedFieldEffectAuthority(repository)
        repository.bind_current_cover_replay(
            selected.consideration_service.replay_reference
        )
        repository.bind_owner_cover_validation(
            selected.consideration_service.require_owner_cover
        )
        repository.bind_cover_consideration_currentness(lambda *_: False)
        snapshot = authority.resolve(decision)
        consent = FakeConsentCurrentness(
            repository.field_effect_consent_envelope_identity
        )
        consent.allow(
            connection=snapshot.connection,
            library=snapshot.library,
            destination=snapshot.destination,
        )
        target = FakeTargetService()
        clock = Clock()
        application = GuardedFieldApplication(
            repository,
            target,
            FakeBackupReadiness(),
            FakeCapabilityObserver(CAPABILITY),
            authority,
            PersistedEffectDependencies(repository),
            consent,
            PrivateCoverRecoveryStore(
                root / "recovery", lambda _plan: b"incumbent-original"
            ),
            FakeForwardReevaluation(),
            clock,
            FakePreclaimHook(),
            FakePreclaimHook(),
            FakePreclaimHook(),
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
        if written:
            target.seed(operation.plan)
            assert application.apply(operation.plan.plan_id).state == "verified"
        else:
            repository.claim_field_effect(
                operation.plan.plan_id, "planned", "1" * 64, clock()
            )
        detail = InspectCurrentReviewCase(
            repository, selected.consideration_service
        ).run(selected.review_case_id)
        cover = next(
            field for field in detail["fields"] if field["destination"] == "cover"
        )
        repository.close()
    assert cover["classification"] == "human_recorded"
    assert cover["editable"] is False
    assert cover["classification_reason"] == reason
