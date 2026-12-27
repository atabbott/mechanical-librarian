"""Real request, persisted authored admission and guarded synthetic effect proofs."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application import reviewer_contracts
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.description_advice import DescriptionAdviceService
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import (
    openrouter_profile,
)
from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceSettings,
)
from tests.support.cover_selections import ALL_COVER_POINTERS
from tests.support.description_advice import (
    DESCRIPTION_KEY,
    DESCRIPTION_MODEL,
    DescriptionOpenRouter,
    _guarded_application,
    _prepared,
    _preserved_description_report,
)
from tests.support.ledger_copies import assert_ledger_copies
from tests.support.ledger_partition import (
    copied_store,
    opens,
    regenerate,
    reopen_without_derived_rows,
    rewrite_no_change,
)
from tests.support.owner_field_record import (
    hold_token,
    record_recomputes,  # noqa: F401
)
from tests.support.pending_case_reads import assert_case_reads_partition


@pytest.mark.parametrize("version_drift", [False, True])
def test_real_service_candidate_admits_through_persisted_authority(
    tmp_path: Path,
    version_drift: bool,
) -> None:
    repository, store, binding, candidate, deterministic = _prepared(tmp_path)
    decision = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    authority = PersistedFieldEffectAuthority(repository)
    assert store.read(binding.review_case_id)["application_outcome"] is None
    snapshot = authority.resolve(decision)
    assert snapshot.decision_value == {
        "kind": "text",
        "value": "Authored synthetic description.",
    }
    assert (
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 12)
        == decision
    )
    from tests.support.field_effects import CAPABILITY

    application, target = _guarded_application(repository, tmp_path, authority)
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
    from dataclasses import replace

    assert authority.current(operation.plan.authority)
    assert not authority.current(
        replace(operation.plan.authority, source="fake_service")
    )
    assert not authority.current(
        replace(operation.plan.authority, qualification_identity="f" * 64)
    )
    target.seed(operation.plan)
    verified = application.apply(operation.plan.plan_id)
    assert verified.state == "verified"
    assert target.read(operation.plan).value == "Authored synthetic description."
    advice = store.read(binding.review_case_id)
    assert advice["current"] is False
    assert advice["application_outcome"] == "verified"
    assert advice["selection"]["decision_id"] == decision.decision_id
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase

    description = next(
        field
        for field in InspectCurrentReviewCase(repository).run(binding.review_case_id)[
            "fields"
        ]
        if field["destination"] == "description"
    )
    assert description["needs_attention"] is False
    page = repository.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=25
    )
    assert any(
        event["state"] == "verified" and event["record"].get("advised") is True
        for event in page["events"]
    )
    assert any(
        event["record"]["source_kind"] == "description_decision"
        for event in page["events"]
    )

    application_history = repository.get_review_case_history(
        decision.review_case_id, 50
    )
    assert any(
        event["kind"] == "description_application"
        and event["state"] == "verified"
        and event["candidate"]["candidate_id"] == candidate.candidate_id
        for event in application_history
    )

    from mechanical_librarian.application.review_web import RecordHumanDecision
    from mechanical_librarian.domain.human_decision import HumanDecision

    acknowledgement = RecordHumanDecision(repository, clock=lambda: 40).run(
        decision.review_case_id,
        proposal_id=deterministic.proposal_id,
        target_fingerprint=decision.target_fingerprint,
        destination="description",
        actor="owner",
        outcome="keep_current",
        selected_value=None,
        idempotency_key="restore-description-after-authored-write",
    )
    reversal = HumanDecision.from_json(
        repository._connection.execute(
            "SELECT document FROM human_decisions WHERE decision_id=?",
            (acknowledgement["decision_id"],),
        ).fetchone()[0]
    )
    assert any(
        event["kind"] == "description_selected" and event["state"] == "superseded"
        for event in repository.get_review_case_history(decision.review_case_id, 50)
    )
    assert reversal.to_json() in repository.pending_field_effect_decision_documents(100)
    restored = authority.resolve(reversal)
    assert restored.pre_value == "Authored synthetic description."
    assert restored.decision_value == {"kind": "text", "value": snapshot.pre_value}
    reverse_operation = application.plan(
        reversal,
        connection=restored.connection,
        library=restored.library,
        work_id=restored.work_id,
        destination=restored.destination,
        pre_value=restored.pre_value,
        desired_value=restored.decision_value,
        target_fingerprint=restored.target_fingerprint,
        target_version=restored.target_version,
        dependency_digests=restored.dependency_digests,
        capability_digest=CAPABILITY,
        allow_corrective_keep_current=True,
    )
    assert reverse_operation is not None
    if version_drift:
        target._versions[target._key(reverse_operation.plan)] = "f" * 64
    reversal_result = application.apply(reverse_operation.plan.plan_id)
    assert reversal_result.state == ("stale" if version_drift else "verified")
    if version_drift:
        assert reversal_result.failure == "target_changed"
        assert (
            target.read(reverse_operation.plan).value
            == "Authored synthetic description."
        )
    else:
        assert target.read(reverse_operation.plan).value == snapshot.pre_value
        # The ordinary human predecessor remains authoritative after it settles;
        # older authored history must not displace it on a later owner decision.
        next_ack = RecordHumanDecision(repository, clock=lambda: 50).run(
            decision.review_case_id,
            proposal_id=deterministic.proposal_id,
            target_fingerprint=decision.target_fingerprint,
            destination="description",
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="keep-restored-description-after-reversal",
        )
        next_decision = HumanDecision.from_json(
            repository._connection.execute(
                "SELECT document FROM human_decisions WHERE decision_id=?",
                (next_ack["decision_id"],),
            ).fetchone()[0]
        )
        assert authority.resolve(next_decision).pre_value == snapshot.pre_value
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (1,)
    assert repository._connection.execute(
        "SELECT count(*) FROM current_description_decisions"
    ).fetchone() == (0,)
    # The authored write's copy is the title Activity shows for it now
    # (ADR-0108).
    assert (
        assert_ledger_copies(repository)["activity_field_effect_automatic_description"]
        > 0
    )
    # Its ledger stands without the derived rows it was made against.
    # A write stopped for the owner's decision needs the owner's go-ahead
    # (ADR-0108 step 4), when version drift stopped it.
    assert reopen_without_derived_rows(
        repository, tmp_path / "regenerated", retire_pending=version_drift
    )["field_effects.display_title"]

    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    reopened.close()


@pytest.mark.parametrize(
    "automatic,disposition", [(False, "ready"), (True, "needs_review")]
)
def test_parked_advice_preserves_deterministic_authority(
    tmp_path: Path, automatic: bool, disposition: str
) -> None:
    repository, store, binding, candidate, deterministic = _prepared(
        tmp_path, automatic=automatic, disposition=disposition
    )
    with pytest.raises(ValueError, match="automatic admission unavailable"):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    assert PersistedFieldEffectAuthority(repository).resolve(deterministic)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    repository.close()


@pytest.mark.parametrize("field", ["preferences_digest", "request_digest"])
def test_mismatched_candidate_contract_cannot_gain_authority(
    tmp_path: Path, field: str
) -> None:
    from mechanical_librarian.domain.description_advice import (
        DescriptionAdviceCandidate,
    )

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    attempt = store.begin_attempt(
        candidate.request_identity,
        binding,
        candidate.engine,
        candidate.model,
        12,
        lambda: True,
        retry=True,
    )
    assert attempt is not None
    altered = DescriptionAdviceCandidate.create(
        **{
            **candidate.model_dump(exclude={"candidate_id"}),
            "attempt_id": attempt[0],
            field: "f" * 64,
        }
    )
    assert store.start(attempt[0], 13, lambda: True)
    store.finish(attempt[0], altered, 14, lambda: True)
    with pytest.raises(ValueError, match="candidate request mismatch"):
        store.admit(altered.candidate_id, binding, "human", "a" * 64, 15)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    repository.close()


def test_settings_drift_refuses_previously_admitted_authority(tmp_path: Path) -> None:
    from mechanical_librarian.domain.field_effect import FieldEffectError

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
    store.bind_settings(DescriptionAdviceSettings(remove_praise=False))
    with pytest.raises(FieldEffectError, match="authority_binding"):
        PersistedFieldEffectAuthority(repository).resolve(decision)
    repository.close()


_BELOW_FLOOR = pytest.mark.parametrize(
    "description",
    [
        "n/a",
        '"A triumph." \u2014 Critic',
        "A story that ends...",
        "<p>A story.</p>",
        "\u200b\u2060",
        "\u3164\u2800",
    ],
    ids=["placeholder", "praise", "cutoff", "markup", "zero_width", "fillers"],
)


@_BELOW_FLOOR
def test_automatic_admission_refuses_rewrite_below_description_floor(
    tmp_path: Path, description: str
) -> None:
    repository, store, binding, candidate, _ = _prepared(
        tmp_path, description=description
    )
    assert candidate.output.description == description
    with pytest.raises(ValueError, match="description automatic admission unavailable"):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    advice = store.read(binding.review_case_id)
    assert advice["candidate"]["candidate_id"] == candidate.candidate_id
    assert advice["selection"] is None
    # The card shows what is written: the copy, else the visible text.
    marked = description.startswith("<")
    assert (advice["formatted"], advice["visible_text"]) == (
        ("<p>A story.</p>", "A story.") if marked else (None, description)
    )
    decision = store.admit(candidate.candidate_id, binding, "human", "b" * 64, 12)
    assert decision.origin == "human"
    selected = store.read(binding.review_case_id)["selected_advice"]
    assert (selected["formatted"], selected["visible_text"]) == (
        advice["formatted"],
        advice["visible_text"],
    )
    # The advice is read as any description is: markup is written as its
    # formatted copy beside the visible text (#1995).
    snapshot = PersistedFieldEffectAuthority(repository).resolve(decision)
    assert (snapshot.decision_value, snapshot.decision_form) == (
        ({"kind": "text", "value": "A story."}, "<p>A story.</p>")
        if description.startswith("<")
        else ({"kind": "text", "value": description}, None)
    )
    repository.close()


@pytest.mark.parametrize(
    "description",
    [
        "<p>An unclosed story.",
        "<b>A <i>crossed</b> story.</i>",
        "A story. &#" + "1" * 5000 + ";",
    ],
    ids=["unclosed", "crossed", "undecodable_reference"],
)
def test_advice_the_reader_refuses_cannot_be_chosen(
    tmp_path: Path, description: str
) -> None:
    # Text the description reader refuses is never written (#1995, D3).
    repository, store, binding, candidate, _ = _prepared(
        tmp_path, description=description
    )
    advice = store.read(binding.review_case_id)
    assert (advice["readable"], advice["formatted"], advice["visible_text"]) == (
        False,
        None,
        None,
    )
    with pytest.raises(ValueError, match="description advice unreadable"):
        store.admit(candidate.candidate_id, binding, "human", "b" * 64, 12)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    repository.close()


@_BELOW_FLOOR
def test_authority_refuses_automatic_decision_below_floor(
    tmp_path: Path, description: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mechanical_librarian.adapters.persistence import description_advice
    from mechanical_librarian.domain.field_effect import FieldEffectError

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, description=description
    )
    with monkeypatch.context() as floor:
        floor.setattr(description_advice, "automatic_floor_met", lambda _text: True)
        # Their invisible characters are in no source either (#2771).
        floor.setattr(description_advice, "adds_unsourced_address", lambda *_: False)
        decision = store.admit(
            candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
        )
    assert decision.origin == "automatic_policy"
    with pytest.raises(FieldEffectError, match="authority_binding"):
        PersistedFieldEffectAuthority(repository).resolve(decision)
    repository.close()


@pytest.mark.parametrize(
    "description",
    ["&#8203;", "&nbsp;&#x2060;", "&lt;br&gt;&#8203;", "&lt;hr&gt;\u3164"],
    ids=["zero_width", "spaces", "encoded_line_break", "encoded_rule"],
)
def test_advice_whose_references_show_nothing_is_never_automatic(
    tmp_path: Path, description: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The floor judges the text the reader writes, after its references are
    decoded and any markup they spell is read, at admission and again at the
    write (#2347)."""
    from mechanical_librarian.adapters.persistence import description_advice
    from mechanical_librarian.domain.field_effect import FieldEffectError

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, description=description
    )
    with pytest.raises(ValueError, match="description automatic admission unavailable"):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    with monkeypatch.context() as floor:
        floor.setattr(description_advice, "automatic_floor_met", lambda _text: True)
        # Their invisible characters are in no source either (#2771).
        floor.setattr(description_advice, "adds_unsourced_address", lambda *_: False)
        decision = store.admit(
            candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
        )
    with pytest.raises(FieldEffectError, match="authority_binding"):
        PersistedFieldEffectAuthority(repository).resolve(decision)
    repository.close()


_DESCRIPTION_CHOICE_SQL = (
    "SELECT has_owner_decision_actions FROM review_case_field_facts "
    "WHERE review_case_id=? AND destination='description'"
)


def test_automatic_advice_admits_a_description_every_source_repeats(
    tmp_path: Path,
) -> None:
    """The field offers the adviser's text and Keep current here (#1905)."""
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, report_override=_preserved_description_report()
    )
    case_id = binding.review_case_id
    # Every source repeats the current description: the facts still count no
    # choice, and the advice is what the owner chooses or keeps against.
    assert repository._connection.execute(
        _DESCRIPTION_CHOICE_SQL, (case_id,)
    ).fetchone() == (0,)
    decision = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    assert decision.origin == "automatic_policy"
    assert PersistedFieldEffectAuthority(repository).resolve(
        decision
    ).decision_value == {"kind": "text", "value": "Authored synthetic description."}
    assert decision.to_json() in repository.pending_field_effect_decision_documents(100)
    # The automatic description arm reads the same rows by case (#2115).
    assert_case_reads_partition(repository)
    description = next(
        field
        for field in InspectCurrentReviewCase(repository).run(case_id)["fields"]
        if field["destination"] == "description"
    )
    assert description["classification"] == "automatic_recorded"
    assert description["editable"] is True
    assert description["needs_attention"] is False
    assert description["decision_actions"] == ["keep_current", "accept"]
    assert description["proposed_values"] == []
    assert description["description_advice"]["selection"]["decision_id"] == (
        decision.decision_id
    )
    assert repository._connection.execute(
        _DESCRIPTION_CHOICE_SQL, (case_id,)
    ).fetchone() == (0,)
    repository.close()


