"""Real SQLite attempt state and immutable history proofs."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceCandidate,
)
from tests.support.description_advice import _publish_successor
from tests.support.owner_field_record import (
    hold_token,
    record_recomputes,  # noqa: F401
    resume,
)


def test_attempt_persisted_before_dispatch_and_success_rebinds_without_call(
    tmp_path: Path,
) -> None:
    from tests.support.description_advice import _prepared

    repository, store, binding, original, _ = _prepared(tmp_path)
    path = tmp_path / "reports.sqlite"
    attempt = store.begin_attempt(
        original.request_identity,
        binding,
        original.engine,
        original.model,
        12,
        lambda: store.binding_is_current(binding),
        retry=True,
    )
    assert attempt is not None and attempt[1] is None
    with sqlite3.connect(path) as observer:
        assert observer.execute(
            "SELECT state FROM description_advice_attempts ORDER BY rowid DESC LIMIT 1"
        ).fetchone() == ("requested",)
    assert store.start(attempt[0], 13, lambda: store.binding_is_current(binding))
    candidate = DescriptionAdviceCandidate.create(
        **{
            **original.model_dump(exclude={"candidate_id"}),
            "attempt_id": attempt[0],
            "created_at": 14,
        }
    )
    assert store.finish(
        attempt[0], candidate, 14, lambda: store.binding_is_current(binding)
    )
    assert store.begin_attempt(
        original.request_identity,
        binding,
        original.engine,
        original.model,
        15,
        lambda: store.binding_is_current(binding),
    ) == (attempt[0], candidate, None)
    with sqlite3.connect(path) as observer:
        assert observer.execute(
            "SELECT count(*) FROM description_advice_attempts"
        ).fetchone() == (2,)
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            observer.execute("UPDATE description_advice_candidates SET document='{}'")
    repository.close()
    reopened = open_repository(path, create=False)
    assert (
        reopened.description_advice_store().read(binding.review_case_id)["state"]
        == "succeeded"
    )
    reopened.close()


@pytest.mark.parametrize(
    "fixture", ["base-schema-before-f39.json", "base-schema-v39-before-f39.json"]
)
def test_base_schema_is_rejected_without_mutation(tmp_path: Path, fixture: str) -> None:
    from mechanical_librarian.application.metadata_report import MetadataReportError

    path = tmp_path / "predecessor.sqlite"
    objects = json.loads(
        (
            Path(__file__).parents[1]
            / "support/automatic_decision_predecessors"
            / fixture
        ).read_text()
    )
    with sqlite3.connect(path) as connection:
        for kind in ("table", "index", "trigger"):
            for actual_kind, _name, statement in objects:
                if actual_kind == kind and statement is not None:
                    connection.execute(statement)
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    ("phase", "outcome"),
    [
        ("requested", "interrupted"),
        ("running", "success"),
        ("running", "failed"),
        ("running", "interrupted"),
    ],
)
def test_coalesced_retry_is_consumed_and_terminal_continuation_does_not_retry(
    tmp_path, phase, outcome
):
    from tests.support.description_advice import _prepared

    repository, store, binding, original, _ = _prepared(tmp_path)
    attempt = store.begin_attempt(
        original.request_identity,
        binding,
        original.engine,
        original.model,
        12,
        lambda: store.binding_is_current(binding),
        retry=True,
    )
    assert attempt is not None
    if phase == "running":
        assert store.start(attempt[0], 13, lambda: store.binding_is_current(binding))
    _report, fresh = _publish_successor(repository, binding)
    store.request_retry(fresh.review_case_id, 14)
    assert store.pending_retry(fresh.review_case_id)
    assert (
        store.begin_attempt(
            original.request_identity,
            fresh,
            original.engine,
            original.model,
            15,
            lambda: store.binding_is_current(fresh),
        )
        is None
    )
    assert repository._connection.execute(
        "SELECT retry FROM description_preparation_pending WHERE review_case_id=?",
        (fresh.review_case_id,),
    ).fetchone() == (0,)
    if outcome == "interrupted":
        if phase == "requested":
            assert (
                store.start(attempt[0], 16, lambda: store.binding_is_current(binding))
                is False
            )
        store.interrupt_recovered(16)
        candidate = None
    else:
        candidate = (
            DescriptionAdviceCandidate.create(
                **{
                    **original.model_dump(exclude={"candidate_id"}),
                    "attempt_id": attempt[0],
                    "created_at": 16,
                }
            )
            if outcome == "success"
            else None
        )
        assert (
            store.finish(
                attempt[0],
                candidate,
                16,
                lambda: False,
                failure="invalid_output" if candidate is None else None,
            )
            is False
        )
    before = store.read(fresh.review_case_id)
    assert before["current"] is (candidate is None)
    assert (before["candidate"] is not None) is (candidate is not None)
    reused = store.begin_attempt(
        original.request_identity,
        fresh,
        original.engine,
        original.model,
        17,
        lambda: store.binding_is_current(fresh),
    )
    assert reused == ((attempt[0], candidate, None) if candidate is not None else None)
    assert store.read(fresh.review_case_id)["current"] is True
    assert (store.read(fresh.review_case_id)["candidate"] is not None) is (
        candidate is not None
    )
    assert (
        repository._connection.execute(
            "SELECT 1 FROM description_preparation_pending WHERE review_case_id=?",
            (fresh.review_case_id,),
        ).fetchone()
        is None
    )
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (2,)
    repository.close()


@pytest.mark.parametrize("replace_pointer", [False, True])
def test_late_completion_preserves_replaced_pointer_and_newer_retry(
    tmp_path, replace_pointer
):
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from mechanical_librarian.domain.description_advice import (
        DescriptionAdviceSettings,
        description_digest,
    )
    from tests.support.description_advice import _prepared

    captured = []
    repository, store, binding, original, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _r, _report, _d, access, calls: captured.append(
            (access, calls)
        ),
    )
    access, calls = captured[0]
    attempt = store.begin_attempt(
        original.request_identity,
        binding,
        original.engine,
        original.model,
        12,
        lambda: store.binding_is_current(binding),
        retry=True,
    )
    assert attempt is not None
    assert store.start(attempt[0], 13, lambda: store.binding_is_current(binding))
    report, fresh = _publish_successor(repository, binding)
    assert (
        store.begin_attempt(
            original.request_identity,
            fresh,
            original.engine,
            original.model,
            14,
            lambda: store.binding_is_current(fresh),
        )
        is None
    )
    candidate = None
    if replace_pointer:
        settings = DescriptionAdviceSettings(remove_marketing=False)
        store.bind_settings(settings)
        replacement = fresh.model_copy(
            update={"preferences_digest": description_digest(settings.model_dump())}
        )
        candidate = DescriptionAdviceService(
            store, access, store.current_settings, lambda: 15
        ).prepare(report, replacement, lambda: store.binding_is_current(replacement))
        assert (
            candidate is not None
            and candidate.request_identity != original.request_identity
        )
        assert len(calls) == 2
    store.request_retry(fresh.review_case_id, 16)
    old_candidate = DescriptionAdviceCandidate.create(
        **{
            **original.model_dump(exclude={"candidate_id"}),
            "attempt_id": attempt[0],
            "created_at": 17,
        }
    )
    assert store.finish(attempt[0], old_candidate, 17, lambda: False) is False
    assert store.read(fresh.review_case_id)["candidate"]["candidate_id"] == (
        candidate.candidate_id if candidate is not None else old_candidate.candidate_id
    )
    assert store.read(fresh.review_case_id)["current"] is replace_pointer
    assert repository._connection.execute(
        "SELECT retry,requested_at FROM description_preparation_pending WHERE review_case_id=?",
        (fresh.review_case_id,),
    ).fetchone() == (2, 16)
    repository.close()


def test_retry_arriving_during_public_identity_read_is_consumed_as_retry(tmp_path):
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from tests.support.description_advice import _prepared

    captured = []
    repository, store, binding, original, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, report, _decision, access, calls: (
            captured.append((report, access, calls))
        ),
    )
    report, access, calls = captured[0]
    identity = access.current_description_rewrite_identity
    captured_retry = store.pending_retry(binding.review_case_id)
    assert captured_retry is None

    def arriving_retry():
        store.request_retry(binding.review_case_id, 11)
        return identity()

    access.current_description_rewrite_identity = arriving_retry
    service = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 12
    )
    candidate = service.prepare(
        report,
        binding,
        lambda: store.binding_is_current(binding),
        retry=bool(captured_retry),
    )
    access.current_description_rewrite_identity = identity
    assert candidate is not None and candidate.candidate_id != original.candidate_id
    assert len(calls) == 2
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (2,)
    assert not store.pending_retry(binding.review_case_id)
    assert (
        service.prepare(report, binding, lambda: store.binding_is_current(binding))
        == candidate
    )
    assert len(calls) == 2
    repository.close()


@pytest.mark.parametrize("terminal", ["succeeded", "failed", "interrupted"])
@pytest.mark.parametrize("pending", [False, True])
def test_terminal_attempt_requires_persisted_or_explicit_retry(
    tmp_path, terminal, pending
):
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from tests.support.description_advice import _prepared

    captured = []
    repository, store, binding, original, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, report, _decision, access, calls: (
            captured.append((report, access, calls))
        ),
    )
    report, access, calls = captured[0]
    prior_count = 1
    if terminal != "succeeded":
        attempt = store.begin_attempt(
            original.request_identity,
            binding,
            original.engine,
            original.model,
            11,
            lambda: store.binding_is_current(binding),
            retry=True,
        )
        assert attempt is not None
        assert store.start(attempt[0], 12, lambda: store.binding_is_current(binding))
        if terminal == "failed":
            assert store.finish(
                attempt[0],
                None,
                13,
                lambda: store.binding_is_current(binding),
                failure="invalid_output",
            )
        else:
            store.interrupt_recovered(13)
        prior_count = 2
    if pending:
        store.request_retry(binding.review_case_id, 14)
        assert (
            store.begin_attempt(
                original.request_identity,
                binding,
                original.engine,
                original.model,
                15,
                lambda: False,
            )
            is None
        )
        assert store.pending_retry(binding.review_case_id)
    service = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 16
    )
    candidate = service.prepare(
        report, binding, lambda: store.binding_is_current(binding)
    )
    if pending:
        assert candidate is not None and candidate.candidate_id != original.candidate_id
    else:
        assert candidate == (original if terminal == "succeeded" else None)
    assert len(calls) == (2 if pending else 1)
    assert repository._connection.execute(
        "SELECT count(*) FROM description_advice_attempts"
    ).fetchone() == (prior_count + int(pending),)
    assert not store.pending_retry(binding.review_case_id)
    assert (
        service.prepare(report, binding, lambda: store.binding_is_current(binding))
        == candidate
    )
    assert len(calls) == (2 if pending else 1)
    repository.close()


@pytest.mark.parametrize("origin", ["human", "automatic_policy"])
@pytest.mark.parametrize(
    "state",
    ["requested", "running", "failed", "daily_limit", "interrupted", "succeeded"],
)
def test_selected_advice_survives_retry(tmp_path, origin, state):
    from tests.support.description_advice import _prepared

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(candidate.candidate_id, binding, origin, "a" * 64, 11)
    assert decision is not None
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
    latest = None
    if state != "requested":
        assert store.start(attempt[0], 13, lambda: store.binding_is_current(binding))
    if state in {"failed", "daily_limit"}:
        assert store.finish(
            attempt[0],
            None,
            14,
            lambda: store.binding_is_current(binding),
            failure="unavailable" if state == "failed" else "daily_limit",
        )
    elif state == "interrupted":
        store.interrupt_recovered(14)
    elif state == "succeeded":
        latest = DescriptionAdviceCandidate.create(
            **{
                **candidate.model_dump(exclude={"candidate_id"}),
                "attempt_id": attempt[0],
                "created_at": 14,
            }
        )
        assert store.finish(
            attempt[0], latest, 14, lambda: store.binding_is_current(binding)
        )
    advice = store.read(binding.review_case_id)
    assert advice["state"] == ("failed" if state == "daily_limit" else state)
    assert advice["failure"] == (
        "unavailable"
        if state == "failed"
        else state
        if state in {"daily_limit", "interrupted"}
        else None
    )
    assert advice["candidate"] == (None if latest is None else latest.model_dump())
    assert advice["selection"]["decision_id"] == decision.decision_id
    assert (
        advice["selected_advice"]["candidate"]["candidate_id"] == candidate.candidate_id
    )
    assert advice["selected_advice"]["current"] is True
    assert store.authority_value(decision) is not None
    if latest is not None and origin == "human":
        with pytest.raises(ValueError, match="automatic admission unavailable"):
            store.admit(latest.candidate_id, binding, "automatic_policy", "b" * 64, 15)
        replacement = store.admit(latest.candidate_id, binding, "human", "c" * 64, 15)
        assert replacement.candidate_id == latest.candidate_id
    repository.close()
    reopened = open_repository(tmp_path / "reports.sqlite", create=False)
    retained = reopened.description_advice_store().read(binding.review_case_id)
    assert retained["selection"]["decision_id"] == (
        replacement.decision_id
        if latest is not None and origin == "human"
        else decision.decision_id
    )
    assert (
        retained["selected_advice"]["candidate"]["candidate_id"]
        == retained["selection"]["candidate_id"]
    )
    reopened.close()


@pytest.mark.parametrize("reselect", ["before", "after", "never"])
def test_disabled_task_cancellation_preserves_reselection_intent(tmp_path, reselect):
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from tests.support.description_advice import (
        DESCRIPTION_KEY,
        DESCRIPTION_MODEL,
        _prepared,
    )

    def reselect_adviser():
        access.configure_openrouter(
            expected_revision=3,
            api_key=DESCRIPTION_KEY,
            model=DESCRIPTION_MODEL,
            task="description_rewrite",
        )

    captured = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repo, report, _decision, access, calls: captured.append(
            (report, access, calls)
        ),
    )
    report, access, calls = captured[0]
    store.request_retry(binding.review_case_id, 20)
    access.select_none(expected_revision=2, task="description_rewrite")
    with pytest.raises(ValueError, match="retry unavailable"):
        store.request_retry(binding.review_case_id, 21)
    if reselect == "before":
        reselect_adviser()
    service = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 22
    )
    assert (
        service.prepare(report, binding, lambda: store.binding_is_current(binding))
        is None
    )
    assert repository._connection.execute(
        "SELECT count(*) FROM description_preparation_pending"
    ).fetchone() == ((1,) if reselect == "before" else (0,))
    if reselect == "after":
        reselect_adviser()
        assert repository._connection.execute(
            "SELECT count(*) FROM description_preparation_pending"
        ).fetchone() == (1,)
    assert len(calls) == 1
    repository.close()


def test_configured_unavailable_identity_keeps_pending_intent(tmp_path, monkeypatch):
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from tests.support.description_advice import (
        DESCRIPTION_KEY,
        DESCRIPTION_MODEL,
        _prepared,
    )

    def reselect_adviser():
        access.configure_openrouter(
            expected_revision=3,
            api_key=DESCRIPTION_KEY,
            model=DESCRIPTION_MODEL,
            task="description_rewrite",
        )

    captured = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repo, report, _decision, access, calls: captured.append(
            (report, access, calls)
        ),
    )
    report, access, calls = captured[0]
    store.request_retry(binding.review_case_id, 20)
    monkeypatch.setattr(access, "current_description_rewrite_identity", lambda: None)
    assert (
        DescriptionAdviceService(
            store, access, store.current_settings, lambda: 21
        ).prepare(report, binding, lambda: True)
        is None
    )
    assert store.pending_retry(binding.review_case_id)
    assert len(calls) == 1
    repository.close()


def test_disabled_late_success_keeps_history_without_resurrecting_continuation(
    tmp_path,
):
    from tests.support.description_advice import _prepared

    captured = []
    repository, store, binding, original, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repo, _report, _decision, access, _calls: (
            captured.append(access)
        ),
    )
    attempt = store.begin_attempt(
        original.request_identity,
        binding,
        original.engine,
        original.model,
        12,
        lambda: store.binding_is_current(binding),
        retry=True,
    )
    assert attempt is not None
    assert store.start(attempt[0], 13, lambda: store.binding_is_current(binding))
    _, fresh = _publish_successor(repository, binding)
    assert (
        store.begin_attempt(
            original.request_identity,
            fresh,
            original.engine,
            original.model,
            14,
            lambda: store.binding_is_current(fresh),
        )
        is None
    )
    captured[0].select_none(expected_revision=2, task="description_rewrite")
    store.consume_pending_if_unconfigured(fresh.review_case_id)
    candidate = DescriptionAdviceCandidate.create(
        **{
            **original.model_dump(exclude={"candidate_id"}),
            "attempt_id": attempt[0],
            "created_at": 15,
        }
    )
    assert store.finish(attempt[0], candidate, 15, lambda: False) is False
    assert repository._connection.execute(
        "SELECT count(*) FROM description_preparation_pending"
    ).fetchone() == (0,)
    assert (
        store.read(fresh.review_case_id)["candidate"]["candidate_id"]
        == candidate.candidate_id
    )
    assert store.read(fresh.review_case_id)["current"] is False
    repository.close()


@pytest.mark.parametrize(
    "candidate_present,failure",
    [
        (False, None),
        (True, "unavailable"),
        (True, "invalid_output"),
        (False, "unknown"),
    ],
)
def test_finish_rejects_inconsistent_success_failure_without_mutation(
    tmp_path, candidate_present, failure
):
    from tests.support.description_advice import _prepared

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    before = repository._connection.total_changes
    with pytest.raises(ValueError, match="failure mismatch"):
        store.finish(
            candidate.attempt_id,
            candidate if candidate_present else None,
            12,
            lambda: True,
            failure=failure,
        )
    assert repository._connection.total_changes == before
    assert store.read(binding.review_case_id)["state"] == "succeeded"
    repository.close()


def test_a_successor_carrying_the_owners_hold_admits_its_description_held(
    tmp_path,
):
    """F59 R10: the owner's authored description holds the field, and the hold
    follows the work to its successor. Automatic admission still records the
    successor's description, so the hold has a decision to hold and says so;
    nothing is written until Resume releases it. While held it is not pending
    either (R-D), so no pass resolves it into a failure and no permission offer
    counts it."""
    from types import SimpleNamespace

    from mechanical_librarian.adapters.field_effect_authority import (
        PersistedFieldEffectAuthority,
    )
    from mechanical_librarian.adapters.field_effect_fakes import (
        FakeBackupReadiness,
        FakeCapabilityObserver,
        FakeDependencyCurrentness,
        FakeForwardReevaluation,
        FakeTargetService,
    )
    from mechanical_librarian.adapters.field_effect_runtime import (
        PersistedEffectConsent,
    )
    from mechanical_librarian.application.continuous_field_effects import (
        ContinuousGuardedApplication,
    )
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from mechanical_librarian.application.field_effects import GuardedFieldApplication
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from tests.support.description_advice import _prepared

    access = []
    repository, store, binding, original, _ = _prepared(
        tmp_path, pipeline_probe=lambda *values: access.append(values[3])
    )
    owner = store.admit(original.candidate_id, binding, "human", "e" * 64, 11)
    assert (
        hold_token(repository, binding.review_case_id, "description")
        == owner.decision_id
    )
    report, fresh = _publish_successor(repository, binding)
    successor = fresh.review_case_id
    assert hold_token(repository, successor, "description") == owner.decision_id
    # Preparation projects the successor, which is where Resume is offered
    # from: the field is Automatic on it (ADR-0108).
    repository.persist_shadow_outcome(successor, 12)
    candidate = DescriptionAdviceService(
        store, access[0], store.current_settings, lambda: 12
    ).prepare(report, fresh, lambda: store.binding_is_current(fresh))
    assert candidate is not None
    decision = store.admit(
        candidate.candidate_id, fresh, "automatic_policy", "a" * 64, 15
    )
    assert decision.origin == "automatic_policy"
    field = next(
        value
        for value in InspectCurrentReviewCase(repository).run(successor)["fields"]
        if value["destination"] == "description"
    )
    assert (field["manual_hold"], field["human_decision"]) == (True, None)
    # The admitted automatic description is the field's evaluation.
    assert field["automatic_withheld_reason"] is None
    authority = PersistedFieldEffectAuthority(repository)
    with pytest.raises(FieldEffectError):
        authority.resolve(decision)

    def pending() -> tuple[list[object], list[object]]:
        documents = [
            document
            for document in repository.pending_field_effect_decision_documents(32)
            if json.loads(document)["decision_id"] == decision.decision_id
        ]
        counts = [
            row
            for row in repository.pending_field_effect_decision_counts()
            if row["destination"] == "description"
        ]
        return documents, counts

    assert pending() == ([], [])
    connection, library = repository._connection.execute(
        "SELECT connection_name,library_name FROM current_review_case_lineages "
        "WHERE review_case_id=?",
        (successor,),
    ).fetchone()
    repository.grant_field_effect_consents(connection, (library,), ("description",), 16)
    capabilities = FakeCapabilityObserver("c" * 64)
    application = GuardedFieldApplication(
        repository,
        FakeTargetService(),
        FakeBackupReadiness(),
        capabilities,
        authority,
        FakeDependencyCurrentness(),
        PersistedEffectConsent(repository),
        SimpleNamespace(),
        FakeForwardReevaluation(),
        lambda: 17,
    )
    scheduler = ContinuousGuardedApplication(
        repository,
        {(connection, library): application},
        {(connection, library): capabilities},
        authority,
        ((connection, library),),
        lambda: 17,
        lambda *_: None,
    )
    assert scheduler.schedule() == 0
    assert scheduler.activity()["last_failure"] is None
    assert repository._connection.execute(
        "SELECT count(*) FROM field_effects WHERE decision_id=?",
        (decision.decision_id,),
    ).fetchone() == (0,)
    assert resume(repository, successor, "description", 18)
    documents, counts = pending()
    assert len(documents) == 1
    assert [(row["origin"], row["count"]) for row in counts] == [("automatic", 1)]
    assert authority.resolve(decision).decision_value == {
        "kind": "text",
        "value": "Authored synthetic description.",
    }
    repository.close()


def test_a_matching_check_reuses_description_advice_and_makes_no_model_request(
    tmp_path,
):
    """Description advice does not depend on Book matching, so a matching
    check's projection reuses what exists and never asks the model, even
    for a request with no earlier attempt or with a pending retry (#1355)."""
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessApplicationError,
    )
    from mechanical_librarian.domain.description_advice import (
        DescriptionAdviceSettings,
        description_digest,
    )
    from tests.support.description_advice import _prepared

    captured = []
    repository, store, binding, original, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, report, _decision, access, calls: (
            captured.append((report, access, calls))
        ),
    )
    report, access, calls = captured[0]

    def refuse():
        raise AssertionError("model request during a matching check")

    access.dispatch_description_rewrite = refuse

    def attempts() -> int:
        return repository._connection.execute(
            "SELECT count(*) FROM description_advice_attempts"
        ).fetchone()[0]

    before = attempts()
    service = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 20
    )
    current = lambda: store.binding_is_current(binding)  # noqa: E731
    # An earlier candidate is reused, even with a retry pending.
    store.request_retry(binding.review_case_id, 19)
    reused = service.prepare(report, binding, current, reuse_only=True)
    assert reused is not None and reused.candidate_id == original.candidate_id
    assert store.pending_retry(binding.review_case_id)
    # A request with no earlier attempt starts none.
    settings = DescriptionAdviceSettings(remove_marketing=False)
    store.bind_settings(settings)
    fresh = binding.model_copy(
        update={"preferences_digest": description_digest(settings.model_dump())}
    )
    assert (
        service.prepare(
            report, fresh, lambda: store.binding_is_current(fresh), reuse_only=True
        )
        is None
    )
    assert attempts() == before
    assert len(calls) == 1

    # One an earlier day's limit left out keeps saying so: only a preparation
    # that may ask asks it again (#2798).
    def limited(_identity, *, owner=False):
        raise ReviewerAccessApplicationError("daily_limit")

    access.dispatch_description_rewrite = limited
    shown = lambda: store.binding_is_current(fresh)  # noqa: E731
    assert service.prepare(report, fresh, shown) is None
    access.dispatch_description_rewrite = refuse
    repository._connection.execute("DELETE FROM current_description_advice")
    next_day = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 86_420
    )
    assert next_day.prepare(report, fresh, shown, reuse_only=True) is None
    assert store.read(fresh.review_case_id)["failure"] == "daily_limit"
    assert attempts() == before + 1

    # One that failed for any other reason waits for the owner's Try again,
    # however many days pass.
    repository._connection.execute(
        "UPDATE description_advice_attempts SET failure='unavailable' "
        "WHERE failure='daily_limit'"
    )
    assert next_day.prepare(report, fresh, shown) is None
    assert store.read(fresh.review_case_id)["failure"] == "unavailable"
    assert attempts() == before + 1
    repository.close()


