"""An Automatic genres decision the list's reading does not hold (#1347).

The owner is offered genres read through the genre list while Automatic
still writes them as the source names them (ADR-0118, decision 10). The case
page and the effect validator both reach the decision's value through the
source-named reading, so the case opens and the write binds.
"""

import json
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import field_effect_validation
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_policy import preview_policy
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFieldState
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    evaluate_report,
    source_named_genre_result,
)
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
        ["Fantasy Fiction", "Ghost Stories"],
        [["Fantasy", "Horror"]],
    ),
    "audiobook": (
        audnexus_book_report(),
        [
            "Literature & Fiction",
            "Mystery, Thriller & Suspense",
            "Science Fiction & Fantasy",
        ],
        [
            [
                "Adventure",
                "Hard Science Fiction",
                "Science Fiction",
                "Space Opera",
                "Thriller",
            ]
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


@pytest.mark.parametrize("media", CASES)
def test_the_case_opens_and_automatic_s_source_names_bind(
    tmp_path: Path, media: str
) -> None:
    report, written, offered = CASES[media]
    report = MetadataReport.from_json(report.to_json())
    with closing(open_repository(tmp_path / "genres.sqlite")) as repository:
        case_id, proposal = publish_genre_case(repository, report)
        decision = _decision(repository, case_id)
        (alternative,) = next(
            result.alternatives
            for result in proposal.results
            if result.destination.value == "genres"
        )
        # The decision is none of the alternatives the owner is offered.
        assert decision.candidate_id != alternative.alternative_id
        field = _genres(repository, case_id)
        assert field["automatic_decision"]["selected_value"] == {
            "kind": "list",
            "value": written,
        }
        assert [option["value"] for option in field["proposed_values"]] == offered
        authority = repository.field_effect_authority_source(decision)
        assert authority["decision_value"] == {"kind": "list", "value": written}


def test_a_no_change_row_for_source_names_lets_the_store_reopen(
    tmp_path: Path,
) -> None:
    """Genres already written, but for capitals, are recorded as no change.

    The candidate is in no alternative the case holds, and the store checks
    the row against its decision every time it opens.
    """
    names = ("Fantasy", "Literature & Fiction")
    report = genre_report(
        current=tuple(name.lower() for name in names),
        state=TargetFieldState.VALUE,
        genres=names,
    )
    store = tmp_path / "no-change.sqlite"
    with closing(open_repository(store)) as repository:
        case_id, proposal = publish_genre_case(
            repository, report, options={"genres": "replace"}
        )
        decision = _decision(repository, case_id)
        assert decision.outcome == "candidate"
        assert decision.candidate_id not in {
            alternative.alternative_id
            for result in proposal.results
            for alternative in result.alternatives
        }
        assert repository.record_current_field_effect_no_change(decision, 10)
    with closing(open_repository(store)) as repository:
        assert _decision(repository, case_id) == decision


LEFT_OUT = (
    "Another source gave a value that is not offered here. "
    "Choose whether to use this one."
)


@pytest.mark.parametrize(
    ("report", "withheld"),
    (
        # Both sources share Horror, so the one list offered holds every name.
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Horror Fiction",), ()),
                ("audnexus", "audnexus", ("Ghost Stories", "History"), ()),
            ),
            None,
            id="two providers",
        ),
        # Two records of one provider are combined as two providers are.
        pytest.param(
            audiobook_genre_report(
                None, ("Horror Fiction",), ("Ghost Stories", "History")
            ),
            None,
            id="two records of one provider",
        ),
        # Format words count as no genres, so the same is true beside them.
        pytest.param(
            audiobook_genre_report(
                ("Audiobook",), ("Horror Fiction",), ("Ghost Stories", "History")
            ),
            None,
            id="an audiobook with only format words",
        ),
        # The second record's genre is left out, but its tag is in the list.
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Ghost Stories",), ()),
                ("audnexus", "audnexus", ("Literature & Fiction",), ("Horror",)),
            ),
            None,
            id="a record that gives its tag",
        ),
        # Control: the second source's only name is left out of the list.
        pytest.param(
            sourced_genre_report(
                ("hardcover", "hardcover", ("Horror Fiction",), ()),
                ("audnexus", "audnexus", ("Literature & Fiction",), ()),
            ),
            LEFT_OUT,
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
            LEFT_OUT,
            id="two combine and a third is left out",
        ),
    ),
)
def test_a_combined_list_is_not_said_to_leave_a_source_out(
    tmp_path: Path, report: MetadataReport, withheld: str | None
) -> None:
    """Automatic abstains over two sources' names; the owner is offered one list."""
    with closing(open_repository(tmp_path / "combined.sqlite")) as repository:
        case_id, _ = publish_genre_case(repository, report)
        field = _genres(repository, case_id)
    assert field["automatic_decision"] is None
    proposed = field["proposed_values"]
    assert isinstance(proposed, list) and len(proposed) == 1
    assert field["automatic_withheld_reason"] == withheld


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
def test_a_source_name_no_value_can_hold_offers_nothing_as_named(
    tmp_path: Path, report: MetadataReport, destination: str
) -> None:
    """A source naming a genre no proposal value can hold (U+200B) offers no
    genres as named, so Automatic abstains on them rather than decide from
    the other source, and every preview and projection over the book works."""
    report = MetadataReport.from_json(report.to_json())
    named = source_named_genre_result(report)
    assert (named.outcome, named.alternatives) == (ProposalOutcome.INELIGIBLE, ())
    store = tmp_path / "odd.sqlite"
    with closing(open_repository(store)) as repository:
        case_id, _ = publish_genre_case(repository, report, destination)
        assert _genres(repository, case_id)["automatic_decision"] is None
        library = (report.target.library,)
        for draft in (_ask_except(), _ask_except(genres="automatic")):
            impact = preview_policy(draft, library, {}, repository).libraries[0]
            assert impact.cases_total == 1
        assert repository.persist_shadow_outcome(case_id, 20) is not None
    with closing(open_repository(store)) as repository:
        assert _genres(repository, case_id)["automatic_decision"] is None


def test_a_forged_genres_candidate_is_refused(tmp_path: Path) -> None:
    report, _, _ = CASES["ebook"]
    with closing(open_repository(tmp_path / "forged.sqlite")) as repository:
        case_id, _ = publish_genre_case(repository, report)
        decision = _decision(repository, case_id)
        fields = {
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
            )
        }
        forged = AutomaticDecision.create(
            **fields, candidate_id="alternative_" + "0" * 64
        )
        with pytest.raises(FieldEffectError) as refused:
            repository.field_effect_authority_source(forged)
        assert refused.value.code == "authority_binding"


def test_without_the_source_named_reading_the_case_fails_closed(
    tmp_path: Path,
) -> None:
    """Control: read only through the list, the decision no longer binds."""
    report, _, _ = CASES["ebook"]
    with closing(open_repository(tmp_path / "closed.sqlite")) as repository:
        case_id, _ = publish_genre_case(repository, report)
        decision = _decision(repository, case_id)
        listed = next(
            result
            for result in evaluate_report(report).results
            if result.destination.value == "genres"
        )
        with patch.object(
            field_effect_validation,
            "source_named_genre_result",
            lambda _report, _level=None: listed,
        ):
            with pytest.raises(FieldEffectError) as refused:
                repository.field_effect_authority_source(decision)
            assert refused.value.code == "authority_binding"
            with pytest.raises(Exception, match="unavailable"):
                _genres(repository, case_id)
