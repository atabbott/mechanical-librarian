"""An owner's chosen description kept across a new reading (#2153; ADR-0108,
"The question check", step 5).

One more work of the prepared library holds a description its source offers
a different text for, so the field offers a choice. The owner chooses the
adviser's text through the real service and command; the work is then read
again through the real publication, admission and projection, after a real
`regenerate-derived` run or an ordinary read, so the question check runs on
its first new case. The guarded application then plans and writes through
the fake target. Every test ends with the record equal to the ledger's fold.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import (
    description_advice as description_advice_store,
)
from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.description_advice import (
    validate_description_history,
)
from mechanical_librarian.adapters.persistence.question_check import (
    record_carry_outcome,
    validate_carry_outcomes,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.description_advice import DescriptionAdviceService
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import openrouter_profile
from mechanical_librarian.domain.description_advice import (
    AuthoredDescriptionDecision,
    DescriptionAdviceBinding,
    DescriptionAdviceCandidate,
    DescriptionAdviceSettings,
    description_digest,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import HumanDecision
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
from tests.support.ledger_partition import rewrite
from tests.support.owner_field_record import assert_record_recomputes, resume
from tests.support.prepared_library import (
    Library,
    accept,
    applier,
    current_proposal,
    planned,
    prepared,
    regenerate,
)
from tests.support.proposal_evidence import (
    _report as _proposal_report,
)
from tests.support.proposal_evidence import (
    _target_work_candidate,
    _target_work_report,
)

_ITEM = "item-70"
# What Audiobookshelf holds, what the source offers, and the adviser's text.
_CURRENT = "An earlier description of the work."
_OFFERED = "A qualified description."
_CHOSEN = "Ōwner-chosen synthetic description."
_OTHER_MODEL = "anthropic/claude-sonnet-5"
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


def _never(*_args: object) -> str:
    pytest.fail("the question check asked the reviewer")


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


def _activity(library: Library) -> list[tuple[object, ...]]:
    """The work's description rows in Activity, oldest first."""
    page = library.root.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=100
    )
    return sorted(
        (
            str(row.get("origin")),
            str(row.get("event_type")),
            str(row.get("state")),
            str(row.get("change_id")),
        )
        for row in page["events"]
        if row.get("work_id") == _ITEM and row.get("destination") == "description"
    )


def _description_plans(library: Library) -> dict[str, Any]:
    return {
        decision: operation
        for decision, operation in planned(library).items()
        if operation.plan.work_id == _ITEM
        and operation.plan.destination == "description"
    }


def _again(library: Library, path: str, at: int) -> str:
    """The work read again: after `regenerate-derived` (the ledger names
    another derived partition; the command needs no flag), or an ordinary
    read whose report changes only its publisher."""
    if path == "regeneration":
        lines = regenerate(library, at)
        assert "  Descriptions you chose that are not yet in Audiobookshelf: 1." in (
            " ".join(lines)
        )
        _store(library)
        return _read(library, _book(), at + 2)
    return _read(library, _book(publisher=f"Publisher read at {at}"), at)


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


