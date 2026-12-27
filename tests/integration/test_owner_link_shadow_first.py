"""Evidence reached through an owner link decides nothing on its own (#1477).

End to end through the real seams: `GenerateMetadataReport` with real
adapters over synthetic answers and a real report store, then
`evaluate_report`, the shadow review packet, `decide_shadow_packet` and the
cover identity classifier. One ebook and one audiobook work link: the report
publishes, no `recommend_candidate` stands only on records the link or its
anchor reached, no ASIN proposal cites them, and no such cover verifies: it
reads `owner_link_match` or `owner_link_anchor_match`, outside the eligible
identities every switch and automatic cover mode reads. Each
assertion has an ungated control showing the same records would otherwise
have decided, been proposed or verified.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.application import cover_identity
from mechanical_librarian.application.cover_consideration import _IDENTITY_ELIGIBLE
from mechanical_librarian.application.metadata_report import (
    ProviderBinding,
    _link_stands,
)
from mechanical_librarian.application.owner_link_preparation import (
    owner_link_anchor_moved,
    resettled_owner_link,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverDesignation,
    CoverProvenance,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    LocalClaim,
    MetadataReport,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
    candidate_admission_basis,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLink,
    OwnerLinkScope,
    OwnerLinkTarget,
)
from mechanical_librarian.domain.proposal_set import (
    evaluate_report,
    owner_link_reached,
    provider_candidate_level_admission,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support import owner_link_preparation as prep
from tests.support.audiobook_providers import payload
from tests.support.cover_producers import _preview
from tests.support.genre_reports import publish_genre_case
from tests.support.hardcover_evidence import books_envelope, hardcover_answer
from tests.support.linked_books import (
    EDITION_LINK,
    WORK_LINK,
    _hardcover,
    _linked_book,
    _open_library,
    _volume,
)
from tests.support.metadata_report_doubles import audio_result
from tests.support.owner_link_audiobooks import (
    _LEAD_EDITION,
    AUDIO_AUTHOR,
    AUDIO_TITLE,
    LEAD_ASIN,
    _audio_report,
    _audnexus,
    _DescriptorObserver,
    _ungated,
)
from tests.support.owner_links import LINKED_AUTHOR, LINKED_TITLE
from tests.support.review_web_doubles import review_web_context


def _decisions(report: MetadataReport) -> dict[str, tuple[str, str]]:
    proposals = evaluate_report(report)
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposals, report), proposals, report
    )
    packet = ShadowReviewPacket.from_json(packet.to_json(), report, proposals)
    return {
        value.destination: (value.recommendation, value.reason_code)
        for value in decide_shadow_packet(packet).decisions
    }


def _reached(report: MetadataReport) -> set[str]:
    """Every claim reference of a record only the link or its anchor reached."""
    return {
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        if owner_link_reached(report, provider, candidate) is not None
        for claim in candidate.claims
    }


def _asin_citations(report: MetadataReport) -> set[str]:
    return {
        reference
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.ASIN
        for alternative in result.alternatives
        for reference in alternative.evidence_references
    }


_LINK_OUTCOMES = {"owner_link_match", "owner_link_anchor_match"}
_COVER_KINDS = {
    "audible_catalog": CoverSourceKind.AUDIBLE_CATALOG,
    "hardcover": CoverSourceKind.HARDCOVER,
}


def _cover_outcomes(report: MetadataReport) -> list[str]:
    """How a cover each reached record states would classify."""
    outcomes = []
    for provider in report.providers:
        kind = _COVER_KINDS.get(provider.authority or "")
        for candidate in provider.candidates:
            if kind is None or owner_link_reached(report, provider, candidate) is None:
                continue
            source = CoverSource(
                cover_source_id(kind, candidate.identity),
                kind,
                CoverSourceState.RETRIEVED,
                CoverArtifact.create(b"reached", _preview(5), "image/png", 400, 600),
                provenance=CoverProvenance(
                    provider.provider,
                    CoverDesignation.DEFAULT,
                    candidate.work_identity,
                    candidate.identity,
                ),
            )
            outcomes.append(
                cover_identity._classify_sources(
                    report, (source,), WorkIdentityLevel.TITLE_AND_CREATOR
                )[0]
            )
    return outcomes


# --- Ebook: a Hardcover work link, Google Books by ISBN and by the anchor ---


def _ebook_report(
    tmp_path: Path, *, isbn_record: tuple[str, str] = (LINKED_TITLE, LINKED_AUTHOR)
) -> MetadataReport:
    """One linked ebook; `isbn_record` is the title and author Google states."""
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", WORK_LINK)
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed=prep.ISBN,
        canonical=prep.ISBN,
        excerpt=prep.ISBN,
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )
    return prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "hardcover",
                True,
                lambda: _hardcover(lambda: prep._json(books_envelope(_linked_book()))),
                authority="hardcover",
            ),
            ProviderBinding(
                "google_books",
                True,
                lambda: prep._google([], lambda _: _volume(*isbn_record)),
                authority="google_books",
            ),
        ),
        (isbn,),
    )


def _link_only(report: MetadataReport) -> dict[str, bool]:
    """Each proposal's candidates as the packet summarises them for the gate."""
    proposals = evaluate_report(report)
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposals, report), proposals, report
    )
    return {
        proposal["destination"]: all(
            value["decision_summary"]["owner_link_only"]
            for value in proposal["candidates"]
        )
        for proposal in json.loads(packet.to_json())["proposals"]
    }


