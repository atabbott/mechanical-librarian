"""Automatic genres decisions read through the genre list (#1347).

Automatic decides the genres the owner is offered, read through the list the
set was read with, under Fill only, Tidy and add, and Replace (ADR-0118,
decision 9). The case page and the effect validator both reach the decision's
value from the case's own alternatives, so the case opens and the write binds.
"""

import json
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_policy import preview_policy
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFieldState
from tests.support.genre_reports import (
    audiobook_genre_report,
    audnexus_book_report,
    genre_report,
    publish_genre_case,
    sourced_genre_report,
)

CASES = {
    "ebook": (
        genre_report(genres=("Fantasy Fiction", "Ghost Stories")),
        ["Fantasy", "Horror"],
    ),
    "audiobook": (
        audnexus_book_report(),
        [
            "Adventure",
            "Hard Science Fiction",
            "Science Fiction",
            "Space Opera",
            "Thriller",
        ],
    ),
}


def _genres(repository, case_id: str) -> dict[str, object]:
    return next(
        field
        for field in InspectCurrentReviewCase(repository).run(case_id)["fields"]
        if field["destination"] == "genres"
    )


def _decision(repository, case_id: str) -> AutomaticDecision:
    (decision,) = (
        AutomaticDecision.from_json(raw)
        for raw in repository.get_review_case_decisions(case_id)
        if json.loads(raw)["destination"] == "genres"
    )
    return decision


def _forged(decision: AutomaticDecision, **changes: Any) -> AutomaticDecision:
    """The decision made again by hand with `changes`."""
    fields: dict[str, Any] = {
        name: getattr(decision, name)
        for name in (
            "review_case_id",
            "report_id",
            "proposal_set_id",
            "proposal_id",
            "target_fingerprint",
            "destination",
            "outcome",
            "resolved_policy_id",
            "policy_generation",
            "rule_id",
            "policy_category",
            "policy_option",
            "qualification_manifest_sha256",
            "source_outcome_id",
            "bundle_id",
            "occurred_at",
            "candidate_id",
        )
    }
    return AutomaticDecision.create(**(fields | changes))


@pytest.mark.parametrize("media", CASES)
def test_the_case_opens_and_automatic_binds_the_offered_genres(
    tmp_path: Path, media: str
) -> None:
    report, offered = CASES[media]
    report = MetadataReport.from_json(report.to_json())
    with closing(open_repository(tmp_path / "genres.sqlite")) as repository:
        case_id, proposal = publish_genre_case(repository, report)
        decision = _decision(repository, case_id)
        (alternative,) = next(
            result.alternatives
            for result in proposal.results
            if result.destination.value == "genres"
        )
        # Automatic decides the one list the owner is offered.
        assert decision.candidate_id == alternative.alternative_id
        field = _genres(repository, case_id)
        assert field["automatic_decision"]["selected_value"] == {
            "kind": "list",
            "value": offered,
        }
        assert [option["value"] for option in field["proposed_values"]] == [offered]
        authority = repository.field_effect_authority_source(decision)
        assert authority["decision_value"] == {"kind": "list", "value": offered}


def test_a_tidy_decision_binds_its_tidied_value(tmp_path: Path) -> None:
    """Tidy and add renames in place, keeps an unknown name and adds the
    source's genres; the validator works the same value out again."""
    report = genre_report(
        current=("Zorblax", "Fantasy Fiction"),
        state=TargetFieldState.VALUE,
        genres=("Horror Fiction",),
    )
    with closing(open_repository(tmp_path / "tidy.sqlite")) as repository:
        case_id, _ = publish_genre_case(repository, report, options={"genres": "add"})
        decision = _decision(repository, case_id)
        authority = repository.field_effect_authority_source(decision)
        assert authority["decision_value"] == {
            "kind": "list",
            "value": ["Zorblax", "Fantasy", "Horror"],
        }
        # A decision that claims Tidy where the outcome chose Replace is
        # refused, so a hand-made Tidy value cannot bind.
        forged = _forged(decision, policy_option="replace")
        with pytest.raises(FieldEffectError) as refused:
            repository.field_effect_authority_source(forged)
        assert refused.value.code == "authority_binding"