@pytest.mark.parametrize("origin", ["human", "automatic_policy"])
def test_description_authority_lapses_for_automatic_only_when_the_field_stops_offering_a_choice(
    tmp_path: Path, origin: str
) -> None:
    from mechanical_librarian.domain.field_effect import FieldEffectError

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(candidate.candidate_id, binding, origin, "a" * 64, 11)
    authority = PersistedFieldEffectAuthority(repository)
    assert authority.resolve(decision).decision_value == {
        "kind": "text",
        "value": "Authored synthetic description.",
    }
    # The offer changes after admission, so the field no longer offers a choice.
    repository._connection.execute(
        "UPDATE review_case_field_facts SET has_owner_decision_actions=0 "
        "WHERE review_case_id=? AND destination='description'",
        (binding.review_case_id,),
    )
    if origin == "automatic_policy":
        with pytest.raises(FieldEffectError, match="authority_binding"):
            authority.resolve(decision)
    else:
        # An owner's choice is never withdrawn by a later offer change.
        assert authority.resolve(decision).decision_value == {
            "kind": "text",
            "value": "Authored synthetic description.",
        }
    repository.close()


def test_owner_can_choose_advice_on_a_description_every_source_repeats(
    tmp_path: Path,
) -> None:
    """Choosing the adviser's text there is the owner's to make (#1905)."""
    from mechanical_librarian.application.review_web import (
        InspectCurrentReviewCase,
        RecordHumanDecision,
    )

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, automatic=False, report_override=_preserved_description_report()
    )
    acknowledgement = RecordHumanDecision(
        repository, clock=lambda: 12
    ).select_description(
        binding.review_case_id,
        candidate.candidate_id,
        binding,
        "choose-advice-every-source-repeats",
    )
    assert acknowledgement["advised"] is True
    assert hold_token(repository, binding.review_case_id, "description") is not None
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (1,)
    # The owner's description is pending, and its arm reads it by case (#2115).
    assert any(
        json.loads(document).get("origin") == "human"
        for document in repository.pending_field_effect_decision_documents(100)
    )
    assert_case_reads_partition(repository)
    description = next(
        field
        for field in InspectCurrentReviewCase(repository).run(binding.review_case_id)[
            "fields"
        ]
        if field["destination"] == "description"
    )
    assert description["classification"] == "human_recorded"
    assert description["editable"] is True
    assert description["decision_actions"] == ["keep_current", "accept"]
    repository.close()


@pytest.mark.parametrize("origin", ["human", "automatic_policy"])
def test_authored_same_text_uses_no_change_and_has_permanent_history(
    tmp_path: Path, origin: str
) -> None:
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase

    repository, store, binding, candidate, _ = _prepared(tmp_path, same_current=True)
    decision = store.admit(candidate.candidate_id, binding, origin, "a" * 64, 11)
    assert repository.record_current_field_effect_no_change(decision, 12)
    assert repository.record_current_field_effect_no_change(decision, 13)
    assert repository._connection.execute(
        "SELECT count(*) FROM field_effects"
    ).fetchone() == (0,)
    assert repository._connection.execute(
        "SELECT origin FROM field_effect_no_changes"
    ).fetchall() == [(origin,)]
    reader = InspectCurrentReviewCase(repository)
    field = next(
        field
        for field in reader.run(binding.review_case_id)["fields"]
        if field["destination"] == "description"
    )
    assert field["needs_attention"] is False
    assert field["description_advice"]["candidate"]["provenance"] == "authored_content"
    assert field["description_advice"]["application_outcome"] == "no_change_required"
    assert field["description_advice"]["current"] is True
    page = repository.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=25
    )
    assert any(
        event["state"] == "no_change_required"
        and event["record"].get("advised") is True
        for event in page["events"]
    )
    events = reader.history(binding.review_case_id)["items"]
    assert any(
        event["kind"] == "description_application"
        and event["state"] == "no_change_required"
        and event["candidate"]["advised"] is True
        for event in events
    )
    selected = next(
        event for event in events if event["kind"] == "description_selected"
    )
    assert selected["candidate"]["advised"] is True
    assert selected["decision"]["decision_id"] == decision.decision_id
    # Its copy is the title Activity shows for it now (ADR-0108).
    assert assert_ledger_copies(repository)["activity_no_change_" + origin] == 1
    assert (
        reopen_without_derived_rows(repository, tmp_path / "regenerated")[
            "field_effect_no_changes.display_title"
        ]
        == 1
    )
    # While its report is there, the row's version is the report's; once a
    # regeneration took the report, the row stands.
    path = copied_store(repository, tmp_path / "changed")
    rewrite_no_change(path, "target_version", "0" * 64)
    assert not opens(path)
    regenerate(path)
    assert opens(path)
    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    reopened.close()


def test_real_projection_hook_prepares_and_admits_description(tmp_path: Path) -> None:
    from dataclasses import replace

    from mechanical_librarian.bootstrap import composition
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from tests.support.cover_pipeline import _run_qualified_cover_pipeline
    from tests.support.preparation_pipeline import _pipeline_configuration

    def pipeline_probe(repository, report, deterministic, access, calls):
        configuration = _pipeline_configuration()
        assert configuration.review is not None
        configuration = replace(
            configuration,
            review=replace(
                configuration.review,
                description_automatic_application=True,
            ),
        )
        recovery = composition.SQLiteProviderRecoveryStore.open(
            tmp_path / "provider-recovery.sqlite"
        )
        supervisor = composition.create_review_pipeline(
            configuration,
            tmp_path / "reports.sqlite",
            tmp_path / "catalogue.sqlite",
            tmp_path / "artifacts",
            access,
            database_authority=repository.authority,
            provider_recovery=recovery,
        )
        proposal = ProposalSet.from_json(
            repository._connection.execute(
                "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
                (deterministic.proposal_set_id,),
            ).fetchone()[0]
        )
        pipeline = _run_qualified_cover_pipeline(
            repository,
            tmp_path,
            report,
            proposal,
            supervisor,
            repository_factory=supervisor._pipeline._repository_factory,
        )
        try:
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("description pipeline did not settle")
            assert len(calls) == 1
            assert repository._connection.execute(
                "SELECT stage,state,failure_code FROM review_preparation_work WHERE item_id='item-1'"
            ).fetchone() == ("complete", "complete", None)
            assert repository._connection.execute(
                "SELECT count(*) FROM current_description_decisions"
            ).fetchone() == (1,)
            for factory in (
                supervisor._pipeline._repository_factory,
                supervisor._pipeline._observation_repository_factory,
            ):
                bound = factory()
                try:
                    assert (
                        bound.description_advice_store().read(
                            deterministic.review_case_id
                        )["current"]
                        is True
                    )
                    # The composed identity reads the current profile bytes.
                    with patch.object(
                        reviewer_contracts,
                        "openrouter_profile",
                        lambda _model: b"changed-synthetic-profile",
                    ):
                        assert (
                            bound.description_advice_store().read(
                                deterministic.review_case_id
                            )["current"]
                            is False
                        )
                finally:
                    bound.close()
            assert len(calls) == 1
            from mechanical_librarian.adapters.persistence.description_advice import (
                request_description_preparation,
            )

            for name in ("_extract", "_providers", "_propose", "_admit"):
                setattr(
                    pipeline,
                    name,
                    lambda *_: pytest.fail(
                        "unchanged advice requeue repeated upstream work"
                    ),
                )
            retained = repository._connection.execute(
                "SELECT report_id,proposal_set_id,review_case_id FROM review_preparation_work WHERE item_id='item-1'"
            ).fetchone()
            pipeline._clock = lambda: 20
            supervisor._pipeline = pipeline
            supervisor.set_paused(True)
            request_description_preparation(
                repository._connection, 20, review_case_id=deterministic.review_case_id
            )
            supervisor._schedule_due()
            assert pipeline.run_next(1) is False
            assert len(calls) == 1
            assert repository._connection.execute(
                "SELECT count(*) FROM description_preparation_pending"
            ).fetchone() == (1,)
            supervisor.set_paused(False)
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("description projection requeue did not settle")
            assert len(calls) == 1
            assert (
                repository._connection.execute(
                    "SELECT report_id,proposal_set_id,review_case_id FROM review_preparation_work WHERE item_id='item-1'"
                ).fetchone()
                == retained
            )
            pipeline._clock = lambda: 30
            repository.description_advice_store().request_retry(
                deterministic.review_case_id, 30
            )
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("explicit description retry did not settle")
            assert len(calls) == 2
            assert repository._connection.execute(
                "SELECT count(*) FROM description_advice_attempts"
            ).fetchone() == (2,)
            # A retry recorded while preparation is paused waits, then runs at
            # the first due scan after resume (#1784).
            supervisor.set_paused(True)
            pipeline._clock = lambda: 40
            repository.description_advice_store().request_retry(
                deterministic.review_case_id, 40
            )
            supervisor._schedule_due()
            assert pipeline.run_next(1) is False
            assert len(calls) == 2
            assert repository._connection.execute(
                "SELECT retry FROM description_preparation_pending WHERE review_case_id=?",
                (deterministic.review_case_id,),
            ).fetchall() == [(2,)]
            interval = supervisor._polling_interval_seconds
            assert interval is not None
            supervisor._clock = lambda: 40 + interval
            supervisor.set_paused(False)
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("description retry recorded while paused did not settle")
            assert len(calls) == 3
            assert repository._connection.execute(
                "SELECT count(*) FROM description_advice_attempts"
            ).fetchone() == (3,)
            assert repository._connection.execute(
                "SELECT count(*) FROM description_preparation_pending"
            ).fetchone() == (0,)
        finally:
            supervisor.stop()
            recovery.close()

    repository, *_ = _prepared(
        tmp_path,
        pipeline_probe=pipeline_probe,
    )
    repository.close()


@pytest.mark.parametrize(
    "last_scan_state",
    ["completed", "completed_with_failures"],
    ids=("completed", "completed_with_failures"),
)
def test_resume_starts_pending_description_work_without_waiting_for_a_poll(
    tmp_path: Path, last_scan_state: str
) -> None:
    from dataclasses import replace

    from mechanical_librarian.bootstrap import composition
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from tests.support.cover_pipeline import _run_qualified_cover_pipeline
    from tests.support.preparation_pipeline import _pipeline_configuration

    scan_sql = (
        "SELECT state,requested_at,updated_at FROM review_preparation_scans "
        "WHERE connection_name='primary' AND library_name='ebooks' "
        "ORDER BY requested_at DESC,scan_id DESC LIMIT 1"
    )
    trigger_sql = (
        "SELECT count(*) FROM review_preparation_presentation WHERE row_kind='trigger'"
    )

    def pipeline_probe(repository, report, deterministic, access, calls):
        configuration = _pipeline_configuration()
        assert configuration.review is not None
        configuration = replace(
            configuration,
            review=replace(
                configuration.review,
                description_automatic_application=True,
            ),
        )
        recovery = composition.SQLiteProviderRecoveryStore.open(
            tmp_path / "provider-recovery.sqlite"
        )
        supervisor = composition.create_review_pipeline(
            configuration,
            tmp_path / "reports.sqlite",
            tmp_path / "catalogue.sqlite",
            tmp_path / "artifacts",
            access,
            database_authority=repository.authority,
            provider_recovery=recovery,
        )
        proposal = ProposalSet.from_json(
            repository._connection.execute(
                "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
                (deterministic.proposal_set_id,),
            ).fetchone()[0]
        )
        pipeline = _run_qualified_cover_pipeline(
            repository,
            tmp_path,
            report,
            proposal,
            supervisor,
            repository_factory=supervisor._pipeline._repository_factory,
        )
        connection = repository._connection

        def settle(message: str) -> None:
            for _ in range(64):
                if not pipeline.run_next(1):
                    return
            pytest.fail(message)

        try:
            settle("description pipeline did not settle")
            assert len(calls) == 1
            if last_scan_state == "completed_with_failures":
                connection.execute(
                    "UPDATE review_preparation_scans SET state='completed_with_failures' "
                    "WHERE connection_name='primary' AND library_name='ebooks'"
                )
            state, _requested, updated = connection.execute(scan_sql).fetchone()
            assert state == last_scan_state
            # Both clocks sit inside one polling interval of the last scan, so
            # only the resume itself can start the waiting work.
            now = updated + 1
            pipeline._clock = lambda: now
            supervisor._clock = lambda: now
            supervisor._pipeline = pipeline
            supervisor.set_paused(True)
            repository.description_advice_store().request_retry(
                deterministic.review_case_id, now
            )
            supervisor._schedule_due()
            assert pipeline.run_next(1) is False
            assert len(calls) == 1
            assert connection.execute(
                "SELECT retry FROM description_preparation_pending WHERE review_case_id=?",
                (deterministic.review_case_id,),
            ).fetchall() == [(2,)]
            triggers = connection.execute(trigger_sql).fetchone()
            attempts = connection.execute(
                "SELECT count(*) FROM description_advice_attempts"
            ).fetchone()[0]

            supervisor.set_paused(False)

            state, requested, _updated = connection.execute(scan_sql).fetchone()
            assert (state, requested) == ("queued", now)
            assert connection.execute(trigger_sql).fetchone() == triggers
            settle("description work pending at resume did not settle")
            assert len(calls) == 2
            assert connection.execute(
                "SELECT count(*) FROM description_advice_attempts"
            ).fetchone() == (attempts + 1,)
            assert connection.execute(
                "SELECT count(*) FROM description_preparation_pending"
            ).fetchone() == (0,)

            # Negative control: a resume with no waiting description work
            # requests no scan.
            settled = connection.execute(scan_sql).fetchone()
            supervisor.set_paused(True)
            supervisor.set_paused(False)
            assert connection.execute(scan_sql).fetchone() == settled
            assert pipeline.run_next(1) is False

            # Negative control: a resume while already running requests
            # nothing, even with a pending row present.
            connection.execute(
                "INSERT INTO description_preparation_pending VALUES(?,0,?)",
                (deterministic.review_case_id, now),
            )
            connection.commit()
            supervisor.set_paused(False)
            assert connection.execute(scan_sql).fetchone() == settled
            assert pipeline.run_next(1) is False
            connection.execute("DELETE FROM description_preparation_pending")
            connection.commit()
        finally:
            supervisor.stop()
            recovery.close()

    repository, *_ = _prepared(
        tmp_path,
        pipeline_probe=pipeline_probe,
    )
    repository.close()


@pytest.mark.parametrize(
    "malformed", ["not-json", "oversized", "extra", "duplicate", "wrong-request"]
)
def test_invalid_adviser_output_is_bounded_failed_history_without_retry(
    tmp_path, malformed
):
    def transform(response):
        if malformed == "not-json":
            return "private raw failure canary"
        if malformed == "oversized":
            return "x" * 65537
        if malformed == "duplicate":
            return response.replace('"result":', '"result":{},"result":')
        document = json.loads(response)
        if malformed == "extra":
            document["result"]["tool_instruction"] = "private raw failure canary"
        else:
            document["request_sha256"] = "f" * 64
        return canonical_json(document)

    repository, store, binding, candidate, deterministic = _prepared(
        tmp_path, output_transform=transform
    )
    assert candidate is None
    assert PersistedFieldEffectAuthority(repository).resolve(deterministic)
    attempt = repository._connection.execute(
        "SELECT state,failure,engine,model FROM description_advice_attempts"
    ).fetchone()
    assert attempt == ("failed", "invalid_output", "openrouter", DESCRIPTION_MODEL)
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_candidates"
    ).fetchone() == (0,)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    assert "private raw failure canary" not in str(store.read(binding.review_case_id))
    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    assert (
        reopened.description_advice_store().read(binding.review_case_id)["state"]
        == "failed"
    )
    reopened.close()


