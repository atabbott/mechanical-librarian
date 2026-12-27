"""A list union takes the owner's linked record's members like any other's.

End to end through the real seams: `GenerateMetadataReport` over synthetic
Audible, Audnexus and Hardcover answers, then the real policy, proposal,
review case, persisted shadow outcome and review read. The audiobook's own
ASIN finds one Audnexus record; its Hardcover work link leads, through an
audio edition, to a second one. A tag fill unions both records' tags
(ADR-0104).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.metadata_policy import _cell, preview_policy
from mechanical_librarian.application.metadata_report import (
    DerivedRegenerationRequired,
)
from mechanical_librarian.application.regenerate_derived import upgrade_on_start
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
)
from tests.support.audiobook_providers import payload
from tests.support.close_recordings import _profile
from tests.support.genre_reports import publish_genre_case
from tests.support.ledger_partition import rewrite
from tests.support.owner_link_audiobooks import (
    _LEAD_EDITION,
    AUDIO_AUTHOR,
    AUDIO_TITLE,
    LEAD_ASIN,
    _audio_report,
)
from tests.support.policy_preview import _Capture
from tests.support.prepared_library import _not_configured, current_proposal

OWN_ASIN = payload("audnexus_book")["asin"]

# One record's Audnexus genres and tags.
_Terms = tuple[tuple[str, ...], tuple[str, ...]]


def _audnexus(own: _Terms, linked: _Terms) -> Callable[[httpx.Request], httpx.Response]:
    """The captured Audnexus book, stating each record's own genres and tags."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chapters"):
            return httpx.Response(404, json={})
        book = payload("audnexus_book")
        book["asin"] = request.url.path.split("/")[2]
        assert book["asin"] in {OWN_ASIN, LEAD_ASIN}
        genres, tags = own if book["asin"] == OWN_ASIN else linked
        book["genres"] = [
            {"asin": f"9{index:010d}", "name": name, "type": kind}
            for index, (kind, name) in enumerate(
                [*(("genre", name) for name in genres), *(("tag", tag) for tag in tags)]
            )
        ]
        return httpx.Response(200, json=book)

    return answer


def _report(
    tmp_path: Path,
    own: _Terms,
    linked: _Terms,
    current: dict[TargetDestination, object],
) -> MetadataReport:
    """The audiobook beside its admitted work link, holding its own ASIN,
    title and author, so its own record represents the work without it."""
    tmp_path.mkdir(mode=0o700)
    report = _audio_report(
        tmp_path,
        search=False,
        editions=(_LEAD_EDITION,),
        current={
            TargetDestination.ASIN: OWN_ASIN,
            TargetDestination.TITLE: AUDIO_TITLE,
            TargetDestination.AUTHORS: (AUDIO_AUTHOR,),
            **current,
        },
        audnexus=_audnexus(own, linked),
    )
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    # The second recording is in the report only through the link's anchor.
    assert {
        candidate.identity
        for provider in report.providers
        if provider.provider == "audnexus"
        for candidate in provider.candidates
    } == {
        f"audnexus-book-{OWN_ASIN}",
        f"audnexus-book-{LEAD_ASIN}",
    }
    return report


def _automatic(
    tmp_path: Path,
    terms: tuple[_Terms, _Terms],
    category: str,
    option: str,
    current: tuple[str, ...] | None = None,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    """Prepare the work, publish its case with `category` Automatic, and read
    the stored outcome, the decisions and the review field."""
    report = _report(
        tmp_path,
        *terms,
        {} if current is None else {TargetDestination(category): current},
    )
    # The store the report was prepared in holds the link row, so the case has
    # read the current link.
    with closing(open_repository(tmp_path / "state.sqlite3")) as repository:
        case_id, _ = publish_genre_case(
            repository, report, category=category, options={category: option}
        )
        outcome = next(
            value
            for value in json.loads(repository.persist_shadow_outcome(case_id, 4))[
                "outcomes"
            ]
            if value["destination"] == category
        )
        decided = {
            json.loads(raw)["destination"]
            for raw in repository.get_review_case_decisions(case_id)
        }
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == category
        )
    return outcome, decided, field


def _written(field: dict[str, Any]) -> list[str] | None:
    decision = field["automatic_decision"]
    return None if decision is None else decision["selected_value"]["value"]


_FANTASY = ("Fantasy",)


