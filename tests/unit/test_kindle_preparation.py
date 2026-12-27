"""An AZW3 or MOBI ebook is prepared from its own header (#751).

The header reader itself is proved in `test_kindle_header_reader.py`. These
tests prove what the application does with what it read: the claims, the
report's Kindle section, the second search by the header's title and
authors, the ISBN that opens no lane, the failure codes, and that nothing on
such a work is decided automatically.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mechanical_librarian.adapters.evidence_extractors.isolated_epub import (
    IsolatedEpubInspector,
)
from mechanical_librarian.adapters.evidence_extractors.isolated_kindle import (
    IsolatedKindleInspector,
    kindle_claims,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    _entry as catalogue_entry,
)
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.cover_taste_judge import (
    _recording_decides,
)
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _validate_automatic_decision_authority,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    CurrentnessError,
    EpubInspector,
    GenerateMetadataReport,
    InspectionResult,
    ItemInspectionError,
    KindleInspector,
    MetadataDiscoveryPlan,
    ProviderBinding,
    ReportRepository,
    TargetFile,
    TargetSnapshot,
    UnsupportedMediaError,
    metadata_discovery_plan,
    provider_isbn_applicability,
    require_report_current,
)
from mechanical_librarian.application.review_pipeline import (
    ReviewPipelineError,
    kindle_inspection_failure_code,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.kindle_inspection import (
    KINDLE_HEADER_BASIS,
    KindleEncryption,
    KindleGeneration,
    KindleHeaderFacts,
    KindleHeaderSection,
    KindleHeaderValue,
    KindleInspectionOutcome,
    KindleRecord,
    automatic_excluded_format,
)
from mechanical_librarian.domain.metadata_report import (
    KINDLE_HEADER_AUTHOR_BASIS,
    ClaimKind,
    ClaimScope,
    FieldSource,
    FieldState,
    FileFacts,
    IdentifierRelation,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    ReportValueError,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
    derive_field_results,
)
from mechanical_librarian.domain.proposal_set import (
    FILE_STATED_ISBN_REASON,
    ProposalOutcome,
    evaluate_report,
    file_stated_isbn_witness,
)
from mechanical_librarian.domain.shadow_outcome import _kindle_destination
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.field_effects import _EffectEnvironment, effects  # noqa: F401
from tests.support.hardcover_evidence import books_envelope
from tests.support.kindle_fixtures import full_book
from tests.support.metadata_report_doubles import (
    FakeInspector,
    FakeReportRepository,
    FakeTarget,
)
from tests.support.proposal_evidence import _claim as _provider_claim
from tests.support.proposal_evidence import (
    _fields,
    _target_work_candidate,
    _target_work_report,
)
from tests.support.proposal_evidence import _result as _proposal_result

_FACTS = KindleHeaderFacts(KindleEncryption.NONE, KindleGeneration.KF8, True)


def _values(
    title: str = "Header Title", authors: tuple[str, ...] = ("Ada Example",)
) -> tuple[KindleHeaderValue, ...]:
    return (
        KindleHeaderValue(KindleRecord.FULL_NAME, "Header Full Name"),
        KindleHeaderValue(KindleRecord.LONG_TITLE, title),
        *(KindleHeaderValue(KindleRecord.AUTHOR, value) for value in authors),
        KindleHeaderValue(KindleRecord.PUBLISHER, "Example Press"),
        KindleHeaderValue(KindleRecord.ISBN, "978-0-306-40615-7"),
        KindleHeaderValue(KindleRecord.PUBLISHING_DATE, "2019-04-02"),
        KindleHeaderValue(KindleRecord.LANGUAGE, "en"),
    )


def _result(values: tuple[KindleHeaderValue, ...] | None = None) -> InspectionResult:
    claims, records = kindle_claims(_values() if values is None else values)
    return InspectionResult(
        "c" * 64, claims, kindle=KindleHeaderSection(_FACTS, records)
    )


# --- Claims ------------------------------------------------------------------


def test_the_long_title_is_the_title_and_each_value_is_a_header_claim() -> None:
    claims, records = kindle_claims(_values())

    assert {claim.basis for claim in claims} == {KINDLE_HEADER_BASIS}
    by_kind = {claim.kind: claim for claim in claims}
    assert by_kind[ClaimKind.TITLE].canonical == "Header Title"
    assert [claim.canonical for claim in claims if claim.kind is ClaimKind.TITLE] == [
        "Header Title"
    ]
    assert by_kind[ClaimKind.CREATOR].canonical == "Ada Example"
    assert by_kind[ClaimKind.PUBLISHER].canonical == "Example Press"
    assert by_kind[ClaimKind.LANGUAGE].canonical == "en"
    isbn = by_kind[ClaimKind.ISBN]
    assert (isbn.canonical, isbn.checksum) == ("9780306406157", "valid_isbn_13")
    # Recorded unlabelled: nothing in the header says which edition it names.
    assert (isbn.applicability, isbn.applicability_basis) == ("unknown", "unlabelled")
    # Every claim names the header record it was read from, in claim order.
    assert tuple(reference for reference, _ in records) == tuple(
        claim.reference for claim in claims
    )
    assert dict(records)[isbn.reference] is KindleRecord.ISBN


def test_the_full_name_is_the_title_only_without_a_long_title() -> None:
    claims, records = kindle_claims(
        (KindleHeaderValue(KindleRecord.FULL_NAME, "Header Full Name"),)
    )

    ((reference, record),) = records
    (claim,) = claims
    assert (claim.kind, claim.canonical) == (ClaimKind.TITLE, "Header Full Name")
    assert (reference, record) == (claim.reference, KindleRecord.FULL_NAME)


def test_a_value_the_shared_grammar_refuses_is_dropped_or_closed() -> None:
    claims, _ = kindle_claims(
        (
            KindleHeaderValue(KindleRecord.LANGUAGE, "not a language tag"),
            # Calibre writes its own book UUID here; it is not an ASIN.
            KindleHeaderValue(KindleRecord.ASIN, "ec83c95c-b5c3-4928-bf87-f7fb3549"),
            KindleHeaderValue(KindleRecord.ISBN, "978-0-306-40615-8"),
            KindleHeaderValue(KindleRecord.DESCRIPTION, "x" * 513),
        )
    )

    kinds = {claim.kind: claim for claim in claims}
    # A language tag the EPUB grammar refuses is kept as a malformed claim,
    # as the EPUB package's is, and names no value.
    assert kinds[ClaimKind.LANGUAGE].state is FieldState.MALFORMED
    assert kinds[ClaimKind.LANGUAGE].canonical is None
    assert ClaimKind.ASIN not in kinds
    assert kinds[ClaimKind.ISBN].state is FieldState.MALFORMED
    assert kinds[ClaimKind.ISBN].canonical is None
    assert kinds[ClaimKind.DESCRIPTION].state is FieldState.OVERSIZED


def test_an_asin_shaped_value_is_recorded() -> None:
    claims, _ = kindle_claims((KindleHeaderValue(KindleRecord.ASIN, "B00SYNTHE1"),))

    (claim,) = claims
    assert (claim.kind, claim.canonical) == (ClaimKind.ASIN, "B00SYNTHE1")


# --- Preparation -------------------------------------------------------------


def _service(
    selected: TargetFile,
    result: InspectionResult,
    sent: list[dict[str, object]],
    *,
    authors: tuple[str, ...] = ("Ada Example",),
    title: str = "Target Title",
    answer_title: str = "Header Title",
    kindle: bool = True,
    returned: tuple[str, str] | None = None,
    mount: MediaMountConfiguration | None = None,
    inspector: object | None = None,
    kindle_inspector: object | None = None,
) -> GenerateMetadataReport:
    """`returned` is the (title, author) of the book answered when
    `answer_title` is asked; by default the book asked for."""
    book_title, book_author = returned or (answer_title, "Ada Example")

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        titles = cast("dict[str, list[str]]", body["variables"]).get("titles", [])
        books = (
            [
                {
                    "id": 10,
                    "title": book_title,
                    "release_date": "2001-02-03",
                    "contributions": [
                        {
                            "id": 1,
                            "contribution": None,
                            "author": {"id": 7, "name": book_author},
                        }
                    ],
                }
            ]
            if answer_title in titles
            else []
        )
        return httpx.Response(200, json=books_envelope(books))

    snapshot = TargetSnapshot(
        "ebook",
        title,
        (selected,),
        fields=tuple(
            TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors)
            if field.destination is TargetDestination.AUTHORS and authors
            else field
            for field in default_target_fields(title)
        ),
    )
    header = kindle_inspector or FakeInspector(result)
    return GenerateMetadataReport(
        target=FakeTarget([snapshot] * 2),
        inspector=cast(
            "EpubInspector", inspector or FakeInspector(InspectionResult("c" * 64, ()))
        ),
        kindle_inspector=cast("KindleInspector", header) if kindle else None,
        repository_factory=lambda: cast(ReportRepository, FakeReportRepository()),
        providers=(
            ProviderBinding(
                "catalogue",
                True,
                lambda: HardcoverMetadataProvider(
                    "catalogue",
                    httpx.Client(transport=httpx.MockTransport(answer)),
                    65_536,
                ),
                authority="hardcover",
            ),
        ),
        connection=TargetConnectionConfiguration(
            "primary", "https://example.invalid", "/private/target"
        ),
        library=LibraryConfiguration(
            "ebooks", "primary", "library-id", "ebook", "books", ("catalogue",)
        ),
        mount=mount or MediaMountConfiguration("books", "/media", "/library", True),
        limits=ReportLimits(),
    )


@pytest.mark.parametrize("file_format", ["azw3", "mobi"])
def test_a_kindle_file_is_prepared_from_its_header(file_format: str) -> None:
    sent: list[dict[str, object]] = []
    selected = TargetFile("a" * 64, f"book.{file_format}", file_format)

    report = MetadataReport.from_json(
        _service(selected, _result(), sent).run("item-1", 0)
    )

    assert report.file.format == file_format
    assert report.kindle == KindleHeaderSection(
        _FACTS, cast("KindleHeaderSection", _result().kindle).claim_records
    )
    header = tuple(
        claim for claim in report.local_claims if claim.basis == KINDLE_HEADER_BASIS
    )
    assert {claim.kind for claim in header} >= {
        ClaimKind.TITLE,
        ClaimKind.CREATOR,
        ClaimKind.ISBN,
    }
    assert "kindle_header_title" in report.local_reasons
    # The header is the file's own source in the field results.
    title = next(
        value for value in report.field_results if value.kind is ClaimKind.TITLE
    )
    assert any(
        value.source is FieldSource.KINDLE_HEADER and value.state is FieldState.VALID
        for value in title.sources
    )
    # The stored document replays: the Kindle section, both WORK lanes and
    # what each admitted.
    assert MetadataReport.from_json(report.to_json()) == report


def test_the_header_title_and_authors_are_asked_when_they_differ() -> None:
    sent: list[dict[str, object]] = []
    selected = TargetFile("a" * 64, "book.azw3", "azw3")

    report = MetadataReport.from_json(
        _service(selected, _result(), sent).run("item-1", 0)
    )

    asked = {
        cast("dict[str, list[str]]", body["variables"])["titles"][0] for body in sent
    }
    assert asked == {"Target Title", "Header Title"}
    (provider,) = report.providers
    work = {lane.identity: lane for lane in provider.lanes}
    assert len(work) == 2
    # Only the header lane found the book, admitted against what it asked.
    found = [
        lane for lane in provider.lanes if lane.status is ProviderStatus.CANDIDATES
    ]
    assert len(found) == 1
    assert [candidate.work_identity for candidate in provider.candidates] == [
        "hardcover-work-0000000010"
    ]
    assert MetadataReport.from_json(report.to_json()) == report


@pytest.mark.parametrize(
    ("title", "authors"),
    [
        ("Target Title", ("Ada Exam\u200cple",)),
        ("Target Ti\u200ctle", ("Ada Example",)),
        ("Target Ti\u00adtle", ("Ada Example",)),
    ],
    ids=["joiner_in_author", "joiner_in_title", "soft_hyphen_in_title"],
)
def test_a_header_that_differs_only_by_a_spelling_mark_asks_once(
    title: str, authors: tuple[str, ...]
) -> None:
    """Names and titles are compared without spelling marks (#2554)."""
    selected = TargetFile("a" * 64, "book.azw3", "azw3")
    sent: list[dict[str, object]] = []
    plain: list[dict[str, object]] = []

    marked = MetadataReport.from_json(
        _service(selected, _result(_values(title, authors)), sent).run("item-1", 0)
    )
    _service(selected, _result(_values("Target Title")), plain).run("item-1", 0)

    assert sent == plain
    assert MetadataReport.from_json(marked.to_json()) == marked


def test_two_header_authors_that_differ_only_by_a_spelling_mark_ask_nothing() -> None:
    """One author stated twice names no author set, as for an EPUB."""
    selected = TargetFile("a" * 64, "book.azw3", "azw3")
    authors = ("Ada Example", "Ada Exam\u200cple")
    sent: list[dict[str, object]] = []

    _service(selected, _result(_values(authors=authors)), sent).run("item-1", 0)

    assert "Header Title" not in {
        title
        for body in sent
        for title in cast("dict[str, list[str]]", body["variables"])["titles"]
    }


def test_the_header_title_is_read_without_its_soft_hyphens() -> None:
    """As an EPUB's title is (#2522): the owner is offered the title as it
    reads, and a source that states it so agrees."""
    selected = TargetFile("a" * 64, "book.azw3", "azw3")
    report = MetadataReport.from_json(
        _service(selected, _result(_values("Hea\u00adder Title")), []).run("item-1", 0)
    )

    (claim,) = (
        claim
        for claim in report.local_claims
        if claim.basis == KINDLE_HEADER_BASIS and claim.kind is ClaimKind.TITLE
    )
    assert (claim.observed, claim.canonical) == (
        "Hea\u00adder Title",
        "Header Title",
    )
    (offered,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.TITLE
    )
    values = {alternative.value.value for alternative in offered.alternatives}
    assert "Header Title" in values
    assert "Hea\u00adder Title" not in values
    assert MetadataReport.from_json(report.to_json()) == report


def test_a_header_lane_candidate_from_another_work_is_refused() -> None:
    # The header lane admits against the title and authors it asked with, as
    # every alternative lane does: a different book answered to it is
    # refused, not kept because the header asked.
    sent: list[dict[str, object]] = []
    selected = TargetFile("a" * 64, "book.azw3", "azw3")

    report = MetadataReport.from_json(
        _service(
            selected, _result(), sent, returned=("A Different Book", "Someone Else")
        ).run("item-1", 0)
    )

    asked = {
        cast("dict[str, list[str]]", body["variables"])["titles"][0] for body in sent
    }
    assert asked == {"Target Title", "Header Title"}
    (provider,) = report.providers
    assert len({lane.identity for lane in provider.lanes}) == 2
    assert provider.candidates == ()
    assert all(lane.status is not ProviderStatus.CANDIDATES for lane in provider.lanes)
    assert MetadataReport.from_json(report.to_json()) == report


def test_a_header_that_repeats_the_target_asks_once() -> None:
    sent: list[dict[str, object]] = []
    selected = TargetFile("a" * 64, "book.azw3", "azw3")

    report = MetadataReport.from_json(
        _service(
            selected,
            _result(_values(title="Target Title")),
            sent,
            answer_title="Target Title",
        ).run("item-1", 0)
    )

    (provider,) = report.providers
    assert [lane.kind for lane in provider.lanes] == [ProviderQueryKind.WORK]
    assert provider.candidates


def test_a_target_with_no_author_asks_with_the_header_alone() -> None:
    sent: list[dict[str, object]] = []
    selected = TargetFile("a" * 64, "book.mobi", "mobi")

    report = MetadataReport.from_json(
        _service(selected, _result(), sent, authors=()).run("item-1", 0)
    )

    assert sent
    assert all(
        cast("dict[str, list[str]]", body["variables"])["titles"][0] == "Header Title"
        and cast("dict[str, list[str]]", body["variables"])["authors"]
        == ["Ada Example"]
        for body in sent
    )
    assert MetadataReport.from_json(report.to_json()) == report


def test_the_header_isbn_opens_no_lane() -> None:
    selected = TargetFile("a" * 64, "book.azw3", "azw3")
    snapshot = TargetSnapshot(
        "ebook",
        "Target Title",
        (selected,),
        fields=tuple(
            TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, ("Ada",))
            if field.destination is TargetDestination.AUTHORS
            else field
            for field in default_target_fields("Target Title")
        ),
    )

    plan = metadata_discovery_plan(snapshot, _result().claims)

    assert type(plan) is MetadataDiscoveryPlan
    assert {lane.kind for lane in plan.lanes} == {ProviderQueryKind.WORK}
    assert [lane.author_basis for lane in plan.lanes].count(
        KINDLE_HEADER_AUTHOR_BASIS
    ) == 1


