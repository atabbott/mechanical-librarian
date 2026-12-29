"""Records an owner link brings in count like any other match (ADR-0104).

End to end through the real seams: `GenerateMetadataReport` with real
adapters over synthetic answers and a real report store, then
`evaluate_report`, the shadow review packet, `decide_shadow_packet`, the
published case and the cover identity classifier. Each field keeps its own
evidence rules, so an ebook's title and authors can still be left to the
owner.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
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
from mechanical_librarian.domain.human_decision import manual_cover_eligible
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLink,
    OwnerLinkScope,
    OwnerLinkTarget,
)
from mechanical_librarian.domain.proposal_set import (
    evaluate_report,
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
from tests.support.owner_link_audiobooks import (
    _LEAD_EDITION,
    AUDIO_AUTHOR,
    AUDIO_TITLE,
    LEAD_ASIN,
    _audio_report,
    _DescriptorObserver,
)
from tests.support.owner_links import LINKED_AUTHOR, LINKED_TITLE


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


def _asin_citations(report: MetadataReport) -> set[str]:
    return {
        reference
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.ASIN
        for alternative in result.alternatives
        for reference in alternative.evidence_references
    }


_COVER_KINDS = {
    "audible_catalog": CoverSourceKind.AUDIBLE_CATALOG,
    "hardcover": CoverSourceKind.HARDCOVER,
}


def _cover_outcomes(report: MetadataReport) -> set[str]:
    """How a cover each source's records state would classify."""
    outcomes = set()
    for provider in report.providers:
        kind = _COVER_KINDS.get(provider.authority or "")
        for candidate in provider.candidates:
            if kind is None:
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
            outcomes.add(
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


def test_an_ebook_work_links_cover_reads_as_a_title_search_would_find_it(
    tmp_path: Path,
) -> None:
    report = _ebook_report(tmp_path)
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    assert _cover_outcomes(report) == {"title_creator_work_match"}


OTHER_ISBN = "9781861972712"
_FILE_AUTHOR = "Unknown Person"
_LINKED_RECORD = (900, prep.ISBN, LINKED_TITLE, LINKED_AUTHOR)


def _cover_choices(
    tmp_path: Path,
    file_isbn_form: str,
    other: tuple[str, str],
    *,
    answers: bool = True,
    linked: bool = True,
    level: WorkIdentityLevel = WorkIdentityLevel.IDENTIFIER,
) -> tuple[str | None, dict[str, bool]]:
    """The link's outcome, and whether the owner may choose each record's cover.

    One ebook whose file names `_FILE_AUTHOR` and another edition's ISBN. The
    owner links the edition `prep.ISBN`, which Hardcover knows only while it
    `answers`; `other` is the title and author of the file's ISBN there.
    """
    path = prep._store(tmp_path)
    if linked:
        prep._link(
            path,
            "ebooks",
            "ebook",
            OwnerLinkTarget(
                OwnerLinkScope.EDITION,
                "hardcover",
                prep.ISBN,
                LINKED_TITLE,
                (LINKED_AUTHOR,),
            ),
        )
    records = (*((_LINKED_RECORD,) if answers else ()), (901, OTHER_ISBN, *other))

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked = json.dumps(body.get("variables"))
        rows: list[dict[str, object]] = []
        books: list[dict[str, object]] = []
        for number, isbn, title, author in records:
            if body["operationName"] != "MetadataEvidenceByIsbn" or isbn not in asked:
                continue
            rows.append(
                {
                    "id": number,
                    "book_id": number + 1000,
                    "isbn_13": isbn,
                    "title": title,
                }
            )
            books.append(
                {
                    "id": number + 1000,
                    "title": title,
                    "contributions": [
                        {
                            "id": number,
                            "contribution": None,
                            "author": {"id": number, "name": author},
                        }
                    ],
                }
            )
        return prep._json(hardcover_answer(request, rows, books))

    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "hardcover",
                True,
                lambda: HardcoverMetadataProvider(
                    "hardcover",
                    httpx.Client(transport=httpx.MockTransport(handle)),
                    65_536,
                    sleep=lambda _: None,
                    jitter=lambda: 0.0,
                ),
                authority="hardcover",
            ),
        ),
        (
            LocalClaim.create(
                kind=ClaimKind.CREATOR,
                observed=_FILE_AUTHOR,
                canonical=_FILE_AUTHOR,
                excerpt=_FILE_AUTHOR,
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                basis="package_metadata",
                scope=ClaimScope.WORK,
            ),
            LocalClaim.create(
                kind=ClaimKind.ISBN,
                observed=OTHER_ISBN,
                canonical=OTHER_ISBN,
                excerpt=OTHER_ISBN,
                applicability=file_isbn_form,
                checksum="valid_isbn_13",
                applicability_basis=file_isbn_form,
            ),
        ),
    )
    names = {900: "linked", 901: "file"}
    choices = {}
    for candidate in prep._provider(report, "hardcover").candidates:
        source = CoverSource(
            cover_source_id(CoverSourceKind.HARDCOVER, candidate.identity),
            CoverSourceKind.HARDCOVER,
            CoverSourceState.RETRIEVED,
            CoverArtifact.create(b"edition", _preview(5), "image/png", 400, 600),
            provenance=CoverProvenance(
                "hardcover",
                CoverDesignation.EXACT_EDITION,
                candidate.work_identity,
                candidate.identity,
            ),
        )
        outcome, reasons, _ = cover_identity._classify_sources(report, (source,), level)
        # The link never verifies the record: its own identifiers would.
        assert not candidate.identity.endswith("900") or not outcome.startswith(
            "verified"
        )
        choices[names[int(candidate.identity.rsplit("-", 1)[-1])]] = (
            manual_cover_eligible(
                {
                    "incumbent": False,
                    "identity": {"outcome": outcome, "reasons": reasons},
                }
            )
        )
    facts = report.owner_link
    return None if facts is None else facts.outcome, choices