def test_an_ebook_work_link_decides_nothing_on_what_only_it_reached(
    tmp_path: Path,
) -> None:
    report = _ebook_report(tmp_path)
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    # Google Books' ISBN record names the linked book, not the file's local
    # title: it represents the work only against the anchor.
    google = prep._provider(report, "google_books")
    assert {
        owner_link_reached(report, google, value) for value in google.candidates
    } == {"owner_link_anchor"}
    gated = _link_only(report)
    assert gated["title"] and gated["authors"] and gated["language"]
    assert not gated["isbn"]  # The local ISBN claim is the item's own.
    assert not any(
        recommendation == "recommend_candidate"
        for recommendation, _ in _decisions(report).values()
    )
    # The linked record's own cover is the linked book's: never verified, so
    # never selectable, ranked or switched to.
    assert _cover_outcomes(report) == ["owner_link_match"]
    assert not set(_cover_outcomes(report)) & _IDENTITY_ELIGIBLE
    # Control: ungated, the same records count as any other source's. This
    # single-source ebook stays manual on the engine's own preservation and
    # sufficiency rules, so the gate's effect shows in the packet summary.
    with _ungated():
        assert not any(_link_only(report).values())
        assert not set(_cover_outcomes(report)) & _LINK_OUTCOMES


def test_an_isbn_record_naming_the_items_own_book_is_not_the_links(
    tmp_path: Path,
) -> None:
    report = _ebook_report(tmp_path, isbn_record=(prep.LOCAL_TITLE, prep.LOCAL_AUTHOR))
    google = prep._provider(report, "google_books")
    assert [
        owner_link_reached(report, google, value) for value in google.candidates
    ] == [None]


# --- Audiobook: a Hardcover work link, Audible search and the Audnexus feed --