def test_a_kindle_file_is_unsupported_without_its_reader() -> None:
    selected = TargetFile("a" * 64, "book.azw3", "azw3")

    with pytest.raises(UnsupportedMediaError):
        _service(selected, _result(), [], kindle=False).run("item-1", 0)


@pytest.mark.parametrize("file_format", ["pdf", "azw", "prc", "kfx"])
def test_every_other_ebook_format_stays_unsupported(file_format: str) -> None:
    selected = TargetFile("a" * 64, f"book.{file_format}", file_format)

    with pytest.raises(UnsupportedMediaError):
        _service(selected, _result(), []).run("item-1", 0)


def test_a_refused_header_reaches_the_owner_as_its_closed_code() -> None:
    class _Refusing:
        def inspect(self, mount, relative_path, maximum_bytes):
            raise ItemInspectionError(KindleInspectionOutcome.MALFORMED)

    service = _service(TargetFile("a" * 64, "book.azw3", "azw3"), _result(), [])
    service._kindle_inspector = _Refusing()

    with pytest.raises(ItemInspectionError) as raised:
        service.run("item-1", 0)

    assert raised.value.outcome is KindleInspectionOutcome.MALFORMED
    assert kindle_inspection_failure_code(raised.value.outcome) == "parser_refused"


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (KindleInspectionOutcome.SUCCESS, "success"),
        (KindleInspectionOutcome.MALFORMED, "parser_refused"),
        (KindleInspectionOutcome.RESOURCE_LIMIT, "parser_refused"),
        (KindleInspectionOutcome.TIMEOUT, "parser_refused"),
        (KindleInspectionOutcome.CANCELLATION, "parser_refused"),
        (KindleInspectionOutcome.UNAVAILABLE_SOURCE, "unreadable_media"),
        (KindleInspectionOutcome.UNSTABLE_SOURCE, "unreadable_media"),
        (KindleInspectionOutcome.CHILD_FAILURE, "internal_failure"),
        (KindleInspectionOutcome.INTERNAL_FAILURE, "internal_failure"),
    ],
)
def test_every_kindle_outcome_has_an_existing_failure_code(
    outcome: KindleInspectionOutcome, code: str
) -> None:
    assert kindle_inspection_failure_code(outcome) == code


