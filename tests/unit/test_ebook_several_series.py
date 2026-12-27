"""An ebook offered several series is the owner's until #987 (#2932)."""

import json
from contextlib import closing

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
    RecordHumanDecision,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.automatic_refusal import AUTOMATIC_REFUSAL_TEXT
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from tests.support.audiobook_reports import publish_audiobook_preview
from tests.support.same_name_series import same_name_series_report


@pytest.mark.parametrize("media", ("ebook", "audiobook"))
def test_the_ebook_asks_and_takes_the_whole_list(tmp_path, media: str) -> None:
    report = same_name_series_report(
        media, name="Reading Order", second_series=("Wider World", "8")
    )
    with closing(open_repository(tmp_path / "series.sqlite")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository,
            report,
            ("series", "title_layout"),
            selected_options={
                "series": "primary_narrative",
                "title_layout": "preserve",
            },
        )
        outcomes = ShadowOutcomeSet.from_json(
            repository.persist_shadow_outcome(case_id, 4)
        )
        series = next(v for v in outcomes.outcomes if v.destination == "series")
        written = [
            json.loads(value)["destination"]
            for value in repository.get_review_case_decisions(case_id)
        ]
        asking = [
            item["destination"]
            for item in BrowseReviewLibrary(repository).attention(
                search=None, limit=50, cursor=None
            )["items"]
        ]
        if media == "audiobook":
            assert series.disposition == "candidate"
            assert "series" in written and "series" not in asking
            decision = next(
                value
                for value in map(
                    AutomaticDecision.from_json,
                    repository.get_review_case_decisions(case_id),
                )
                if value.destination == "series"
            )
            assert repository.field_effect_authority_source(decision)[
                "decision_value"
            ] == {
                "kind": "series",
                "value": [{"name": "Reading Order", "sequence": "1"}],
            }
            return
        assert series.disposition == "abstention"
        assert series.reason_code == "series_several_offered"
        assert "series" not in written and "series" in asking

        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == "series"
        )
        assert AUTOMATIC_REFUSAL_TEXT["series_several_offered"] in json.dumps(field)
        (offered,) = field["proposed_values"]
        assert [member["name"] for member in offered["value"]] == [
            "Reading Order",
            "Wider World",
        ]
        RecordHumanDecision(repository, clock=lambda: 10).run(
            case_id,
            proposal_id=field["proposal_id"],
            target_fingerprint=field["target_fingerprint"],
            destination="series",
            actor="owner",
            outcome="accept",
            selected_value=offered,
            idempotency_key="accept-the-whole-list",
        )
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == "series"
        )
        assert field["human_decision"]["selected_value"] == offered