@pytest.mark.parametrize(
    "path", ["regeneration", "reread"], ids=["regeneration", "reread"]
)
def test_an_unwritten_description_is_kept_and_written_once(
    tmp_path: Path, path: str
) -> None:
    """AC1 and AC2: the same question on the next case carries the chosen
    description. Attention does not ask it, the case page shows the owner's
    text as current, Automatic stays off it, nothing plans before consent,
    and after consent the carried row alone plans and writes the text once."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        case_id = _again(library, path, 900)
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == "carried" and carried is not None
        assert (case_id, "description") not in library.attention()
        # The case page, once advice is prepared on the new case.
        candidate, binding = _advise(library, case_id, _book(), _advising(_CHOSEN), 910)
        store = _store(library)
        page = store.read(case_id)
        assert page is not None and page["selection"] is not None
        assert page["selection"]["decision_id"] == carried
        selected = page["selected_advice"]
        assert selected["current"] is True and selected["visible_text"] == _CHOSEN
        # Automatic never decides the description the owner's choice holds:
        # it is refused, and no automatic description decision exists to be
        # pending.
        with pytest.raises(ValueError, match="automatic admission unavailable"):
            store.admit(
                candidate.candidate_id, binding, "automatic_policy", "c" * 64, 911
            )
        assert library.root._connection.execute(
            "SELECT count(*) FROM automatic_description_decisions"
        ).fetchone() == (0,)
        # Nothing plans before consent.
        assert _written(library, tmp_path, 920) == []
        assert _description_plans(library) == {}
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 921
        )
        assert _written(library, tmp_path, 922) == [(carried, _CHOSEN)]
        assert set(_description_plans(library)) == {carried}
        # Activity: the owner's recorded choice and the write, and no row of
        # the carried copy.
        owner = [row for row in _activity(library) if row[0] == "human"]
        assert [row[2] for row in owner].count("recorded") == 1
        assert ("human", "review", "recorded", chosen) in owner
        assert [row[2] for row in owner].count("verified") == 1
        assert all(row[3] != carried for row in owner)
        # Written: nothing is planned again.
        assert _written(library, tmp_path, 923) == []
        assert_record_recomputes(library.root._connection)


@pytest.mark.parametrize(
    ("change", "outcome"),
    [
        ("sources", "question_changed"),
        ("cleanup", "question_changed"),
        ("target", "target_changed"),
        ("nothing_to_advise", "question_changed"),
    ],
    ids=["sources", "cleanup", "target", "nothing_to_advise"],
)
def test_a_changed_question_asks_the_description_again(
    tmp_path: Path, change: str, outcome: str
) -> None:
    """AC3: other source descriptions, other cleanup choices, another
    description in Audiobookshelf, or a reading with nothing to advise (the
    outcome a recording admission refusal shares; the units prove that
    refusal and a field that no longer offers a choice) ask the description
    again: no carried row, no plan and no write, while History
    keeps the original's row and text."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        if change == "cleanup":
            _store(library, _SETTINGS.model_copy(update={"remove_marketing": False}))
        report = {
            "sources": _book(offered="Another source description."),
            "cleanup": _book(publisher="Publisher read again"),
            "target": _book(current="A description edited in Audiobookshelf."),
            "nothing_to_advise": _book(offered=None),
        }[change]
        case_id = _read(library, report, 900)
        assert _outcome(library, chosen, case_id) == (outcome, None)
        if change != "nothing_to_advise":
            assert (case_id, "description") in library.attention()
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 921
        )
        assert _written(library, tmp_path, 922) == []
        history = [
            (row[0], json.loads(row[1])["output"]["description"])
            for row in library.root._connection.execute(
                "SELECT decision_id,candidate_document FROM owner_authored_descriptions"
            )
        ]
        assert history == [(chosen, _CHOSEN)]
        assert_record_recomputes(library.root._connection)


def test_a_new_reviewer_model_still_carries(tmp_path: Path) -> None:
    """AC4: after the choice the owner picks another description model. The
    question names no reviewer, so the next reading carries the choice and
    writes it; advice prepared there under the new model leaves the owner's
    choice shown and current, and Automatic still may not decide."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        newer = _advising("A newer model's description.")
        select_openrouter_description(library.root, newer, _OTHER_MODEL)
        case_id = _again(library, "regeneration", 900)
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == "carried" and carried is not None
        candidate, binding = _advise(library, case_id, _book(), newer, 910)
        assert candidate.model == _OTHER_MODEL
        store = _store(library)
        page = store.read(case_id)
        assert page is not None and page["selection"]["decision_id"] == carried
        assert page["selected_advice"]["current"] is True
        assert page["selected_advice"]["visible_text"] == _CHOSEN
        assert page["visible_text"] == "A newer model's description."
        with pytest.raises(ValueError, match="automatic admission unavailable"):
            store.admit(
                candidate.candidate_id, binding, "automatic_policy", "c" * 64, 911
            )
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 921
        )
        assert _written(library, tmp_path, 922) == [(carried, _CHOSEN)]
        assert_record_recomputes(library.root._connection)


def test_the_check_sends_no_reviewer_request(tmp_path: Path) -> None:
    """AC6: after the choice the reviewer is one that fails the test if it
    is asked anything. The run, the reading, the carry, the plan and the
    write all go ahead without it."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        select_openrouter_description(library.root, _never)
        case_id = _again(library, "regeneration", 900)
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == "carried"
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 921
        )
        assert _written(library, tmp_path, 922) == [(carried, _CHOSEN)]
        assert_record_recomputes(library.root._connection)