def test_an_unknown_outcome_is_no_code() -> None:
    with pytest.raises(ReviewPipelineError):
        kindle_inspection_failure_code(cast("KindleInspectionOutcome", "other"))


def test_a_kindle_file_changed_since_its_report_is_no_longer_current(
    tmp_path: Path,
) -> None:
    # The report binds the whole file's digest; currentness re-digests the
    # AZW3 as it does an EPUB, so a file rewritten since is re-prepared.
    data = full_book().build()
    path = tmp_path / "book.azw3"
    path.write_bytes(data)
    mount = MediaMountConfiguration("books", str(tmp_path), str(tmp_path), True)
    selected = TargetFile("a" * 64, "book.azw3", "azw3")
    epub = IsolatedEpubInspector(cast("CoverArtifactStore", None))
    service = _service(
        selected,
        _result(),
        [],
        mount=mount,
        inspector=epub,
        kindle_inspector=IsolatedKindleInspector(),
    )
    report = MetadataReport.from_json(service.run("item-1", 0))
    snapshot = cast("FakeTarget", service._target).snapshots[0]

    def current() -> bool:
        return require_report_current(
            FakeTarget([snapshot]), epub, mount, ReportLimits(), report
        )

    assert report.file.content_digest == hashlib.sha256(data).hexdigest()
    assert current()
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 0xFF]))
    with pytest.raises(CurrentnessError):
        current()