@pytest.mark.parametrize("level", list(WorkIdentityLevel))
@pytest.mark.parametrize("file_isbn_form", ["ebook", "print"])
def test_a_linked_editions_cover_is_not_contradicted_by_what_the_file_says(
    tmp_path: Path, file_isbn_form: str, level: WorkIdentityLevel
) -> None:
    # A wrong author or ISBN in the file is often why the owner linked the
    # book, so neither refuses the linked edition's cover (ADR-0104 decision
    # 5). An ebook ISBN the file states still verifies its own record.
    outcome, choices = _cover_choices(
        tmp_path, file_isbn_form, ("Zed Book", "Third Writer"), level=level
    )
    assert outcome == "admitted"
    assert choices == {"linked": True, "file": file_isbn_form == "ebook"}


def test_a_record_that_only_matches_the_file_is_contradicted_by_the_link(
    tmp_path: Path,
) -> None:
    matching = (prep.LOCAL_TITLE, _FILE_AUTHOR)
    (tmp_path / "link").mkdir(mode=0o700)
    (tmp_path / "none").mkdir(mode=0o700)
    assert _cover_choices(tmp_path / "link", "print", matching) == (
        "admitted",
        {"linked": True, "file": False},
    )
    # Control: without the link the same record's cover can be chosen.
    assert _cover_choices(tmp_path / "none", "print", matching, linked=False) == (
        None,
        {"file": True},
    )


@pytest.mark.parametrize("linked", [True, False])
def test_an_unread_link_does_not_clear_a_contradicted_cover(
    tmp_path: Path, linked: bool
) -> None:
    # No anchor was read, so another book's record is held to the file's own
    # author, as it is with no link.
    assert _cover_choices(
        tmp_path, "print", ("Zed Book", "Third Writer"), answers=False, linked=linked
    ) == ("missing" if linked else None, {"file": False})