def test_an_audiobook_work_link_publishes_and_decides_nothing_it_alone_reached(
    tmp_path: Path,
) -> None:
    # The main phase searches Audible with the anchor and feeds the ASINs it
    # promoted to Audnexus: the report publishes, every record those lanes
    # kept is reached through the link, and nothing decides on them.
    report = _audio_report(tmp_path)
    assert report.owner_link is not None
    assert report.owner_link.anchor == (AUDIO_TITLE, (AUDIO_AUTHOR,))
    audnexus = prep._provider(report, "audnexus")
    assert audnexus.candidates
    assert all(
        owner_link_reached(report, audnexus, value) == "owner_link_anchor"
        for value in audnexus.candidates
    )
    reached = _reached(report)
    gated = _decisions(report)
    assert not any(
        recommendation == "recommend_candidate" for recommendation, _ in gated.values()
    )
    assert not _asin_citations(report) & reached
    # The linked record's cover and one Audible kept on the anchor alone.
    assert set(_cover_outcomes(report)) == {
        "owner_link_match",
        "owner_link_anchor_match",
    }
    assert not set(_cover_outcomes(report)) & _IDENTITY_ELIGIBLE
    with _ungated():
        # Ungated, Audible's record verifies by the work it admitted.
        assert set(_cover_outcomes(report)) & _IDENTITY_ELIGIBLE
        ungated = _decisions(report)
        assert _asin_citations(report) & reached
    assert any(
        recommendation == "recommend_candidate"
        for recommendation, _ in ungated.values()
    )


_OWN_ASIN = "B0SYNE7P1K"


@pytest.mark.parametrize(
    ("minutes", "basis"),
    ((970, "target"), (60, None)),
    ids=("the_recording", "another_running_time"),
)
def test_a_record_the_files_own_asin_kept_is_not_the_links(
    tmp_path: Path, minutes: int, basis: str | None
) -> None:
    # The file names its product itself, so what a source answers about that
    # ASIN is the item's own evidence, even with a running time that keeps it
    # from being taken as the recording.
    def audnexus(request: httpx.Request) -> httpx.Response:
        answer = _audnexus(request)
        if answer.status_code != 200:
            return answer
        return httpx.Response(200, json={**answer.json(), "runtimeLengthMin": minutes})

    report = _audio_report(
        tmp_path,
        audio=audio_result(
            (
                (ClaimKind.ASIN, _OWN_ASIN, "embedded_tag", None),
                (ClaimKind.DURATION, "58200.000", "embedded_tag", None),
            )
        ),
        audnexus=audnexus,
    )
    provider = prep._provider(report, "audnexus")
    (candidate,) = provider.candidates
    assert candidate_admission_basis(provider, candidate) == basis
    assert owner_link_reached(report, provider, candidate) is None


def test_a_record_the_items_own_title_also_admits_is_not_the_links(
    tmp_path: Path,
) -> None:
    # The library's title and author differ from the linked record's in case
    # alone, so its own ASIN's product is admitted without the anchor.
    report = _audio_report(
        tmp_path,
        current={
            TargetDestination.TITLE: AUDIO_TITLE.upper(),
            TargetDestination.AUTHORS: (AUDIO_AUTHOR,),
            TargetDestination.ASIN: _OWN_ASIN,
        },
    )
    assert report.owner_link is not None
    assert report.owner_link.anchor == (AUDIO_TITLE, (AUDIO_AUTHOR,))
    provider = prep._provider(report, "audnexus")
    reached = {
        value.identity: owner_link_reached(report, provider, value)
        for value in provider.candidates
    }
    assert reached[f"audnexus-book-{_OWN_ASIN}"] is None


def test_hardcover_link_audio_editions_feed_the_asin_sources_as_link_reached(
    tmp_path: Path,
) -> None:
    # S18: the linked book's audio editions are leads like a search's. With
    # no Audible match, the lead reaches Audnexus on the anchor's inputs.
    (tmp_path / "lead").mkdir(mode=0o700)
    (tmp_path / "bare").mkdir(mode=0o700)
    report = _audio_report(tmp_path / "lead", search=False, editions=(_LEAD_EDITION,))
    audnexus = prep._provider(report, "audnexus")
    assert [value.identity for value in audnexus.candidates] == [
        f"audnexus-book-{LEAD_ASIN}"
    ]
    assert {
        owner_link_reached(report, audnexus, value) for value in audnexus.candidates
    } == {"owner_link_anchor"}
    assert not _asin_citations(report) & _reached(report)
    # Control: with no audio edition listed, nothing reaches Audnexus.
    bare = _audio_report(tmp_path / "bare", search=False)
    assert not prep._provider(bare, "audnexus").candidates