# --- The report's Kindle section ---------------------------------------------


def _kindle_report() -> MetadataReport:
    sent: list[dict[str, object]] = []
    selected = TargetFile("a" * 64, "book.azw3", "azw3")
    return MetadataReport.from_json(
        _service(selected, _result(), sent).run("item-1", 0)
    )


def test_a_kindle_report_without_its_header_section_is_refused() -> None:
    report = _kindle_report()

    with pytest.raises(ReportValueError):
        replace(report, kindle=None)


def test_an_epub_report_with_a_header_section_is_refused() -> None:
    report = _kindle_report()

    with pytest.raises(ReportValueError):
        replace(
            report,
            file=FileFacts(
                report.file.selected_index,
                report.file.identity,
                report.file.content_digest,
                "epub",
            ),
        )


def test_a_header_section_must_name_exactly_the_header_claims() -> None:
    report = _kindle_report()
    section = cast("KindleHeaderSection", report.kindle)

    with pytest.raises(ReportValueError):
        replace(
            report,
            kindle=KindleHeaderSection(section.facts, section.claim_records[1:]),
        )
    with pytest.raises(ReportValueError):
        replace(
            report,
            kindle=KindleHeaderSection(
                section.facts, tuple(reversed(section.claim_records))
            ),
        )


# --- Catalogue ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("ext", "classification"),
    [
        ("azw3", "singular-supported"),
        ("mobi", "singular-supported"),
        ("epub", "singular-supported"),
        ("azw", "needs-attention"),
        ("prc", "needs-attention"),
        ("pdf", "needs-attention"),
    ],
)
def test_the_catalogue_prepares_azw3_and_mobi_as_it_does_epub(
    ext: str, classification: str
) -> None:
    mount = MediaMountConfiguration("books", "/library", "/media", True)
    summary = {"id": "item-1", "libraryId": "library-1", "updatedAt": 1}
    detail = {
        "id": "item-1",
        "libraryId": "library-1",
        "updatedAt": 1,
        "path": "/media/books/Title",
        "isFile": False,
        "media": {
            "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
            "ebookFile": {
                "ebookFormat": ext,
                "ino": "inode",
                "metadata": {"relPath": f"title.{ext}", "size": 7},
            },
        },
    }
    library = LibraryConfiguration("books", "primary", "library-1", "book", None, ())

    entry = catalogue_entry("primary", library, mount, summary, detail)

    assert entry.classification == classification
    assert entry.format == ext
    assert (entry.file_identity is not None) is (classification == "singular-supported")