# --- Audiobook: a Hardcover work link, Audible search and the Audnexus feed --


def test_an_audiobook_work_link_decides_on_the_records_it_reached(
    tmp_path: Path,
) -> None:
    # The main phase searches Audible with the anchor and feeds the ASINs it
    # promoted to Audnexus. The item's own title finds none of them.
    report = _audio_report(tmp_path)
    assert report.owner_link is not None
    assert report.owner_link.anchor == (AUDIO_TITLE, (AUDIO_AUTHOR,))
    audnexus = {
        claim.reference
        for candidate in prep._provider(report, "audnexus").candidates
        for claim in candidate.claims
    }
    assert _asin_citations(report) & audnexus
    assert _cover_outcomes(report) & _IDENTITY_ELIGIBLE
    assert "recommend_candidate" in {
        recommendation for recommendation, _ in _decisions(report).values()
    }


def test_hardcover_link_audio_editions_feed_the_asin_sources(tmp_path: Path) -> None:
    # S18: the linked book's audio editions are leads like a search's. With
    # no Audible match, the lead reaches Audnexus on the anchor's inputs.
    (tmp_path / "lead").mkdir(mode=0o700)
    (tmp_path / "bare").mkdir(mode=0o700)
    report = _audio_report(tmp_path / "lead", search=False, editions=(_LEAD_EDITION,))
    assert [
        value.identity for value in prep._provider(report, "audnexus").candidates
    ] == [f"audnexus-book-{LEAD_ASIN}"]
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


def test_a_file_recording_link_decides_as_the_search_link_to_its_asin(
    tmp_path: Path,
) -> None:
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
    decisions = _decisions(filed)
    assert decisions == _decisions(searched)
    assert "recommend_candidate" in {value for value, _ in decisions.values()}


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


# --- The live automatic policy: rich fields decide on what a link reached ---


# A genre the shipped list knows, so the link's record offers it (#1347).
_GENRES = ["Fantasy"]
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
    return report


def _automatic_outcome(
    tmp_path: Path, report: MetadataReport, category: str, destination: str
) -> tuple[Any, ...]:
    """Publish the case with one category Automatic and read what was decided."""
    tmp_path.mkdir(mode=0o700)
    with closing(open_repository(tmp_path / "policy.sqlite3")) as repository:
        case_id, _ = publish_genre_case(repository, report, category=category)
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
def test_automatic_genres_decide_on_what_the_link_reached(
    tmp_path: Path, basis: str
) -> None:
    report = _genre_report(tmp_path, basis)
    outcome, decided, field = _automatic_outcome(
        tmp_path / "case", report, "genres", "genres"
    )
    assert (outcome["disposition"], outcome["reason_code"]) == (
        "candidate",
        "unique_supported_candidate",
    )
    assert outcome["candidate_id"] is not None
    assert "genres" in decided
    assert field["automatic_decision"] is not None
    assert field["automatic_withheld_reason"] is None


@pytest.mark.parametrize("basis", ["owner_link", "owner_link_anchor"])
def test_an_ebooks_description_is_decided_on_what_the_link_reached(
    tmp_path: Path, basis: str
) -> None:
    """The link's own record, and one its anchor found, describe the work as a
    record found by the file's own title and author does."""
    outcome, decided, field = _automatic_outcome(
        tmp_path / "case",
        _genre_report(tmp_path, basis),
        "description_fill",
        "description",
    )
    assert (outcome["disposition"], outcome["reason_code"]) == (
        "candidate",
        "unique_supported_candidate",
    )
    assert "description" in decided
    assert _DESCRIPTION in [value["value"] for value in field["proposed_values"]]
    assert field["automatic_withheld_reason"] is None