@pytest.mark.parametrize("corruption", ["failure", "identity", "binding"])
def test_startup_rejects_incoherent_description_attempt_history(tmp_path, corruption):
    from mechanical_librarian.application.metadata_report import MetadataReportError

    repository, *_ = _prepared(tmp_path, output_transform=lambda _: "invalid")
    if corruption == "failure":
        repository._connection.execute(
            "UPDATE description_advice_attempts SET failure=NULL"
        )
    elif corruption == "identity":
        repository._connection.execute(
            "UPDATE description_advice_attempts SET request_identity=?", ("z" * 64,)
        )
    else:
        document = json.loads(
            repository._connection.execute(
                "SELECT binding_document FROM description_advice_attempts"
            ).fetchone()[0]
        )
        document["target_fingerprint"] = "f" * 64
        repository._connection.execute(
            "UPDATE description_advice_attempts SET binding_document=?",
            (canonical_json(document),),
        )
    repository.close()
    with pytest.raises(MetadataReportError):
        open_repository(tmp_path / "reports.sqlite", create=False)


def test_owner_decision_during_transport_wins_without_holding_sqlite_write_lock(
    tmp_path,
):
    import sqlite3

    from mechanical_librarian.application.review_web import RecordHumanDecision

    def owner_before_response(repository, access, binding, deterministic):
        # A second actual connection can acquire the writer while the model call
        # is active; the attempt is already durably running at this boundary.
        with sqlite3.connect(tmp_path / "reports.sqlite", timeout=0) as observer:
            observer.execute("BEGIN IMMEDIATE")
            assert observer.execute(
                "SELECT state FROM description_advice_attempts"
            ).fetchone() == ("running",)
            observer.rollback()
        RecordHumanDecision(repository, clock=lambda: 10).run(
            binding.review_case_id,
            proposal_id=deterministic.proposal_id,
            target_fingerprint=binding.target_fingerprint,
            destination="description",
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="owner-keeps-description-before-adviser-response",
        )

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, during_dispatch=owner_before_response
    )
    assert candidate is not None
    with pytest.raises(ValueError):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "e" * 64, 11)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    assert repository._connection.execute(
        "SELECT count(*) FROM human_decisions"
    ).fetchone() == (1,)
    assert store.read(binding.review_case_id)["candidate"]["advised"] is True
    repository.close()


def test_second_preparation_worker_observes_running_attempt_without_lock_or_dispatch(
    tmp_path,
):
    from concurrent.futures import ThreadPoolExecutor

    from mechanical_librarian.domain.metadata_report import MetadataReport

    second_calls = []

    def blocked_dispatch(repository, access, binding, deterministic):
        def second_worker():
            second = open_repository(
                tmp_path / "reports.sqlite", authority=repository.authority
            )
            store = second.description_advice_store()
            settings = DescriptionAdviceSettings(automatic_application=True)
            store.bind_settings(settings)
            store.bind_identity(repository.description_advice_store()._identity)
            report = MetadataReport.from_json(
                second.get_review_case_report(binding.review_case_id)
            )

            def unexpected_dispatch(*_args) -> str:
                second_calls.append("unexpected dispatch")
                pytest.fail("unchanged in-flight request must not dispatch")

            other_access = ReviewerAccessOperations(
                second.reviewer_access_store(),
                openrouter_factory=lambda _key, model: DescriptionOpenRouter(
                    model, unexpected_dispatch
                ),
            )
            try:
                service = DescriptionAdviceService(
                    store, other_access, lambda: settings, lambda: 10
                )
                assert (
                    service.prepare(
                        report, binding, lambda: store.binding_is_current(binding)
                    )
                    is None
                )
                assert second._connection.execute(
                    "SELECT state FROM description_advice_attempts"
                ).fetchone() == ("running",)
                second._connection.execute("BEGIN IMMEDIATE")
                second._connection.rollback()
            finally:
                second.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(second_worker).result(timeout=2)

    repository, *_ = _prepared(tmp_path, during_dispatch=blocked_dispatch)
    assert second_calls == []
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (1,)
    repository.close()


def test_interrupted_explicit_attempt_does_not_fall_back_to_older_success_or_retry(
    tmp_path,
):
    repository, store, binding, candidate, _ = _prepared(tmp_path)
    interrupted = store.begin_attempt(
        candidate.request_identity,
        binding,
        candidate.engine,
        candidate.model,
        20,
        lambda: True,
        retry=True,
    )
    assert interrupted is not None
    assert store.start(interrupted[0], 20, lambda: True)
    store.interrupt_recovered(21)
    assert store.read(binding.review_case_id)["state"] == "interrupted"
    assert store.read(binding.review_case_id)["candidate"] is None
    assert (
        store.begin_attempt(
            candidate.request_identity,
            binding,
            candidate.engine,
            candidate.model,
            22,
            lambda: True,
        )
        is None
    )
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (2,)
    settings = store.current_settings()
    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    recovered = reopened.description_advice_store()
    recovered.bind_settings(settings)
    recovered.bind_identity(
        lambda engine, model: (candidate.model, candidate.profile_digest)
    )
    assert recovered.read(binding.review_case_id)["state"] == "interrupted"
    assert (
        recovered.begin_attempt(
            candidate.request_identity,
            binding,
            candidate.engine,
            candidate.model,
            23,
            lambda: True,
        )
        is None
    )
    retry = recovered.begin_attempt(
        candidate.request_identity,
        binding,
        candidate.engine,
        candidate.model,
        24,
        lambda: True,
        retry=True,
    )
    assert retry is not None and retry[0] != interrupted[0] and retry[1] is None
    assert retry[2] == "owner"
    assert reopened._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (3,)
    reopened.close()


def test_an_automatic_description_writes_only_in_the_automatic_posture(
    tmp_path: Path,
) -> None:
    """Leaving Automatic admits the same case again; its description waits (#1568)."""
    from mechanical_librarian.domain.proposal_set import ProposalSet

    repository, store, binding, candidate, deterministic = _prepared(tmp_path)
    decision = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )

    def pending() -> bool:
        return decision.to_json() in repository.pending_field_effect_decision_documents(
            100
        )

    def automatic_counted() -> bool:
        return any(
            row["origin"] == "automatic"
            for row in repository.pending_field_effect_decision_counts()
        )

    assert pending() and automatic_counted()
    assert repository.enter_shadow_preview(20, ("ebooks",)) == "preview"
    proposal = ProposalSet.from_json(
        repository.get_proposal(deterministic.proposal_set_id)
    )
    assert json.loads(repository.admit_review_case(proposal)) == {
        "review_case_id": decision.review_case_id,
        "schema_version": "review-admission-v1",
        "status": "admitted",
    }
    repository.persist_shadow_outcome(decision.review_case_id, 30)
    assert repository._connection.execute(
        "SELECT decision_id FROM current_description_decisions WHERE review_case_id=?",
        (decision.review_case_id,),
    ).fetchone() == (decision.decision_id,)
    assert not pending() and not automatic_counted()
    repository.close()


def test_a_paused_automatic_description_waits_unclaimed(tmp_path: Path) -> None:
    """While Automatic is paused a planned automatic description waits rather
    than going stale, and is sent once Automatic is resumed (#2338)."""
    from mechanical_librarian.application.field_effects import (
        GuardedApplicationError,
    )
    from tests.support.field_effects import CAPABILITY

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    application, target = _guarded_application(repository, tmp_path, authority)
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
    plan_id = operation.plan.plan_id
    target.seed(operation.plan)
    repository.pause_automatic_safety(True, 40)
    assert repository.field_effect_deferred(plan_id)
    assert repository.next_field_effect_plan_id(None) is None
    with pytest.raises(GuardedApplicationError, match="^deferred$"):
        application.apply(plan_id)
    assert repository.get_field_effect(plan_id).state == "planned"
    assert repository.field_effect_activity_summary()["counts"] == {}
    repository.pause_automatic_safety(False, 50)
    assert repository.next_field_effect_plan_id(None) == (plan_id, snapshot.library)
    # Paused again after the guards ran, the claim refuses its binding and
    # the plan still waits.
    application._claim_hook = lambda _plan: repository.pause_automatic_safety(True, 60)
    with pytest.raises(GuardedApplicationError, match="^deferred$"):
        application.apply(plan_id)
    assert repository.get_field_effect(plan_id).state == "planned"
    application._claim_hook = lambda _plan: None
    repository.pause_automatic_safety(False, 70)
    assert application.apply(plan_id).state == "verified"
    assert target.read(operation.plan).value == "Authored synthetic description."
    repository.close()


def test_an_automatic_description_plan_from_before_leaving_automatic_is_stale(
    tmp_path: Path,
) -> None:
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from tests.support.field_effects import CAPABILITY

    repository, store, binding, candidate, deterministic = _prepared(tmp_path)
    decision = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    application, _ = _guarded_application(repository, tmp_path, authority)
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
    assert authority.current(operation.plan.authority)
    assert repository.enter_shadow_preview(20, ("ebooks",)) == "preview"
    repository.admit_review_case(
        ProposalSet.from_json(repository.get_proposal(deterministic.proposal_set_id))
    )
    repository.persist_shadow_outcome(decision.review_case_id, 30)
    # The same case is current again, but a plan formed for its automatic
    # description in Automatic is not current in Preview (#1568).
    assert not authority.current(operation.plan.authority)
    repository.close()


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "dropped"])
def test_leaving_automatic_reconciles_a_store_whose_only_automatic_record_is_a_description(
    tmp_path: Path, kept: bool
) -> None:
    """An automatic description alone reactivates the unchanged policy on
    leaving Automatic, even under a policy with no automatic destination,
    since one admitted while an earlier policy set Description to Automatic
    stays current under the later one (#1574; the #2354 amendment of
    ADR-0115). The control drops that current description first: nothing is
    then left to reconcile."""
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.description_advice import _activate_ask_only_policy

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    connection = repository._connection
    assert decision.to_json() in repository.pending_field_effect_decision_documents(100)
    report = _automatic_no_change_inputs("description_preserved")[0]
    _activate_ask_only_policy(repository, report)
    # The later policy sets no automatic destination, so only the description
    # can count, and its binding names the earlier generation.
    assert decision.to_json() not in repository.pending_field_effect_decision_documents(
        100
    )
    assert connection.execute(
        "SELECT count(*) FROM current_description_decisions current "
        "JOIN automatic_description_decisions automatic "
        "ON automatic.decision_id=current.decision_id"
    ).fetchone() == (1,)
    if not kept:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DELETE FROM current_description_decisions")
        connection.execute("PRAGMA foreign_keys=ON")
    policy_id, generation, posture = connection.execute(
        "SELECT active_policy_id,generation,posture FROM metadata_policy_state"
    ).fetchone()
    assert posture == "automatic"
    assert repository.enter_shadow_preview(20, ("ebooks",)) == "preview"
    assert connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone() == (policy_id, generation + kept)
    transition = repository.metadata_policy_transition()
    if kept:
        assert connection.execute(
            "SELECT count(*) FROM current_review_case_lineages "
            "WHERE review_case_id IS NOT NULL"
        ).fetchone() == (0,)
        assert transition is not None
        assert (
            transition.from_policy_id,
            transition.to_policy_id,
            transition.generation,
        ) == (policy_id, policy_id, generation + 1)
    repository.close()


def test_advice_automatic_off_retains_qualified_deterministic_description_fill(
    tmp_path,
):
    from tests.support.description_advice import _description_candidate
    from tests.support.proposal_evidence import _target_work_report

    source = "This complete provider description contains specific words about a synthetic journey through an old library and the people who preserve its stories."
    report = _target_work_report(
        (
            (
                "catalogue",
                "hardcover",
                (_description_candidate("catalogue", "edition-1", "work-1", source),),
                True,
            ),
        )
    )
    repository, store, binding, candidate, deterministic = _prepared(
        tmp_path, automatic=False, report_override=report
    )
    assert deterministic.outcome == "candidate"
    snapshot = PersistedFieldEffectAuthority(repository).resolve(deterministic)
    assert snapshot.pre_value is None
    assert snapshot.decision_value == {"kind": "text", "value": source}
    assert (
        deterministic.to_json()
        in repository.pending_field_effect_decision_documents(100)
    )
    with pytest.raises(ValueError):
        store.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    assert (
        deterministic.to_json()
        in repository.pending_field_effect_decision_documents(100)
    )
    from tests.support.field_effects import CAPABILITY

    application, target = _guarded_application(
        repository, tmp_path, PersistedFieldEffectAuthority(repository)
    )
    operation = application.plan(
        deterministic,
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
    assert application.apply(operation.plan.plan_id).state == "verified"
    assert target.read(operation.plan).value == source
    assert store.read(binding.review_case_id)["current"] is False
    assert store.read(binding.review_case_id)["application_outcome"] is None
    with pytest.raises(ValueError, match="description advice is stale"):
        store.admit(candidate.candidate_id, binding, "human", "b" * 64, 30)
    repository.close()


def test_fake_authority_requires_explicit_value_for_persisted_authored_decision(
    tmp_path: Path,
) -> None:
    from mechanical_librarian.adapters.field_effect_fakes import (
        FakeAuthorityCurrentness,
    )

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
    persisted = PersistedFieldEffectAuthority(repository).resolve(decision)
    fake = FakeAuthorityCurrentness()
    with pytest.raises(KeyError):
        fake.bind(
            decision,
            connection=persisted.connection,
            library=persisted.library,
            work_id=persisted.work_id,
            target_version=persisted.target_version,
        )
    fake.authored_values[decision.decision_id] = persisted.decision_value
    fake.bind(
        decision,
        connection=persisted.connection,
        library=persisted.library,
        work_id=persisted.work_id,
        target_version=persisted.target_version,
    )
    assert fake.resolve(decision).decision_value == persisted.decision_value
    assert fake.resolve(decision).source == "fake_service"
    repository.close()


@pytest.mark.parametrize("boundary", ["preclaim", "claim", "target"])
def test_profile_drift_between_guarded_boundaries_never_writes(
    tmp_path: Path,
    boundary: str,
) -> None:
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from tests.support.field_effects import CAPABILITY

    identity = (DESCRIPTION_MODEL, openrouter_profile(DESCRIPTION_MODEL))
    calls = []

    def capture(_repository, _report, _decision, _access, dispatched):
        calls.append(dispatched)

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, bound_identity=lambda: identity, pipeline_probe=capture
    )
    decision = store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    application, target = _guarded_application(repository, tmp_path, authority)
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
    if boundary == "target":
        repository.claim_field_effect(
            operation.plan.plan_id, "planned", "b" * 64, application._clock()
        )
    identity = (identity[0], b"changed-synthetic-profile")
    if boundary == "claim":
        with pytest.raises(FieldEffectError, match="authority_binding"):
            repository.claim_field_effect(
                operation.plan.plan_id, "planned", "b" * 64, 14
            )
    else:
        if boundary == "target":
            # A stranded claim returns to retryable unsent; its next apply
            # meets the drift at the full guards (#1382).
            assert application.apply(operation.plan.plan_id).state == "retryable"
        assert application.apply(operation.plan.plan_id).state == "stale"
    assert target.read(operation.plan).value == snapshot.pre_value
    assert target._effects == {}
    assert len(calls[0]) == 1
    repository.close()