# --- Automatic ---------------------------------------------------------------


def test_a_kindle_format_is_outside_the_qualified_automatic_matrix() -> None:
    assert automatic_excluded_format("azw3")
    assert automatic_excluded_format("mobi")
    assert not automatic_excluded_format("epub")
    assert not automatic_excluded_format("m4b")


def test_automatic_is_withdrawn_to_ask_on_a_kindle_work_and_only_there() -> None:
    kindle = _kindle_report()
    epub = _target_work_report(())

    assert _kindle_destination(kindle, "automatic") == "ask"
    for destination in ("ask", "ignore", "unsupported"):
        assert _kindle_destination(kindle, destination) == destination
    assert _kindle_destination(epub, "automatic") == "automatic"


def test_no_automatic_authority_binds_to_a_kindle_work() -> None:
    kindle = _kindle_report()

    with pytest.raises(FieldEffectError) as raised:
        _validate_automatic_decision_authority(
            cast("object", None),  # type: ignore[arg-type]
            cast("object", None),  # type: ignore[arg-type]
            kindle,
            cast("object", None),  # type: ignore[arg-type]
            cast("object", None),  # type: ignore[arg-type]
        )
    assert str(raised.value) == "authority_binding"
    assert not _recording_decides(kindle.to_json())


def _as_kindle(report: MetadataReport) -> MetadataReport:
    return MetadataReport.create(
        target=report.target,
        file=FileFacts(
            report.file.selected_index,
            report.file.identity,
            report.file.content_digest,
            "azw3",
        ),
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        field_results=derive_field_results(report.local_claims),
        cover_sources=report.cover_sources,
        kindle=KindleHeaderSection(_FACTS, ()),
    )