@pytest.mark.parametrize(
    ("medium", "scope", "stands"),
    [
        pytest.param("audiobook", OwnerLinkScope.WORK, True, id="audiobook-work"),
        pytest.param("audiobook", OwnerLinkScope.RECORDING, True, id="recording"),
        pytest.param("ebook", OwnerLinkScope.WORK, False, id="ebook-work"),
    ],
)
def test_any_standing_audiobook_link_supersedes_the_carried_admission(
    medium: str, scope: OwnerLinkScope, stands: bool
) -> None:
    # Finding 4 (coordinator ruling): under a work link a carried product
    # would be re-admitted on the local values, so a work link supersedes the
    # carried admission as a recording link does.
    link = OwnerLink(
        "owner_link_" + "0" * 64,
        medium,
        scope,
        "audible_catalog" if scope is OwnerLinkScope.RECORDING else "hardcover",
        "B0SYNREC01" if scope is OwnerLinkScope.RECORDING else "4321",
    )
    assert _link_stands(link, "audiobook") is stands
    assert not _link_stands(None, "audiobook")


def test_a_recording_link_the_anchored_search_also_finds_prepares(
    tmp_path: Path,
) -> None:
    # Codex P1 on #1938: the linked product reaches the link phase as the
    # exact edition and the anchored search as a related one, under one cover
    # source. The phases' descriptors merge as one lane's would, so the
    # observer admits them once and the report publishes.
    asin = payload("audible_search")["products"][0]["asin"]
    observer = _DescriptorObserver()
    report = _audio_report(
        tmp_path,
        link=OwnerLinkTarget(OwnerLinkScope.RECORDING, "audible_catalog", asin, "A"),
        cover_observer=observer,
    )
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    audible = prep._provider(report, "audible_catalog")
    assert {lane.kind for lane in audible.lanes} == {
        ProviderQueryKind.ASIN,
        ProviderQueryKind.WORK,
    }
    (linked,) = (
        value for value in observer.descriptors if value.provider == "audible_catalog"
    )
    assert linked.provenance is not None
    assert linked.provenance.designation is CoverDesignation.EXACT_EDITION


def test_a_file_recording_link_decides_nothing_it_alone_reached(
    tmp_path: Path,
) -> None:
    """An identifiers file's recording link (#1478) is shadow-first too: it
    prepares as the search link to the same ASIN, and nothing it alone
    reached decides."""
    asin = payload("audible_search")["products"][0]["asin"]
    (tmp_path / "search").mkdir(mode=0o700)
    (tmp_path / "file").mkdir(mode=0o700)
    searched = _audio_report(
        tmp_path / "search",
        link=OwnerLinkTarget(OwnerLinkScope.RECORDING, "audible_catalog", asin, "A"),
    )
    filed = _audio_report(
        tmp_path / "file",
        link=OwnerLinkTarget(OwnerLinkScope.RECORDING, None, asin, None),
    )
    assert filed.owner_link is not None and searched.owner_link is not None
    assert filed.owner_link.outcome == "admitted"
    assert filed.owner_link == replace(searched.owner_link, runtime_confirmed=False)
    # What only the link reached is cited by no decision, exactly as for the
    # search link to the same ASIN.
    assert not _asin_citations(filed) & _reached(filed)
    assert _decisions(filed) == _decisions(searched)