def test_a_description_chosen_before_format_3_is_asked_again_once(
    tmp_path: Path,
) -> None:
    """AC5: a choice with no question, as the earlier producer left it, is
    asked again on the next reading; the owner's next choice keeps its
    question, so the reading after that carries it."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        library.close()
        assert library.database is not None
        assert (
            rewrite(
                library.database, "DELETE FROM owner_authored_description_questions"
            )
            == 1
        )
        assert (
            rewrite(
                library.database,
                "UPDATE owner_field_answers SET offer_digest=NULL,"
                "seen_target_digest=NULL WHERE source='authored_description'",
            )
            == 1
        )
        library.reopen()
        _store(library)
        assert_record_recomputes(library.root._connection)
        report = _book(publisher="Publisher read once")
        case_id = _read(library, report, 900)
        assert _outcome(library, chosen, case_id) == ("asked_again", None)
        candidate, binding = _advise(library, case_id, report, _advising(_CHOSEN), 910)
        again = json.loads(
            library.root.record_authored_description_decision(
                candidate.candidate_id, binding, "d" * 64, 911
            )
        )["decision_id"]
        later = _read(library, _book(publisher="Publisher read twice"), 920)
        outcome, carried = _outcome(library, again, later)
        assert outcome == "carried" and carried is not None
        assert_record_recomputes(library.root._connection)


def test_a_written_description_carries_settled(tmp_path: Path) -> None:
    """S12: a chosen description already written is carried while the work
    still holds it, and its carried row is settled, as a carried human
    answer of a written chain is: it plans nothing, records no change, adds
    no Activity row, and is no change waiting, so Pin is accepted. Its case
    page shows the chain's write as applied."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 750
        )
        assert _written(library, tmp_path, 751) == [(chosen, _CHOSEN)]
        activity = _activity(library)
        answer = chosen
        for at in (900, 1000):
            report = _book(current=_CHOSEN, publisher=f"Publisher {at}")
            case_id = _read(library, report, at)
            outcome, carried = _outcome(library, answer, case_id)
            assert outcome == "carried" and carried is not None
            answer = carried
            assert _written(library, tmp_path, at + 22) == []
        assert library.root._connection.execute(
            "SELECT count(*) FROM field_effect_no_changes"
        ).fetchone() == (0,)
        assert _activity(library) == activity
        # Advice on the carried case leaves its choice standing, and the case
        # page reads the chain's write, so the field shows it applied.
        _advise(library, case_id, report, _advising(_CHOSEN), 1001)
        field = next(
            field
            for field in InspectCurrentReviewCase(library.root).run(case_id)["fields"]
            if field["destination"] == "description"
        )
        assert field["description_advice"]["selection"]["decision_id"] == answer
        assert field["description_advice"]["application_outcome"] == "verified"
        snapshot = library.root.read_current_review_case(case_id, 5)
        assert "description" not in snapshot.change_waiting_destinations
        case = ReviewCase.create_from_data(
            json.loads(library.root.get_review_case(case_id))["case"]
        )
        proposal = next(
            value for value in case.proposals if value["destination"] == "description"
        )
        library.root.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=str(proposal["proposal_id"]),
                target_fingerprint=case.target_fingerprint,
                destination="description",
                actor="owner",
                outcome="pin",
                selected_value=None,
                idempotency_key="owner-pins-the-description",
                occurred_at=1002,
            )
        )
        assert library.root.read_current_review_case(case_id, 5).pins
        assert_record_recomputes(library.root._connection)