def test_primary_and_independent_activity_bind_passive_profile_after_reopen(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace

    from mechanical_librarian.bootstrap import composition
    from tests.support.preparation_pipeline import _pipeline_configuration

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    configuration = _pipeline_configuration()
    assert configuration.review is not None
    configuration = replace(
        configuration,
        review=replace(
            configuration.review,
            description_automatic_application=True,
        ),
    )

    def forbidden(*_args, **_kwargs):
        pytest.fail(
            "passive identity must not touch auth, access serialization, or transport"
        )

    monkeypatch.setattr(composition, "OpenRouterReviewer", forbidden)
    assert configuration.review is not None
    access = composition._compose_reviewer_access(repository, configuration.review)
    import threading

    primary_gate = threading.Lock()

    def serialized(_call):
        with primary_gate:
            return forbidden()

    access.attach_serialization(serialized)
    assert store.read(binding.review_case_id)["current"] is True

    def independent():
        reopened = open_repository(
            tmp_path / "reports.sqlite", authority=repository.authority
        )
        try:
            raw = reopened.description_advice_store().read(binding.review_case_id)
            assert raw["current"] is False
            assert raw["candidate"]["candidate_id"] == candidate.candidate_id
            composition.compose_field_effect_activity_projection(
                configuration, reopened
            )
            assert (
                reopened.description_advice_store().read(binding.review_case_id)[
                    "current"
                ]
                is True
            )
            with patch.object(
                reviewer_contracts,
                "openrouter_profile",
                lambda _model: b"changed-synthetic-profile",
            ):
                assert (
                    reopened.description_advice_store().read(binding.review_case_id)[
                        "current"
                    ]
                    is False
                )
        finally:
            reopened.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with primary_gate:
            pool.submit(independent).result(timeout=5)
    assert store.read(binding.review_case_id)["current"] is True
    access.attach_serialization(lambda call: call())
    repository.close()


@pytest.mark.parametrize("failed", [False, True])
def test_parked_and_failed_preparation_are_authored_activity_without_authority(
    tmp_path: Path,
    failed: bool,
) -> None:
    from mechanical_librarian.domain.activity_records import readable_activity_event

    repository, store, binding, candidate, _ = _prepared(
        tmp_path,
        automatic=False,
        output_transform=(lambda _response: "invalid synthetic result")
        if failed
        else None,
    )
    page = repository.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=25
    )
    events = [
        event
        for event in page["events"]
        if event["record"]["source_kind"] == "description_preparation"
    ]
    assert len(events) == 1
    event = events[0]
    assert event["state"] == ("failed" if failed else "succeeded")
    assert event["record"]["advised"] is True
    readable_activity_event(event, None)
    facts = {fact["label"]: fact["value"] for fact in event["evidence"]}
    assert facts["Written by"] == "Description adviser"
    assert facts["What happens next"] == (
        "Nothing is written until you choose a description in Library."
    )
    assert "Authored content" not in str(event["evidence"])
    assert "write authority" not in str(event["evidence"])
    assert (
        "could not be prepared" in event["change"]
        if failed
        else "prepared for review" in event["change"]
    )
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    repository.close()