def test_a_successor_keeps_the_anchor_its_carried_lanes_were_asked_with(
    tmp_path: Path,
) -> None:
    # Codex P2-3 on #1938: a retried link lane that now keeps a record from
    # a provider sorted first would settle another anchor than the one the
    # carried main-phase lanes were admitted against, and publication failed
    # on their lineage. The source's anchor stands, and the moved anchor asks
    # for a fresh preparation instead.
    asin = payload("audible_search")["products"][0]["asin"]
    report = _audio_report(
        tmp_path,
        link=OwnerLinkTarget(OwnerLinkScope.RECORDING, "audible_catalog", asin, "A"),
    )
    facts = report.owner_link
    assert facts is not None and facts.anchor == (AUDIO_TITLE, (AUDIO_AUTHOR,))
    # As if the source had read its anchor from a record another provider
    # kept while Audible's link lane was unavailable.
    source = replace(facts, anchor=(AUDIO_TITLE, ("C. Halloway",)))
    assert resettled_owner_link(source, report.providers, None).anchor == (
        source.anchor
    )
    assert owner_link_anchor_moved(source, report.providers, None)
    # Control: a source that read this anchor keeps it and asks for nothing.
    assert resettled_owner_link(facts, report.providers, None) == facts
    assert not owner_link_anchor_moved(facts, report.providers, None)


def test_a_successor_whose_retry_reads_the_first_anchor_asks_for_preparation(
    tmp_path: Path,
) -> None:
    # Codex R1-1 on #1938: an admitted source whose record stated no complete
    # creator set read no anchor, so its main lanes were asked with none. A
    # retry that now reads one keeps the source's (none) for those lanes and
    # asks for a fresh preparation, as a moved anchor does.
    asin = payload("audible_search")["products"][0]["asin"]
    report = _audio_report(
        tmp_path,
        link=OwnerLinkTarget(OwnerLinkScope.RECORDING, "audible_catalog", asin, "A"),
    )
    facts = report.owner_link
    assert facts is not None and facts.anchor is not None
    source = replace(facts, anchor=None)
    assert resettled_owner_link(source, report.providers, None).anchor is None
    assert owner_link_anchor_moved(source, report.providers, None)


def test_a_title_less_item_s_link_leads_without_inputs_ask_nothing(
    tmp_path: Path,
) -> None:
    # Codex R1-2 on #1938: a title-less audiobook with no ASIN of its own has
    # no main lane for a linked Hardcover book's audio-edition leads to stand
    # on. A lead with no input provenance is not asked, and the report
    # publishes the link's own evidence.
    report = _audio_report(
        tmp_path,
        search=False,
        editions=(_LEAD_EDITION,),
        titled=False,
    )
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    hardcover = prep._provider(report, "hardcover")
    assert [lane.kind for lane in hardcover.lanes] == [ProviderQueryKind.LINK]
    assert [value.identity for value in hardcover.candidates] == [
        "hardcover-work-0000004321"
    ]
    assert not prep._provider(report, "audnexus").candidates


@pytest.mark.parametrize(
    ("book", "anchor"),
    [
        pytest.param(_linked_book, (LINKED_TITLE,), id="anchor"),
        pytest.param(list, None, id="no-anchor-read"),
    ],
)
@pytest.mark.parametrize(
    "level",
    [WorkIdentityLevel.TITLE_AND_CREATOR_EXACT, WorkIdentityLevel.TITLE_AND_CREATOR],
    ids=["title-and-creator-exact", "title-and-creator"],
)
def test_a_wider_level_reads_the_standing_link_not_the_local_values(
    tmp_path: Path,
    book: Callable[[], list[dict[str, object]]],
    anchor: tuple[str] | None,
    level: WorkIdentityLevel,
) -> None:
    # Codex R1-3 on #1938: a record naming only the file's own title and
    # author is not admitted by a wider Book matching level while the owner's
    # link stands, whether it anchors the linked book or no anchor was read.
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", WORK_LINK)
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed=prep.ISBN,
        canonical=prep.ISBN,
        excerpt=prep.ISBN,
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )
    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "hardcover",
                True,
                lambda: _hardcover(lambda: prep._json(books_envelope(book()))),
                authority="hardcover",
            ),
            ProviderBinding(
                "google_books",
                True,
                lambda: prep._google(
                    [], lambda _: _volume(prep.LOCAL_TITLE, prep.LOCAL_AUTHOR)
                ),
                authority="google_books",
            ),
        ),
        (isbn,),
    )
    assert report.owner_link is not None
    assert (report.owner_link.anchor or (None,))[:1] == (anchor or (None,))
    google = prep._provider(report, "google_books")
    (local,) = google.candidates

    def admitted() -> bool:
        record = provider_candidate_level_admission(report, google, local, level)
        return record is not None and record.admission is not None

    assert not admitted()
    # Control: without the link the same record meets the level on the
    # file's own title and author.
    with mock.patch.object(type(report.owner_link), "stands", False):
        assert admitted()