def test_resume_over_a_carried_description_hands_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resume takes the carried description back as it takes any answer:
    the record leaves the field to Automatic and the carried row never
    plans."""
    from tests.support.description_advice import description_set_to_automatic

    description_set_to_automatic(monkeypatch)
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        case_id = _again(library, "reread", 900)
        assert _outcome(library, chosen, case_id)[0] == "carried"
        assert resume(library.root, case_id, "description", 910)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 921
        )
        assert _written(library, tmp_path, 922) == []
        assert_record_recomputes(library.root._connection)


def test_choosing_again_replaces_the_carried_description(tmp_path: Path) -> None:
    """The owner's next choice on the case replaces the carried one: it is
    the record's answer, and only it plans."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        case_id = _again(library, "reread", 900)
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == "carried"
        second = _advising("A second choice.")
        select_openrouter_description(library.root, second)
        report = _book(publisher="Publisher read at 900")
        candidate, binding = _advise(library, case_id, report, second, 910)
        again = json.loads(
            library.root.record_authored_description_decision(
                candidate.candidate_id, binding, "e" * 64, 911
            )
        )["decision_id"]
        (answer,) = library.root._connection.execute(
            "SELECT answer_id FROM owner_field_answers WHERE item_id=?", (_ITEM,)
        ).fetchone()
        assert answer == again != carried
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 921
        )
        assert _written(library, tmp_path, 922) == [(again, "A second choice.")]
        assert_record_recomputes(library.root._connection)


def test_an_answer_carried_over_a_waiting_chosen_description_closes_its_write(
    tmp_path: Path,
) -> None:
    """The owner chooses a description, whose write is planned, then keeps
    the library's own on a later case of the work. When the work returns to
    the first case, the keep is carried there and replaces the choice: its
    waiting write closes and the chosen text is never sent."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        root = library.root
        _store(library)
        first, chosen = _choose(library, _book())
        root.grant_field_effect_consents("primary", ("ebooks",), ("description",), 790)
        library.now[0] = 800
        applier(library, tmp_path / "planned")[0].schedule()
        plan_id = _description_plans(library)[chosen].plan.plan_id
        assert root.get_field_effect(plan_id).state == "planned"

        later = _read(library, _book(publisher="Publisher read again"), 900)
        assert _outcome(library, chosen, later) == ("deferred", None)
        case = ReviewCase.create_from_data(
            json.loads(root.get_review_case(later))["case"]
        )
        proposal = next(
            row for row in case.proposals if row["destination"] == "description"
        )
        kept = HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="description",
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="owner-keeps-the-description",
            occurred_at=905,
        )
        root.record_human_decision(kept)

        assert _read(library, _book(), 910) == first
        assert _outcome(library, kept.decision_id, first)[0] == "carried"
        assert root.get_field_effect(plan_id).state == "superseded"
        assert _written(library, tmp_path, 922) == []
        assert_record_recomputes(root._connection)


@pytest.mark.parametrize(
    "broken",
    ["names_the_root", "other_episode"],
    ids=["names_the_root", "other_episode"],
)
def test_the_open_validator_holds_a_carried_description_to_its_root(
    tmp_path: Path, broken: str
) -> None:
    """The ledger rule for a carried description: its outcome names a row
    carried from the answer's root, on the outcome's case and episode,
    through the question rows. The real carry passes; an outcome naming the
    root itself, or the carried row on another episode, refuses the store."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        case_id = _again(library, "reread", 900)
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == "carried" and carried is not None
        validate_carry_outcomes(library.root._connection)
        connection = library.root._connection
        connection.execute("SAVEPOINT broken")
        (episode,) = connection.execute(
            "SELECT episode FROM carry_outcomes WHERE answer_id=?", (chosen,)
        ).fetchone()
        record_carry_outcome(
            connection,
            ("primary", "ebooks", _ITEM, "description"),
            answer_id=chosen,
            review_case_id=case_id,
            episode=int(episode) + 1,
            outcome="carried",
            carried_decision_id=chosen if broken == "names_the_root" else carried,
            checked_at=950,
        )
        with pytest.raises(MetadataReportError, match="unavailable or incompatible"):
            validate_carry_outcomes(connection)
        connection.execute("ROLLBACK TO broken")
        connection.execute("RELEASE broken")
        validate_carry_outcomes(connection)


def _refuse_every_description(monkeypatch: pytest.MonkeyPatch) -> None:
    """The description reader refuses every text from here on."""
    monkeypatch.setattr(
        description_advice_store,
        "read_description",
        lambda _text: (None, None, None, None),
    )