def test_a_tidy_decision_with_no_source_binds_cites_nothing_and_is_written(
    tmp_path: Path,
) -> None:
    """No source offers the book a genre: Tidy and add still renames the names
    it holds. The decision cites nothing, opens on the case, binds only the
    candidate this set and these names derive, and survives a reopen."""
    report = genre_report(
        current=("Zorblax", "Fantasy Fiction", "Fiction"),
        state=TargetFieldState.VALUE,
        genres=(),
    )
    tidied = {"kind": "list", "value": ["Zorblax", "Fantasy"]}
    path = tmp_path / "sourceless.sqlite"
    with closing(open_repository(path)) as repository:
        case_id, proposal = publish_genre_case(
            repository, report, options={"genres": "add"}
        )
        assert not next(
            result.alternatives
            for result in proposal.results
            if result.destination.value == "genres"
        )
        decision = _decision(repository, case_id)
        field = _genres(repository, case_id)
        assert field["automatic_decision"]["selected_value"] == tidied
        assert field["proposed_values"] == []
        authority = repository.field_effect_authority_source(decision)
        assert authority["decision_value"] == tidied
        assert repository.field_effect_plan_row(decision)["sources"] == []
        for changes in (
            {"candidate_id": "alternative_" + "0" * 64},
            {"policy_option": "replace"},
        ):
            with pytest.raises(FieldEffectError) as refused:
                repository.field_effect_authority_source(_forged(decision, **changes))
            assert refused.value.code == "authority_binding"
    with closing(open_repository(path, create=False)) as repository:
        assert (
            _genres(repository, case_id)["automatic_decision"]["selected_value"]
            == tidied
        )


def test_activity_shows_the_value_tidy_writes(tmp_path: Path) -> None:
    """Activity's New value for a Tidy and add decision is the value it
    writes, the held genres renamed with the source's added, not the
    source's own list; Policy option names Tidy and add (#1347 T13)."""
    from mechanical_librarian.domain.activity_records import readable_activity_event

    report = genre_report(
        current=("Zorblax", "Fantasy Fiction"),
        state=TargetFieldState.VALUE,
        genres=("Horror Fiction",),
    )
    with closing(open_repository(tmp_path / "activity.sqlite")) as repository:
        publish_genre_case(repository, report, options={"genres": "add"})
        activity = repository.field_effect_activity_page(
            search=None, event_type="metadata", occurred_after=0, page=1, page_size=50
        )
        (event,) = (
            value for value in activity["events"] if value["destination"] == "genres"
        )
        readable_activity_event(
            event,
            MetadataReport.from_json(activity["report_documents"][report.report_id]),
        )
    evidence = {fact["label"]: fact["value"] for fact in event["evidence"]}
    assert evidence["Previous value"] == "Zorblax, Fantasy Fiction"
    assert evidence["New value"] == "Zorblax, Fantasy, Horror"
    assert evidence["Policy option"] == "Genres: Tidy and add"


def test_a_list_read_no_change_row_lets_the_store_reopen(tmp_path: Path) -> None:
    """Genres already written, but for capitals, are recorded as no change.

    The candidate is the case's own alternative, and the store checks the row
    against its decision every time it opens.
    """
    report = genre_report(
        current=("fantasy", "horror"),
        state=TargetFieldState.VALUE,
        genres=("Fantasy Fiction", "Ghost Stories"),
    )
    store = tmp_path / "no-change.sqlite"
    with closing(open_repository(store)) as repository:
        case_id, proposal = publish_genre_case(
            repository, report, options={"genres": "replace"}
        )
        decision = _decision(repository, case_id)
        assert decision.outcome == "candidate"
        assert decision.candidate_id in {
            alternative.alternative_id
            for result in proposal.results
            for alternative in result.alternatives
        }
        assert repository.record_current_field_effect_no_change(decision, 10)
    with closing(open_repository(store)) as repository:
        assert _decision(repository, case_id) == decision