@pytest.mark.parametrize(
    ("title", "beside", "outcome"),
    [
        pytest.param(
            LINKED_TITLE,
            {"title": LINKED_TITLE, "authors": [LINKED_AUTHOR]},
            "candidate",
            id="anchor-beside",
        ),
        pytest.param(LINKED_TITLE, None, "candidate", id="no-anchor"),
        pytest.param(
            "Zed Book",
            {"title": LINKED_TITLE, "authors": [LINKED_AUTHOR]},
            "abstention",
            id="another-title",
        ),
        pytest.param(
            LINKED_TITLE,
            {"title": "Zed Book", "description": "Another book's text. " * 8},
            "abstention",
            id="no-anchor-titles-differ",
        ),
        pytest.param(
            f"{LINKED_TITLE} (Abridged)", None, "abstention", id="variant-title"
        ),
    ],
)
def test_a_linked_edition_with_no_author_still_describes_the_work(
    tmp_path: Path, title: str, beside: dict[str, object] | None, outcome: str
) -> None:
    """Open Library's ISBN lookup states no authors. Its title search states
    them, and is refused beside the link's own reading of the same edition."""
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", EDITION_LINK)
    google = ProviderBinding(
        "google_books",
        True,
        lambda: prep._google(
            [],
            lambda _: {
                "totalItems": 1,
                "items": [
                    {
                        "id": "volume_1",
                        "volumeInfo": {
                            **(beside or {}),
                            "industryIdentifiers": [
                                {"type": "ISBN_13", "identifier": prep.ISBN}
                            ],
                            "printType": "BOOK",
                            "language": "en",
                        },
                    }
                ],
            },
        ),
        authority="google_books",
    )
    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "open_library",
                True,
                lambda: _open_library(
                    [],
                    "eBook",
                    title=title,
                    description=_DESCRIPTION,
                    every_search=True,
                ),
                authority="open_library",
            ),
            *((google,) if beside else ()),
        ),
    )
    facts = report.owner_link
    assert facts is not None and facts.outcome == "admitted"
    assert (facts.anchor is not None) is ("authors" in (beside or {}))
    decision, decided, _ = _automatic_outcome(
        tmp_path / "case", report, "description_fill", "description"
    )
    assert decision["disposition"] == outcome
    assert ("description" in decided) is (outcome == "candidate")


_FILE_ISBN = "9780140328721"
_FILE_ISBN_CLAIM = LocalClaim.create(
    kind=ClaimKind.ISBN,
    observed=_FILE_ISBN,
    canonical=_FILE_ISBN,
    excerpt=_FILE_ISBN,
    applicability="ebook",
    checksum="valid_isbn_13",
    applicability_basis="ebook",
)


def _google_volumes(
    *rows: tuple[str, str, str | tuple[str, ...]], silent: str | None = None
) -> ProviderBinding:
    """Google Books holding one volume for each ISBN, title and author. The
    `silent` ISBN's volume names no language."""

    def answer(query: str) -> object:
        for isbn, title, author in rows:
            if isbn in query:
                names = (author,) if type(author) is str else author
                found: Any = _volume(title, names[0])
                volume = found["items"][0]
                volume["volumeInfo"]["authors"] = list(names)
                volume["id"] = f"volume_{isbn}"
                volume["volumeInfo"]["industryIdentifiers"][0]["identifier"] = isbn
                if isbn == silent:
                    del volume["volumeInfo"]["language"]
                return found
        return {"totalItems": 0}

    return ProviderBinding(
        "google_books",
        True,
        lambda: prep._google([], answer),
        authority="google_books",
    )