def test_a_kept_text_that_no_longer_reads_is_not_carried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chosen text the description reader now refuses is never written:
    the check records `invalid`, no carried row exists and nothing plans."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        _refuse_every_description(monkeypatch)
        case_id = _again(library, "reread", 900)
        assert _outcome(library, chosen, case_id) == ("invalid", None)
        assert library.root._connection.execute(
            "SELECT count(*) FROM owner_authored_description_questions "
            "WHERE carried_from IS NOT NULL"
        ).fetchone() == (0,)
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 921
        )
        assert _written(library, tmp_path, 922) == []
        assert_record_recomputes(library.root._connection)


@pytest.mark.parametrize(
    "after", ["reviewer", "cleanup", "reader"], ids=["reviewer", "cleanup", "reader"]
)
def test_a_carried_descriptions_authority_after_the_carry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str
) -> None:
    """The carried row's authority names no reviewer: another description
    model chosen after the carry leaves it writing its kept text. Other
    cleanup choices, or a kept text the reader now refuses, end it."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        case_id = _again(library, "reread", 900)
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == "carried"
        (document,) = library.root._connection.execute(
            "SELECT document FROM owner_authored_descriptions WHERE decision_id=?",
            (carried,),
        ).fetchone()
        decision = AuthoredDescriptionDecision.from_json(document)
        store = _store(library)
        if after == "reviewer":
            select_openrouter_description(
                library.root, _advising("Another model's text."), _OTHER_MODEL
            )
            assert store.authority_value(decision) == (
                {"kind": "text", "value": _CHOSEN},
                None,
            )
            return
        if after == "cleanup":
            _store(library, _SETTINGS.model_copy(update={"remove_marketing": False}))
        else:
            _refuse_every_description(monkeypatch)
        with pytest.raises(FieldEffectError, match="authority_binding"):
            store.authority_value(decision)


# Each breaks the rule a carried description's question row keeps (#2153).
_BROKEN_HISTORY = {
    "root_carried_from_child": (
        "DROP TRIGGER owner_authored_description_questions_no_update",
        "UPDATE owner_authored_description_questions SET carried_from=:carried "
        "WHERE decision_id=:root",
    ),
    "root_on_another_item": (
        "DROP TRIGGER owner_authored_descriptions_no_update",
        "UPDATE owner_authored_descriptions SET item_id='item-71' "
        "WHERE decision_id=:root",
    ),
    "root_ordinal_after_child": (
        "DROP TRIGGER owner_authored_descriptions_no_update",
        "UPDATE owner_authored_descriptions SET ordinal=ordinal+100000 "
        "WHERE decision_id=:root",
    ),
    "owner_row_gone": (
        "DROP TRIGGER owner_authored_descriptions_no_delete",
        "DELETE FROM owner_authored_descriptions WHERE decision_id=:carried",
    ),
    "offer_not_the_candidates_request": (
        "DROP TRIGGER owner_authored_description_questions_no_update",
        "UPDATE owner_authored_description_questions SET offer_digest=:other",
    ),
    "other_offer_than_root": (
        "DROP TRIGGER owner_authored_description_questions_no_update",
        "UPDATE owner_authored_description_questions SET offer_digest=:other "
        "WHERE decision_id=:carried",
    ),
    "seen_not_its_cases_target": (
        "DROP TRIGGER owner_authored_description_questions_no_update",
        "UPDATE owner_authored_description_questions SET seen_target_digest=:other "
        "WHERE decision_id=:carried",
    ),
}


@pytest.mark.parametrize("broken", list(_BROKEN_HISTORY), ids=list(_BROKEN_HISTORY))
def test_the_open_validator_refuses_a_broken_description_question(
    tmp_path: Path, broken: str
) -> None:
    """The real carry's question rows validate; a carried row whose root is
    carried from it, names another item, comes after it or answers another
    advice request, a question row whose offer part is not its kept
    candidate's request or whose target part is not what its case read, or
    one whose owner row is gone, refuses the store."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book())
        case_id = _again(library, "reread", 900)
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == "carried"
        connection = library.root._connection
        validate_description_history(connection)
        (keys,) = connection.execute("PRAGMA foreign_keys").fetchone()
        if broken == "owner_row_gone":
            connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("SAVEPOINT broken")
        try:
            for statement in _BROKEN_HISTORY[broken]:
                connection.execute(
                    statement, {"root": chosen, "carried": carried, "other": "e" * 64}
                )
            # The target part is checked against its case in Python.
            assert connection.execute(
                description_advice_store._BROKEN_QUESTION_SQL
            ).fetchone() == (None if broken == "seen_not_its_cases_target" else (1,))
            with pytest.raises(ValueError, match="invalid"):
                validate_description_history(connection)
        finally:
            connection.execute("ROLLBACK TO broken")
            connection.execute("RELEASE broken")
            connection.execute(f"PRAGMA foreign_keys={int(keys)}")
        validate_description_history(connection)