def test_an_owner_answer_without_an_authored_description_holds_later_advice(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    """ADR-0085 Amendment 1: an owner's answer on the description holds the
    field even where the case has no automatic or authored description, so a
    later reading's automatic advice is recorded but never written until
    Resume. Before the amendment the answer set no hold, and the later
    reading's advice was admitted and written over the owner's choice."""
    from tests.support.description_advice import description_set_to_automatic

    description_set_to_automatic(monkeypatch)
    from mechanical_librarian.adapters.field_effect_authority import (
        PersistedFieldEffectAuthority,
    )
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from mechanical_librarian.domain.human_decision import HumanDecision
    from mechanical_librarian.domain.review_case import ReviewCase
    from tests.support.description_advice import _prepared

    access = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        automatic_policy=("cover_order", "fixed_source_order"),
        pipeline_probe=lambda *values: access.append(values[3]),
    )
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(binding.review_case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "description"
    )
    owner = HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="description",
        actor="owner",
        outcome="keep_current",
        selected_value=None,
        idempotency_key="owner-keeps-description",
        occurred_at=11,
    )
    repository.record_human_decision(owner)
    assert repository._connection.execute(
        "SELECT count(*) FROM current_description_decisions"
    ).fetchone() == (0,)
    assert (
        hold_token(repository, binding.review_case_id, "description")
        == owner.decision_id
    )
    report, fresh = _publish_successor(repository, binding)
    assert (
        hold_token(repository, fresh.review_case_id, "description") == owner.decision_id
    )
    candidate = DescriptionAdviceService(
        store, access[0], store.current_settings, lambda: 12
    ).prepare(report, fresh, lambda: store.binding_is_current(fresh))
    assert candidate is not None
    decision = store.admit(
        candidate.candidate_id, fresh, "automatic_policy", "a" * 64, 15
    )
    with pytest.raises(FieldEffectError):
        PersistedFieldEffectAuthority(repository).resolve(decision)
    assert decision.to_json() not in repository.pending_field_effect_decision_documents(
        32
    )
    repository.close()


