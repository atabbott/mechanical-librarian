"""An AZW3 or MOBI ebook is prepared from its own header (#751).

The header reader itself is proved in `test_kindle_header_reader.py`. These
tests prove what the application does with what it read: the claims, the
report's Kindle section, the second search by the header's title and
authors, the ISBN that opens no lane, the failure codes, and that nothing on
such a work is decided automatically.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import cast

import httpx
import pytest

from mechanical_librarian.adapters.evidence_extractors.isolated_kindle import (
    kindle_claims,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    _entry as catalogue_entry,
)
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
    GenerateMetadataReport,
    InspectionResult,
    ItemInspectionError,
    MetadataDiscoveryPlan,
    ProviderBinding,
    ReportRepository,
    TargetFile,
    TargetSnapshot,
    UnsupportedMediaError,
    metadata_discovery_plan,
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
    FieldSource,
    FieldState,
    FileFacts,
    MetadataReport,
    ProviderQueryKind,
    ProviderStatus,
    ReportValueError,
    TargetDestination,
    TargetField,
    TargetFieldState,
    default_target_fields,
    derive_field_results,
)
from mechanical_librarian.domain.shadow_outcome import _kindle_destination
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.field_effects import _EffectEnvironment, effects  # noqa: F401
from tests.support.hardcover_evidence import books_envelope
from tests.support.metadata_report_doubles import (
    FakeInspector,
    FakeReportRepository,
    FakeTarget,
)
from tests.support.proposal_evidence import (
    _target_work_candidate,
    _target_work_report,
)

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
) -> GenerateMetadataReport:
    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        titles = cast("dict[str, list[str]]", body["variables"]).get("titles", [])
        books = (
            [
                {
                    "id": 10,
                    "title": answer_title,
                    "release_date": "2001-02-03",
                    "contributions": [
                        {
                            "id": 1,
                            "contribution": None,
                            "author": {"id": 7, "name": "Ada Example"},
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
    inspector = FakeInspector(result)
    return GenerateMetadataReport(
        target=FakeTarget([snapshot] * 2),
        inspector=FakeInspector(InspectionResult("c" * 64, ())),
        kindle_inspector=inspector if kindle else None,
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
        mount=MediaMountConfiguration("books", "/media", "/library", True),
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