@pytest.mark.parametrize(
    ("anchored", "file_title", "linked_title", "asks"),
    [
        pytest.param(True, prep.LOCAL_TITLE, LINKED_TITLE, True, id="anchor-read"),
        pytest.param(False, prep.LOCAL_TITLE, LINKED_TITLE, True, id="no-anchor"),
        pytest.param(
            False, "Harbour Saga: Book 2", "Harbour Saga", True, id="another-volume"
        ),
        pytest.param(
            False,
            prep.LOCAL_TITLE,
            f"{prep.LOCAL_TITLE} (Saga, #2)",
            False,
            id="same-title-decorated",
        ),
    ],
)
def test_two_sources_agreeing_with_the_file_never_outvote_the_linked_book(
    tmp_path: Path, anchored: bool, file_title: str, linked_title: str, asks: bool
) -> None:
    """The file carries another book's ISBN, title and author, so the lookup
    by that ISBN finds the wrong book at two sources (#2250, #2893)."""
    wrong = {
        "id": 77,
        "title": file_title,
        "contributions": [
            {
                "id": 1,
                "contribution": "Author",
                "author": {"id": 8, "name": prep.LOCAL_AUTHOR},
            }
        ],
    }
    row = {"id": 901, "book_id": 77, "isbn_13": _FILE_ISBN, "title": file_title}

    def hardcover(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        found = _FILE_ISBN in json.dumps(body.get("variables"))
        return prep._json(
            hardcover_answer(request, [row], [wrong])
            if found and body["operationName"] == "MetadataEvidenceByIsbn"
            else hardcover_answer(request, [], [])
        )

    google = _google_volumes(
        (_FILE_ISBN, file_title, prep.LOCAL_AUTHOR),
        *(((prep.ISBN, LINKED_TITLE, LINKED_AUTHOR),) if anchored else ()),
    )
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", EDITION_LINK)
    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "hardcover",
                True,
                lambda: HardcoverMetadataProvider(
                    "hardcover",
                    httpx.Client(transport=httpx.MockTransport(hardcover)),
                    65_536,
                    sleep=lambda _: None,
                    jitter=lambda: 0.0,
                ),
                authority="hardcover",
            ),
            google,
            ProviderBinding(
                "open_library",
                True,
                lambda: _open_library([], "eBook", title=linked_title),
                authority="open_library",
            ),
        ),
        (_FILE_ISBN_CLAIM,),
        title=file_title,
    )
    link = report.owner_link
    assert link is not None and link.outcome == "admitted"
    assert (link.anchor is not None) is anchored
    results = {
        result.destination: (
            result.outcome.value,
            {value.value.value for value in result.alternatives},
        )
        for result in evaluate_report(report).results
    }
    assert results[TargetDestination.TITLE] == (
        ("unresolved_choice", {file_title, linked_title})
        if asks
        else ("keep", {file_title})
    )
    # Open Library's ISBN lookup states no authors to offer.
    assert results[TargetDestination.AUTHORS] == (
        ("unresolved_choice", {(prep.LOCAL_AUTHOR,), (LINKED_AUTHOR,)})
        if anchored
        else ("keep", {(prep.LOCAL_AUTHOR,)})
    )


