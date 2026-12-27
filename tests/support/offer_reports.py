"""Reports whose offers ask the owner or apply without asking."""

from __future__ import annotations

from collections.abc import Callable

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    audio_local_claims,
    audio_target_fields,
    audiobook_candidate,
    publish_audiobook_preview,
    qualified_audiobook,
    synthetic_audiobook_original_date_report,
)
from tests.support.genre_reports import genre_report
from tests.support.proposal_evidence import (
    _claim,
    _exact_edition_cover,
    _explicit_local_ebook_isbn,
    _fields,
    _local_isbn,
    _local_subtitle,
    _provider,
    _report,
)
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import bibliographic_source as _source
from tests.support.single_source_reports import _with_publisher

_BUILTIN = dict(MetadataPolicyProfile.builtin().destinations)


_AUTOMATIC = tuple(name for name, value in _BUILTIN.items() if value == "automatic")


def _isbn_report(local_families: int) -> MetadataReport:
    """An ebook with an empty ISBN two editions' sources offer.

    `local_families` says how many of the two the file itself states.
    """
    local = (
        _explicit_local_ebook_isbn(),
        _local_isbn("9780140328721", "valid_isbn_13"),
    )[:local_families]
    return _report(
        fields=_fields(
            isbn=TargetField(TargetDestination.ISBN, TargetFieldState.MISSING)
        ),
        local_claims=local,
        providers=tuple(
            _provider(
                name,
                edition,
                (
                    _claim(
                        name,
                        edition,
                        ClaimKind.ISBN,
                        isbn,
                        scope=ClaimScope.EDITION,
                        applicability="ebook",
                    ),
                ),
            )
            for name, edition, isbn in (
                ("catalogue", "edition-1", "9780306406157"),
                ("other", "edition-2", "9780140328721"),
            )
        ),
        covers=(
            _exact_edition_cover(),
            _exact_edition_cover("other", "edition-2", "other-work"),
        ),
    )


def _asin_report(*, confirmed: bool = True) -> MetadataReport:
    """A recording carrying an ASIN, with a second source's other ASIN.

    Confirmed, the recording's own source states the carried ASIN; otherwise
    both sources state other ones, so nothing confirms it.
    """
    claims = audio_local_claims()
    base = admitted_audiobook_report()
    providers = (
        qualified_audiobook(
            claims,
            candidates=(
                audiobook_candidate(claims)
                if confirmed
                else audiobook_candidate(
                    claims, identity="audible-product-B0OTHER001", asin="B0OTHER001"
                ),
            ),
        ),
        qualified_audiobook(
            claims,
            provider="registry",
            authority="audnexus",
            candidates=(
                audiobook_candidate(
                    claims,
                    provider="registry",
                    identity="registry-B0UKSYN000",
                    asin="B0UKSYN000",
                ),
            ),
        ),
    )
    fields = tuple(
        TargetField(TargetDestination.ASIN, TargetFieldState.VALUE, "B0SYNE7P1K")
        if field.destination is TargetDestination.ASIN
        else field
        for field in audio_target_fields()
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", fields),
        file=base.file,
        local_claims=claims,
        local_reasons=base.local_reasons,
        providers=tuple(sorted(providers, key=lambda value: value.provider)),
        audio=base.audio,
    )


def _date_report(current: str | None = "2019") -> MetadataReport:
    """A recording whose source states the book's first publication."""
    return synthetic_audiobook_original_date_report(current, "2001-02-03")


def _subtitle_report(
    title: str, subtitle: str, *, series: str | None = None, local: bool = False
) -> MetadataReport:
    """An ebook with an empty subtitle one source offers."""
    return _bibliographic_report(
        current_title=title,
        providers=(
            _source(
                "catalogue",
                "edition-1",
                titles=(title,),
                subtitle=subtitle,
                series=series,
                sequence=None if series is None else "3",
            ),
        ),
        local_claims=(_local_subtitle(subtitle, ClaimScope.WORK),) if local else (),
    )


_SUBTITLE_REPEATS_TITLE = ("Secret History Rising", "Secret History")


_SUBTITLE_RESTATES_SERIES = ("Secret History", "Mistborn, Book 3")


_SUBTITLE_ONE_SOURCE = ("Secret History", "A Tale of Courage")


def _single_source_report() -> MetadataReport:
    """An ebook whose one source proposes another publisher (#1310)."""
    return _with_publisher(
        genre_report(current=("Mystery",), genres=("Fantasy",)),
        "Old Mill Books",
        ("Harbor Light Audio",),
    )


# The fixture, the field and the policy category that sets it to Ask me.
_RULES: dict[str, tuple[Callable[[], MetadataReport], str, tuple[str, ...]]] = {
    "isbn_editions": (lambda: _isbn_report(2), "isbn", ("isbn_form",)),
    "asin_confirmed": (_asin_report, "asin", ("asin",)),
    "date_year_kept": (_date_report, "publishedDate", ("date_precision",)),
    "subtitle_repeats_title": (
        lambda: _subtitle_report(*_SUBTITLE_REPEATS_TITLE),
        "subtitle",
        ("title_layout", "subtitle"),
    ),
    "subtitle_restates_series": (
        lambda: _subtitle_report(*_SUBTITLE_RESTATES_SERIES, series="Mistborn"),
        "subtitle",
        ("title_layout", "subtitle"),
    ),
    "subtitle_single_source": (
        lambda: _subtitle_report(*_SUBTITLE_ONE_SOURCE),
        "subtitle",
        ("title_layout", "subtitle"),
    ),
    "single_source": (_single_source_report, "publisher", ("publisher_preference",)),
}


def _publish(
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    *,
    ask: tuple[str, ...] = (),
) -> tuple[str, ResolvedMetadataPolicy]:
    """Publish under the built-in policy, `ask` set to Ask me, with Automatic's
    outcome persisted as preparation persists it."""
    case_id, resolved = publish_audiobook_preview(
        repository, report, tuple(name for name in _AUTOMATIC if name not in ask)
    )
    repository.persist_shadow_outcome(case_id, 4)
    return case_id, resolved


def _stored(rule: str) -> str:
    """The code the facts store for a rule's sentence: a one-source subtitle
    that restates the series is stored as one source, and the work's page
    names the series (#2252, O1)."""
    return "subtitle_single_source" if rule == "subtitle_restates_series" else rule
