"""An empty description or genre list filled at the owner's Book matching level.

The live set decides it, so the level's records are read by the replay, the
outcome and the write alike (ADR-0096, #2899).
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from mechanical_librarian.application.metadata_report import provider_observation
from mechanical_librarian.domain.level_proposal_set import (
    derive_level,
    live_proposal_set,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalResult,
    ProposalSet,
    ProposalValueError,
    evaluate_report,
    level_fill_evidence,
    source_named_genre_result,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import (
    ShadowFieldOutcome,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support import refused_identities as retained
from tests.support.genre_reports import audiobook_genre_report
from tests.support.level_answers import SYNOPSIS, _claim, _refused, _report, _synopsis

_IDENTIFIER = WorkIdentityLevel.IDENTIFIER
_WIDE = WorkIdentityLevel.TITLE_AND_CREATOR
_NOTE = "Originally published: London, 1937."


def _policy(report: MetadataReport, **destinations: str) -> ResolvedMetadataPolicy:
    builtin = MetadataPolicyProfile.builtin()
    profile = MetadataPolicyProfile.create(
        "Level fills",
        dict(builtin.options),
        {**dict(builtin.destinations), **destinations},
    )
    return resolve_policy(profile, report.target.library)


def _genres(*values: str, identity: str = "refused-1") -> tuple[Any, ...]:
    return tuple(
        _claim(identity, ClaimKind.GENRE, value, raw_order=3 + index)
        for index, value in enumerate(values)
    )


def _with(report: MetadataReport, **changes: Any) -> MetadataReport:
    parts: dict[str, Any] = {
        "target": report.target,
        "file": report.file,
        "local_claims": report.local_claims,
        "local_reasons": report.local_reasons,
        "providers": report.providers,
        **changes,
    }
    return MetadataReport.from_json(MetadataReport.create(**parts).to_json())


def _result(live: ProposalSet, destination: TargetDestination) -> ProposalResult:
    return next(value for value in live.results if value.destination is destination)


def _values(live: ProposalSet, destination: TargetDestination) -> list[object]:
    return [value.value.value for value in _result(live, destination).alternatives]


def _outcomes(
    report: MetadataReport, live: ProposalSet, policy: ResolvedMetadataPolicy
) -> dict[str, ShadowFieldOutcome]:
    case = ReviewCase.create(live, report)
    packet = ShadowReviewPacket.create(case, live, report, include_policy_ignored=True)
    return {
        value.destination: value
        for value in ShadowOutcomeSet.create(
            case,
            decide_shadow_packet(packet),
            policy,
            1,
            report,
            live,
            media_kind=live.media_kind,
        ).outcomes
    }


def test_the_level_fills_an_empty_description_and_genre_list() -> None:
    report = _report(_refused(_synopsis(), *_genres("Fantasy")))
    policy = _policy(report)
    live = live_proposal_set(report, policy, _WIDE, 0)

    assert live.level_fills is not None
    assert live.level_fills.to_data() == {
        "destinations": ["description", "genres"],
        "work_identity_level": "title_and_creator",
    }
    assert _values(live, TargetDestination.DESCRIPTION) == [SYNOPSIS]
    assert _values(live, TargetDestination.GENRES) == [("Fantasy",)]
    outcomes = _outcomes(report, live, policy)
    for destination in ("description", "genres"):
        assert outcomes[destination].disposition == "candidate"
        assert outcomes[destination].policy_destination == "automatic"

    # Every other field is the `identifier` one, and the owner is not asked
    # about the filled ones a second time.
    identifier = live_proposal_set(report, policy, _IDENTIFIER, 0)
    filled = {TargetDestination.DESCRIPTION, TargetDestination.GENRES}
    assert [value for value in live.results if value.destination not in filled] == [
        value for value in identifier.results if value.destination not in filled
    ]
    derivation = derive_level(
        report, live, ReviewCase.create(live, report), policy, 1, _WIDE
    )
    assert derivation.notes == ()
    assert derivation.offer is None or not {"description", "genres"} & {
        value["destination"] for value in json.loads(derivation.offer)["fields"]
    }


def test_the_default_level_fills_nothing_new() -> None:
    report = _report(_refused(_synopsis(), *_genres("Fantasy")))
    policy = _policy(report)
    live = live_proposal_set(report, policy, _IDENTIFIER, 0)

    assert live.level_fills is None
    assert "level_fills" not in json.loads(live.to_json())
    assert live == evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )


def test_a_filled_set_reads_back_and_replays_only_with_its_fills() -> None:
    report = _report(_refused(_synopsis()))
    policy = _policy(report)
    live = live_proposal_set(report, policy, _WIDE, 3)
    destinations = human_review_destinations(policy)

    assert ProposalSet.from_json(live.to_json()) == live
    assert (
        evaluate_report(
            report,
            policy.resolved_id,
            destinations,
            derived_epoch=3,
            level_fills=live.level_fills,
        )
        == live
    )
    assert (
        evaluate_report(report, policy.resolved_id, destinations, derived_epoch=3)
        != live
    )


@pytest.mark.parametrize(
    "fills",
    (
        {"destinations": [], "work_identity_level": "title_and_creator"},
        {"destinations": ["title"], "work_identity_level": "title_and_creator"},
        {"destinations": ["description"], "work_identity_level": "identifier"},
        {"destinations": ["description"], "work_identity_level": "anything"},
        {
            "destinations": ["genres", "description"],
            "work_identity_level": "title_and_creator",
        },
    ),
)
def test_a_document_naming_other_fills_is_refused(fills: dict[str, object]) -> None:
    report = _report(_refused(_synopsis()))
    live = live_proposal_set(report, _policy(report), _WIDE, 0)
    document = {**json.loads(live.to_json()), "level_fills": fills}
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(
            json.dumps(
                document, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
        )


@pytest.mark.parametrize("destination", ("ask", "ignore"))
def test_a_field_that_is_not_automatic_keeps_asking(destination: str) -> None:
    report = _report(_refused(_synopsis(), *_genres("Fantasy")))
    policy = _policy(report, description_fill=destination, genres=destination)
    assert live_proposal_set(report, policy, _WIDE, 0).level_fills is None


def test_a_description_already_set_is_never_replaced_from_the_level() -> None:
    report = _report(_refused(_synopsis()))
    current = TargetField(
        TargetDestination.DESCRIPTION, TargetFieldState.VALUE, "The owner's text."
    )
    report = _with(
        report,
        target=replace(
            report.target,
            fields=tuple(
                current if value.destination is current.destination else value
                for value in report.target.fields
            ),
        ),
    )
    assert live_proposal_set(report, _policy(report), _WIDE, 0).level_fills is None


def test_a_catalogue_note_is_never_the_description_filled() -> None:
    """The note is on the record a fixed order prefers, and still loses."""
    note = _claim("refused-1", ClaimKind.DESCRIPTION, _NOTE, raw_order=2)
    alone = _report(_refused(note))
    assert live_proposal_set(alone, _policy(alone), _WIDE, 0).level_fills is None

    providers = []
    for source, text in (("hardcover", _NOTE), ("open_library", SYNOPSIS)):
        base = retained._candidate("refused-1", provider=source)
        stated = _claim(
            "refused-1", ClaimKind.DESCRIPTION, text, provider=source, raw_order=2
        )
        lane = retained._refused_lane(replace(base, claims=(*base.claims, stated)))
        providers.append(provider_observation(source, (lane,), authority=source))
    report = _with(alone, providers=tuple(providers))
    policy = _policy(report)
    live = live_proposal_set(report, policy, _WIDE, 0)
    assert set(_values(live, TargetDestination.DESCRIPTION)) == {_NOTE, SYNOPSIS}
    chosen = _outcomes(report, live, policy)["description"].candidate_id
    assert [
        value.value.value
        for value in _result(live, TargetDestination.DESCRIPTION).alternatives
        if value.alternative_id == chosen
    ] == [SYNOPSIS]


def test_a_genre_list_holding_a_format_word_still_asks() -> None:
    report = _report(_refused(*_genres("Fantasy", "Audiobook")))
    assert live_proposal_set(report, _policy(report), _WIDE, 0).level_fills is None


def test_the_level_fills_genres_as_the_source_names_them() -> None:
    """The genre list only changes what the owner is offered (#1347)."""
    report = _report(_refused(*_genres("Hard Sci-Fi", "Fantasy & Magic")))
    policy = _policy(report)
    live = live_proposal_set(report, policy, _WIDE, 0)

    assert live.level_fills is not None
    evidence = level_fill_evidence(report, live, TargetDestination.GENRES)
    (named,) = source_named_genre_result(report, evidence).alternatives
    assert named.value.value == ("Hard Sci-Fi", "Fantasy & Magic")
    assert _values(live, TargetDestination.GENRES) == [
        ("Fantasy", "Hard Science Fiction")
    ]
    outcome = _outcomes(report, live, policy)["genres"]
    assert (outcome.disposition, outcome.candidate_id) == (
        "candidate",
        named.alternative_id,
    )


def test_an_audiobook_with_no_accepted_recording_takes_no_level_description() -> None:
    """Only genres are automatic beside an unaccepted recording (ADR-0073)."""
    report = audiobook_genre_report(
        ("Drama",), ("Fantasy",), recording_runtime="40000.000"
    )
    assert live_proposal_set(report, _policy(report), _WIDE, 0).level_fills is None