@pytest.mark.parametrize(
    ("isbn", "stored", "named", "outcome", "offered"),
    [
        pytest.param(
            prep.ISBN,
            ("Author, Local",),
            (prep.LOCAL_AUTHOR,),
            "propose_change",
            {(prep.LOCAL_AUTHOR,)},
            id="linked-record",
        ),
        pytest.param(
            _FILE_ISBN,
            ("Author, Local",),
            (prep.LOCAL_AUTHOR,),
            "unresolved_choice",
            {("Author, Local",), (prep.LOCAL_AUTHOR,)},
            id="file-isbn-record",
        ),
        # Audiobookshelf keeps the authors a book has, in their order and
        # capitals, and adds new names after them (#2880, #2884).
        pytest.param(
            prep.ISBN,
            ("Author, Local", "Second Person"),
            (prep.LOCAL_AUTHOR, "Second Person"),
            "unresolved_choice",
            {("Author, Local", "Second Person"), ("Second Person", prep.LOCAL_AUTHOR)},
            id="linked-record-would-be-stored-reordered",
        ),
        pytest.param(
            prep.ISBN,
            ("Second Person", prep.LOCAL_AUTHOR),
            (prep.LOCAL_AUTHOR, "Second Person"),
            "keep",
            {("Second Person", prep.LOCAL_AUTHOR)},
            id="linked-record-in-another-order",
        ),
        pytest.param(
            prep.ISBN,
            (prep.LOCAL_AUTHOR.upper(),),
            (prep.LOCAL_AUTHOR,),
            "keep",
            {(prep.LOCAL_AUTHOR.upper(),)},
            id="linked-record-in-other-capitals",
        ),
    ],
)
def test_one_record_turns_a_name_round_only_when_the_link_found_it(
    tmp_path: Path,
    isbn: str,
    stored: tuple[str, ...],
    named: tuple[str, ...],
    outcome: str,
    offered: set[tuple[str, ...]],
) -> None:
    """The book's own ISBN record may turn a name round alone (#2901). While
    an edition link stands that is the linked record, not the file's ISBN's."""
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", EDITION_LINK)
    report = prep._prepare_ebook(
        path,
        (
            _google_volumes((isbn, prep.LOCAL_TITLE, named)),
            ProviderBinding(
                "open_library",
                True,
                lambda: _open_library([], "eBook"),
                authority="open_library",
            ),
        ),
        (
            _FILE_ISBN_CLAIM,
            *(
                LocalClaim.create(
                    kind=ClaimKind.CREATOR,
                    observed=name,
                    canonical=name,
                    excerpt=name,
                    applicability="not_applicable",
                    scope=ClaimScope.WORK,
                    role="author",
                    basis="package_metadata",
                    checksum="not_applicable",
                    applicability_basis="not_applicable",
                )
                for name in stored
            ),
        ),
        fields=tuple(
            replace(field, value=stored)
            if field.destination is TargetDestination.AUTHORS
            else field
            for field in prep._fields()
        ),
    )
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    (authors,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.AUTHORS
    )
    assert authors.outcome.value == outcome
    assert {value.value.value for value in authors.alternatives} == offered


_ISBN_WRITTEN = "file_stated_isbn"
_ISBN_ASKS = "manifestation_verification_required"


def _file_isbn_claims(isbn: str) -> tuple[LocalClaim, ...]:
    """One ISBN the package and the copyright page both state, unlabelled."""
    return tuple(
        LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed=isbn,
            canonical=isbn,
            excerpt=isbn,
            applicability="unknown",
            checksum="valid_isbn_13",
            applicability_basis="unlabelled",
            basis=basis,
        )
        for basis in ("package_metadata", "opening_matter")
    )


@pytest.mark.parametrize(
    ("record", "alone", "linked"),
    [
        pytest.param(
            (LINKED_TITLE, LINKED_AUTHOR), _ISBN_ASKS, _ISBN_WRITTEN, id="linked-book"
        ),
        # The ISBN is the book's the owner linked away from.
        pytest.param(
            (prep.LOCAL_TITLE, prep.LOCAL_AUTHOR),
            _ISBN_WRITTEN,
            _ISBN_ASKS,
            id="files-book",
        ),
        pytest.param(None, "file_page_isbn", _ISBN_ASKS, id="no-record"),
    ],
)
def test_only_the_linked_books_record_confirms_the_isbn_its_file_states(
    tmp_path: Path, record: tuple[str, str] | None, alone: str, linked: str
) -> None:
    """The package and the copyright page of one file agree on its ISBN, which
    fills an empty one by itself only while no link stands (#2253, #2893)."""
    path = prep._store(tmp_path)

    def reasons() -> tuple[str, ...]:
        report = prep._prepare_ebook(
            path,
            (
                ProviderBinding(
                    "hardcover",
                    True,
                    lambda: _hardcover(
                        lambda: prep._json(books_envelope(_linked_book()))
                    ),
                    authority="hardcover",
                ),
                _google_volumes(*(((_FILE_ISBN, *record),) if record else ())),
            ),
            _file_isbn_claims(_FILE_ISBN),
        )
        (isbn,) = (
            result
            for result in evaluate_report(report).results
            if result.destination is TargetDestination.ISBN
        )
        return isbn.reasons

    assert reasons() == (alone,)
    prep._link(path, "ebooks", "ebook", WORK_LINK)
    assert reasons() == (linked,)


