"""A list member only the owner's link supports decides nothing (#2331).

End to end through the real seams: `GenerateMetadataReport` over synthetic
Audible, Audnexus and Hardcover answers, then the real policy, proposal,
review case, persisted shadow outcome and review read. The audiobook's own
ASIN finds one Audnexus record; its Hardcover work link leads, through an
audio edition, to a second record kept only by the link's anchor. A tag fill
unions both records' tags into one value citing both, so the whole-value
link gate alone let a tag only the link's record holds be written. Each
withheld list has an ungated control showing Automatic would otherwise
write it, and a list whose every member the item itself holds still
decides.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_policy import _cell, preview_policy
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.audiobook_corroboration import owner_band_recordings
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
)
from mechanical_librarian.domain.proposal_set import owner_link_reached
from tests.integration.test_owner_link_close_recording import _case
from tests.integration.test_owner_link_shadow_first import (
    _LEAD_EDITION,
    LEAD_ASIN,
    _ungated,
)
from tests.support.audiobook_providers import payload
from tests.support.close_recordings import _beside_another_listing, _profile
from tests.support.genre_reports import publish_genre_case
from tests.support.owner_link_audiobooks import (
    AUDIO_AUTHOR,
    AUDIO_TITLE,
    _audio_report,
)
from tests.support.owner_link_audiobooks import _audnexus as _captured_audnexus
from tests.support.policy_preview import _Capture

OWN_ASIN = payload("audnexus_book")["asin"]
WITHHELD = "Only the book you linked supports this value, so it is left to you."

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
        candidate.identity: owner_link_reached(report, provider, candidate)
        for provider in report.providers
        if provider.provider == "audnexus"
        for candidate in provider.candidates
    } == {
        f"audnexus-book-{OWN_ASIN}": None,
        f"audnexus-book-{LEAD_ASIN}": "owner_link_anchor",
    }
    return report


def _automatic(
    tmp_path: Path,
    terms: tuple[_Terms, _Terms],
    category: str,
    option: str,
    current: tuple[str, ...] | None = None,
    *,
    ungated: bool = False,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    """Prepare the work, publish its case with `category` Automatic, and read
    the stored outcome, the decisions and the review field."""
    report = _report(
        tmp_path,
        *terms,
        {} if current is None else {TargetDestination(category): current},
    )
    with (
        _ungated() if ungated else ExitStack(),
        # The store the report was prepared in holds the link row, so the
        # case has read the current link.
        closing(open_repository(tmp_path / "state.sqlite3")) as repository,
    ):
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
    ("own", "linked", "option", "current", "ungated_value"),
    [
        (("Own Tag",), ("Linked Tag",), "fill_empty", None, ["Own Tag", "Linked Tag"]),
        (
            ("Own Tag",),
            ("Linked Tag",),
            "add",
            ("Owner Tag",),
            ["Owner Tag", "Own Tag", "Linked Tag"],
        ),
        (
            ("Own Tag",),
            ("Own Tag", "Linked Tag"),
            "fill_empty",
            None,
            ["Own Tag", "Linked Tag"],
        ),
    ],
    ids=["fill_empty", "add_beside_a_current_tag", "link_record_a_superset"],
)
def test_a_tag_only_the_link_supports_leaves_the_whole_list_to_the_owner(
    tmp_path: Path,
    own: tuple[str, ...],
    linked: tuple[str, ...],
    option: str,
    current: tuple[str, ...] | None,
    ungated_value: list[str],
) -> None:
    """The audit found ["Own Tag", "Linked Tag"] decided and written."""
    terms = ((_FANTASY, own), (_FANTASY, linked))
    outcome, decided, field = _automatic(
        tmp_path / "gated", terms, "tags", option, current
    )
    assert (outcome["policy_destination"], outcome["disposition"]) == (
        "automatic",
        "abstention",
    )
    assert outcome["reason_code"] == "owner_link_unqualified"
    assert outcome["candidate_id"] is None
    assert outcome["would_admit"]["rule"] == "owner_link"
    assert "tags" not in decided
    assert _written(field) is None
    assert field["automatic_withheld_reason"] == WITHHELD
    # Control: the same records with an ordinary admission write the union.
    outcome, decided, field = _automatic(
        tmp_path / "ungated", terms, "tags", option, current, ungated=True
    )
    assert (outcome["disposition"], outcome["reason_code"]) == (
        "candidate",
        "unique_supported_candidate",
    )
    assert "tags" in decided
    assert _written(field) == ungated_value


@pytest.mark.parametrize(
    ("linked", "option", "current", "value"),
    [
        (("Own Tag",), "fill_empty", None, ["Own Tag"]),
        (("Linked Tag",), "add", ("linked tag",), ["linked tag", "Own Tag"]),
    ],
    ids=["the_link_repeats_the_own_tag", "the_link_s_tag_is_already_current"],
)
def test_a_tag_list_the_item_itself_holds_every_member_of_still_decides(
    tmp_path: Path,
    linked: tuple[str, ...],
    option: str,
    current: tuple[str, ...] | None,
    value: list[str],
) -> None:
    terms = ((_FANTASY, ("Own Tag",)), (_FANTASY, linked))
    outcome, decided, field = _automatic(
        tmp_path / "report", terms, "tags", option, current
    )
    assert (outcome["disposition"], outcome["reason_code"]) == (
        "candidate",
        "unique_supported_candidate",
    )
    assert "would_admit" not in outcome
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
@pytest.mark.parametrize("ungated", [False, True], ids=["gated", "ungated"])
def test_a_genre_only_the_link_supports_is_never_written(
    tmp_path: Path,
    option: str,
    current: tuple[str, ...] | None,
    routed: tuple[str, str],
    ungated: bool,
) -> None:
    """Genres choose one source's list, and the link's longer list disagrees
    with the item's own, so nothing is chosen with or without the gate."""
    terms = ((_FANTASY, ()), ((*_FANTASY, "Linked Genre"), ()))
    outcome, decided, field = _automatic(
        tmp_path / "report", terms, "genres", option, current, ungated=ungated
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


@pytest.mark.parametrize(
    ("linked", "ungated", "expected"),
    [
        (
            ("Linked Tag",),
            False,
            ("owner_link_unqualified", ("ask", '["Own Tag", "Linked Tag"]')),
        ),
        (("Linked Tag",), True, (None, ("write", '["Own Tag", "Linked Tag"]'))),
        (("Own Tag",), False, (None, ("write", '["Own Tag"]'))),
    ],
    ids=["link_only_member", "ungated", "the_link_repeats_the_own_tag"],
)
def test_the_policy_preview_shows_no_write_for_a_list_the_link_shares(
    tmp_path: Path,
    linked: tuple[str, ...],
    ungated: bool,
    expected: tuple[str | None, tuple[str, str | None]],
) -> None:
    """The preview reads the same routing as the stored outcome, so it never
    shows a write the outcome leaves to the owner."""
    report = _report(
        tmp_path / "report", (_FANTASY, ("Own Tag",)), (_FANTASY, linked), {}
    )
    with _ungated() if ungated else ExitStack():
        assert _preview_tags(report) == expected


def _band_audnexus(
    linked: tuple[str, ...],
) -> Callable[[httpx.Request], httpx.Response]:
    """The captured Audnexus answer, the files' own listing holding one tag
    and the linked recording `linked`."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chapters"):
            return _captured_audnexus(request)
        book = json.loads(_captured_audnexus(request).content)
        own = request.url.path.split("/")[2] == "B0SYNE7P2K"
        book["genres"] = [
            *(value for value in book["genres"] if value["type"] == "genre"),
            *(
                {"asin": f"8{index:010d}", "name": tag, "type": "tag"}
                for index, tag in enumerate(("Own Tag",) if own else linked)
            ),
        ]
        return httpx.Response(200, json=book)

    return answer


@pytest.mark.parametrize(
    ("linked", "outcome", "line"),
    [
        (
            ("Own Tag", "Linked Tag"),
            ("abstention", "owner_link_unqualified"),
            WITHHELD,
        ),
        (
            ("Own Tag",),
            ("manual", "unique_supported_candidate"),
            "The recording you linked has a different running time from your "
            "files, so this is left to you.",
        ),
    ],
    ids=["link_only_member", "the_link_repeats_the_own_tag"],
)
def test_beside_a_recording_only_the_owner_s_band_keeps_the_link_s_tag_names_the_link(
    tmp_path: Path,
    linked: tuple[str, ...],
    outcome: tuple[str, str],
    line: str,
) -> None:
    """Beside such a recording a rich value is asked, but one with a member
    only the link supports keeps its route and is withheld naming the link,
    as a value only the link reached is (#2220). Nothing is written."""
    report = _beside_another_listing(
        tmp_path / "report", audnexus=_band_audnexus(linked)
    )
    assert owner_band_recordings(report)
    decided, outcomes, fields = _case(tmp_path / "case", report)
    assert outcomes["tags"] == outcome
    assert decided == set()
    assert fields["tags"]["automatic_withheld_reason"] == line
