"""A description the owner wrote or chose, before and after a regeneration."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.description_advice import DescriptionAdviceService
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import openrouter_profile
from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceBinding,
    DescriptionAdviceCandidate,
    DescriptionAdviceSettings,
    description_digest,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.description_advice import (
    DescriptionOpenRouter,
    _description_candidate,
    select_openrouter_description,
)
from tests.support.prepared_library import Library, applier, current_proposal, planned
from tests.support.proposal_evidence import _report as _proposal_report
from tests.support.proposal_evidence import _target_work_candidate, _target_work_report

_ITEM = "item-70"


# What Audiobookshelf holds, what the source offers, and the adviser's text.
_CURRENT = "An earlier description of the work."


_OFFERED = "A qualified description."


_CHOSEN = "Ōwner-chosen synthetic description."


_SETTINGS = DescriptionAdviceSettings(automatic_application=True)


_CHOSEN_AT = 700


def _book(
    *,
    current: str = _CURRENT,
    offered: str | None = _OFFERED,
    publisher: str | None = None,
) -> MetadataReport:
    """The work as a reading reports it: the description it holds, the one
    its source offers (none with ``offered`` None), and with ``publisher`` an
    unrelated field changed."""
    candidate = (
        _description_candidate("catalogue", "edition-1", "work-1", offered)
        if offered is not None
        else _target_work_candidate("catalogue", "edition-1", "work-1")
    )
    if offered is None:
        candidate = replace(
            candidate,
            claims=tuple(
                claim
                for claim in candidate.claims
                if claim.kind is not ClaimKind.DESCRIPTION
            ),
        )
    base = _target_work_report((("catalogue", "hardcover", (candidate,), True),))
    fields = tuple(
        TargetField(field.destination, TargetFieldState.VALUE, current, restorable=True)
        if field.destination is TargetDestination.DESCRIPTION
        else TargetField(field.destination, TargetFieldState.VALUE, publisher)
        if publisher is not None and field.destination is TargetDestination.PUBLISHER
        else field
        for field in base.target.fields
    )
    report = _proposal_report(
        fields=fields, local_claims=base.local_claims, providers=base.providers
    )
    return MetadataReport.create(
        target=replace(report.target, item=_ITEM),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
    )


def _advising(text: str) -> Callable[..., str]:
    """An OpenRouter adviser that answers ``text`` as ready."""

    def advise(
        _profile: bytes,
        instruction: bytes,
        inputs: bytes,
        schema: bytes,
        _images: object,
    ) -> str:
        request = ContainedReviewRequest(
            instruction.decode(), inputs.decode(), schema.decode()
        )
        return canonical_json(
            {
                "request_sha256": request.digest,
                "result": {"description": text, "disposition": "ready"},
            }
        )

    return advise


def _store(library: Library, settings: DescriptionAdviceSettings = _SETTINGS) -> Any:
    """The description store with this run's settings and model identities
    bound, as composition binds them at each start."""
    store = library.root.description_advice_store()
    store.bind_settings(settings)
    store.bind_identity(
        lambda engine, model: (
            (model, hashlib.sha256(openrouter_profile(model)).hexdigest())
            if engine == "openrouter" and model is not None
            else None
        )
    )
    return store


def _read(library: Library, report: MetadataReport, at: int) -> str:
    """Read the work as a scan does: published, proposed at the ledger's
    epoch, admitted and projected, so the question check runs on its case."""
    repository = library.root
    current = repository._connection.execute(
        "SELECT report_id FROM current_metadata_reports WHERE item_id=?", (_ITEM,)
    ).fetchone()
    repository.publish(report, lambda: True, current and current[0])
    proposal = current_proposal(repository, report)
    repository.publish_proposal(proposal)
    admitted = json.loads(repository.admit_review_case(proposal))
    assert admitted["status"] in {"admitted", "superseded"}, admitted
    case_id = str(admitted["review_case_id"])
    repository.reconcile_case_level(case_id, at)
    repository.persist_shadow_outcome(case_id, at)
    return case_id


def _access(library: Library, runner: Callable[..., str]) -> ReviewerAccessOperations:
    """Reviewer access over the store as it is now open, with the adviser
    the owner selected answering through ``runner``."""
    return ReviewerAccessOperations(
        library.root.reviewer_access_store(),
        openrouter_factory=lambda _key, selected: DescriptionOpenRouter(
            selected, runner
        ),
    )


def _binding(
    library: Library, case_id: str, access: ReviewerAccessOperations, store: Any
) -> DescriptionAdviceBinding:
    case = ReviewCase.from_json(
        library.root._connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?", (case_id,)
        ).fetchone()[0]
    )
    return DescriptionAdviceBinding(
        review_case_id=case_id,
        report_id=case.report_id,
        proposal_set_id=case.proposal_set_id,
        target_fingerprint=case.target_fingerprint,
        policy_generation=library.generation(),
        access_revision=access.read().revision,
        preferences_digest=description_digest(store.current_settings().model_dump()),
    )


def _advise(
    library: Library,
    case_id: str,
    report: MetadataReport,
    runner: Callable[..., str],
    at: int,
) -> tuple[DescriptionAdviceCandidate, DescriptionAdviceBinding]:
    """Prepare the case's description advice through the real service."""
    access = _access(library, runner)
    store = _store(library)
    binding = _binding(library, case_id, access, store)
    candidate = DescriptionAdviceService(
        store, access, store.current_settings, lambda: at
    ).prepare(report, binding, lambda: store.binding_is_current(binding))
    assert candidate is not None
    return candidate, binding


def _choose(
    library: Library, report: MetadataReport, at: int = _CHOSEN_AT
) -> tuple[str, str]:
    """Read the work, prepare its advice and record the owner's choice of it
    through the real command. Returns the case and the chosen description."""
    select_openrouter_description(library.root, _advising(_CHOSEN))
    case_id = _read(library, report, at)
    candidate, binding = _advise(library, case_id, report, _advising(_CHOSEN), at)
    chosen = json.loads(
        library.root.record_authored_description_decision(
            candidate.candidate_id,
            binding,
            description_digest({"chosen": case_id, "at": at}),
            at + 1,
        )
    )
    return case_id, str(chosen["decision_id"])


def _outcome(library: Library, answer: str, case_id: str) -> tuple[str, str | None]:
    (row,) = library.root._connection.execute(
        "SELECT outcome,carried_decision_id FROM carry_outcomes "
        "WHERE answer_id=? AND review_case_id=?",
        (answer, case_id),
    ).fetchall()
    return str(row[0]), row[1]


def _description_plans(library: Library) -> dict[str, Any]:
    return {
        decision: operation
        for decision, operation in planned(library).items()
        if operation.plan.work_id == _ITEM
        and operation.plan.destination == "description"
    }


def _written(library: Library, tmp_path: Path, at: int) -> list[tuple[str, object]]:
    """Plan under consent and send every planned description write of the
    work through the guarded application; returns what the target got."""
    scheduler, service, target = applier(library, tmp_path / f"writes-{at}")
    sent: list[tuple[str, object]] = []
    real = target.apply

    def apply(plan: Any) -> Any:
        sent.append((plan.authority.decision_id, plan.desired_value))
        return real(plan)

    target.apply = apply  # type: ignore[method-assign]  # reason: record each write the target receives.
    library.now[0] = at
    scheduler.schedule()
    for operation in _description_plans(library).values():
        if library.root.get_field_effect(operation.plan.plan_id).state == "planned":
            target.seed(operation.plan)
            assert service.apply(operation.plan.plan_id).state == "verified"
    return sent