def test_a_pinned_description_admits_no_automatic_advice(tmp_path):
    """ADR-0085 Amendment 2 (#1346, AC8 and AC15): a pin the record keeps for
    the work keeps automatic advice out of the description on a later case,
    while the owner's own advice choice is still admitted and ends the pin.
    An answer without a pin refuses no automatic admission (the test above),
    so only the pin can refuse it."""
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from mechanical_librarian.domain.human_decision import HumanDecision
    from mechanical_librarian.domain.review_case import ReviewCase
    from tests.support.description_advice import _prepared

    access = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        automatic_policy=("cover_order", "fixed_source_order"),
        pipeline_probe=lambda *values: access.append(values[3]),
    )
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(binding.review_case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "description"
    )
    pin = HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="description",
        actor="owner",
        outcome="pin",
        selected_value=None,
        idempotency_key="owner-pins-description",
        occurred_at=11,
    )
    repository.record_human_decision(pin)
    report, fresh = _publish_successor(repository, binding)

    def hold() -> dict[str, object]:
        """The record's description answer for the work, and its pin."""
        answer, pinned = repository._connection.execute(
            "SELECT answer_id,pin_fingerprint FROM owner_field_answers "
            "WHERE destination='description'"
        ).fetchone()
        return {"decision_id": answer, "pin": pinned}

    assert hold()["decision_id"] == pin.decision_id
    assert hold()["pin"] is not None
    candidate = DescriptionAdviceService(
        store, access[0], store.current_settings, lambda: 12
    ).prepare(report, fresh, lambda: store.binding_is_current(fresh))
    assert candidate is not None
    with pytest.raises(ValueError, match="automatic admission unavailable"):
        store.admit(candidate.candidate_id, fresh, "automatic_policy", "a" * 64, 15)
    assert repository._connection.execute(
        "SELECT (SELECT count(*) FROM owner_authored_descriptions WHERE review_case_id=?)"
        "+(SELECT count(*) FROM automatic_description_decisions WHERE review_case_id=?)",
        (fresh.review_case_id,) * 2,
    ).fetchone() == (0,)
    owner = store.admit(candidate.candidate_id, fresh, "human", "b" * 64, 16)
    assert owner.origin == "human"
    assert (hold()["decision_id"], hold()["pin"]) == (owner.decision_id, None)
    repository.close()


