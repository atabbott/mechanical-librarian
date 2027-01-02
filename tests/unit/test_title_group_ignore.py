"""Subtitle or Series on Ignore leaves the title as it is on Ask me (#2722, #2729).

The title, subtitle and series are decided together. An ignored subtitle or
series is cut down only after their combinations are formed, so the title is
decided exactly as with that field on Ask me, while the ignored field offers
nothing and reaches neither the owner nor the reviewer.
"""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalSet,
    ProposalValueError,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.audiobook_reports import publish_audiobook_preview
from tests.support.decision_books import Decided, decide, generated_book, report_for

# Books whose title was decided or written differently between Ask me and
# Ignore on Series before #2722 (audiobook 67 wrote another title). On
# audiobook 242 the title's manual outcome comes only from the withheld
# series (shadow_review.py, decision_manual).
SERIES_BOOKS = (("audiobook", 4), ("audiobook", 67), ("audiobook", 242), ("ebook", 15))


def _decided(media: str, seed: int, field: str, setting: str) -> Decided:
    return decide(
        replace(generated_book(seed, media), destinations=((field, setting),))
    )


@pytest.mark.parametrize(("media", "seed"), SERIES_BOOKS)
def test_series_on_ignore_decides_the_title_as_on_ask_me(media: str, seed: int) -> None:
    ask = _decided(media, seed, "series", "ask")
    ignore = _decided(media, seed, "series", "ignore")
    for name in ("title", "subtitle"):
        assert ask.fields.get(name) == ignore.fields.get(name), name
    series = ignore.fields.get("series")
    assert series is None or (series.disposition == "ignore" and not series.writes)
    # Nothing is chosen for the ignored series, even from its kept result.
    assert all(
        value.candidate_id is None
        for value in ignore.outcome.outcomes
        if value.destination == "series"
    )


@pytest.mark.parametrize(("media", "seed"), SERIES_BOOKS)
def test_an_ignored_series_is_kept_for_the_title_decision_alone(
    media: str, seed: int
) -> None:
    ask = _decided(media, seed, "series", "ask").proposal
    ignored = _decided(media, seed, "series", "ignore")
    proposal = ignored.proposal
    stored = {value.destination: value for value in proposal.results}
    series = stored[TargetDestination.SERIES]
    assert series.outcome is ProposalOutcome.INELIGIBLE
    assert series.reasons == ("policy_ignored",)
    assert series.alternatives == ()
    asked = {value.destination: value for value in ask.results}
    assert proposal.policy_withheld == (asked[TargetDestination.SERIES],)
    assert proposal.decision_results == ask.results
    assert proposal.bibliographic_combinations == ask.bibliographic_combinations
    assert ProposalSet.from_json(proposal.to_json()) == proposal

    case = ReviewCase.create(proposal, ignored.report)
    owner = ShadowReviewPacket.create(case, proposal, ignored.report)
    assert "series" not in {value["destination"] for value in owner.proposals}
    assert not any(
        selection["destination"] == "series"
        for combination in owner.bibliographic_combinations
        for selection in combination["selections"]
    )
    decision = ShadowReviewPacket.create(
        case, proposal, ignored.report, include_policy_ignored=True
    )
    # The decision preview reads this packet, so it names the title the
    # stored decision does, as on Ask me (#2722).
    asked_case = ReviewCase.create(ask, ignored.report)
    # A book whose title nothing disputes has no title decision on either side.
    asked_title = {
        value.destination: (value.recommendation, value.reason_code)
        for value in decide_shadow_packet(
            ShadowReviewPacket.create(
                asked_case, ask, ignored.report, include_policy_ignored=True
            )
        ).decisions
    }.get("title")
    decided_title = {
        value.destination: (value.recommendation, value.reason_code)
        for value in decide_shadow_packet(decision).decisions
    }.get("title")
    assert decided_title == asked_title
    assert (decided_title is None) is (seed == 242)
    (offered,) = (
        value for value in decision.proposals if value["destination"] == "series"
    )
    assert {value["candidate_id"] for value in offered["candidates"]} == {
        value.alternative_id for value in asked[TargetDestination.SERIES].alternatives
    }


@pytest.mark.parametrize(("media", "seed"), (("audiobook", 1), ("ebook", 1)))
def test_subtitle_follows_its_own_setting(media: str, seed: int) -> None:
    decided = {
        setting: _decided(media, seed, "subtitle", setting)
        for setting in ("ask", "ignore")
    }
    assert decided["ask"].fields.get("title") == decided["ignore"].fields.get("title")
    subtitle = decided["ignore"].fields.get("subtitle")
    assert subtitle is None or (
        subtitle.disposition == "ignore" and not subtitle.writes
    )
    assert all(
        value.candidate_id is None
        for value in decided["ignore"].outcome.outcomes
        if value.destination == "subtitle"
    )
    asked = decided["ask"].fields.get("subtitle")
    assert asked is None or asked.disposition == "manual"


def test_a_withheld_result_must_stand_for_an_ignored_field() -> None:
    proposal = _decided("audiobook", 67, "series", "ignore").proposal
    document = json.loads(proposal.to_json())
    empty = {**document, "policy_withheld": []}
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(json.dumps(empty, sort_keys=True, separators=(",", ":")))
    with pytest.raises(ProposalValueError):
        ProposalSet.create(
            report_id=proposal.report_id,
            target_fingerprint=proposal.target_fingerprint,
            results=proposal.decision_results,
            resolved_policy_id=proposal.resolved_policy_id,
            bibliographic_combinations=proposal.bibliographic_combinations,
            media_kind=proposal.media_kind,
            policy_withheld=proposal.policy_withheld,
        )


def test_an_automatic_title_beside_an_ignored_series_projects(
    tmp_path: Path,
) -> None:
    """The field-effect check cites the title's combination from the results
    the decision was made on, withheld series included, so an automatic
    title decision beside an ignored series still projects (#2722)."""
    builtin = dict(MetadataPolicyProfile.builtin().destinations)
    automatic = tuple(key for key, value in builtin.items() if value == "automatic")
    destinations = {
        **{key: value for key, value in builtin.items() if key not in automatic},
        "series": "ignore",
        "subtitle": "ask",
    }
    report = report_for(generated_book(14, "ebook"))
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository, report, automatic, selected_destinations=destinations
        )
        assert case_id is not None
        repository.persist_shadow_outcome(case_id, 4)
        connection = repository._connection
        case = ReviewCase.from_json(
            connection.execute(
                "SELECT document FROM review_cases WHERE review_case_id=?",
                (case_id,),
            ).fetchone()[0]
        )
        proposal = ProposalSet.from_json(case.proposal_document)
        stored = MetadataReport.from_json(
            connection.execute(
                "SELECT document FROM metadata_reports WHERE report_id=?",
                (case.report_id,),
            ).fetchone()[0]
        )
        row = connection.execute(
            "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=?",
            (case_id,),
        ).fetchone()
        outcome = ShadowOutcomeSet.from_json(row[0]) if row else None
        titles = [
            decision
            for (document,) in connection.execute(
                "SELECT document FROM automatic_decisions WHERE review_case_id=?",
                (case_id,),
            )
            if (decision := AutomaticDecision.from_json(document)).destination
            == "title"
        ]
    assert proposal.policy_withheld
    assert titles
    assert outcome is not None
    for decision in titles:
        _automatic_decision_value(
            decision, case, stored, proposal, outcome, starter_genre_list()
        )
