"""Covers while nothing admits the audiobook's recording (#2239).

The files state no running time beside their own ASIN, and that Audible
product has a cover. Its identity is a verified work match, but no cover is
ranked or recommended until the recording is admitted. The owner can still
choose it, and nothing is automatic.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.metadata_report import ClaimKind
from mechanical_librarian.domain.proposal_set import (
    provider_candidate_represents_target_recording,
)
from tests.support.close_recordings import (
    _NAMED,
    ASIN,
    STATED,
    _Covers,
    _report,
    cover_library,
    unadmitted_own_asin,
)


def _offered(library: Any) -> dict[str, Any]:
    return next(row for row in library.comparison["candidates"] if not row["incumbent"])


@pytest.mark.parametrize(
    ("size", "stage"),
    [
        pytest.param(
            None, ("empty", None, ["no_confirmed_candidates"]), id="missing-cover"
        ),
        pytest.param(
            (100, 100), ("keep", "below_floor", ["below_floor"]), id="tiny-cover"
        ),
    ],
)
def test_no_cover_is_ranked_or_recommended_while_the_recording_is_not_admitted(
    tmp_path: Path,
    size: tuple[int, int] | None,
    stage: tuple[str, str | None, list[str]],
) -> None:
    report = unadmitted_own_asin(tmp_path / "report", size)
    assert report.audio is not None
    assert not admitted_audiobook_identity(report)
    assert any(
        provider_candidate_represents_target_recording(report, provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
    )
    with cover_library(tmp_path / "library", report, link=None) as library:
        stored = json.loads(
            library.repository.current_cover_consideration_document(
                library.case.review_case_id
            )
        )
        for policy in (
            library.comparison["policy"],
            json.loads(stored["policy_report_document"]),
        ):
            assert (
                policy["status"],
                policy["recommended_candidate_reference"],
                policy["acceptable_candidate_references"],
                policy["owner_ready"],
            ) == ("abstained", None, [], False)
            assert (
                policy["stage"]["outcome"],
                policy["stage"]["reason"],
                policy["reasons"],
            ) == stage
        offered = _offered(library)
        assert offered["identity"]["outcome"] == "verified_work_match"
        assert (
            offered["deterministic_rank"],
            offered["state"],
            offered["selectable"],
            offered["manual_eligible"],
        ) == (None, "excluded", False, True)
        assert {
            context["recommendation"]
            for context in library.comparison["choice_contexts"]
        } == {"no_recommendation"}
        assert library.comparison["ready"] is True
        library.service.validate_decision(
            library.case.review_case_id,
            library.comparison["consideration_id"],
            "accept",
            {"kind": "cover", "value": offered["artifact_id"]},
        )
        assert (
            library.repository.get_review_case_decisions(library.case.review_case_id)
            == ()
        )


def test_the_same_cover_is_recommended_once_the_running_time_admits_it(
    tmp_path: Path,
) -> None:
    own = (ClaimKind.ASIN, ASIN, "embedded_tag", None)
    report = _report(
        tmp_path / "report",
        STATED,
        own,
        link=None,
        current=_NAMED,
        cover_observer=_Covers(),
    )
    assert admitted_audiobook_identity(report)
    with cover_library(tmp_path / "library", report, link=None) as library:
        policy = library.comparison["policy"]
        offered = _offered(library)
        assert (policy["status"], policy["owner_ready"]) == ("recommended", True)
        assert policy["recommended_candidate_reference"] == offered["reference"]
        assert (
            offered["deterministic_rank"],
            offered["state"],
            offered["selectable"],
        ) == (1, "recommended", True)