OTHER_ISBN = "9781861972712"


def _volumes(isbn: str, count: int) -> object:
    return {
        "totalItems": count,
        "items": [
            {
                "id": f"volume_other_{index}",
                "volumeInfo": {
                    "title": f"Other Title {index}",
                    "authors": [prep.LOCAL_AUTHOR],
                    "industryIdentifiers": [{"type": "ISBN_13", "identifier": isbn}],
                    "printType": "BOOK",
                    "language": "en",
                },
            }
            for index in range(count)
        ],
    }


def test_a_link_record_stays_when_the_phases_together_pass_the_bound(
    tmp_path: Path,
) -> None:
    # Codex R2 on #1938: the link phase keeps one record and the main phase
    # five others, each within the bound, together over it. The main phase's
    # lanes take the shared overflow; the link record's lane keeps it, so the
    # link still replays admitted with its anchor and the report publishes.
    path = prep._store(tmp_path)
    prep._link(
        path,
        "ebooks",
        "ebook",
        OwnerLinkTarget(
            OwnerLinkScope.EDITION,
            "google_books",
            prep.ISBN,
            LINKED_TITLE,
            (LINKED_AUTHOR,),
        ),
    )
    opening = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed=OTHER_ISBN,
        canonical=OTHER_ISBN,
        excerpt=OTHER_ISBN,
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )
    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "google_books",
                True,
                lambda: prep._google(
                    [],
                    lambda query: (
                        _volume(LINKED_TITLE, LINKED_AUTHOR)
                        if query == f"isbn:{prep.ISBN}"
                        else _volumes(OTHER_ISBN, 5)
                        if query == f"isbn:{OTHER_ISBN}"
                        else {"totalItems": 0}
                    ),
                ),
                authority="google_books",
            ),
        ),
        (opening,),
    )
    facts = report.owner_link
    assert facts is not None
    assert (facts.outcome, facts.anchor) == (
        "admitted",
        (LINKED_TITLE, (LINKED_AUTHOR,)),
    )
    google = prep._provider(report, "google_books")
    by_family = {lane.matched_family: lane for lane in google.lanes}
    assert len(by_family[prep.ISBN].candidates) == 1
    assert by_family[OTHER_ISBN].status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
    assert not by_family[OTHER_ISBN].candidates


# --- The live automatic policy: rich fields decide nothing a link reached ---


_GENRES = ["Synthetic Fantasy"]
_DESCRIPTION = (
    "A lighthouse keeper on a drowned coast finds a ledger that records the"
    " tides of a sea that no longer exists, and follows it inland."
)


def _genre_book() -> dict[str, object]:
    """The linked book, carrying one Hardcover genre."""
    (book,) = _linked_book()
    return {
        **book,
        "description": _DESCRIPTION,
        "taggings": [
            {
                "id": 1,
                "tag": {
                    "id": 1,
                    "tag": _GENRES[0],
                    "tag_category": {"id": 1, "category": "Genre"},
                },
            }
        ],
    }