def test_a_qualified_automatic_policy_decides_nothing_on_a_kindle_work(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    epub = _target_work_report(
        (
            (
                "catalogue",
                "hardcover",
                (_target_work_candidate("catalogue", "edition-1", "work-1"),),
                True,
            ),
        )
    )
    kindle = _as_kindle(epub)

    decisions = _automatic_decisions(
        effects, kindle, "description_fill", "safe_plain_text", qualified=True
    )

    assert decisions == ()


def test_the_same_epub_work_is_decided_automatically(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    epub = _target_work_report(
        (
            (
                "catalogue",
                "hardcover",
                (_target_work_candidate("catalogue", "edition-1", "work-1"),),
                True,
            ),
        )
    )

    decisions = _automatic_decisions(
        effects, epub, "description_fill", "safe_plain_text", qualified=True
    )

    assert any(
        value.destination == "description" and value.outcome == "candidate"
        for value in decisions
    )


def _in_format(report: MetadataReport, file_format: str) -> MetadataReport:
    """The same report over an EPUB or a Kindle file, nothing else moved."""
    return MetadataReport.create(
        target=report.target,
        file=FileFacts(
            report.file.selected_index,
            report.file.identity,
            report.file.content_digest,
            file_format,
        ),
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        field_results=report.field_results,
        cover_sources=report.cover_sources,
        library_languages=report.library_languages,
        owner_link=report.owner_link,
        kindle=KindleHeaderSection(_FACTS, ()) if file_format != "epub" else None,
    )


@pytest.mark.parametrize("file_format", ["epub", "azw3"])
def test_automatic_description_advice_is_admitted_on_no_kindle_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_format: str
) -> None:
    # Ready advice above the floor, in Automatic, with nothing of the owner's
    # in the way: the EPUB's is admitted automatically, the AZW3's is not
    # until #1482, and the owner can still choose it. The harness policy keeps
    # Description on Ask me, so the field is read as Automatic (#2354).
    from mechanical_librarian.application.description_advice import (
        DescriptionAdviceService,
    )
    from tests.support.automatic_no_change import _automatic_no_change_inputs
    from tests.support.description_advice import (
        _prepared,
        description_set_to_automatic,
    )

    description_set_to_automatic(monkeypatch)

    original, *_ = _automatic_no_change_inputs("description_preserved")
    report = _in_format(original, file_format)
    access: list[Any] = []
    repository, store, binding, _, _ = _prepared(
        tmp_path,
        automatic_policy=("cover_order", "fixed_source_order"),
        report_override=report,
        pipeline_probe=lambda *values: access.append(values[3]),
    )
    # The refusal reads the format from the stored report of the case.
    assert repository._connection.execute(
        "SELECT json_extract(m.document,'$.file.format') FROM review_cases c "
        "JOIN metadata_reports m ON m.report_id=c.report_id "
        "WHERE c.review_case_id=?",
        (binding.review_case_id,),
    ).fetchone() == (file_format,)
    candidate = DescriptionAdviceService(
        store, access[0], store.current_settings, lambda: 12
    ).prepare(report, binding, lambda: store.binding_is_current(binding))
    assert candidate is not None

    if file_format == "epub":
        decision = store.admit(
            candidate.candidate_id, binding, "automatic_policy", "a" * 64, 15
        )
        assert decision.origin == "automatic_policy"
    else:
        with pytest.raises(ValueError, match="automatic admission unavailable"):
            store.admit(
                candidate.candidate_id, binding, "automatic_policy", "a" * 64, 15
            )
        owner = store.admit(candidate.candidate_id, binding, "human", "b" * 64, 16)
        assert owner.origin == "human"
    repository.close()


@pytest.mark.parametrize("file_format", ["epub", "azw3"])
def test_no_automatic_cover_authority_is_admitted_on_a_kindle_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_format: str
) -> None:
    # A measured replacement in Automatic, every safety condition met: the
    # EPUB's cover consideration is admitted as automatic authority, the
    # AZW3's is not until #1482.
    from unittest.mock import patch

    from mechanical_librarian.adapters.persistence.cover_considerations import (
        expand_cover_consideration,
    )
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.bootstrap import composition
    from mechanical_librarian.domain.cover_evidence import CoverDesignation
    from mechanical_librarian.domain.metadata_policy import (
        DEFAULT_OPTIONS,
        OPTION_CATALOGUE,
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )
    from tests.support.cover_pipeline import (
        _measured_record,
        _run_qualified_cover_pipeline,
        _test_reviewer_access,
    )
    from tests.support.cover_producers import _qualified_cover_report
    from tests.support.preparation_pipeline import _pipeline_configuration

    _measured_record(monkeypatch)
    tmp_path.chmod(0o700)
    database = tmp_path / "reports.sqlite"
    repository = open_repository(database)
    qualified, _ = _qualified_cover_report(
        tmp_path,
        incumbent_size=(200, 300),
        candidate_size=(3000, 4500),
        candidate_designation=CoverDesignation.EXACT_EDITION,
        typed_timeout=True,
    )
    report = _in_format(qualified, file_format)
    options = dict(DEFAULT_OPTIONS) | {"cover_order": "fixed_source_order"}
    destinations = {
        category: "unsupported" if category == "explicit" else "ask"
        for category in OPTION_CATALOGUE
    } | {"cover_order": "automatic"}
    profile = MetadataPolicyProfile.create("Covers automatic", options, destinations)
    resolved = resolve_policy(profile, report.target.library)
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    repository.activate_qualified_automatic(3)
    supervisor = composition.create_review_pipeline(
        _pipeline_configuration(),
        database,
        tmp_path / "catalogue.sqlite",
        tmp_path / "artifacts",
        _test_reviewer_access(repository),
        database_authority=repository.authority,
        provider_recovery=composition.SQLiteProviderRecoveryStore.open(
            tmp_path / "provider-recovery.sqlite"
        ),
    )
    with patch.object(composition, "OpenRouterReviewer"):
        pipeline = _run_qualified_cover_pipeline(
            repository, tmp_path, report, proposal, supervisor
        )
        while pipeline.run_next(1):
            pass
    row = repository._connection.execute(
        "SELECT consideration.document,report.document,report.document_digest,"
        "consideration.document_digest,consideration.report_id "
        "FROM current_cover_considerations current JOIN cover_considerations "
        "consideration ON consideration.consideration_id=current.consideration_id "
        "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id"
    ).fetchone()
    assert row is not None
    document = expand_cover_consideration(*row)
    assert json.loads(json.loads(document)["report_document"])["file"]["format"] == (
        file_format
    )

    basis = repository._cover_considerations._cover_admission_basis(document)

    assert (basis is not None) is (file_format == "epub")
    supervisor.stop()
    repository.close()