@pytest.mark.parametrize("beneath", ["keep_current", "nothing", "nothing_repeated"])
def test_a_pin_never_reopens_a_description_choice(tmp_path, beneath):
    """ADR-0085 Amendment 2 (#1346, K-D11): where the owner's advice choice
    stands on the description, alone or over an earlier answer, a pin is
    refused. Accepting it would drop the advice choice, so the chosen text
    would never be written, and would make an earlier answer the field's
    decision again. The same holds on a description every source repeats
    (#1912)."""
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase
    from mechanical_librarian.domain.human_decision import (
        HumanDecision,
        HumanDecisionError,
    )
    from mechanical_librarian.domain.review_case import ReviewCase
    from tests.support.description_advice import (
        _prepared,
        _preserved_description_report,
    )

    repository, store, binding, original, _ = _prepared(
        tmp_path,
        report_override=_preserved_description_report()
        if beneath == "nothing_repeated"
        else None,
    )
    connection = repository._connection
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(binding.review_case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "description"
    )

    def owner(outcome: str, at: int) -> HumanDecision:
        return HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="description",
            actor="owner",
            outcome=outcome,
            selected_value=None,
            idempotency_key=f"owner-{outcome.replace('_', '-')}-description",
            occurred_at=at,
        )

    def state() -> tuple[object, ...]:
        return (
            connection.execute(
                "SELECT review_case_id,decision_id FROM current_description_decisions"
            ).fetchall(),
            connection.execute(
                "SELECT decision_id FROM human_decisions ORDER BY ordinal"
            ).fetchall(),
            connection.execute("SELECT * FROM owner_field_answers").fetchall(),
            repository.pending_field_effect_decision_documents(32),
        )

    if beneath == "keep_current":
        repository.record_human_decision(owner("keep_current", 11))
    chosen = store.admit(original.candidate_id, binding, "human", "e" * 64, 12)
    before = state()
    assert before[0] == [(binding.review_case_id, chosen.decision_id)]
    # The advice choice is the description's pending write.
    assert chosen.to_json() in repository.pending_field_effect_decision_documents(32)
    assert (
        hold_token(repository, binding.review_case_id, "description")
        == chosen.decision_id
    )
    with pytest.raises(HumanDecisionError) as refused:
        repository.record_human_decision(owner("pin", 13))
    assert refused.value.code == "pin_change_waiting"
    assert state() == before
    description = next(
        field
        for field in InspectCurrentReviewCase(repository).run(binding.review_case_id)[
            "fields"
        ]
        if field["destination"] == "description"
    )
    assert description["pin_control"] == {"pin": "change_waiting", "unpin": False}
    repository.close()


