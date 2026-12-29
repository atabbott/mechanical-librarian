import hashlib
import json
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import field_effect_validation
from mechanical_librarian.adapters.persistence.cover_taste_judge import (
    recording_decides,
)
from mechanical_librarian.application.cover_taste_contract import (
    TASTE_INSTRUCTION_SHA256,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    TASTE_JUDGE_INSTRUCTION_SHA256,
)
from mechanical_librarian.domain.audiobook_decision_qualification import (
    F46_IDENTITIES_BY_DESTINATION,
    F46_PASSING_AUTOMATIC_OPTIONS,
)
from mechanical_librarian.domain.cover_qualification import (
    COVER_ELECTION_QUALIFICATION_SCHEMA,
    QUALIFICATION_CANDIDATE_SHA256,
    CoverQualificationCase,
    qualify_cover_election,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    MEASURED_REPLACEMENT_IDENTITY,
    REPLACEMENT_TARGET_STATES,
    TASTE_REPLACEMENT_IDENTITY,
    UNCONFIRMED_REPLACEMENT_IDENTITY,
    measured_replacement_record,
    replacement_checked,
    unconfirmed_replacement_record,
)
from mechanical_librarian.domain.cover_rules import (
    COLOUR_BINS,
    COVER_FLOOR_SHORT_EDGE,
    LAYOUT_VALUES,
    CoverIssue,
    CoverMeasures,
    CoverOutcome,
    CoverProtection,
    CoverRuleCandidate,
    CurrentCover,
    CurrentCoverRead,
    elect_measured_covers,
)
from mechanical_librarian.domain.deterministic_cover_election import (
    CoverActualTargetState,
    CoverElectionCandidate,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from tests.support.audiobook_covers import (
    SYNTHETIC_MEASURED_RECORD,
    SYNTHETIC_UNCONFIRMED_RECORD,
    audiobook_cover_environment,
)


def _candidate(
    reference: str, identity: str, ordinal: int, *, incumbent: bool = False
) -> CoverElectionCandidate:
    return CoverElectionCandidate(
        reference=reference,
        identity=identity,
        identity_citations=("identity_" + reference,),
        source_citations=("source_" + reference,),
        incumbent=incumbent,
        width=100 + ordinal,
        height=150 + ordinal,
        packet_ordinal=ordinal,
    )


def test_qualification_returns_only_aggregate_safe_counts() -> None:
    first = _candidate("candidate_a", "verified_work_match", 0)
    second = _candidate("candidate_b", "verified_manifestation_match", 1)
    case = CoverQualificationCase(
        candidates=(first, second),
        expected_identity=(
            (first.reference, "verified_work_match"),
            (second.reference, "verified_manifestation_match"),
        ),
        expected_order=(second.reference, first.reference),
        expected_recommendation=second.reference,
        provider_fetching=False,
        expected_ready=True,
        duplicates_collapsed=True,
    )

    summary = qualify_cover_election("development", (case,) * 30)

    assert summary == {
        "candidate_sha256": QUALIFICATION_CANDIDATE_SHA256,
        "cohort": "development",
        "packet_count": 30,
        "passed": True,
        "duplicate_collapse_failures": 0,
        "false_admissions": 0,
        "readiness_disagreements": 0,
        "recommendation_disagreements": 0,
        "rank_order_disagreements": 0,
    }
    assert "candidate_a" not in str(summary)


def test_candidate_digest_is_the_public_manifest_file_bytes() -> None:
    manifest = (
        Path(__file__).parents[2]
        / "docs"
        / "development"
        / f"{COVER_ELECTION_QUALIFICATION_SCHEMA}.json"
    ).read_bytes()

    assert hashlib.sha256(manifest).hexdigest() == QUALIFICATION_CANDIDATE_SHA256


def test_qualification_fails_closed_on_false_admission_and_active_fetching() -> None:
    candidate = _candidate("candidate_a", "verified_work_match", 0)
    case = CoverQualificationCase(
        candidates=(candidate,),
        expected_identity=((candidate.reference, None),),
        expected_order=(),
        expected_recommendation=None,
        provider_fetching=True,
        expected_ready=False,
        duplicates_collapsed=True,
    )

    summary = qualify_cover_election("holdout_a", (case,) * 10)

    assert summary["false_admissions"] == 10
    assert summary["recommendation_disagreements"] == 0
    assert summary["passed"] is False


def test_qualification_compares_rank_to_an_independent_expected_order() -> None:
    first = _candidate("candidate_a", "verified_work_match", 0)
    second = _candidate("candidate_b", "verified_manifestation_match", 1)
    case = CoverQualificationCase(
        candidates=(first, second),
        expected_identity=(
            (first.reference, "verified_work_match"),
            (second.reference, "verified_manifestation_match"),
        ),
        expected_order=(first.reference, second.reference),
        expected_recommendation=first.reference,
        provider_fetching=False,
        expected_ready=True,
        duplicates_collapsed=True,
    )

    summary = qualify_cover_election("holdout_b", (case,) * 10)

    assert summary["rank_order_disagreements"] == 10
    assert summary["recommendation_disagreements"] == 10
    assert summary["passed"] is False


def test_qualification_counts_every_uncollapsed_or_unready_packet() -> None:
    candidate = _candidate("candidate_a", "verified_work_match", 0)
    case = CoverQualificationCase(
        candidates=(candidate,),
        expected_identity=((candidate.reference, candidate.identity),),
        expected_order=(candidate.reference,),
        expected_recommendation=None,
        provider_fetching=True,
        expected_ready=True,
        duplicates_collapsed=False,
    )

    summary = qualify_cover_election("holdout_a", (case,) * 10)

    assert summary["duplicate_collapse_failures"] == 10
    assert summary["readiness_disagreements"] == 10
    assert summary["passed"] is False


def _expectation(**change: Any) -> CoverQualificationCase:
    candidate = _candidate("candidate_a", "verified_work_match", 0)
    values: dict[str, Any] = dict(
        candidates=(candidate,),
        expected_identity=((candidate.reference, candidate.identity),),
        expected_order=(candidate.reference,),
        expected_recommendation=candidate.reference,
        provider_fetching=False,
        expected_ready=True,
        duplicates_collapsed=True,
    )
    return CoverQualificationCase(**(values | change))


@pytest.mark.parametrize(
    ("cohort", "cases"),
    (
        ("holdout_c", ()),
        ("development", [_expectation()]),
        ("development", (_expectation(expected_order=("candidate_a",) * 2),)),
        (
            "development",
            (_expectation(expected_order=(), expected_recommendation=None),),
        ),
        ("development", (_expectation(expected_ready=False),)),
    ),
    ids=(
        "unknown-cohort",
        "cases-not-a-tuple",
        "order-repeats-a-cover",
        "order-omits-a-confirmed-cover",
        "unready-with-a-recommendation",
    ),
)
def test_qualification_refuses_malformed_input_and_expectations(
    cohort: str, cases: Any
) -> None:
    qualify_cover_election("development", (_expectation(),))
    with pytest.raises(ValueError):
        qualify_cover_election(cohort, cases)


def test_prospective_target_states_separate_owner_readiness_from_automatic_choice() -> (
    None
):
    incumbent = _candidate(
        "incumbent", "verified_manifestation_match", 0, incumbent=True
    )
    downgrade = _candidate("downgrade", "verified_work_match", 1)
    owner_only = CoverQualificationCase(
        candidates=(incumbent, downgrade),
        expected_identity=(
            (incumbent.reference, incumbent.identity),
            (downgrade.reference, downgrade.identity),
        ),
        expected_order=(downgrade.reference,),
        expected_recommendation=None,
        provider_fetching=False,
        expected_ready=True,
        duplicates_collapsed=True,
        actual_target_state=CoverActualTargetState.CONFIRMED,
    )
    unknown = CoverQualificationCase(
        candidates=(downgrade,),
        expected_identity=((downgrade.reference, downgrade.identity),),
        expected_order=(downgrade.reference,),
        expected_recommendation=None,
        provider_fetching=False,
        expected_ready=True,
        duplicates_collapsed=True,
        actual_target_state=CoverActualTargetState.UNKNOWN,
    )
    fetching = CoverQualificationCase(
        candidates=(downgrade,),
        expected_identity=((downgrade.reference, downgrade.identity),),
        expected_order=(downgrade.reference,),
        expected_recommendation=None,
        provider_fetching=True,
        expected_ready=False,
        duplicates_collapsed=True,
        actual_target_state=CoverActualTargetState.KNOWN_EMPTY,
    )

    for case in (owner_only, unknown, fetching):
        summary = qualify_cover_election("development", (case,))
        assert summary["packet_count"] == 1
        assert summary["passed"] is False
        assert summary["false_admissions"] == 0
        assert summary["readiness_disagreements"] == 0
        assert summary["recommendation_disagreements"] == 0
        assert summary["rank_order_disagreements"] == 0


def _stage(state: Any) -> dict[str, Any]:
    policy = json.loads(state.consideration["policy_report_document"])
    return cast(dict[str, Any], policy["stage"])


def test_measured_replacement_without_a_record_is_a_suggestion(tmp_path):
    # The incumbent is under the floor and a square copy clears it: the stage
    # replaces, but without a record the switch stays a suggestion and
    # nothing is decided (#1363 D9).
    with audiobook_cover_environment(
        tmp_path / "case", [(200, 200), (600, 600)]
    ) as state:
        assert state.decisions == []
        stage = _stage(state)
        assert (stage["outcome"], stage["reason"]) == ("replace", "below_floor")
        assert state.consideration["candidates"]


def test_a_synthetic_measured_record_admits_the_switch(tmp_path):
    with audiobook_cover_environment(
        tmp_path / "case",
        [(200, 200), (600, 600)],
        measured_record=SYNTHETIC_MEASURED_RECORD,
    ) as state:
        assert len(state.decisions) == 1
        decision = state.decisions[0]
        assert decision.qualification_identity == MEASURED_REPLACEMENT_IDENTITY
        assert decision.policy_option == "fixed_source_order:measured_replacement"
        assert decision.qualification_manifest_sha256 == SYNTHETIC_MEASURED_RECORD
        assert decision.reason == "below_floor"
        stage = _stage(state)
        assert decision.candidate_reference == stage["choice"]
        row = next(
            x
            for x in state.consideration["candidates"]
            if x["reference"] == decision.candidate_reference
        )
        assert state.snapshots[0].decision_value == {
            "kind": "cover",
            "value": row["artifact_id"],
        }


def test_an_audiobooks_confirmed_cover_is_only_suggested(tmp_path):
    # The same case and record that switch above, as shipped (#1418).
    with audiobook_cover_environment(
        tmp_path / "case",
        [(200, 200), (600, 600)],
        measured_record=measured_replacement_record(),
        confirmed_checked=False,
    ) as state:
        assert _stage(state)["outcome"] == "replace"
        assert state.decisions == []
        # The taste preview and the Policy preview read the same answer.
        assert not recording_decides(state.report, "confirmed")
        assert recording_decides(state.report, "unknown")
    with audiobook_cover_environment(
        tmp_path / "unconfirmed",
        [(200, 200), (600, 600)],
        unknown_incumbent=True,
        unconfirmed_record=unconfirmed_replacement_record(),
        confirmed_checked=False,
    ) as state:
        assert len(state.decisions) == 1


def test_a_planned_write_refuses_an_audiobooks_confirmed_cover(tmp_path, monkeypatch):
    # The check runs again at the write, whatever admission let through (#1418).
    with audiobook_cover_environment(
        tmp_path / "case",
        [(200, 200), (600, 600)],
        measured_record=measured_replacement_record(),
    ) as state:
        (decision,) = state.decisions
        authority = PersistedFieldEffectAuthority(state.repo)
        assert authority.resolve(decision)
        monkeypatch.setattr(
            field_effect_validation, "replacement_checked", replacement_checked
        )
        with pytest.raises(FieldEffectError, match="authority_binding"):
            authority.resolve(decision)


def test_measured_record_never_admits_a_kept_cover(tmp_path):
    # The 700x700 copy of the same picture is under 1.5 times the current
    # cover's area, so it is no sharper copy and the cover is kept.
    with audiobook_cover_environment(
        tmp_path / "case",
        [(600, 600), (700, 700)],
        measured_record=SYNTHETIC_MEASURED_RECORD,
    ) as state:
        assert state.decisions == []
        assert _stage(state)["outcome"] == "keep"
        assert all(
            row["candidate_kind"] != "larger_copy"
            for row in state.consideration["candidates"]
        )


def test_a_larger_copy_of_the_same_picture_is_a_sharper_copy(tmp_path):
    # The packet binds the decoded 1200x1200 copy to the 600x600 current
    # cover, since their previews match; the stage still sees it (#1363).
    with audiobook_cover_environment(
        tmp_path / "case",
        [(600, 600), (1200, 1200)],
        measured_record=SYNTHETIC_MEASURED_RECORD,
    ) as state:
        stage = _stage(state)
        assert (stage["outcome"], stage["reason"]) == ("replace", "sharper_copy")
        row = next(
            x
            for x in state.consideration["candidates"]
            if x["reference"] == stage["choice"]
        )
        assert (row["candidate_kind"], row["width"], row["height"]) == (
            "larger_copy",
            1200,
            1200,
        )
        assert [d.reason for d in state.decisions] == ["sharper_copy"]
        assert state.decisions[0].candidate_reference == stage["choice"]


TASTE_MANIFEST = (
    Path(__file__).parents[2]
    / "docs/reference/cover-taste-replacement-qualification-manifest-v1.json"
)
REPLACEMENT_MANIFEST = (
    Path(__file__).parents[2]
    / "docs/reference/cover-replacement-qualification-manifest-v1.json"
)


def test_both_replacement_records_are_their_manifest():
    payload = REPLACEMENT_MANIFEST.read_bytes()
    record = hashlib.sha256(payload).hexdigest()
    assert measured_replacement_record() == unconfirmed_replacement_record() == record
    manifest = json.loads(payload)
    assert set(manifest["identities"]) == set(REPLACEMENT_TARGET_STATES)
    assert manifest["excludes"] == {"current_cover": "confirmed", "medium": "audiobook"}
    assert [
        (audiobook, state)
        for audiobook in (False, True)
        for state in ("confirmed", "unknown")
        if not replacement_checked(audiobook=audiobook, target_state=state)
    ] == [(True, "confirmed")]


@pytest.mark.parametrize("identity", sorted(REPLACEMENT_TARGET_STATES))
def test_a_replacement_identity_is_in_no_other_shipped_manifest(identity):
    root = Path(__file__).parents[2]
    shipped = [
        path
        for folder in ("docs/reference", "src")
        for path in (root / folder).rglob("*.json")
    ]
    assert [
        path.name for path in shipped if identity in path.read_text(encoding="utf-8")
    ] == [REPLACEMENT_MANIFEST.name]
    assert identity not in F46_PASSING_AUTOMATIC_OPTIONS
    assert all(
        identity not in identities
        for identities in F46_IDENTITIES_BY_DESTINATION.values()
    )


def test_retained_qualification_predecessor_bytes_are_frozen():
    root = Path(__file__).parents[1] / "support/retained_qualification_predecessors"
    provenance = json.loads((root / "provenance.json").read_text())
    assert provenance["source_sha"] == "48781428ac0358ad573f2400821758596585418a"
    for name, digest in provenance["documents"].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest


def test_retained_audiobook_cover_replacement_stays_refused():
    import inspect

    from mechanical_librarian.domain.automatic_decision import AutomaticDecisionError
    from mechanical_librarian.domain.cover_automatic_decision import (
        CoverAutomaticDecision,
    )

    fixture = json.loads(
        (
            Path(__file__).parents[1]
            / "support/retained_qualification_predecessors/cover.json"
        ).read_text()
    )
    document = fixture["decision"]
    retained = json.loads(document)
    assert retained["qualification_identity"] == (
        "cover_order:replace_if_strictly_better:audiobook_cover_replace"
    )
    # The retained decision's earlier F46 digest no longer decodes (ADR-0087).
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.from_json(document)
    parameters = inspect.signature(CoverAutomaticDecision.create).parameters
    assert "qualification_manifest_sha256" not in parameters
    values: dict[str, Any] = {
        key: tuple(retained[key])
        if key in {"rank_key", "citation_ids"}
        else retained.get(key)
        for key in parameters
    }
    # Its replacement option was removed with the material rule (#1363 Q11),
    # so even a current digest cannot rebind it: the sentinel stays refused.
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(**values)
    # Rebinding it under the taste identity needs the verdict that chose it.
    with pytest.raises(AutomaticDecisionError):
        CoverAutomaticDecision.create(
            **{
                **values,
                "qualification_identity": TASTE_REPLACEMENT_IDENTITY,
                "policy_option": "fixed_source_order:taste_replacement",
                "reason": "below_floor",
            }
        )


def _art(art: int) -> CoverMeasures:
    colour = [0] * COLOUR_BINS
    colour[2 * art] = 100
    block = 0 if art == 0 else ((1 << 16) - 1) << (16 * (art - 1))
    return CoverMeasures(
        f"{block:016x}", f"{block:016x}", tuple(colour), (0,) * LAYOUT_VALUES
    )


def _unconfirmed(
    size: tuple[int, int] | None,
    *,
    edition: bool = False,
    contradicted: bool = False,
    retainable: bool = True,
) -> CurrentCover:
    if size is None:
        return CurrentCover(
            "current", None, CurrentCoverRead.UNREADABLE, retainable=retainable
        )
    return CurrentCover(
        "current",
        None,
        CurrentCoverRead.READABLE,
        retainable=True,
        width=size[0],
        height=size[1],
        measures=_art(0),
        edition_outside_library_languages=edition,
        contradicted=contradicted,
    )


_SMALL = COVER_FLOOR_SHORT_EDGE - 1
# Each prospective check over a current cover whose identity is not confirmed:
# the medium, the current cover, the candidates, the outcome and the reason.
_PROSPECTIVE_CHECKS = {
    "wrong_shape": (
        "ebook",
        _unconfirmed((500, 500)),
        (CoverRuleCandidate("other", "verified_work_match", 400, 600, 0, _art(1)),),
        CoverOutcome.REPLACE,
        CoverIssue.WRONG_SHAPE,
    ),
    "below_floor": (
        "ebook",
        _unconfirmed((_SMALL, 2 * _SMALL)),
        (CoverRuleCandidate("other", "verified_work_match", 400, 600, 0, _art(1)),),
        CoverOutcome.REPLACE,
        CoverIssue.BELOW_FLOOR,
    ),
    "edition_language": (
        "ebook",
        _unconfirmed((400, 600), edition=True),
        (CoverRuleCandidate("other", "verified_work_match", 400, 600, 0, _art(1)),),
        CoverOutcome.REPLACE,
        CoverIssue.EDITION_LANGUAGE,
    ),
    "sharper_copy": (
        "ebook",
        _unconfirmed((400, 600)),
        (CoverRuleCandidate("copy", "verified_work_match", 800, 1200, 0, _art(0)),),
        CoverOutcome.REPLACE,
        CoverIssue.SHARPER_COPY,
    ),
    "unreadable": (
        "audiobook",
        _unconfirmed(None),
        (CoverRuleCandidate("other", "verified_work_match", 600, 600, 0, _art(1)),),
        CoverOutcome.REPLACE,
        CoverIssue.UNREADABLE,
    ),
    "contradicted": (
        "ebook",
        _unconfirmed((500, 500), contradicted=True),
        (CoverRuleCandidate("other", "verified_work_match", 400, 600, 0, _art(1)),),
        CoverOutcome.HOLD,
        CoverIssue.CURRENT_CONTRADICTED,
    ),
}


@pytest.mark.parametrize(
    "protection",
    (CoverProtection.PROTECTED, CoverProtection.UNPROTECTED),
    ids=("protected", "unprotected"),
)
@pytest.mark.parametrize(
    "check", list(_PROSPECTIVE_CHECKS), ids=list(_PROSPECTIVE_CHECKS)
)
def test_prospective_unconfirmed_current_cover_checks(
    check: str, protection: CoverProtection
) -> None:
    """A11 (#1362): each issue check and the contradiction, under both settings.

    A replacement of a current cover that is not confirmed is admitted only
    under the unconfirmed identity.
    """
    medium, current, candidates, outcome, reason = _PROSPECTIVE_CHECKS[check]
    election = elect_measured_covers(
        candidates,
        medium=medium,
        current=current,
        protection=protection,
        prefer_edition=False,
        title_conflict=False,
        omnibus=False,
    )

    assert (election.outcome, election.reason) == (outcome, reason)
    assert (election.choice is None) is (outcome is CoverOutcome.HOLD)
    assert REPLACEMENT_TARGET_STATES[UNCONFIRMED_REPLACEMENT_IDENTITY] == "unknown"


def test_an_unconfirmed_switch_is_admitted_only_under_its_own_record(tmp_path):
    """A10 (#1362): the measured record admits nothing over an unconfirmed cover."""
    with audiobook_cover_environment(
        tmp_path / "measured",
        [(200, 200), (600, 600)],
        unknown_incumbent=True,
        measured_record=SYNTHETIC_MEASURED_RECORD,
    ) as state:
        assert (_stage(state)["outcome"], _stage(state)["reason"]) == (
            "replace",
            "below_floor",
        )
        assert state.decisions == []
    with audiobook_cover_environment(
        tmp_path / "unconfirmed",
        [(200, 200), (600, 600)],
        unknown_incumbent=True,
        unconfirmed_record=SYNTHETIC_UNCONFIRMED_RECORD,
    ) as state:
        (decision,) = state.decisions
        assert decision.qualification_identity == UNCONFIRMED_REPLACEMENT_IDENTITY
        assert decision.policy_option == "fixed_source_order:unconfirmed_replacement"
        assert decision.qualification_manifest_sha256 == SYNTHETIC_UNCONFIRMED_RECORD
        assert decision.reason == "below_floor"
        assert state.snapshots[0].pre_value is not None


def test_the_taste_identity_has_its_own_record_and_never_fills() -> None:
    """#1372 PR 5 K1: one taste identity, whose record names what was tested."""
    from mechanical_librarian.domain import cover_qualification_policy as policy

    assert policy.TASTE_REPLACEMENT_IDENTITY == (
        "cover_order:fixed_source_order:taste_replacement"
    )
    assert policy.TASTE_REPLACEMENT_TARGET_STATES == {"confirmed", "unknown"}
    # A separate set, so the one-state-per-identity map keeps its readers.
    assert policy.TASTE_REPLACEMENT_IDENTITY not in policy.REPLACEMENT_TARGET_STATES
    assert policy.TASTE_REPLACEMENT_IDENTITY in policy.RECORDED_IDENTITIES
    payload = TASTE_MANIFEST.read_bytes()
    record = hashlib.sha256(payload).hexdigest()
    assert policy.replacement_record(policy.TASTE_REPLACEMENT_IDENTITY) == record
    manifest = json.loads(payload)
    assert manifest["identities"] == [policy.TASTE_REPLACEMENT_IDENTITY]
    assert manifest["excludes"] == {"current_cover": "confirmed", "medium": "audiobook"}
    # A changed instruction has not been tested, so it needs a new record.
    assert manifest["instructions"] == {
        "build": TASTE_INSTRUCTION_SHA256,
        "judge": TASTE_JUDGE_INSTRUCTION_SHA256,
    }
    root = Path(__file__).parents[2]
    assert [
        path.name
        for folder in ("docs/reference", "src")
        for path in (root / folder).rglob("*.json")
        if policy.TASTE_REPLACEMENT_IDENTITY in path.read_text(encoding="utf-8")
    ] == [TASTE_MANIFEST.name]