@pytest.mark.parametrize("during_dispatch", [False, True])
def test_verified_deterministic_fill_retires_advice_before_successor_scan(
    tmp_path: Path,
    during_dispatch: bool,
) -> None:
    from mechanical_librarian.domain.metadata_report import (
        TargetField,
        TargetFieldState,
    )
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.field_effects import CAPABILITY
    from tests.support.proposal_evidence import _report

    base, *_ = _automatic_no_change_inputs("description_preserved")
    report = _report(
        fields=tuple(
            TargetField(field.destination, TargetFieldState.EMPTY, None)
            if field.destination.value == "description"
            else field
            for field in base.target.fields
        ),
        local_claims=base.local_claims,
        providers=base.providers,
    )
    writes = []
    captured = []

    def capture(_repository, _report, _decision, access, calls):
        captured.append((access, calls))

    def write(repository, _access, binding, deterministic):
        authority = PersistedFieldEffectAuthority(repository)
        snapshot = authority.resolve(deterministic)
        application, target = _guarded_application(repository, tmp_path, authority)
        operation = application.plan(
            deterministic,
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
        assert application.apply(operation.plan.plan_id).state == "verified"
        assert target.read(operation.plan).value == "A qualified description."
        writes.append(operation.plan)

    repository, store, binding, candidate, deterministic = _prepared(
        tmp_path,
        automatic=False,
        report_override=report,
        during_dispatch=write if during_dispatch else None,
        result_current=not during_dispatch,
        pipeline_probe=capture,
    )
    if not during_dispatch:
        write(repository, None, binding, deterministic)
    assert len(writes) == 1
    advice = store.read(binding.review_case_id)
    assert advice["current"] is False
    assert advice["candidate"]["candidate_id"] == candidate.candidate_id
    assert advice["application_outcome"] is None
    with pytest.raises(ValueError, match="description advice is stale"):
        store.admit(candidate.candidate_id, binding, "human", "e" * 64, 30)
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (1,)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    reopened = open_repository(
        tmp_path / "reports.sqlite", create=False, authority=repository.authority
    )
    assert (
        reopened.description_advice_store().read(binding.review_case_id)["current"]
        is False
    )
    assert (
        reopened.description_advice_store().read(binding.review_case_id)["candidate"][
            "candidate_id"
        ]
        == candidate.candidate_id
    )
    reopened.close()

    from mechanical_librarian.domain.metadata_policy import human_review_destinations
    from mechanical_librarian.domain.proposal_set import evaluate_report

    successor = _report(
        fields=tuple(
            TargetField(
                field.destination, TargetFieldState.VALUE, "A qualified description."
            )
            if field.destination.value == "description"
            else field
            for field in report.target.fields
        ),
        local_claims=report.local_claims,
        providers=report.providers,
    )
    resolved = repository.current_resolved_metadata_policy(successor.target.library)
    assert resolved is not None
    proposal = evaluate_report(
        successor, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish(successor, lambda: True, expected_current=report.report_id)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    assert case_id != binding.review_case_id
    fresh = binding.model_copy(
        update={
            "review_case_id": case_id,
            "report_id": successor.report_id,
            "proposal_set_id": proposal.proposal_set_id,
            "target_fingerprint": successor.target.fingerprint,
        }
    )
    access, calls = captured[0]
    reused = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 40
    ).prepare(successor, fresh, lambda: store.binding_is_current(fresh))
    assert reused == candidate
    assert len(calls) == 1
    assert store.read(case_id)["current"] is True
    assert store.read(case_id)["binding"] == fresh.model_dump()
    # The successor's binding is current (no "stale" refusal), and its sources
    # now repeat the written description, so the field offers the advice and
    # Keep current beside it (#1905).
    assert store.admit(
        candidate.candidate_id, fresh, "human", "f" * 64, 41
    ).binding == (fresh)
    repository.close()


def test_running_request_successor_waits_for_durable_cached_continuation(tmp_path):
    from mechanical_librarian.domain.metadata_policy import human_review_destinations
    from mechanical_librarian.domain.metadata_report import TargetField
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.proposal_evidence import _report

    original, *_ = _automatic_no_change_inputs("description_preserved")
    successor = _report(
        fields=tuple(
            TargetField(field.destination, field.state, "Observed successor text.")
            if field.destination.value == "description"
            else field
            for field in original.target.fields
        ),
        local_claims=original.local_claims,
        providers=original.providers,
    )
    joined = []

    def coalesce(repository, access, binding, _deterministic):
        resolved = repository.current_resolved_metadata_policy(successor.target.library)
        proposal = evaluate_report(
            successor, resolved.resolved_id, human_review_destinations(resolved)
        )
        repository.publish(successor, lambda: True, expected_current=original.report_id)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        fresh = binding.model_copy(
            update={
                "review_case_id": case_id,
                "report_id": successor.report_id,
                "proposal_set_id": proposal.proposal_set_id,
                "target_fingerprint": successor.target.fingerprint,
            }
        )
        store = repository.description_advice_store()
        service = DescriptionAdviceService(
            store, access, store.current_settings, lambda: 11
        )
        assert (
            service.prepare(successor, fresh, lambda: store.binding_is_current(fresh))
            is None
        )
        joined.append((fresh, service))

    repository, store, _binding, candidate, _ = _prepared(
        tmp_path, automatic=False, during_dispatch=coalesce, result_current=False
    )
    fresh, service = joined[0]
    before = store.read(fresh.review_case_id)
    assert before["candidate"]["candidate_id"] == candidate.candidate_id
    assert before["current"] is False
    assert repository._connection.execute(
        "SELECT retry FROM description_preparation_pending WHERE review_case_id=?",
        (fresh.review_case_id,),
    ).fetchone() == (0,)
    with pytest.raises(ValueError, match="description advice is stale"):
        store.admit(candidate.candidate_id, fresh, "human", "e" * 64, 12)
    assert (
        service.prepare(successor, fresh, lambda: store.binding_is_current(fresh))
        == candidate
    )
    assert store.read(fresh.review_case_id)["current"] is True
    assert (
        repository._connection.execute(
            "SELECT 1 FROM description_preparation_pending WHERE review_case_id=?",
            (fresh.review_case_id,),
        ).fetchone()
        is None
    )
    assert (
        store.admit(candidate.candidate_id, fresh, "human", "f" * 64, 13).binding
        == fresh
    )
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (1,)
    repository.close()


@pytest.mark.parametrize("before_cutover", [False, True])
@pytest.mark.parametrize("automatic", [False, True])
def test_coalesced_successor_continues_through_real_projection(
    tmp_path, before_cutover, automatic
):
    from concurrent.futures import ThreadPoolExecutor
    from dataclasses import replace
    from threading import Event

    from mechanical_librarian.bootstrap import composition
    from mechanical_librarian.domain.metadata_policy import human_review_destinations
    from mechanical_librarian.domain.metadata_report import TargetField
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.cover_pipeline import _run_qualified_cover_pipeline
    from tests.support.preparation_pipeline import _pipeline_configuration
    from tests.support.proposal_evidence import _report

    original, *_ = _automatic_no_change_inputs("description_preserved")
    successor = _report(
        fields=tuple(
            TargetField(field.destination, field.state, "Observed successor text.")
            if field.destination.value == "description"
            else field
            for field in original.target.fields
        ),
        local_claims=original.local_claims,
        providers=original.providers,
    )
    entered, release, finished, cleanup = Event(), Event(), Event(), Event()
    captured = []
    results = []

    def block(repository, access, binding, _decision):
        captured.append((repository.authority, access, binding))
        entered.set()
        assert release.wait(10)

    def prepare():
        result = None
        try:
            result = _prepared(
                tmp_path,
                automatic=automatic,
                during_dispatch=block,
                result_current=False,
            )
            results.append(result[3])
            finished.set()
            assert cleanup.wait(10)
            return result[3]
        finally:
            finished.set()
            if result is not None:
                result[0].close()

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(prepare)
        assert entered.wait(10)
        authority, _worker_access, original_binding = captured[0]
        access_repository = open_repository(
            tmp_path / "reports.sqlite", authority=authority
        )
        access = ReviewerAccessOperations(
            access_repository.reviewer_access_store(),
            openrouter_factory=lambda _key, model: DescriptionOpenRouter(
                model,
                lambda *_: pytest.fail("continuation dispatched again"),
            ),
        )
        configuration = _pipeline_configuration()
        assert configuration.review is not None
        configuration = replace(
            configuration,
            review=replace(
                configuration.review,
                description_automatic_application=automatic,
            ),
        )
        recovery = composition.SQLiteProviderRecoveryStore.open(
            tmp_path / "recovery.sqlite"
        )
        supervisor = composition.create_review_pipeline(
            configuration,
            tmp_path / "reports.sqlite",
            tmp_path / "catalogue.sqlite",
            tmp_path / "artifacts",
            access,
            database_authority=authority,
            provider_recovery=recovery,
        )
        repository = supervisor._pipeline._repository_factory()
        resolved = repository.current_resolved_metadata_policy(successor.target.library)
        proposal = evaluate_report(
            successor, resolved.resolved_id, human_review_destinations(resolved)
        )
        pipeline = _run_qualified_cover_pipeline(
            repository,
            tmp_path,
            successor,
            proposal,
            supervisor,
            repository_factory=supervisor._pipeline._repository_factory,
        )

        def extract_successor(bound, action, claim_next):
            bound.publish(
                successor,
                lambda: True,
                expected_current=original.report_id,
                after_publication=lambda current, published: (
                    current.complete_review_extraction_publication(
                        action, published.report_id, 10, 0, None, claim_next, None
                    )
                ),
            )
            return successor.report_id, True

        pipeline._extract = extract_successor
        supervisor._pipeline = pipeline
        original_prepare = pipeline._before_projection
        joined: list[str] = []

        def join(bound, action):
            original_prepare(bound, action)
            assert action.review_case_id is not None
            if not joined:
                joined.append(action.review_case_id)
                for name in ("_extract", "_providers", "_propose", "_admit"):
                    setattr(
                        pipeline,
                        name,
                        lambda *_: pytest.fail(
                            "cached continuation repeated upstream work"
                        ),
                    )
                assert bound._connection.execute(
                    "SELECT candidate_id FROM current_description_advice WHERE review_case_id=?",
                    (action.review_case_id,),
                ).fetchone() == (None,)
                if before_cutover:
                    release.set()
                    assert finished.wait(10)
                    assert bound._connection.execute(
                        "SELECT rescan_requested FROM review_preparation_scans WHERE scan_id=?",
                        (action.scan_id,),
                    ).fetchone() == (1,)

        pipeline._before_projection = join
        try:
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
            else:
                pytest.fail("successor projection did not settle")
            assert len(joined) == 1
            case_id = joined[0]
            assert case_id != original_binding.review_case_id
            if before_cutover:
                assert repository._connection.execute(
                    "SELECT state FROM review_preparation_scans"
                ).fetchone() == ("queued",)
                for _ in range(64):
                    if not pipeline.run_next(1):
                        break
                else:
                    pytest.fail("coalesced rescan did not settle")
            else:
                supervisor.set_paused(True)
                release.set()
                assert finished.wait(10)
                assert repository._connection.execute(
                    "SELECT retry FROM description_preparation_pending WHERE review_case_id=?",
                    (case_id,),
                ).fetchone() == (0,)
                assert pipeline.run_next(1) is False
                repository.close()
                repository = supervisor._pipeline._repository_factory()
                assert (
                    repository.description_advice_store().read(case_id)["current"]
                    is False
                )
                for name in ("_extract", "_providers", "_propose", "_admit"):
                    setattr(
                        pipeline,
                        name,
                        lambda *_: pytest.fail(
                            "cached continuation repeated upstream work"
                        ),
                    )
                pipeline._clock = lambda: 30
                supervisor.set_paused(False)
                for _ in range(64):
                    if not pipeline.run_next(1):
                        break
                else:
                    pytest.fail("reopened paused continuation did not settle")
            assert finished.is_set()
            assert len(results) == 1
            candidate = results[0]
            advice = repository.description_advice_store().read(case_id)
            assert advice["current"] is True
            assert advice["candidate"]["candidate_id"] == candidate.candidate_id
            assert (advice["selection"] is not None) is automatic
            if not automatic:
                from mechanical_librarian.domain.description_advice import (
                    DescriptionAdviceBinding,
                )

                fresh = DescriptionAdviceBinding.model_validate(advice["binding"])
                assert (
                    repository.description_advice_store()
                    .admit(candidate.candidate_id, fresh, "human", "d" * 64, 31)
                    .binding
                    == fresh
                )
            assert repository._connection.execute(
                "SELECT count(*) FROM description_advice_attempts"
            ).fetchone() == (1,)
            assert (
                repository._connection.execute(
                    "SELECT 1 FROM description_preparation_pending WHERE review_case_id=?",
                    (case_id,),
                ).fetchone()
                is None
            )
        finally:
            release.set()
            supervisor.stop()
            recovery.close()
            repository.close()
            access_repository.close()
            cleanup.set()
            future.result(timeout=10)


@pytest.mark.parametrize("wrong_model", [False, True])
def test_composed_openrouter_description_uses_exact_text_model_without_fallback(
    tmp_path: Path,
    monkeypatch,
    wrong_model: bool,
) -> None:
    import httpx

    from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterReviewer
    from mechanical_librarian.bootstrap import composition
    from mechanical_librarian.domain.metadata_report import MetadataReport
    from tests.support.preparation_pipeline import _pipeline_configuration

    repository, store, binding, _, _ = _prepared(tmp_path, automatic=False)
    posted = []

    def transport(request):
        assert request.url.host == "openrouter.ai"
        if request.url.path == "/api/v1/key":
            return httpx.Response(200, json={"data": {"is_free_tier": True}})
        if request.url.path == "/api/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "example/text",
                            "architecture": {
                                "input_modalities": ["text"],
                                "output_modalities": ["text"],
                            },
                            "supported_parameters": ["structured_outputs"],
                            "pricing": {
                                "prompt": "0.000001",
                                "completion": "0.000002",
                                "request": "0",
                            },
                        }
                    ]
                },
            )
        assert request.url.path == "/api/v1/chat/completions"
        posted.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "other/model" if wrong_model else "example/text",
                "choices": [
                    {
                        "message": {
                            "content": canonical_json(
                                {
                                    "description": "Composed OpenRouter description.",
                                    "disposition": "ready",
                                }
                            )
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(
        composition,
        "OpenRouterReviewer",
        lambda key, model: OpenRouterReviewer(
            key, model, transport=httpx.MockTransport(transport)
        ),
    )

    def forbidden(*_args, **_kwargs):
        pytest.fail("OpenRouter description must not use the cover dispatch")

    monkeypatch.setattr(OpenRouterReviewer, "run", forbidden)
    review = _pipeline_configuration().review
    assert review is not None
    access = composition._compose_reviewer_access(repository, review)
    selected = access.configure_openrouter(
        expected_revision=2,
        api_key="synthetic-secret",
        model="example/text",
        task="description_rewrite",
    )
    fresh = binding.model_copy(update={"access_revision": selected.revision})
    report = MetadataReport.from_json(
        repository.get_review_case_report(binding.review_case_id)
    )
    candidate = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 20
    ).prepare(report, fresh, lambda: store.binding_is_current(fresh))
    assert len(posted) == 1
    assert posted[0]["model"] == "example/text"
    assert posted[0]["provider"] == {
        "require_parameters": True,
        "allow_fallbacks": False,
        # Twice the catalogue's prices, per million tokens (ADR-0120).
        "max_price": {"prompt": 2.0, "completion": 4.0, "request": 0.0},
    }
    assert "image_url" not in json.dumps(posted)
    assert "synthetic-secret" not in json.dumps(posted)
    if wrong_model:
        assert candidate is None
        assert store.read(binding.review_case_id)["state"] == "failed"
    else:
        assert candidate is not None
        assert candidate.engine == "openrouter" and candidate.model == "example/text"
        assert candidate.access_revision == selected.revision
        assert (
            store.admit(
                candidate.candidate_id, fresh, "human", "e" * 64, 21
            ).candidate_id
            == candidate.candidate_id
        )
    repository.close()


@pytest.mark.parametrize("outcome", ["planned", "target_failure", "readback_failure"])
def test_unverified_effect_does_not_retire_description_binding(
    tmp_path: Path,
    outcome: str,
) -> None:
    from tests.support.field_effects import CAPABILITY

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    application, target = _guarded_application(repository, tmp_path, authority)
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
    if outcome != "planned":
        if outcome == "target_failure":
            target.fail_next = True
        else:
            target.fail_read_after_apply_for.add(operation.plan.plan_id)
        result = application.apply(operation.plan.plan_id)
        assert result.state in {"retryable", "reconciling"}
        assert result.failure is not None
    assert store.binding_is_current(binding)
    assert store.read(binding.review_case_id)["application_outcome"] is None
    assert len(target._effects) == (1 if outcome == "readback_failure" else 0)
    repository.close()


def test_guarded_runtime_composition_binds_its_reopened_description_store(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace
    from unittest.mock import Mock

    from mechanical_librarian.adapters.field_effect_fakes import (
        FakeCapabilityObserver,
        FakeTargetService,
    )
    from mechanical_librarian.bootstrap import composition
    from tests.support.field_effects import CAPABILITY
    from tests.support.preparation_pipeline import _pipeline_configuration

    repository, _, binding, _, _ = _prepared(tmp_path)
    reopened = open_repository(
        tmp_path / "reports.sqlite", authority=repository.authority
    )
    assert (
        reopened.description_advice_store().read(binding.review_case_id)["current"]
        is False
    )
    configuration = _pipeline_configuration()
    assert configuration.review is not None
    configuration = replace(
        configuration,
        review=replace(
            configuration.review,
            description_automatic_application=True,
        ),
    )
    target = FakeTargetService()
    monkeypatch.setattr(
        composition,
        "compose_audiobookshelf_field_effect_target",
        lambda *_args, **_kwargs: target,
    )
    monkeypatch.setattr(
        composition,
        "compose_audiobookshelf_field_effect_capabilities",
        lambda *_args, **_kwargs: FakeCapabilityObserver(CAPABILITY),
    )
    recovery = composition.SQLiteProviderRecoveryStore.open(
        tmp_path / "guarded-provider-recovery.sqlite"
    )
    try:
        composition.compose_continuous_guarded_application(
            configuration,
            reopened,
            tmp_path / "reports.sqlite",
            tmp_path / "guarded-artifacts",
            Mock(),
            provider_recovery=recovery,
        )
        assert (
            reopened.description_advice_store().read(binding.review_case_id)["current"]
            is True
        )
        with patch.object(
            reviewer_contracts,
            "openrouter_profile",
            lambda _model: b"changed-synthetic-profile",
        ):
            assert (
                reopened.description_advice_store().read(binding.review_case_id)[
                    "current"
                ]
                is False
            )
        assert target._effects == {}
    finally:
        recovery.close()
        reopened.close()
        repository.close()


@pytest.mark.parametrize("scope", ["other_field", "other_target"])
def test_other_verified_fake_service_write_preserves_description_binding(
    tmp_path: Path,
    scope: str,
) -> None:
    from dataclasses import replace

    from mechanical_librarian.adapters.field_effect_fakes import (
        FakeAuthorityCurrentness,
    )
    from mechanical_librarian.domain.field_effect import field_value_version
    from tests.support.field_effects import CAPABILITY, DEPENDENCY
    from tests.support.field_effects import decision as fake_decision

    repository, store, binding, _, _ = _prepared(tmp_path)
    destination = "title" if scope == "other_field" else "description"
    work_id = "item-1" if scope == "other_field" else "other-synthetic-work"
    decision = replace(
        fake_decision(destination, {"kind": "text", "value": "Control value"}),
        review_case_id=binding.review_case_id,
        target_fingerprint=binding.target_fingerprint,
    )
    authority = FakeAuthorityCurrentness()
    version = field_value_version(destination, "Before")
    authority.bind(
        decision,
        connection="primary",
        library="ebooks",
        work_id=work_id,
        target_version=version,
    )
    application, target = _guarded_application(repository, tmp_path, authority)
    repository.grant_field_effect_consents("primary", ("ebooks",), (destination,), 12)
    operation = application.plan(
        decision,
        connection="primary",
        library="ebooks",
        work_id=work_id,
        destination=destination,
        pre_value="Before",
        desired_value=decision.selected_value,
        target_fingerprint=binding.target_fingerprint,
        target_version=version,
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    target.seed(operation.plan)
    assert application.apply(operation.plan.plan_id).state == "verified"
    assert target.read(operation.plan).value == "Control value"
    assert store.binding_is_current(binding)
    assert store.read(binding.review_case_id)["current"] is True
    repository.close()


@pytest.mark.parametrize("claimed", [False, True])
def test_authored_admission_replaces_pending_but_not_claimed_deterministic_effect(
    tmp_path: Path, claimed: bool
) -> None:
    from mechanical_librarian.domain.metadata_report import (
        TargetField,
        TargetFieldState,
    )
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.field_effects import CAPABILITY
    from tests.support.proposal_evidence import _report

    base, *_ = _automatic_no_change_inputs("description_preserved")
    report = _report(
        fields=tuple(
            TargetField(field.destination, TargetFieldState.EMPTY, None)
            if field.destination.value == "description"
            else field
            for field in base.target.fields
        ),
        local_claims=base.local_claims,
        providers=base.providers,
    )
    repository, store, binding, candidate, deterministic = _prepared(
        tmp_path, report_override=report
    )
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(deterministic)
    application, target = _guarded_application(repository, tmp_path, authority)
    operation = application.plan(
        deterministic,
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
    if claimed:
        repository.claim_field_effect(
            operation.plan.plan_id, "planned", "b" * 64, application._clock()
        )
        with pytest.raises(ValueError, match="description effect is in flight"):
            store.admit(
                candidate.candidate_id, binding, "automatic_policy", "e" * 64, 20
            )
        assert store.read(binding.review_case_id)["selection"] is None
        assert authority.current(operation.plan.authority)
    else:
        selected = store.admit(
            candidate.candidate_id, binding, "automatic_policy", "e" * 64, 20
        )
        assert selected.to_json() in repository.pending_field_effect_decision_documents(
            100
        )
        assert not authority.current(operation.plan.authority)
    assert target._effects == {}
    assert store.read(binding.review_case_id)["current"] is True
    repository.close()


def test_complete_preparation_never_enters_public_access_gate_inside_sqlite(
    tmp_path: Path,
) -> None:
    observed = []

    def observe(repository, _report, _decision, access, _calls):
        def serialized(call):
            observed.append(repository._connection.in_transaction)
            assert not repository._connection.in_transaction
            return call()

        access.attach_serialization(serialized)

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, pipeline_probe=observe
    )
    assert observed and not any(observed)
    assert store.read(binding.review_case_id)["current"] is True
    assert (
        store.read(binding.review_case_id)["candidate"]["candidate_id"]
        == candidate.candidate_id
    )
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (1,)
    repository.close()


def test_worker_attempt_and_owner_gate_waiting_for_sqlite_complete_without_inversion(
    tmp_path: Path,
) -> None:
    import hashlib
    import threading
    from concurrent.futures import ThreadPoolExecutor

    captured = []

    def capture(_repository, report, _decision, access, calls):
        captured.append((report, access, calls))

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, pipeline_probe=capture
    )
    report, original_access, calls = captured[0]
    gate = threading.RLock()
    worker_begin = threading.Event()
    owner_waiting = threading.Event()
    owner_ready = threading.Event()
    worker_gate_states = []
    settings = store.current_settings()
    profile = openrouter_profile(DESCRIPTION_MODEL)

    def owner():
        own = open_repository(
            tmp_path / "reports.sqlite", authority=repository.authority
        )
        try:
            owner_ready.set()
            assert worker_begin.wait(3)
            with gate:
                own._connection.set_trace_callback(
                    lambda statement: (
                        owner_waiting.set() if statement == "BEGIN IMMEDIATE" else None
                    )
                )
                own._connection.execute("BEGIN IMMEDIATE")
                own._connection.execute(
                    "UPDATE metadata_policy_state SET generation=generation"
                )
                own._connection.commit()
        finally:
            own.close()

    def worker():
        own = open_repository(
            tmp_path / "reports.sqlite", authority=repository.authority
        )
        local = own.description_advice_store()
        local.bind_settings(settings)

        def passive(_engine, _model):
            if own._connection.in_transaction and not worker_begin.is_set():
                worker_begin.set()
                assert owner_waiting.wait(3)
            return candidate.model, hashlib.sha256(profile).hexdigest()

        local.bind_identity(passive)
        access = ReviewerAccessOperations(
            own.reviewer_access_store(),
            openrouter_factory=original_access._openrouter_factory,
        )

        def serialized(call):
            worker_gate_states.append(own._connection.in_transaction)
            assert not own._connection.in_transaction
            assert gate.acquire(timeout=3)
            try:
                return call()
            finally:
                gate.release()

        access.attach_serialization(serialized)
        try:
            assert owner_ready.wait(3)
            prepared = DescriptionAdviceService(
                local, access, local.current_settings, lambda: 30
            ).prepare(
                report,
                binding,
                lambda: local.binding_is_current(binding),
                retry=True,
            )
            assert prepared is not None
            assert local.read(binding.review_case_id)["current"] is True
        finally:
            own.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        owner_future = pool.submit(owner)
        worker_future = pool.submit(worker)
        worker_future.result(timeout=6)
        owner_future.result(timeout=6)
    assert worker_begin.is_set() and owner_waiting.is_set()
    assert worker_gate_states and not any(worker_gate_states)
    assert len(calls) == 2
    repository.close()


@pytest.mark.parametrize(
    "boundary", ["begin_to_start", "start_to_dispatch", "dispatch_to_finish"]
)
@pytest.mark.parametrize(
    "drift", ["access", "task", "model", "profile", "preferences", "staged_case"]
)
def test_attempt_transition_drift_never_publishes_or_admits_stale_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str, drift: str
) -> None:
    identity = (DESCRIPTION_MODEL, openrouter_profile(DESCRIPTION_MODEL))
    captured = []

    def capture(_repository, report, _decision, access, calls):
        captured.append((report, access, calls))

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, bound_identity=lambda: identity, pipeline_probe=capture
    )
    report, access, calls = captured[0]
    staged_current = True

    def change():
        nonlocal identity, staged_current
        if drift == "access":
            access.configure_openrouter(
                expected_revision=2,
                api_key=DESCRIPTION_KEY,
                model=DESCRIPTION_MODEL,
                task="description_rewrite",
            )
        elif drift == "task":
            access.select_none(expected_revision=2, task="description_rewrite")
        elif drift == "model":
            identity = ("changed-synthetic-model", identity[1])
        elif drift == "profile":
            identity = (identity[0], b"changed-synthetic-profile")
        elif drift == "preferences":
            store.bind_settings(
                DescriptionAdviceSettings(
                    automatic_application=True, remove_marketing=False
                )
            )
        else:
            staged_current = False

    if boundary == "begin_to_start":
        original = store.begin_attempt

        def begin(*args, **kwargs):
            result = original(*args, **kwargs)
            assert result is not None
            change()
            return result

        monkeypatch.setattr(store, "begin_attempt", begin)
    elif boundary == "start_to_dispatch":
        original = store.start

        def start(*args, **kwargs):
            result = original(*args, **kwargs)
            assert result
            change()
            return result

        monkeypatch.setattr(store, "start", start)
    else:
        original = store.finish

        def finish(*args, **kwargs):
            change()
            return original(*args, **kwargs)

        monkeypatch.setattr(store, "finish", finish)
    result = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 30
    ).prepare(
        report,
        binding,
        lambda: staged_current and store.binding_is_current(binding),
        retry=True,
    )
    assert result is None
    # The passive model and profile are the store's; the dispatch reads the
    # selection's own, so their drift is found only when the result is kept.
    dispatched = boundary == "dispatch_to_finish" or (
        boundary == "start_to_dispatch"
        and drift in {"model", "profile", "preferences", "staged_case"}
    )
    assert len(calls) == 1 + int(dispatched)
    row = repository._connection.execute(
        "SELECT p.candidate_id,a.state FROM current_description_advice p JOIN description_advice_attempts a ON a.attempt_id=p.attempt_id"
    ).fetchone()
    assert row[0] is None
    assert row[1] == (
        "interrupted"
        if boundary == "begin_to_start"
        else "succeeded"
        if dispatched
        else "failed"
    )
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_candidates"
    ).fetchone() == (1 + int(dispatched),)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions)"
        "+(SELECT count(*) FROM automatic_description_decisions)"
    ).fetchone() == (0,)
    with pytest.raises(ValueError):
        store.admit(candidate.candidate_id, binding, "human", "f" * 64, 31)
    repository.close()


