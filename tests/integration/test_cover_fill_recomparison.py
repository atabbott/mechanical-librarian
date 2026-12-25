"""An unwritten automatic cover fill is planned again on a new comparison (#2329).

One ebook with a known-empty cover is prepared under Automatic covers, so the
stage fills it and the fill is Automatic's pending decision. The cover is then
compared again through the real cover consideration service: after a cover
reviewer save (#2291), after a lookup that started and finished, after a save
of another policy setting or of Book matching, and at later readings that admit
a new case. Each time the new comparison decides again:
the same picture is the pending fill, on the current comparison, superseding
the earlier selection and withdrawing its waiting write, and the cover is not
in Attention. A fill whose write has started is left as it is, and so is a
fill admitted again on its own comparison.
"""

from __future__ import annotations

import json
from contextlib import AbstractContextManager
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import cover_considerations
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.cover_evidence import CoverSourceState
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetFieldState,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.integration.test_cover_choice_carry import _attention, _pending, _read_again
from tests.integration.test_cover_rules_activation import (
    _planned,
    _Prepared,
    _prepared,
    _reprepare,
    _selections,
    _service,
    _stage,
    _started,
)
from tests.support.cover_reviewer_results import _observer_result
from tests.support.prepared_library import current_proposal
from tests.unit.test_shadow_outcome_persistence import (
    _pipeline_configuration,
    _test_reviewer_access,
)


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


def _later_reading(report: MetadataReport, name: str) -> MetadataReport:
    """A later reading of the same work that still offers the same picture."""
    sources = report.cover_sources
    if name == "no_timeout":
        sources = tuple(s for s in sources if s.state is not CoverSourceState.TIMEOUT)
    else:
        sources = tuple(
            s for s in sources if s.artifact is None or s.artifact.width != 200
        )
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=sources,
    )


def test_a_fill_is_planned_again_at_each_later_reading(tmp_path: Path) -> None:
    # On a new case only the candidate's opaque reference differs in its
    # rank, so before #2329 the fill returned only when that reference
    # sorted first. Two readings cover both orders.
    with _empty_cover(tmp_path) as prepared:
        repository = prepared.repository
        before = _fill(repository, prepared.review_case_id)
        previous = prepared.report
        orders = set()
        for name in ("no_small", "no_timeout"):
            report = _later_reading(prepared.report, name)
            later, _ = _read_again(prepared.root, repository, report, previous)
            previous = report
            assert later.review_case_id != prepared.review_case_id
            after = _fill(repository, later.review_case_id)
            _replaced(before, after)
            assert after["rank_key"][:6] == before["rank_key"][:6]
            orders.add(after["rank_key"][6] < before["rank_key"][6])
            before = after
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