@pytest.mark.parametrize("linked", [False, True])
def test_an_edition_linked_by_the_files_own_isbn_fills_it(
    tmp_path: Path, linked: bool
) -> None:
    """Open Library's ISBN lookup states no authors, so there is no anchor to
    compare with; the linked record still states the file's ISBN (#2893)."""
    path = prep._store(tmp_path)
    if linked:
        prep._link(path, "ebooks", "ebook", EDITION_LINK)
    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "open_library",
                True,
                lambda: _open_library([], "eBook", title=prep.LOCAL_TITLE),
                authority="open_library",
            ),
        ),
        _file_isbn_claims(prep.ISBN),
    )
    assert report.owner_link is None or report.owner_link.anchor is None
    (isbn,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.ISBN
    )
    assert isbn.reasons == (_ISBN_WRITTEN if linked else "file_page_isbn",)


@pytest.mark.parametrize(
    ("linked", "isbn", "replaced"),
    [
        pytest.param(False, _FILE_ISBN, True, id="no-link"),
        # The linked edition names no language, and the file's ISBN is not its.
        pytest.param(True, _FILE_ISBN, False, id="files-isbn"),
        pytest.param(True, prep.ISBN, True, id="linked-isbn"),
    ],
)
def test_a_language_is_contradicted_only_on_the_books_own_isbn(
    tmp_path: Path, linked: bool, isbn: str, replaced: bool
) -> None:
    """Two sources name another language on one ISBN (#2256). The book's own is
    the linked edition's while a link to one stands, and otherwise the file's."""
    work = {
        "id": 77,
        "title": LINKED_TITLE,
        "contributions": [
            {
                "id": 1,
                "contribution": "Author",
                "author": {"id": 8, "name": LINKED_AUTHOR},
            }
        ],
    }
    row = {
        "id": 901,
        "book_id": 77,
        "isbn_13": isbn,
        "title": LINKED_TITLE,
        "language": {"code2": "en", "code3": "eng", "language": "English"},
    }

    def hardcover(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        found = (
            isbn in json.dumps(body.get("variables"))
            and body["operationName"] == "MetadataEvidenceByIsbn"
        )
        return prep._json(
            hardcover_answer(request, [row] if found else [], [work] if found else [])
        )

    path = prep._store(tmp_path)
    if linked:
        prep._link(path, "ebooks", "ebook", EDITION_LINK)
    values: dict[TargetDestination, str | tuple[str, ...]] = {
        TargetDestination.LANGUAGE: "nl",
        TargetDestination.AUTHORS: (LINKED_AUTHOR,),
    }
    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "hardcover",
                True,
                lambda: HardcoverMetadataProvider(
                    "hardcover",
                    httpx.Client(transport=httpx.MockTransport(hardcover)),
                    65_536,
                    sleep=lambda _: None,
                    jitter=lambda: 0.0,
                ),
                authority="hardcover",
            ),
            _google_volumes(
                (_FILE_ISBN, LINKED_TITLE, LINKED_AUTHOR),
                (prep.ISBN, LINKED_TITLE, LINKED_AUTHOR),
                silent=None if isbn == prep.ISBN else prep.ISBN,
            ),
        ),
        (_FILE_ISBN_CLAIM,),
        title=LINKED_TITLE,
        fields=tuple(
            replace(
                field,
                state=TargetFieldState.VALUE,
                value=values[field.destination],
            )
            if field.destination in values
            else field
            for field in prep._fields(LINKED_TITLE)
        ),
    )
    assert (report.owner_link is not None) is linked
    assert report.owner_link is None or report.owner_link.anchor is not None
    (language,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.LANGUAGE
    )
    assert language.reasons == (
        ("language_sources_contradict_current",)
        if replaced
        else ("field_policy_conflict",)
    )