def test_a_report_with_nothing_to_advise_removes_its_pending_request(tmp_path):
    """A report with no provider description for its work can never be
    advised, so its pending request goes instead of waiting for good (#2062)."""
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from tests.support.description_advice import _prepared
    from tests.support.level_answers import _refused, _report, _synopsis

    captured = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, report, _decision, access, calls: (
            captured.append((report, access, calls))
        ),
    )
    report, access, calls = captured[0]
    store.request_retry(binding.review_case_id, 20)
    service = DescriptionAdviceService(
        store, access, store.current_settings, lambda: 21
    )
    # Its only description is a refused answer's, so nothing can be advised.
    unadvisable = _report(_refused(_synopsis()))
    assert service.prepare(unadvisable, binding, lambda: True) is None
    assert repository._connection.execute(
        "SELECT count(*) FROM description_preparation_pending"
    ).fetchone() == (0,)
    assert len(calls) == 1
    repository.close()


def _store_description(repository, selection: object) -> None:
    """Save a description selection directly, prices off."""
    from mechanical_librarian.adapters.persistence.documents import _canonical_json
    from mechanical_librarian.domain.reviewer_access import ReviewerAccessDocument

    revision, document = repository._connection.execute(
        "SELECT revision,document FROM reviewer_access WHERE singleton=1"
    ).fetchone()
    stored = ReviewerAccessDocument.model_validate_json(document).model_copy(
        update={
            "revision": revision + 1,
            "description_rewrite": selection,
            "description_metadata": None,
        }
    )
    ReviewerAccessDocument.model_validate(stored.model_dump())
    repository._connection.execute(
        "UPDATE reviewer_access SET revision=?,document=? WHERE singleton=1",
        (stored.revision, _canonical_json(stored.model_dump())),
    )