@pytest.mark.parametrize(
    ("own", "linked", "option", "current", "value"),
    [
        (("Own Tag",), ("Linked Tag",), "fill_empty", None, ["Own Tag", "Linked Tag"]),
        (
            ("Own Tag",),
            ("Linked Tag",),
            "add",
            ("Owner Tag",),
            ["Owner Tag", "Own Tag", "Linked Tag"],
        ),
        (("Own Tag",), ("Own Tag",), "fill_empty", None, ["Own Tag"]),
        (
            ("Own Tag",),
            ("Linked Tag",),
            "add",
            ("linked tag",),
            ["linked tag", "Own Tag"],
        ),
    ],
    ids=["fill_empty", "add", "the_link_repeats_a_tag", "the_link_s_tag_is_current"],
)
def test_a_tag_the_link_supports_joins_the_list(
    tmp_path: Path,
    own: tuple[str, ...],
    linked: tuple[str, ...],
    option: str,
    current: tuple[str, ...] | None,
    value: list[str],
) -> None:
    terms = ((_FANTASY, own), (_FANTASY, linked))
    outcome, decided, field = _automatic(
        tmp_path / "report", terms, "tags", option, current
    )
    assert (outcome["disposition"], outcome["reason_code"]) == (
        "candidate",
        "unique_supported_candidate",
    )
    assert "tags" in decided
    assert _written(field) == value
    assert field["automatic_withheld_reason"] is None


@pytest.mark.parametrize(
    ("option", "current", "routed"),
    [
        ("fill_empty", None, ("automatic", "abstention")),
        # With no one list chosen there is no effect for a recording's
        # qualification to name, so Automatic routes it to the owner.
        ("add", ("Owner Genre",), ("ask", "manual")),
    ],
    ids=["fill_empty", "add_beside_a_current_genre"],
)
def test_genre_lists_that_disagree_stay_the_owners(
    tmp_path: Path,
    option: str,
    current: tuple[str, ...] | None,
    routed: tuple[str, str],
) -> None:
    """Genres choose one source's list, and the link's longer list disagrees
    with the item's own, so a link settles nothing here."""
    terms = ((_FANTASY, ()), ((*_FANTASY, "Linked Genre"), ()))
    outcome, decided, field = _automatic(
        tmp_path / "report", terms, "genres", option, current
    )
    assert (outcome["policy_destination"], outcome["disposition"]) == routed
    assert outcome["candidate_id"] is None
    assert outcome["reason_code"] == "ambiguous_evidence"
    assert "genres" not in decided
    assert _written(field) is None
    assert ["Fantasy", "Linked Genre"] in [
        value["value"] for value in field["proposed_values"]
    ]


def _preview_tags(report: MetadataReport) -> tuple[str | None, tuple[str, str | None]]:
    """The policy preview's tags row with every category Automatic: its
    reason and the cell it shows (#2231 reads the stored routing)."""
    capture = _Capture((report,), _profile("ask"))
    preview = preview_policy(
        _profile("automatic"), (report.target.library,), {}, capture
    )
    (case,) = preview.libraries[0].comparisons
    row = {field.destination: field for field in case.fields}["tags"]
    return row.draft.reason, _cell(row.draft, row.draft_destination)


def test_the_policy_preview_writes_the_list_the_stored_outcome_decides(
    tmp_path: Path,
) -> None:
    report = _report(
        tmp_path / "report",
        (_FANTASY, ("Own Tag",)),
        (_FANTASY, ("Linked Tag",)),
        {},
    )
    assert _preview_tags(report) == (None, ("write", '["Own Tag", "Linked Tag"]'))


def test_a_book_linked_before_an_upgrade_is_decided_without_a_new_link(
    tmp_path: Path,
) -> None:
    """The start drops what an earlier build derived and keeps the owner's
    link, so the next reading decides on what it reaches."""
    report = _report(
        tmp_path / "report", (_FANTASY, ("Own Tag",)), (_FANTASY, ("Linked Tag",)), {}
    )
    database = tmp_path / "report" / "state.sqlite3"
    options = {"tags": "fill_empty"}
    with closing(open_repository(database)) as repository:
        publish_genre_case(repository, report, category="tags", options=options)
    assert (
        rewrite(
            database,
            f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION - 1}",
        )
        == 1
    )
    with pytest.raises(DerivedRegenerationRequired):
        open_repository(database)
    assert (
        upgrade_on_start(
            SQLiteRegenerationStore(database, lambda: 1_700_000_000),
            configuration=_not_configured,
            grace_seconds=0,
        )
        is None
    )
    with closing(open_repository(database)) as repository:
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM owner_links"
        ).fetchone() == (1,)
        assert repository._connection.execute(
            "SELECT COUNT(*) FROM automatic_decisions"
        ).fetchone() == (0,)
        repository.publish(report, lambda: True)
        proposal = current_proposal(repository, report)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        repository.persist_shadow_outcome(case_id, 1_001)
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == "tags"
        )
    assert _written(field) == ["Own Tag", "Linked Tag"]