# --- The file-stated ISBN election (#2443) -----------------------------------


def _isbn_election_report(*, kindle: bool) -> MetadataReport:
    """A report whose only ISBN on offer is the file's, with a same-book record
    stating it: from a Kindle header, or (the control) from an EPUB's package
    and its copyright page, unlabelled in both."""
    isbn = "9780306406157"
    header, records = kindle_claims(_values(title="Header Title"))
    if kindle:
        local_claims = header
    else:
        local_claims = tuple(
            LocalClaim.create(
                kind=ClaimKind.ISBN,
                observed=isbn,
                canonical=isbn,
                excerpt=isbn,
                applicability="unknown",
                basis=basis,
                checksum="valid_isbn_13",
                applicability_basis="unlabelled",
            )
            for basis in ("package_metadata", "opening_matter")
        )
    record = ProviderObservation(
        "catalogue",
        ProviderStatus.CANDIDATES,
        (),
        (
            ProviderCandidate(
                "edition-1",
                "catalogue-work",
                (
                    _provider_claim(
                        "catalogue",
                        "edition-1",
                        ClaimKind.TITLE,
                        "Header Title",
                        scope=ClaimScope.WORK,
                    ),
                    _provider_claim(
                        "catalogue",
                        "edition-1",
                        ClaimKind.CREATOR,
                        "Ada Example",
                        scope=ClaimScope.WORK,
                        role="author",
                    ),
                    _provider_claim(
                        "catalogue",
                        "edition-1",
                        ClaimKind.ISBN,
                        isbn,
                        scope=ClaimScope.EDITION,
                        applicability=provider_isbn_applicability(isbn, local_claims),
                    ),
                ),
            ),
        ),
    )
    return MetadataReport.create(
        target=TargetFacts(
            "primary",
            "ebooks",
            "item-1",
            _fields(
                "Header Title",
                authors=TargetField(
                    TargetDestination.AUTHORS, TargetFieldState.VALUE, ("Ada Example",)
                ),
                isbn=TargetField(TargetDestination.ISBN, TargetFieldState.MISSING),
            ),
        ),
        file=FileFacts(0, "a" * 64, "b" * 64, "azw3" if kindle else "epub"),
        local_claims=local_claims,
        local_reasons=("opening_matter_creator",),
        providers=(record,),
        kindle=KindleHeaderSection(_FACTS, records) if kindle else None,
    )