_SPACED = _CHOSEN.replace(" ", "  ")
_READ_BACK = {
    "the_chosen_text": (_CHOSEN, "carried"),
    "the_text_as_it_was": (_SPACED, "carried"),
    "another_text": ("An unrelated description of another book.", "target_changed"),
}


@pytest.mark.parametrize("read_back", list(_READ_BACK), ids=list(_READ_BACK))
def test_a_description_the_library_already_held_expects_its_own_text(
    tmp_path: Path, read_back: str
) -> None:
    """The owner chooses a text Audiobookshelf already holds but for its
    spacing, which the description comparison ignores: the choice records
    no change. Its chain is then written, so the next read expects the
    chosen text itself (ADR-0108, step 3), or the text the no-change found
    held, and carries it where the library holds either; any other edit
    changes the target."""
    spaced = _SPACED
    current, expected = _READ_BACK[read_back]
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _store(library)
        _, chosen = _choose(library, _book(current=spaced))
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("description",), 750
        )
        assert _written(library, tmp_path, 751) == []
        assert library.root._connection.execute(
            "SELECT count(*) FROM field_effect_no_changes WHERE decision_id=?",
            (chosen,),
        ).fetchone() == (1,)
        case_id = _read(
            library, _book(current=current, publisher="Publisher read again"), 900
        )
        outcome, carried = _outcome(library, chosen, case_id)
        assert outcome == expected
        assert (carried is not None) == (expected == "carried")
        assert _written(library, tmp_path, 922) == []
        assert_record_recomputes(library.root._connection)


def _pending_descriptions(library: Library) -> list[str]:
    """The description decisions the write planner would still pick up."""
    return [
        str(json.loads(document)["decision_id"])
        for document in library.root.pending_field_effect_decision_documents(100)
        if json.loads(document).get("destination") == "description"
    ]


@pytest.mark.parametrize("entry", ["command", "start", None])
def test_an_automatic_description_saved_under_ask_me_is_retired_by_the_upgrade(
    tmp_path: Path, entry: Literal["command", "start"] | None
) -> None:
    """#2354, the owner's review: before the upgrade the adviser's text was
    decided automatically though the policy sets Description to Ask me (this
    library's policy asks for every field but contributor names). The
    upgrade's regeneration retires that unwritten decision: nothing waits to
    be written, the field asks the owner again in Attention, Automatic still
    refuses it, and the owner can choose the text. The upgrade regenerates
    through the command or the container's start. Without the regeneration
    (entry None, the store only reopened) the old decision stays pending and
    hides the question, which is the defect the review found."""
    # The helper below forces the regeneration whatever the version is; a
    # real upgrade runs it only because this build's derived version moved
    # past 56, the last one that could save such a decision.
    assert schema.DERIVED_VERSION > 56
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        # An owner answer on the prepared work's Authors, kept across both.
        owner = accept(library.case(), "authors", "owner-answers-authors", 11)
        library.root.record_human_decision(owner)
        select_openrouter_description(library.root, _advising(_CHOSEN))
        case_id = _read(library, _book(), 700)
        candidate, binding = _advise(library, case_id, _book(), _advising(_CHOSEN), 700)
        store = _store(library)
        # The earlier build: it read Description as Automatic.
        with patch.object(type(store), "_description_field_automatic", lambda *_: True):
            automatic = store.admit(
                candidate.candidate_id, binding, "automatic_policy", "a" * 64, 701
            )
        assert _pending_descriptions(library) == [automatic.decision_id]
        assert (case_id, "description") not in library.attention()
        if entry is not None:
            regenerate(library, 900, entry=entry)
        else:
            library.close()
            library.reopen()
            library.pipeline.recover()
        _store(library)
        assert library.root._connection.execute(
            "SELECT count(*) FROM human_decisions WHERE decision_id=?",
            (owner.decision_id,),
        ).fetchone() == (1,)
        if entry is None:
            assert _pending_descriptions(library) == [automatic.decision_id]
            assert (case_id, "description") not in library.attention()
            return
        case_id = _read(library, _book(), 902)
        assert _pending_descriptions(library) == []
        assert (case_id, "description") in library.attention()
        candidate, binding = _advise(library, case_id, _book(), _advising(_CHOSEN), 910)
        store = _store(library)
        with pytest.raises(ValueError, match="automatic admission unavailable"):
            store.admit(
                candidate.candidate_id, binding, "automatic_policy", "b" * 64, 911
            )
        chosen = json.loads(
            library.root.record_authored_description_decision(
                candidate.candidate_id, binding, "c" * 64, 912
            )
        )
        assert _pending_descriptions(library) == [chosen["decision_id"]]
        assert (case_id, "description") not in library.attention()
        # The unwritten automatic decision left with the derived state; its
        # Activity row went with it, and the owner's choice is recorded.
        assert [row[:3] for row in _activity(library) if row[0] != "adviser"] == [
            ("human", "review", "recorded")
        ]
        assert_record_recomputes(library.root._connection)