def _pending(repository) -> int:
    return repository._connection.execute(
        "SELECT count(*) FROM description_preparation_pending"
    ).fetchone()[0]


def _revision(repository) -> int:
    return repository._connection.execute(
        "SELECT revision FROM reviewer_access WHERE singleton=1"
    ).fetchone()[0]


def test_a_lab_description_is_configured_and_an_off_one_is_not(tmp_path):
    """A lab description selection asks for description work like an
    OpenRouter one: another task's write asks, a retry is accepted and
    pending work stays. With the task off, the same calls ask for nothing,
    refuse the retry and consume what was pending (ADR-0109 s2)."""
    from mechanical_librarian.adapters.persistence.description_advice import (
        request_description_preparation,
    )
    from mechanical_librarian.domain.reviewer_access import OpenAITaskSelection
    from tests.support.description_advice import _prepared

    captured = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        pipeline_probe=lambda _repository, _report, _decision, access, _calls: (
            captured.append(access)
        ),
    )
    access = captured[0]
    case_id = binding.review_case_id

    _store_description(
        repository, OpenAITaskSelection(engine="openai", family="gpt_luna")
    )
    repository._connection.execute("DELETE FROM description_preparation_pending")
    access.select_none(expected_revision=_revision(repository))
    assert _pending(repository) >= 1
    store.request_retry(case_id, 20)
    store.consume_pending_if_unconfigured(case_id)
    assert _pending(repository) >= 1

    _store_description(repository, None)
    # Another task's write asks for no description work.
    repository._connection.execute("DELETE FROM description_preparation_pending")
    access.select_none(expected_revision=_revision(repository))
    assert _pending(repository) == 0
    # A retry that could never run is refused.
    with pytest.raises(ValueError, match="retry unavailable"):
        store.request_retry(case_id, 21)
    assert _pending(repository) == 0
    # Pending work left from before is consumed.
    request_description_preparation(repository._connection, 22, review_case_id=case_id)
    assert _pending(repository) == 1
    store.consume_pending_if_unconfigured(case_id)
    assert _pending(repository) == 0
    repository.close()