@pytest.mark.parametrize("kindle", [True, False], ids=["kindle_header", "epub"])
def test_a_header_isbn_never_qualifies_as_the_file_stated_isbn(kindle: bool) -> None:
    # #2443 elects an empty ebook ISBN the file states when a same-book record
    # witnesses it. A Kindle header's ISBN is never accepted on its own
    # (#751), so the same record that elects an EPUB's ISBN elects nothing
    # from a header.
    report = _isbn_election_report(kindle=kindle)
    result = _proposal_result(evaluate_report(report), TargetDestination.ISBN)
    local = {claim.reference for claim in report.local_claims}
    relations = {
        value.relation
        for value in report.identifier_evidence
        if value.reference in local
    }

    if kindle:
        assert IdentifierRelation.ACCEPTED not in relations
        assert all(
            file_stated_isbn_witness(report, alternative) is None
            for alternative in result.alternatives
        )
        assert result.outcome is not ProposalOutcome.PROPOSE_CHANGE
        assert FILE_STATED_ISBN_REASON not in result.reasons
    else:
        assert relations == {IdentifierRelation.ACCEPTED}
        (alternative,) = result.alternatives
        assert file_stated_isbn_witness(report, alternative) is not None
        assert result.outcome is ProposalOutcome.PROPOSE_CHANGE
        assert result.reasons == (FILE_STATED_ISBN_REASON,)