@pytest.mark.parametrize(
    "report",
    (
        # Both sources share Horror, so the one list offered holds every name.
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Horror Fiction",), ()),
                ("audnexus", "audnexus", ("Ghost Stories", "History"), ()),
            ),
            id="two providers",
        ),
        # Two records of one provider are combined as two providers are.
        pytest.param(
            audiobook_genre_report(
                None, ("Horror Fiction",), ("Ghost Stories", "History")
            ),
            id="two records of one provider",
        ),
        # Format words count as no genres, so the same is true beside them.
        pytest.param(
            audiobook_genre_report(
                ("Audiobook",), ("Horror Fiction",), ("Ghost Stories", "History")
            ),
            id="an audiobook with only format words",
        ),
        # The second record's genre is left out, but its tag is in the list.
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Ghost Stories",), ()),
                ("audnexus", "audnexus", ("Literature & Fiction",), ("Horror",)),
            ),
            id="a record that gives its tag",
        ),
        # Control: the second source's only name is left out of the list.
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Horror Fiction",), ()),
                ("audnexus", "audnexus", ("Literature & Fiction",), ()),
            ),
            id="a left-out source",
        ),
        # Two sources combine, and the third states only a left-out name:
        # its value is offered nowhere, so the sentence stays.
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Horror Fiction",), ()),
                ("audnexus", "audnexus", ("Ghost Stories", "History"), ()),
                ("catalogue", "open_library", ("Literature & Fiction",), ()),
            ),
            id="two combine and a third is left out",
        ),
    ),
)
def test_automatic_decides_the_one_list_the_sources_combine_into(
    tmp_path: Path, report: MetadataReport
) -> None:
    """Sources that share a genre, or that give none, offer one list, and
    Automatic decides it with nothing said withheld."""
    with closing(open_repository(tmp_path / "combined.sqlite")) as repository:
        case_id, _ = publish_genre_case(repository, report)
        field = _genres(repository, case_id)
    proposed = field["proposed_values"]
    assert isinstance(proposed, list) and len(proposed) == 1
    assert field["automatic_decision"]["selected_value"] == {
        "kind": "list",
        "value": proposed[0]["value"],
    }
    assert field["automatic_withheld_reason"] is None


ODD = "Thriller\u200b"


def _ask_except(**chosen: str) -> MetadataPolicyProfile:
    builtin = MetadataPolicyProfile.builtin()
    return MetadataPolicyProfile.create(
        "Preview genres " + chosen.get("genres", "ask"),
        dict(builtin.options) | {"genres": "fill_empty"},
        {
            name: "unsupported" if route == "unsupported" else chosen.get(name, "ask")
            for name, route in builtin.destinations
        },
    )


@pytest.mark.parametrize("destination", ("automatic", "ask"))
@pytest.mark.parametrize(
    "report",
    (
        pytest.param(
            audiobook_genre_report(None, ("Horror Fiction", ODD), ("Ghost Stories",)),
            id="audiobook with a second good source",
        ),
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Horror Fiction", ODD), ()),
                ("catalogue", "open_library", ("Ghost Stories",), ()),
            ),
            id="ebook",
        ),
    ),
)
def test_a_source_name_no_value_can_hold_is_unknown_to_the_list(
    tmp_path: Path, report: MetadataReport, destination: str
) -> None:
    """A source naming a genre no proposal value can hold (U+200B) gives no
    genre for it, so Automatic decides the genres the list reads, and every
    preview and projection over the book works."""
    report = MetadataReport.from_json(report.to_json())
    decided = (
        {"kind": "list", "value": ["Horror"]} if destination == "automatic" else None
    )
    store = tmp_path / "odd.sqlite"
    with closing(open_repository(store)) as repository:
        case_id, _ = publish_genre_case(repository, report, destination)
        decision = _genres(repository, case_id)["automatic_decision"]
        assert (decision and decision["selected_value"]) == decided
        library = (report.target.library,)
        for draft in (_ask_except(), _ask_except(genres="automatic")):
            impact = preview_policy(draft, library, {}, repository).libraries[0]
            assert impact.cases_total == 1
        assert repository.persist_shadow_outcome(case_id, 20) is not None
    with closing(open_repository(store)) as repository:
        decision = _genres(repository, case_id)["automatic_decision"]
        assert (decision and decision["selected_value"]) == decided


def test_a_forged_genres_candidate_is_refused(tmp_path: Path) -> None:
    report, _ = CASES["ebook"]
    with closing(open_repository(tmp_path / "forged.sqlite")) as repository:
        case_id, _ = publish_genre_case(repository, report)
        decision = _decision(repository, case_id)
        forged = _forged(decision, candidate_id="alternative_" + "0" * 64)
        with pytest.raises(FieldEffectError) as refused:
            repository.field_effect_authority_source(forged)
        assert refused.value.code == "authority_binding"