@pytest.mark.parametrize("automatic_outcome", ["keep_current", "candidate"])
def test_automatic_history_values_survive_authored_selection_reversal_and_reopen(
    tmp_path, automatic_outcome
):
    from mechanical_librarian.application.review_web import (
        InspectCurrentReviewCase,
        RecordHumanDecision,
    )
    from mechanical_librarian.domain.metadata_report import (
        TargetField,
        TargetFieldState,
    )
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.proposal_evidence import _report

    original, *_ = _automatic_no_change_inputs("description_preserved")
    report = (
        original
        if automatic_outcome == "keep_current"
        else _report(
            fields=tuple(
                TargetField(field.destination, TargetFieldState.EMPTY, None)
                if field.destination.value == "description"
                else field
                for field in original.target.fields
            ),
            local_claims=original.local_claims,
            providers=original.providers,
        )
    )
    repository, store, binding, candidate, automatic = _prepared(
        tmp_path, automatic=False, report_override=report
    )
    assert automatic.outcome == automatic_outcome

    def event(bound):
        return next(
            item
            for item in InspectCurrentReviewCase(bound).history(binding.review_case_id)[
                "items"
            ]
            if item.get("decision_id") == automatic.decision_id
        )

    before = event(repository)
    assert before["previous_value"] == (
        {"kind": "text", "value": "Existing description."}
        if automatic_outcome == "keep_current"
        else None
    )
    assert before["selected_value"] == {
        "kind": "text",
        "value": "Existing description."
        if automatic_outcome == "keep_current"
        else "A qualified description.",
    }
    store.admit(candidate.candidate_id, binding, "human", "c" * 64, 20)
    assert event(repository) == before
    RecordHumanDecision(repository, clock=lambda: 21).run(
        binding.review_case_id,
        proposal_id=automatic.proposal_id,
        target_fingerprint=binding.target_fingerprint,
        destination="description",
        actor="owner",
        outcome="keep_current",
        selected_value=None,
        idempotency_key="retain-description-after-authored-selection",
    )
    assert event(repository) == before
    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    assert event(reopened) == before
    reopened.close()


@pytest.mark.parametrize(
    "kind,code,expected",
    [
        *[
            (
                "contained",
                code,
                "invalid_output"
                if code in {"malformed_output", "response_format"}
                else "unavailable",
            )
            for code in (
                "auth",
                "cancel",
                "local_cli_abort",
                "malformed_output",
                "profile",
                "profile_contract_mismatch",
                "response_format",
                "runtime",
                "setup",
                "spawn",
                "timeout",
            )
        ],
        ("openrouter", "malformed_response", "invalid_output"),
        *[
            ("openrouter", code, "unavailable")
            for code in (
                "invalid_key",
                "quota_exhausted",
                "rate_limited",
                "model_unavailable",
                "model_text_only",
                "unreachable",
                "transport",
                "profile_mismatch",
                "malformed_request",
                "response_too_large",
                "timed_out",
                "data_policy_refused",
                "image_limit_exceeded",
                "spend_limit_reached",
                "request_refused",
            )
        ],
        ("access", "not_configured", "unavailable"),
        ("unexpected", "private failure canary", "unavailable"),
    ],
)
def test_description_failure_phase_is_bounded_and_not_retried(
    tmp_path, kind, code, expected
):
    from mechanical_librarian.application.contained_reviewer_contract import (
        ContainedReviewerError,
    )
    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessApplicationError,
    )
    from mechanical_librarian.application.reviewer_contracts import (
        OpenRouterReviewerError,
    )

    def fail(_response):
        if kind == "contained":
            raise ContainedReviewerError(code)
        if kind == "openrouter":
            raise OpenRouterReviewerError(code)
        if kind == "access":
            raise ReviewerAccessApplicationError(code)
        raise RuntimeError(code)

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, output_transform=fail
    )
    assert candidate is None
    advice = store.read(binding.review_case_id)
    assert (advice["state"], advice["failure"]) == ("failed", expected)
    assert "private failure canary" not in str(advice)
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (1,)
    history = repository.get_review_case_history(binding.review_case_id, 50)
    assert any(
        event["kind"] == "description_advice_recorded" and event["state"] == "failed"
        for event in history
    )
    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    assert (
        reopened.description_advice_store().read(binding.review_case_id)["failure"]
        == expected
    )
    reopened.close()


def test_real_projection_consumes_disabled_description_intent_once(tmp_path):

    from mechanical_librarian.bootstrap import composition
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from tests.support.cover_pipeline import _run_qualified_cover_pipeline
    from tests.support.preparation_pipeline import _pipeline_configuration

    captured = []
    repository, store, binding, _, deterministic = _prepared(
        tmp_path,
        pipeline_probe=lambda _repo, report, _decision, access, calls: captured.append(
            (report, access, calls)
        ),
    )
    report, access, calls = captured[0]
    configuration = _pipeline_configuration()
    assert configuration.review is not None
    recovery = composition.SQLiteProviderRecoveryStore.open(
        tmp_path / "provider-recovery.sqlite"
    )
    supervisor = composition.create_review_pipeline(
        configuration,
        tmp_path / "reports.sqlite",
        tmp_path / "catalogue.sqlite",
        tmp_path / "artifacts",
        access,
        database_authority=repository.authority,
        provider_recovery=recovery,
    )
    proposal = ProposalSet.from_json(
        repository._connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (deterministic.proposal_set_id,),
        ).fetchone()[0]
    )
    pipeline = _run_qualified_cover_pipeline(
        repository,
        tmp_path,
        report,
        proposal,
        supervisor,
        repository_factory=supervisor._pipeline._repository_factory,
    )
    try:
        for _ in range(64):
            if not pipeline.run_next(1):
                break
        else:
            pytest.fail("initial pipeline did not settle")
        before_calls = len(calls)
        access.select_none(expected_revision=2, task="description_rewrite")
        assert repository._connection.execute(
            "SELECT count(*) FROM description_preparation_pending"
        ).fetchone() == (1,)
        for name in ("_extract", "_providers", "_propose", "_admit"):
            setattr(
                pipeline,
                name,
                lambda *_: pytest.fail("disabled advice repeated upstream work"),
            )
        requested_at = repository._connection.execute(
            "SELECT max(requested_at) FROM review_preparation_scans"
        ).fetchone()[0]
        # The fixture prepared this book at time 10 and the scan below runs at
        # the wall clock, long after its scheduled search fell due (ADR-0102).
        # That search is upstream work this test is not about, so the book
        # stands as one finished before scheduled searches: it has no mark.
        with repository._connection:
            repository._connection.execute(
                "UPDATE review_preparation_work SET research_not_before=NULL"
            )
        pipeline._clock = lambda: requested_at
        for _ in range(64):
            if not pipeline.run_next(1):
                break
        else:
            pytest.fail("disabled advice projection did not settle")
        assert repository._connection.execute(
            "SELECT count(*) FROM description_preparation_pending"
        ).fetchone() == (0,)
        assert len(calls) == before_calls
        assert pipeline.run_next(1) is False
        assert repository._connection.execute(
            "SELECT stage,state,failure_code FROM review_preparation_work WHERE item_id='item-1'"
        ).fetchone() == ("complete", "complete", None)
    finally:
        supervisor.stop()
        recovery.close()
        repository.close()


@pytest.mark.parametrize("same_current", [False, True])
@pytest.mark.parametrize("origin", ["human", "automatic_policy"])
def test_selected_effect_outcome_survives_new_attempt_and_reopen(
    tmp_path, same_current, origin
):
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from mechanical_librarian.domain.description_advice import (
        DescriptionAdviceCandidate,
    )
    from tests.support.field_effects import CAPABILITY

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, same_current=same_current
    )
    decision = store.admit(candidate.candidate_id, binding, origin, "a" * 64, 11)
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    attempt = store.begin_attempt(
        candidate.request_identity,
        binding,
        candidate.engine,
        candidate.model,
        12,
        lambda: store.binding_is_current(binding),
        retry=True,
    )
    assert attempt is not None
    assert store.start(attempt[0], 13, lambda: store.binding_is_current(binding))
    application, target = _guarded_application(repository, tmp_path, authority)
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
    if same_current:
        assert operation is None
        assert repository.record_current_field_effect_no_change(decision, 14)
        outcome = "no_change_required"
    else:
        assert operation is not None
        target.seed(operation.plan)
        assert application.apply(operation.plan.plan_id).state == "verified"
        outcome = "verified"
    for stage in ("running", "succeeded"):
        if stage == "succeeded":
            latest = DescriptionAdviceCandidate.create(
                **{
                    **candidate.model_dump(exclude={"candidate_id"}),
                    "attempt_id": attempt[0],
                    "created_at": 14,
                }
            )
            assert (
                store.finish(
                    attempt[0], latest, 14, lambda: store.binding_is_current(binding)
                )
                is same_current
            )
        advice = store.read(binding.review_case_id)
        assert advice["state"] == stage
        assert advice["selection"]["decision_id"] == decision.decision_id
        assert (
            advice["selected_advice"]["candidate"]["candidate_id"]
            == candidate.candidate_id
        )
        assert advice["application_outcome"] == outcome
        assert advice["selected_advice"]["current"] is same_current
        field = next(
            field
            for field in InspectCurrentReviewCase(repository).run(
                binding.review_case_id
            )["fields"]
            if field["destination"] == "description"
        )
        assert field["needs_attention"] is False
        history = repository.get_review_case_history(binding.review_case_id, 50)
        assert any(
            event["kind"] == "description_application" and event["state"] == outcome
            for event in history
        )
        activity = repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )
        assert any(
            event["state"] == outcome and event["record"].get("advised") is True
            for event in activity["events"]
        )
    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    advice = reopened.description_advice_store().read(binding.review_case_id)
    assert advice["application_outcome"] == outcome
    assert (
        advice["selected_advice"]["candidate"]["candidate_id"] == candidate.candidate_id
    )
    reopened.close()


def test_configured_activity_preserves_candidate_timestamp_exclusion(tmp_path):
    from mechanical_librarian.application.continuous_field_effects import (
        ContinuousGuardedApplication,
    )

    repository, advice, binding, candidate, _ = _prepared(tmp_path)
    decision = advice.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    identity = decision.decision_id
    reader = open_repository(
        tmp_path / "reports.sqlite", create=False, authority=repository.authority
    )

    def activity(owner, **query):
        return ContinuousGuardedApplication(
            owner,
            {},
            {},
            PersistedFieldEffectAuthority(owner),
            (("primary", "books"),),
            lambda: 2000,
            lambda *_: None,
            activity_only=True,
        ).activity(**query)

    try:
        reader.configure_activity_page_reader()
        initial = activity(reader)
        assert initial == activity(repository)
        assert any(row["event_id"] == identity for row in initial["events"])
        connection = repository._connection
        columns = [
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(automatic_description_decisions)"
            )
        ]
        values = list(
            connection.execute(
                "SELECT * FROM automatic_description_decisions WHERE decision_id=?",
                (identity,),
            ).fetchone()
        )
        malformed = json.loads(values[columns.index("document")])
        malformed["occurred_at"] = None
        values[columns.index("document")] = json.dumps(malformed)
        cookie = connection.execute("PRAGMA schema_version").fetchone()
        connection.execute(
            "INSERT OR REPLACE INTO automatic_description_decisions VALUES("
            + ",".join("?" for _ in values)
            + ")",
            values,
        )
        connection.commit()
        assert connection.execute("PRAGMA schema_version").fetchone() == cookie
        remaining = activity(reader)
        assert remaining == activity(repository)
        assert all(row["event_id"] != identity for row in remaining["events"])
        assert remaining["ledger"]["total"] == initial["ledger"]["total"] - 1
        assert activity(reader, search="no readable match") == activity(
            repository, search="no readable match"
        )
    finally:
        reader.close()
        repository.close()