def test_an_owner_choice_records_its_question(tmp_path):
    """The owner's choice records the question it answers (ADR-0108, step
    5): the advice request it was advised for and the description the case
    read. The record holds the same halves, and the check asks the same
    question of the case."""
    from mechanical_librarian.adapters.persistence.description_advice import (
        description_request_digests,
    )
    from mechanical_librarian.domain.decision_question import DecisionQuestion
    from mechanical_librarian.domain.human_decision import case_target_part
    from mechanical_librarian.domain.metadata_report import MetadataReport
    from mechanical_librarian.domain.review_case import ReviewCase
    from tests.support.description_advice import _prepared

    repository, store, binding, candidate, _ = _prepared(tmp_path, automatic=False)
    decision = store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
    (document,) = repository._connection.execute(
        "SELECT document FROM review_cases WHERE review_case_id=?",
        (binding.review_case_id,),
    ).fetchone()
    target = case_target_part(ReviewCase.from_json(document), "description")
    question = (candidate.request_digest, target, None)
    assert (
        repository._connection.execute(
            "SELECT offer_digest,seen_target_digest,carried_from "
            "FROM owner_authored_description_questions WHERE decision_id=?",
            (decision.decision_id,),
        ).fetchone()
        == question
    )
    assert (
        repository._connection.execute(
            "SELECT offer_digest,seen_target_digest FROM owner_field_answers "
            "WHERE answer_id=?",
            (decision.decision_id,),
        ).fetchone()
        == question[:2]
    )
    # The check asks the same question of this case, and the field offers
    # the owner a choice.
    case = ReviewCase.from_json(document)
    asked = (DecisionQuestion(candidate.request_digest, target), True)
    assert store.carry_question(case, candidate.request_digest) == asked
    # An answer to an earlier release's wording is asked under its own; one
    # to another question is not (#2973).
    report = MetadataReport.from_json(
        repository._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (binding.report_id,),
        ).fetchone()[0]
    )
    current, *earlier = description_request_digests(
        report, store.current_settings().cleanup()
    )
    assert current == candidate.request_digest and earlier
    for digest in earlier:
        assert store.carry_question(case, digest) == (
            DecisionQuestion(digest, target),
            True,
        )
    assert store.carry_question(case, "0" * 64) == asked