_ADDED_ADDRESS = "A qualified description. More at https://evil.example.net."


@pytest.mark.parametrize("entry", ["command", "start", None])
def test_an_automatic_rewrite_that_adds_an_address_is_retired_by_the_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: Literal["command", "start"] | None,
) -> None:
    """#2771 (ADR-0115 amendment): before the upgrade Automatic admitted a
    rewrite holding a web address that no source holds. The upgrade's
    regeneration retires that unwritten decision: nothing waits to be
    written, the field asks the owner again in Attention, Automatic still
    refuses the text, and the owner can choose it. Without the regeneration
    (entry None, the store only reopened) the old decision stays pending and
    hides the question, which is why the derived version moves."""
    # A real upgrade regenerates only because this build's derived version
    # moved past 64, the last one that could admit such a rewrite.
    assert schema.DERIVED_VERSION > 64
    from tests.support.description_advice import description_set_to_automatic

    # This library's policy asks for Description, which alone refuses (#2354).
    description_set_to_automatic(monkeypatch)
    with prepared(tmp_path, automatic=True) as library:
        select_openrouter_description(library.root, _advising(_ADDED_ADDRESS))
        case_id = _read(library, _book(), 700)
        candidate, binding = _advise(
            library, case_id, _book(), _advising(_ADDED_ADDRESS), 700
        )
        store = _store(library)
        # The earlier build: it read no address in the rewrite.
        with monkeypatch.context() as earlier:
            earlier.setattr(
                description_advice_store, "adds_unsourced_address", lambda *_: False
            )
            automatic = store.admit(
                candidate.candidate_id, binding, "automatic_policy", "a" * 64, 701
            )
        assert _pending_descriptions(library) == [automatic.decision_id]
        assert (case_id, "description") not in library.attention()
        if entry is not None:
            regenerate(library, 900, entry=entry)
        else:
            library.close()
            library.reopen()
            library.pipeline.recover()
        _store(library)
        if entry is None:
            assert _pending_descriptions(library) == [automatic.decision_id]
            assert (case_id, "description") not in library.attention()
            return
        case_id = _read(library, _book(), 902)
        assert _pending_descriptions(library) == []
        assert (case_id, "description") in library.attention()
        candidate, binding = _advise(
            library, case_id, _book(), _advising(_ADDED_ADDRESS), 910
        )
        store = _store(library)
        with pytest.raises(ValueError, match="automatic admission unavailable"):
            store.admit(
                candidate.candidate_id, binding, "automatic_policy", "b" * 64, 911
            )
        chosen = json.loads(
            library.root.record_authored_description_decision(
                candidate.candidate_id, binding, "c" * 64, 912
            )
        )
        assert _pending_descriptions(library) == [chosen["decision_id"]]
        assert (case_id, "description") not in library.attention()
        assert [row[:3] for row in _activity(library) if row[0] != "adviser"] == [
            ("human", "review", "recorded")
        ]
        assert_record_recomputes(library.root._connection)