def test_configured_activity_reprojects_authored_dependents_before_search(
    tmp_path, monkeypatch
):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from mechanical_librarian.application.continuous_field_effects import (
        ContinuousGuardedApplication,
    )
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from tests.support.field_effects import CAPABILITY

    repository, advice, binding, candidate, _ = _prepared(tmp_path)
    decision = advice.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    service, target = _guarded_application(repository, tmp_path, authority)
    operation = service.plan(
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
    facts = ActivityFactStore(tmp_path / "activity-facts.sqlite")
    reader = open_repository(
        tmp_path / "reports.sqlite", create=False, authority=repository.authority
    )

    def application(owner):
        return ContinuousGuardedApplication(
            owner,
            {},
            {},
            PersistedFieldEffectAuthority(owner),
            (("primary", "books"),),
            lambda: 2000,
            lambda *_: None,
            activity_only=True,
        )

    try:
        reader.configure_activity_page_reader(facts)
        reader.initialize_activity_facts()
        assert application(reader).activity() == application(repository).activity()
        admitted = facts.contents()
        assert admitted is not None
        assert {key[0] for key in admitted.facts} >= {
            "description_preparation",
            "description_decision",
            "field_effect",
        }
        projected = []
        original = reader._field_effect_activity._project_activity_facts

        def project(candidates):
            projected.append(candidates)
            return original(candidates)

        monkeypatch.setattr(
            reader._field_effect_activity, "_project_activity_facts", project
        )
        assert service.apply(operation.plan.plan_id).state == "verified"
        assert application(reader).activity() == application(repository).activity()
        assert projected == [{("field_effect", operation.plan.plan_id)}]
        projected.clear()
        connection = repository._connection
        columns = [
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(description_advice_candidates)"
            )
        ]
        values = list(
            connection.execute(
                "SELECT * FROM description_advice_candidates WHERE candidate_id=?",
                (candidate.candidate_id,),
            ).fetchone()
        )
        values[columns.index("document")] = "{invalid"
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(
            "INSERT OR REPLACE INTO description_advice_candidates VALUES("
            + ",".join("?" for _ in values)
            + ")",
            values,
        )
        connection.commit()
        with pytest.raises(FieldEffectError, match="persistence"):
            reader.field_effect_activity_page(
                search="no readable match",
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            )
        assert {key[0] for key in projected[0]} >= {
            "description_preparation",
            "description_decision",
            "field_effect",
        }
        with pytest.raises(FieldEffectError, match="persistence"):
            repository.field_effect_activity_page(
                search="no readable match",
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            )
    finally:
        reader.close()
        repository.close()


def test_an_automatic_no_change_reopens_after_leaving_automatic(
    tmp_path: Path,
) -> None:
    """Startup binds a no-change to its own generation's outcomes (#1568)."""
    from mechanical_librarian.domain.proposal_set import ProposalSet

    repository, _, _, _, deterministic = _prepared(tmp_path)
    assert repository.record_current_field_effect_no_change(deterministic, 12)
    assert repository.enter_shadow_preview(20, ("ebooks",)) == "preview"
    repository.admit_review_case(
        ProposalSet.from_json(repository.get_proposal(deterministic.proposal_set_id))
    )
    repository.persist_shadow_outcome(deterministic.review_case_id, 30)
    assert repository._connection.execute(
        "SELECT count(*) FROM shadow_decision_outcomes WHERE review_case_id=?",
        (deterministic.review_case_id,),
    ).fetchone() == (2,)
    repository.close()
    open_repository(tmp_path / "reports.sqlite").close()