@pytest.mark.parametrize("origin", ["human", "automatic_policy"])
@pytest.mark.parametrize("listed", [True, False], ids=["listed", "left_out"])
def test_a_decision_writes_after_a_rewording_that_lists_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: str, listed: bool
):
    """Advice stays current, and its decision writes, once a release rewords
    the instruction and lists the one it answered; without that it is stale
    (#2973, ADR-0108, ADR-0115)."""
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from tests.support.description_advice import _prepared
    from tests.support.description_wording import reword

    _, store, binding, candidate, _ = _prepared(
        tmp_path, automatic=origin == "automatic_policy"
    )
    decision = store.admit(candidate.candidate_id, binding, origin, "a" * 64, 11)
    written = store.authority_value(decision)
    reword(monkeypatch, listed=listed)
    assert store.read(binding.review_case_id)["current"] is listed
    if listed:
        assert store.authority_value(decision) == written
    else:
        with pytest.raises(FieldEffectError, match="authority_binding"):
            store.authority_value(decision)


def test_a_recording_admission_refusal_asks_no_description_question():
    """An audiobook whose recording is not admitted has no advice request,
    so a chosen description has no question to be carried against."""
    from mechanical_librarian.adapters.persistence.description_advice import (
        description_request_digests,
    )
    from mechanical_librarian.domain.description_advice import DescriptionPreferences
    from tests.support.audiobook_synopsis import synopsis_report

    with pytest.raises(ValueError, match="recording admission"):
        description_request_digests(synopsis_report(), DescriptionPreferences())