def _anchored_hardcover() -> HardcoverMetadataProvider:
    """Hardcover finds the linked book only when asked with the anchor."""

    def handle(request: httpx.Request) -> httpx.Response:
        titles = (json.loads(request.content).get("variables") or {}).get(
            "titles"
        ) or []
        books = [_genre_book()] if LINKED_TITLE in titles else []
        return prep._json(hardcover_answer(request, [], books))

    return HardcoverMetadataProvider(
        "hardcover",
        httpx.Client(transport=httpx.MockTransport(handle)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def _genre_report(tmp_path: Path, basis: str) -> MetadataReport:
    """An ebook whose only genre is a Hardcover record the link reached.

    `owner_link`: the Hardcover work link's own record. `owner_link_anchor`:
    an Open Library edition link, and Hardcover's record found by the
    anchor's title and creator, as in the installed qualifier's link phase.
    """
    path = prep._store(tmp_path)
    google = ProviderBinding(
        "google_books",
        True,
        lambda: prep._google(
            [],
            lambda query: (
                _volume(LINKED_TITLE, LINKED_AUTHOR)
                if query == f"isbn:{prep.ISBN}"
                else {"totalItems": 0}
            ),
        ),
        authority="google_books",
    )
    bindings: tuple[ProviderBinding, ...]
    if basis == "owner_link":
        prep._link(path, "ebooks", "ebook", WORK_LINK)
        bindings = (
            ProviderBinding(
                "hardcover",
                True,
                lambda: _hardcover(lambda: prep._json(books_envelope([_genre_book()]))),
                authority="hardcover",
            ),
        )
    else:
        prep._link(path, "ebooks", "ebook", EDITION_LINK)
        bindings = (
            ProviderBinding(
                "open_library",
                True,
                lambda: _open_library([], "eBook"),
                authority="open_library",
            ),
            google,
            ProviderBinding(
                "hardcover", True, _anchored_hardcover, authority="hardcover"
            ),
        )
    report = prep._prepare_ebook(path, bindings)
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    hardcover = prep._provider(report, "hardcover")
    genre_records = [
        candidate
        for candidate in hardcover.candidates
        if any(claim.kind is ClaimKind.GENRE for claim in candidate.claims)
    ]
    assert genre_records
    assert {
        owner_link_reached(report, hardcover, value) for value in genre_records
    } == {basis}
    return report


def _with_genres(report: MetadataReport) -> MetadataReport:
    """The same report with genres the library already holds.

    From #1311 an empty genre list fills only from a record proven to be this
    book, which the link's record is not; held genres keep the rule that only
    a contradiction blocks, so the link gate is what holds the value back.
    """
    return MetadataReport.create(
        target=replace(
            report.target,
            fields=tuple(
                TargetField(
                    TargetDestination.GENRES, TargetFieldState.VALUE, ("Existing",)
                )
                if field.destination is TargetDestination.GENRES
                else field
                for field in report.target.fields
            ),
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
        audio=report.audio,
        companion=report.companion,
        library_languages=report.library_languages,
        cover_recovery=report.cover_recovery,
        owner_link=report.owner_link,
        carried_records=report.carried_records,
    )


_GENRES_ADD = {"genres": "add"}


def _automatic_outcome(
    tmp_path: Path,
    report: MetadataReport,
    category: str,
    destination: str,
    options: dict[str, str] | None = None,
) -> tuple[Any, ...]:
    """Publish the case with one category Automatic and read what was decided."""
    tmp_path.mkdir(mode=0o700)
    with closing(open_repository(tmp_path / "policy.sqlite3")) as repository:
        case_id, _ = publish_genre_case(
            repository, report, category=category, options=options
        )
        outcomes = json.loads(repository.persist_shadow_outcome(case_id, 4))
        outcome = next(
            value
            for value in outcomes["outcomes"]
            if value["destination"] == destination
        )
        decided = {
            json.loads(raw)["destination"]
            for raw in repository.get_review_case_decisions(case_id)
        }
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == destination
        )
    return outcome, decided, field


@pytest.mark.parametrize("basis", ["owner_link", "owner_link_anchor"])
def test_automatic_genres_decide_nothing_only_the_link_reached(
    tmp_path: Path, basis: str
) -> None:
    # The installed qualifier's link phase found an anchor-admitted Hardcover
    # genre decided and written automatically (#1477 increment 2).
    report = _with_genres(_genre_report(tmp_path, basis))
    category = destination = "genres"
    outcome, decided, field = _automatic_outcome(
        tmp_path / "gated", report, category, destination, _GENRES_ADD
    )
    assert (outcome["policy_destination"], outcome["disposition"]) == (
        "automatic",
        "abstention",
    )
    assert outcome["reason_code"] == "owner_link_unqualified"
    assert outcome["candidate_id"] is None
    # ADR-0092's note names the value the ungated policy would have written.
    assert outcome["would_admit"]["rule"] == "owner_link"
    assert destination not in decided
    assert field["automatic_decision"] is None
    assert _GENRES in [option["value"] for option in field["proposed_values"]]
    assert field["automatic_withheld_reason"] == (
        "Only the book you linked supports this value, so it is left to you."
    )
    # Control: the same records with an ordinary admission decide.
    with _ungated():
        outcome, decided, field = _automatic_outcome(
            tmp_path / "ungated", report, category, destination, _GENRES_ADD
        )
    assert (outcome["disposition"], outcome["reason_code"]) == (
        "candidate",
        "unique_supported_candidate",
    )
    assert outcome["candidate_id"] is not None
    assert "would_admit" not in outcome
    assert destination in decided


@pytest.mark.parametrize("basis", ["owner_link", "owner_link_anchor"])
def test_an_empty_genre_list_fills_nothing_only_the_link_reached(
    tmp_path: Path, basis: str
) -> None:
    """A linked record that does not match the book fills no empty field (#1311).

    As for a description, the fill's own check abstains with or without the
    link gate, and the genres stay offered for the owner to choose.
    """
    report = _genre_report(tmp_path, basis)
    for label, context in (("gated", ExitStack()), ("ungated", _ungated())):
        with context:
            outcome, decided, field = _automatic_outcome(
                tmp_path / label, report, "genres", "genres"
            )
        assert (outcome["policy_destination"], outcome["reason_code"]) == (
            "automatic",
            "target_work_applicability_unproved",
        )
        assert outcome["candidate_id"] is None
        assert "genres" not in decided
        assert _GENRES in [option["value"] for option in field["proposed_values"]]


def test_preview_results_load_with_a_value_only_the_link_supports(
    tmp_path: Path,
) -> None:
    """The route answers, without the stored note no page shows (#2231)."""
    (tmp_path / "state").mkdir(mode=0o700)
    report = _with_genres(_genre_report(tmp_path, "owner_link"))
    path = tmp_path / "state" / "policy.sqlite3"
    with closing(open_repository(path, cross_thread=True)) as repository:
        case_id, _ = publish_genre_case(repository, report, options=_GENRES_ADD)
        stored = json.loads(repository.persist_shadow_outcome(case_id, 4))
        notes = [value.pop("would_admit", None) for value in stored["outcomes"]]
        assert any(notes)
        del stored["schema_version"]
        served: Any = repository
        context = review_web_context(lambda *_: served)
        web = next(context)
        try:
            web.login()
            response = web.client.get(
                "/api/v1/metadata-policy/preview-mode/outcomes?limit=10"
            )
            assert response.status_code == 200, response.text
            assert response.json()["items"] == [{**stored, "evaluated_at": 4}]
        finally:
            next(context, None)


@pytest.mark.parametrize("basis", ["owner_link", "owner_link_anchor"])
def test_an_automatic_description_fill_decides_nothing_only_the_link_reached(
    tmp_path: Path, basis: str
) -> None:
    """The linked book's description is offered and never filled for the owner.

    Here the description rules' own applicability check already abstains, with
    or without the gate; `test_shadow_outcome_owner_link` proves the gate on a
    projected description.
    """
    report = _genre_report(tmp_path, basis)
    for label, context in (("gated", ExitStack()), ("ungated", _ungated())):
        with context:
            outcome, decided, field = _automatic_outcome(
                tmp_path / label, report, "description_fill", "description"
            )
        assert outcome["policy_destination"] == "automatic"
        assert outcome["candidate_id"] is None
        assert "description" not in decided
        assert _DESCRIPTION in [value["value"] for value in field["proposed_values"]]