@pytest.mark.parametrize("descriptions_only", [False, True])
def test_confirming_automatic_decides_a_description_again_in_the_new_generation(
    tmp_path: Path,
    descriptions_only: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An earlier generation's automatic description never waits again (#1573).

    A store whose only automatic record is the description reconciles on
    leaving Automatic too, so it ends with a current-generation automatic
    description that resolves (#1574).
    """
    import hashlib
    from types import SimpleNamespace
    from typing import Any

    from mechanical_librarian.application.catalogue import CatalogueEntry
    from mechanical_librarian.application.description_advice import (
        admit_staged_description,
        prepare_staged_description,
    )
    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationPipeline,
    )
    from mechanical_librarian.domain.description_advice import (
        AuthoredDescriptionDecision,
    )
    from mechanical_librarian.domain.metadata_policy import (
        ResolvedMetadataPolicy,
        human_review_destinations,
    )
    from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.description_advice import description_set_to_automatic

    if descriptions_only:
        # The policy keeps Description on Ask me (the #2354 amendment).
        description_set_to_automatic(monkeypatch)
    captured = {}

    def probe(repository, report, deterministic, access, calls):
        captured["access"] = access

    repository, store, binding, _, _ = _prepared(
        tmp_path,
        pipeline_probe=probe,
        automatic_policy=(
            ("cover_order", "fixed_source_order") if descriptions_only else None
        ),
    )
    # The field decisions a descriptions-only store never has.
    fields = set() if descriptions_only else {2}
    report, *_ = _automatic_no_change_inputs("description_preserved")
    target = report.target
    connection = repository._connection
    now = [12]

    def extract(bound, action, claim_next):
        bound.publish(report, lambda: True)
        return report.report_id, False

    def propose(bound, report_id):
        generation = bound._connection.execute(
            "SELECT generation FROM metadata_policy_state"
        ).fetchone()[0]
        policy = ResolvedMetadataPolicy.from_data(
            json.loads(
                bound._connection.execute(
                    "SELECT document FROM metadata_policy_resolutions "
                    "WHERE generation=? AND library_name=?",
                    (generation, target.library),
                ).fetchone()[0]
            )
        )
        proposal = evaluate_report(
            report, policy.resolved_id, human_review_destinations(policy)
        )
        bound.publish_proposal(proposal)
        return proposal.proposal_set_id

    def admit(bound, proposal_set_id):
        proposal = ProposalSet.from_json(bound.get_proposal(proposal_set_id))
        value = json.loads(bound.admit_review_case(proposal))
        return value["status"], value.get("review_case_id")

    def project(bound, action):
        case_id = action if type(action) is str else action.review_case_id
        kwargs = {} if type(action) is str else {"staged_action": action}
        outcome = bound.persist_shadow_outcome(case_id, now[0], **kwargs)
        return "stale" if outcome == "stale" else "complete"

    settings = DescriptionAdviceSettings(automatic_application=True).model_dump()
    review: Any = SimpleNamespace(
        **{f"description_{key}": value for key, value in settings.items()}
    )

    def before(bound, action):
        prepare_staged_description(
            bound, action, reviewer_access=captured["access"], review=review
        )

    def after(bound, action, output_id):
        if action.report_id is not None and (
            action.stage == "projection"
            or (action.stage == "admission" and output_id is None)
        ):
            admit_staged_description(bound, action)

    def factory():
        bound = open_repository(
            tmp_path / "reports.sqlite", authority=repository.authority
        )
        bound_store = bound.description_advice_store()
        bound_store.bind_settings(DescriptionAdviceSettings(automatic_application=True))
        bound_store.bind_identity(
            lambda engine, _model: (
                (
                    DESCRIPTION_MODEL,
                    hashlib.sha256(openrouter_profile(DESCRIPTION_MODEL)).hexdigest(),
                )
                if engine == "openrouter"
                else None
            )
        )
        return bound

    entry = CatalogueEntry(
        target.connection,
        target.library,
        "library",
        target.item,
        1,
        "Synthetic work",
        (),
        True,
        False,
        "singular-supported",
        report.file.identity,
        "/book.epub",
        "epub",
        "books",
    )
    pipeline = ReviewPreparationPipeline(
        repository_factory=factory,
        libraries=((target.connection, target.library, "library", "f" * 64),),
        discover=lambda *_: (1, "a" * 64, (entry,)),
        extract=extract,
        providers=lambda *_: (),
        propose=propose,
        admit=admit,
        project=project,
        before_projection=before,
        after_advance=after,
        clock=lambda: now[0],
    )

    def drain() -> None:
        for _ in range(32):
            if not pipeline.run_next():
                return
        pytest.fail("preparation did not settle")

    def automatic_descriptions() -> list[tuple[str, int, bool]]:
        return connection.execute(
            "SELECT d.decision_id,"
            "json_extract(d.document,'$.binding.policy_generation'),"
            "current.decision_id IS NOT NULL FROM automatic_description_decisions d "
            "LEFT JOIN current_description_decisions current "
            "ON current.decision_id=d.decision_id "
            "ORDER BY d.rowid"
        ).fetchall()

    def field_generations() -> set[int]:
        return {
            row[0]
            for row in connection.execute(
                "SELECT policy_generation FROM automatic_decisions"
            )
        }

    def pending_descriptions() -> list[AuthoredDescriptionDecision]:
        return [
            AuthoredDescriptionDecision.from_json(document)
            for document in repository.pending_field_effect_decision_documents(100)
            if json.loads(document).get("schema_version")
            == "authored-description-decision-v1"
        ]

    def automatic_counted() -> int:
        return sum(
            row["count"]
            for row in repository.pending_field_effect_decision_counts()
            if row["origin"] == "automatic"
        )

    repository.request_review_scan(
        target.connection, target.library, "library", "f" * 64, now[0]
    )
    drain()
    ((earlier, earlier_generation, earlier_current),) = automatic_descriptions()
    assert (earlier_generation, earlier_current) == (2, True)
    assert field_generations() == fields
    assert connection.execute(
        "SELECT count(*) FROM " + ALL_COVER_POINTERS
    ).fetchone() == (0,)
    assert [item.decision_id for item in pending_descriptions()] == [earlier]

    now[0] = 20
    assert repository.enter_shadow_preview(20, (target.library,)) == "preview"
    # Leaving reactivates the unchanged policy whatever the store's automatic
    # records are (#1574).
    assert connection.execute(
        "SELECT generation,posture FROM metadata_policy_state"
    ).fetchone() == (3, "preview")
    now[0] = 30
    drain()
    assert pending_descriptions() == [] and automatic_counted() == 0
    repository.activate_qualified_automatic(31)
    # The case is current again in an Automatic posture, but its description
    # was decided in an earlier generation: it waits for nothing.
    assert connection.execute(
        "SELECT generation,posture FROM metadata_policy_state"
    ).fetchone() == (3, "automatic")
    assert pending_descriptions() == [] and automatic_counted() == 0

    now[0] = 40
    drain()
    descriptions = automatic_descriptions()
    assert descriptions[0] == (earlier, 2, False)
    ((current, current_generation, is_current),) = descriptions[1:]
    assert (current_generation, is_current) == (3, True)
    assert field_generations() == ({2, 3} if fields else set())
    (decision,) = pending_descriptions()
    assert decision.decision_id == current
    assert PersistedFieldEffectAuthority(repository).resolve(decision).decision_value
    assert automatic_counted() >= 1
    assert store.read(binding.review_case_id)["current"] is True
    repository.close()


@pytest.mark.parametrize(
    ("current", "advised"),
    (
        ("Authored synthetic description.", "<p>Authored synthetic description.</p>"),
        (
            "Fish & chips for the earlier text.",
            "Fish &amp; chips for the earlier text.",
        ),
    ),
    ids=("markup", "character-reference"),
)
def test_advice_that_reads_as_the_current_text_records_no_change_that_reopens(
    tmp_path: Path, current: str, advised: str
) -> None:
    """Advice whose visible text is what the library holds records no change,
    and startup validation reads it by the same reading (#1995)."""
    from mechanical_librarian.adapters.persistence.field_effect_validation import (
        _validate_field_effect_state,
    )
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.owner_values import rewritten

    report, *_ = _automatic_no_change_inputs("description_preserved")
    repository, store, binding, candidate, _ = _prepared(
        tmp_path,
        automatic=False,
        description=advised,
        report_override=rewritten(report, description=current),
    )
    try:
        assert candidate.output.description == advised
        decision = store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
        assert repository.record_current_field_effect_no_change(decision, 12)
        _validate_field_effect_state(repository._connection)
        assert repository._connection.execute(
            "SELECT count(*) FROM field_effect_no_changes"
        ).fetchone() == (1,)
    finally:
        repository.close()


def test_history_and_activity_show_chosen_advice_as_it_is_written(
    tmp_path: Path,
) -> None:
    """History's advice items and Activity's selected description read as
    the text that is written, never the adviser's own markup (#2003)."""
    from mechanical_librarian.adapters.persistence.description_advice import (
        advised_description,
    )
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from mechanical_librarian.domain.activity_records import readable_activity_event

    raw = '<p>Advised <u>words</u> &nbsp;<a href="x">and</a> <strong>bold</strong>.</p>'
    advised = advised_description(raw)
    assert advised is not None
    plain, copy = advised
    assert copy is not None and "<strong>" in copy and "<u>" not in copy
    repository, store, binding, candidate, _ = _prepared(tmp_path, description=raw)
    store.admit(candidate.candidate_id, binding, "human", "b" * 64, 12)
    items = InspectCurrentReviewCase(repository).history(binding.review_case_id)[
        "items"
    ]
    for kind in ("description_advice_recorded", "description_selected"):
        item = next(item for item in items if item["kind"] == kind)
        assert (item["formatted"], item["visible_text"]) == (copy, plain)
        # The adviser's own text stays recorded as it was, and is not shown.
        assert item["candidate"]["output"]["description"] == raw
    page = repository.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=25
    )
    selected = next(
        event
        for event in page["events"]
        if event["record"]["source_kind"] == "description_decision"
    )
    assert selected["record"]["selected_value"] == {"kind": "text", "value": plain}
    assert selected["record"]["selected_form"] == copy
    readable_activity_event(selected, None)
    (fact,) = (
        fact for fact in selected["evidence"] if fact["label"] == "Selected description"
    )
    assert fact == {"label": "Selected description", "value": plain, "formatted": copy}
    repository.close()


def test_history_shows_unreadable_advice_with_no_copy(tmp_path: Path) -> None:
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase

    repository, _store, binding, _candidate, _ = _prepared(
        tmp_path, description="<p>An unclosed story."
    )
    item = next(
        item
        for item in InspectCurrentReviewCase(repository).history(
            binding.review_case_id
        )["items"]
        if item["kind"] == "description_advice_recorded"
    )
    assert (item["formatted"], item["visible_text"]) == (None, None)
    repository.close()


@pytest.mark.parametrize(
    "variant",
    ["matching_check", "fresh_request", "ordinary"],
    ids=("matching_check", "fresh_request", "ordinary"),
)
def test_description_advice_chosen_with_a_book_matching_check_reaches_the_work(
    tmp_path: Path, variant: str
) -> None:
    """Advice chosen with a Book matching change is carried to the next scan.

    A matching check only reuses earlier advice and makes no model request,
    so it leaves the request waiting; the library's next scan serves it, and
    the library stays unfinished until then (#2062). With ``fresh_request``
    the preferences changed, so no earlier advice answers the request and
    the carried scan makes the model request.
    """
    from dataclasses import replace
    from functools import partial
    from types import SimpleNamespace
    from unittest.mock import patch

    from mechanical_librarian.adapters.persistence.description_advice import (
        request_description_preparation,
    )
    from mechanical_librarian.adapters.persistence.review_preparation import (
        request_matching_check,
    )
    from mechanical_librarian.application import description_advice
    from mechanical_librarian.application.review_pipeline_stages import (
        ReviewPipelineStages,
    )
    from mechanical_librarian.bootstrap import composition
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from tests.support.cover_pipeline import _run_qualified_cover_pipeline
    from tests.support.preparation_pipeline import _pipeline_configuration

    scan_sql = (
        "SELECT state,refresh_count FROM review_preparation_scans "
        "WHERE connection_name='primary' AND library_name='ebooks' "
        "ORDER BY requested_at DESC,scan_id DESC LIMIT 1"
    )

    def pipeline_probe(repository, report, deterministic, access, calls):
        configuration = _pipeline_configuration()
        assert configuration.review is not None
        configuration = replace(
            configuration,
            review=replace(
                configuration.review,
                description_automatic_application=True,
            ),
        )
        recovery = composition.SQLiteProviderRecoveryStore.open(
            tmp_path / "provider-recovery.sqlite"
        )
        supervisor = composition.create_review_pipeline(
            configuration,
            tmp_path / "reports.sqlite",
            tmp_path / "catalogue.sqlite",
            tmp_path / "artifacts",
            access,
            database_authority=repository.authority,
            provider_recovery=recovery,
        )
        proposal = ProposalSet.from_json(
            repository._connection.execute(
                "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
                (deterministic.proposal_set_id,),
            ).fetchone()[0]
        )
        pipeline = _run_qualified_cover_pipeline(
            repository,
            tmp_path,
            report,
            proposal,
            supervisor,
            repository_factory=supervisor._pipeline._repository_factory,
        )
        connection = repository._connection

        def settle(message: str) -> None:
            # A pass that settles a scan claims nothing; one queued again by
            # that settle is claimed by the next pass.
            for _ in range(64):
                if (
                    not pipeline.run_next(1)
                    and connection.execute(scan_sql).fetchone()[0] != "queued"
                ):
                    return
            pytest.fail(message)

        try:
            settle("description pipeline did not settle")
            assert len(calls) == 1
            now = 20
            pipeline._clock = lambda: now
            supervisor._clock = lambda: now
            connection.execute("BEGIN IMMEDIATE")
            # Choosing the adviser, then the Book matching save (#2062).
            request_description_preparation(connection, now)
            request_matching_check(connection, "title_and_creator", updated_at=now)
            connection.execute("COMMIT")

            matching_check = variant != "ordinary"
            if variant == "fresh_request":
                stages = supervisor._pipeline._before_projection.__self__
                described = stages._prepare_description
                review = described.keywords["review"]
                stages._prepare_description = partial(
                    described.func,
                    *described.args,
                    **{
                        **described.keywords,
                        "review": replace(
                            review,
                            description_remove_marketing=(
                                not review.description_remove_marketing
                            ),
                        ),
                    },
                )
            checks = [matching_check]
            original = ReviewPipelineStages._matching_check

            def one_check(stages, bound, action):
                return checks.pop() if checks else original(stages, bound, action)

            # The description stages stamp their requests with the wall
            # clock; here it reads the pipeline's synthetic clock.
            with (
                patch.object(ReviewPipelineStages, "_matching_check", one_check),
                patch.object(
                    description_advice, "time", SimpleNamespace(time=lambda: now)
                ),
            ):
                settle("description work after the matching check did not settle")
            assert checks == []
            assert len(calls) == (2 if variant == "fresh_request" else 1)
            assert (
                connection.execute(
                    "SELECT p.review_case_id FROM description_preparation_pending p "
                    "JOIN review_preparation_work w ON w.review_case_id=p.review_case_id "
                    "WHERE w.stage='complete' AND w.state='complete'"
                ).fetchall()
                == []
            )
            assert (
                connection.execute(
                    "SELECT review_case_id FROM description_preparation_pending "
                    "WHERE review_case_id NOT IN (SELECT review_case_id "
                    "FROM current_review_case_lineages WHERE review_case_id IS NOT NULL)"
                ).fetchall()
                == []
            )
            assert connection.execute(
                "SELECT count(*) FROM description_preparation_pending"
            ).fetchone() == (0,)
            store = repository.description_advice_store()
            settings = store.current_settings()
            if variant == "fresh_request":
                # Read under the preferences the pipeline now prepares with.
                store.bind_settings(
                    settings.model_copy(
                        update={"remove_marketing": not settings.remove_marketing}
                    )
                )
            advice = store.read(deterministic.review_case_id)
            store.bind_settings(settings)
            assert advice is not None and advice["current"] is True
            # The fresh request's advice comes from the carried scan's attempt.
            assert connection.execute(
                "SELECT count(*) FROM description_advice_attempts "
                "WHERE state='succeeded'"
            ).fetchone() == ((2,) if variant == "fresh_request" else (1,))
            # Only the carried request asks for the extra scan.
            assert connection.execute(scan_sql).fetchone() == (
                "completed",
                2 if matching_check else 1,
            )
        finally:
            supervisor.stop()
            recovery.close()

    repository, *_ = _prepared(
        tmp_path,
        pipeline_probe=pipeline_probe,
    )
    repository.close()


def test_a_description_refused_for_credit_is_asked_again_once_the_pause_ends(
    tmp_path,
):
    """S7: the refusal pauses the description's service; its answer ending
    the pause asks again, once and as a retry, each current case whose
    description failed on that service, and a release that ends no pause
    asks nothing (#2279)."""
    from mechanical_librarian.application.reviewer_contracts import (
        OpenRouterReviewerError,
    )

    def refuse(_response):
        raise OpenRouterReviewerError("quota_exhausted")

    repository, store, binding, candidate, _ = _prepared(
        tmp_path, output_transform=refuse
    )
    assert candidate is None
    assert (
        store.read(binding.review_case_id)["state"],
        store.read(binding.review_case_id)["failure"],
    ) == ("failed", "unavailable")
    access = repository.reviewer_access_store()
    [hold] = access.holds()
    assert (hold.engine, hold.reason, hold.refusals) == (
        "openrouter",
        "quota_exhausted",
        1,
    )

    def pending() -> list[tuple[str, int]]:
        return repository._connection.execute(
            "SELECT review_case_id,retry FROM description_preparation_pending"
        ).fetchall()

    repository._connection.execute("DELETE FROM description_preparation_pending")
    assert access.release_hold("anthropic", 2, 20) is False
    assert access.release_hold("openrouter", 1, 20) is False
    assert pending() == []
    assert access.release_hold("openrouter", 2, 20) is True
    assert pending() == [(binding.review_case_id, 1)]
    assert access.holds() == ()
    repository._connection.execute("DELETE FROM description_preparation_pending")
    assert access.release_hold("openrouter", 2, 30) is False
    assert pending() == []
    repository.close()


def test_a_description_the_product_asks_again_is_counted_and_the_owners_is_not(
    tmp_path,
):
    """#2833: once a pause for credit ends, the description the product asks
    again itself counts for the upgrade notice, as any question it sends
    does; the owner's Try again of the same description does not."""
    from mechanical_librarian.adapters.persistence.description_advice import (
        retry_description_preparations,
    )
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from mechanical_librarian.application.reviewer_contracts import (
        OpenRouterReviewerError,
    )

    refusing = [True]

    def answer(response):
        if refusing[0]:
            raise OpenRouterReviewerError("quota_exhausted")
        return response

    captured = []
    repository, store, binding, candidate, _ = _prepared(
        tmp_path,
        output_transform=answer,
        pipeline_probe=lambda _repository, report, _decision, access, calls: (
            captured.append((report, access, calls))
        ),
    )
    assert candidate is None
    report, access, calls = captured[0]
    connection = repository._connection

    def asked() -> int:
        row = connection.execute(
            "SELECT requests FROM reviewer_requests WHERE task='description_rewrite'"
        ).fetchone()
        return 0 if row is None else row[0]

    def prepare(now: int):
        return DescriptionAdviceService(
            store, access, store.current_settings, lambda: now
        ).prepare(report, binding, lambda: store.binding_is_current(binding))

    # The refused question was sent, so it is counted once.
    sent, before = len(calls), asked()
    assert before >= 1
    refusing[0] = False
    assert repository.reviewer_access_store().release_hold("openrouter", 2, 20)
    assert connection.execute(
        "SELECT retry FROM description_preparation_pending"
    ).fetchall() == [(1,)]
    assert prepare(21) is not None
    assert (len(calls), asked()) == (sent + 1, before + 1)
    store.request_retry(binding.review_case_id, 30)
    # The owner's mark is kept when the product asks for the same case too.
    retry_description_preparations(connection, 30, [binding.review_case_id])
    assert connection.execute(
        "SELECT retry FROM description_preparation_pending"
    ).fetchall() == [(2,)]
    assert prepare(31) is not None
    assert (len(calls), asked()) == (sent + 2, before + 1)
    repository.close()


@pytest.mark.parametrize(
    ("failure", "started", "recorded", "again"),
    [
        pytest.param("daily_limit", None, None, True, id="refused"),
        pytest.param("unavailable", None, None, False, id="sent-and-failed"),
        pytest.param("daily_limit", -1, 3_599, True, id="recorded-long-after-midnight"),
        pytest.param("daily_limit", -1, None, False, id="left-running-by-a-fault"),
        pytest.param("daily_limit", 0, 0, False, id="started-the-next-day"),
        pytest.param(
            "daily_limit", 0, -1, False, id="refused-the-next-day-before-the-resume"
        ),
    ],
)
def test_a_description_refused_at_its_daily_limit_is_asked_once_after_midnight(
    tmp_path, failure, started, recorded, again
):
    """Criteria 3 and 4 (#2773): at the description limit the question is
    refused unsent, the case finishes with no advice, and it is not counted
    as asked; after the UTC midnight that ends the day, each description
    refused so is asked again once, as a retry. The attempt says it was the
    limit (#2798).

    DP1: the limit and the attempt read one clock here, as in production.
    One refused at the very end of the day may be recorded after midnight,
    however late: the day waits for it to end, and it is asked again too.
    Negative controls: an attempt that was sent and failed after the limit
    was reached, or that started the next day, is not asked again; and one a fault left
    running holds the day for an hour at most."""
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceSettings,
        description_digest,
    )
    from mechanical_librarian.domain.activity_records import readable_activity_event

    captured = []
    repository, store, binding, _original, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, report, _decision, access, calls: (
            captured.append((report, access, calls))
        ),
    )
    report, access, calls = captured[0]
    day = 20_000
    now = day * 86_400 + 500
    clock = [now]
    limited = ReviewerAccessOperations(
        repository.reviewer_access_store(),
        openrouter_factory=access._openrouter_factory,
        description_daily_requests=1,
        clock=lambda: clock[0],
    )
    connection = repository._connection
    connection.execute(
        "INSERT INTO reviewer_task_requests(task,day,requests) "
        "VALUES('description_rewrite',?,1)",
        (day,),
    )

    def asked() -> int:
        row = connection.execute(
            "SELECT requests FROM reviewer_requests WHERE task='description_rewrite'"
        ).fetchone()
        return 0 if row is None else row[0]

    before = asked()
    # A new question: other preferences make another request.
    settings = DescriptionAdviceSettings(
        automatic_application=True, remove_marketing=False
    )
    store.bind_settings(settings)
    fresh = binding.model_copy(
        update={"preferences_digest": description_digest(settings.model_dump())}
    )
    candidate = DescriptionAdviceService(
        store, limited, store.current_settings, lambda: now
    ).prepare(report, fresh, lambda: store.binding_is_current(fresh))
    assert candidate is None
    assert len(calls) == 1
    assert asked() == before
    assert (
        store.read(fresh.review_case_id)["state"],
        store.read(fresh.review_case_id)["failure"],
    ) == ("failed", "daily_limit")
    [event] = [
        event
        for event in repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )["events"]
        if event["record"]["source_kind"] == "description_preparation"
        and event["state"] == "failed"
    ]
    readable_activity_event(event, None)
    assert {fact["label"]: fact["value"] for fact in event["evidence"]}["Retry"] == (
        "It was left out at the daily limit. It is asked for again when the "
        "limit resets."
    )
    assert limited.daily_limits() == (
        {
            "task": "description_rewrite",
            "limit": 1,
            "reached_at": now,
            "resumes_at": (day + 1) * 86_400,
        },
    )
    connection.execute(
        "UPDATE description_advice_attempts SET failure=? WHERE state='failed'",
        (failure,),
    )
    midnight = (day + 1) * 86_400
    if started is not None:
        # Still under way at midnight.
        connection.execute(
            "UPDATE description_advice_attempts SET state='running',failure=NULL,"
            "created_at=?,updated_at=? WHERE state='failed'",
            (midnight + started, midnight + started),
        )

    def pending() -> list[tuple[str, int]]:
        return connection.execute(
            "SELECT review_case_id,retry FROM description_preparation_pending"
        ).fetchall()

    connection.execute("DELETE FROM description_preparation_pending")
    clock[0] = midnight - 1
    assert limited.resume_after_daily_limits() is False
    assert pending() == []
    clock[0] = midnight
    if recorded == -1:
        # Another day's failure is already recorded when this day resumes.
        connection.execute(
            "UPDATE description_advice_attempts SET state='failed',"
            "failure='daily_limit' WHERE state='running'"
        )
        assert limited.resume_after_daily_limits() is True
        assert pending() == []
    elif started is not None:
        # The day waits only for an attempt started on it.
        waits = started < 0
        assert limited.resume_after_daily_limits() is not waits
        assert pending() == []
        clock[0] = midnight + (3_599 if recorded is None else recorded)
        if recorded is None:
            assert limited.resume_after_daily_limits() is False
            clock[0] += 1
    if recorded is not None and recorded >= 0:
        connection.execute(
            "UPDATE description_advice_attempts SET state='failed',"
            "failure='daily_limit',updated_at=? WHERE state='running'",
            (clock[0],),
        )
    assert limited.resume_after_daily_limits() is (started != 0)
    assert pending() == ([(fresh.review_case_id, 1)] if again else [])
    connection.execute("DELETE FROM description_preparation_pending")
    clock[0] = (day + 2) * 86_400
    assert limited.resume_after_daily_limits() is False
    assert pending() == []
    repository.close()
