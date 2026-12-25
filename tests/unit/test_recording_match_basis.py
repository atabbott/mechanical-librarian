"""Why a review case's recording was accepted (#1300).

A recording a stated runtime admitted carries its admission basis in what the
report already keeps: the product's running time beside the file's, the tight
band they agree within, and the work-identity production that matched. These
cases prove the read model states it, and only where it is true. Every title,
name and identifier here is synthetic.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    qualify_provider_observation,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    RUNTIME_BAND_TIGHT_SECONDS,
    CorroborationValueError,
    _title_production,
    recording_admission_basis,
    recording_identity_basis,
    recording_match_basis,
)
from mechanical_librarian.domain.metadata_report import (
    TARGET_ADMISSION_BASIS,
    ClaimKind,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
    WorkDispatchLineage,
    default_target_fields,
)
from mechanical_librarian.domain.work_identity import (
    WorkTitleTransformationFamily,
    band_stripped_series,
    work_query_ladder,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    audio_local_claims,
    audiobook_candidate,
    chapter_runtime_report,
)
from tests.support.hardcover_work_route import hardcover_work_report
from tests.support.metadata_report_doubles import single_track_audio_facts
from tests.unit.test_recording_admission_basis import _companion_report

_AUTHOR = "Corin Halloway"
_DECORATED = "Plain Work (Example Saga)"
_INVERTED = "Example Saga Book 3 - Plain Work"


def _claims(title: str, seconds: str) -> tuple[LocalClaim, ...]:
    return tuple(
        LocalClaim.create(
            kind=kind,
            observed=value,
            canonical=value,
            excerpt=value,
            applicability="not_applicable",
            basis="embedded_tag",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            occurrence=occurrence,
        )
        for occurrence, (kind, value) in enumerate(
            ((ClaimKind.TITLE, title), (ClaimKind.DURATION, seconds)), 1
        )
    )


def _band_report(
    title: str = _DECORATED,
    *,
    family: WorkTitleTransformationFamily = (
        WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME
    ),
    series: tuple[str, str] = ("Example Saga", "1"),
    local_seconds: str = "58244.201",
    target_series: tuple[TargetSeries, ...] = (),
    exact_beside: bool = False,
) -> MetadataReport:
    """One recording the band-first title production admitted (ADR-0067).

    `exact_beside` puts a second source first in report order, whose own
    product its exact title admitted at another running time.
    """
    claims = _claims(title, local_seconds)
    audio = single_track_audio_facts("b" * 64)
    ladder = work_query_ladder(title, (_AUTHOR,), audiobook=True)
    rung = next(query for query in ladder if query.transformations == (family,))

    def observe(
        provider: str, authority: str, query: Any, candidate: Any
    ) -> ProviderObservation:
        return qualify_provider_observation(
            ProviderObservation(
                provider,
                ProviderStatus.CANDIDATES,
                (),
                (candidate,),
                ProviderQueryKind.WORK,
                authority,
                dispatch_lineage=WorkDispatchLineage.from_query(query),
            ),
            MetadataLookup(
                ProviderQueryKind.WORK, claims, title, (_AUTHOR,), audio=audio
            ),
        )

    observations = (
        observe(
            "catalogue",
            "audible_catalog",
            rung,
            audiobook_candidate(claims, title="Plain Work", series=series),
        ),
        *(
            (
                observe(
                    "atlas",
                    "audnexus",
                    ladder[0],
                    audiobook_candidate(
                        claims,
                        provider="atlas",
                        identity="audnexus-book-B0EXACT001",
                        asin="B0EXACT001",
                        duration="58260.000",
                        title=title,
                    ),
                ),
            )
            if exact_beside
            else ()
        ),
    )
    replaced = {
        TargetDestination.AUTHORS: TargetField(
            TargetDestination.AUTHORS, TargetFieldState.VALUE, (_AUTHOR,)
        ),
        **(
            {
                TargetDestination.SERIES: TargetField(
                    TargetDestination.SERIES, TargetFieldState.VALUE, target_series
                )
            }
            if target_series
            else {}
        ),
    }
    fields = tuple(
        replaced.get(field.destination, field) for field in default_target_fields(title)
    )
    return MetadataReport.from_json(
        MetadataReport.create(
            target=TargetFacts("primary", "audio", "item-1", fields),
            file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
            local_claims=claims,
            local_reasons=("embedded_tag_duration",),
            providers=tuple(sorted(observations, key=lambda value: value.provider)),
            audio=audio,
        ).to_json()
    )


def test_a_decorated_title_states_its_band_and_the_series_set_aside() -> None:
    report = _band_report()

    assert recording_match_basis(report) == {
        "provider": "catalogue",
        "candidate": "audible-product-B0SYNE7P1K",
        "authority": "audible_catalog",
        "file_seconds": 58244,
        "provider_seconds": 58200,
        "band_seconds": RUNTIME_BAND_TIGHT_SECONDS,
        "whole_minutes": False,
        "title_match": "band_parenthesized_series_name",
        "series_name": "Example Saga",
        "series_numbered": False,
        "series_kept": False,
    }
    # The alternative-route note stays silent: the target's own title found it.
    assert recording_admission_basis(report) is None
    assert recording_identity_basis(report) is None


def test_a_series_the_target_already_names_is_kept() -> None:
    basis = recording_match_basis(
        _band_report(target_series=(TargetSeries("example  saga", "1"),))
    )
    assert basis is not None and basis["series_kept"] is True
    other = recording_match_basis(
        _band_report(target_series=(TargetSeries("Another Saga", "1"),))
    )
    assert other is not None and other["series_kept"] is False


@pytest.mark.parametrize(
    ("title", "family", "series", "numbered"),
    (
        (
            _DECORATED,
            WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,
            ("Example Saga", "1"),
            False,
        ),
        (
            "Plain Work (Example Saga, Book 3)",
            WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,
            ("Example Saga", "3"),
            True,
        ),
        (
            "Plain Work (Example Saga 3)",
            WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,
            ("Example Saga", "3"),
            True,
        ),
        (
            _INVERTED,
            WorkTitleTransformationFamily.ORDER_INVERTED_SERIES_PREFIX,
            ("Example Saga", "3"),
            True,
        ),
    ),
    ids=("paren_name", "paren_book_number", "paren_bare_number", "inverted"),
)
def test_a_series_production_says_whether_the_number_went_with_the_name(
    title: str,
    family: WorkTitleTransformationFamily,
    series: tuple[str, str],
    numbered: bool,
) -> None:
    """The case says the number left the title too, when it did (#1300)."""
    basis = recording_match_basis(_band_report(title, family=family, series=series))

    assert basis is not None
    assert (f"band_{family.value}", "Example Saga", numbered) == (
        basis["title_match"],
        basis["series_name"],
        basis["series_numbered"],
    )


def test_a_file_inside_the_band_only_by_whole_minutes_says_so() -> None:
    # 58330 s is 130 s past the stated 970 minutes, but 71 s past 970:59.
    basis = recording_match_basis(_band_report(local_seconds="58330.000"))

    assert basis is not None
    assert (58330, 58200, True) == (
        basis["file_seconds"],
        basis["provider_seconds"],
        basis["whole_minutes"],
    )


def test_an_exact_title_states_its_runtime_and_no_title_rule() -> None:
    basis = recording_match_basis(admitted_audiobook_report())

    assert basis is not None
    assert (58244, 58200, False, None, None, False, False) == (
        basis["file_seconds"],
        basis["provider_seconds"],
        basis["whole_minutes"],
        basis["title_match"],
        basis["series_name"],
        basis["series_numbered"],
        basis["series_kept"],
    )


def test_an_alternative_route_names_the_recording_its_note_names() -> None:
    report = _companion_report()
    admission = recording_admission_basis(report)
    basis = recording_match_basis(report)

    assert admission is not None and basis is not None
    assert (admission["provider"], admission["candidate"]) == (
        basis["provider"],
        basis["candidate"],
    )
    assert basis["title_match"] is None and basis["series_name"] is None


def test_of_two_admitted_products_the_band_one_is_named_with_its_own_runtime() -> None:
    """The product a production admitted is named, though another comes first."""
    report = _band_report(exact_beside=True)
    # Both sources admitted their product, and the exact one is first.
    assert [value.provider for value in report.providers] == ["atlas", "catalogue"]
    assert all(value.candidates for value in report.providers)

    basis = recording_match_basis(report)

    assert basis is not None
    assert (
        "catalogue",
        "audible-product-B0SYNE7P1K",
        "audible_catalog",
        58200,
        "band_parenthesized_series_name",
        "Example Saga",
    ) == (
        basis["provider"],
        basis["candidate"],
        basis["authority"],
        basis["provider_seconds"],
        basis["title_match"],
        basis["series_name"],
    )


def _lane(production: str | None, identity: str = "product-1") -> Any:
    return SimpleNamespace(
        kind=ProviderQueryKind.WORK,
        transformation_lineage=(
            None if production is None else SimpleNamespace(production=production)
        ),
        candidates=(
            SimpleNamespace(
                edition_identity=identity, admission_basis=TARGET_ADMISSION_BASIS
            ),
        ),
    )


@pytest.mark.parametrize(
    ("lanes", "expected"),
    (
        ((None, "band_parenthesized_series_name"), None),
        (("band_parenthesized_series_name", "band_initials_fold"), None),
        (
            ("band_parenthesized_series_name", "band_parenthesized_series_name"),
            "band_parenthesized_series_name",
        ),
        (("band_initials_fold",), "band_initials_fold"),
    ),
    ids=("exact_outranks", "conflicting", "agreeing", "one_lane"),
)
def test_one_product_in_several_work_lanes_names_one_production_or_none(
    lanes: tuple[str | None, ...], expected: str | None
) -> None:
    """An exact lane outranks a band lane, and differing productions name none.

    A discovery plan holds one asserted WORK lane and at most one alternative,
    whose products carry the alternative's basis, so no valid report puts one
    product on the target's identity in two lanes; the rule is held here.
    """
    observation = SimpleNamespace(
        lanes=(*(_lane(value) for value in lanes), _lane(None, "another-product")),
        query_kind=ProviderQueryKind.WORK,
    )
    candidate = SimpleNamespace(identity="product-1")

    assert expected == _title_production(
        cast(Any, None), cast(Any, observation), cast(Any, candidate)
    )


def test_an_ebook_or_a_work_scope_audiobook_states_no_match_basis() -> None:
    ebook = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-2", default_target_fields(_DECORATED)
        ),
        file=FileFacts(0, "a" * 64, "b" * 64, "epub"),
        local_claims=_claims(_DECORATED, "58244.201")[:1],
        local_reasons=("embedded_tag_title",),
        providers=(),
    )
    assert recording_match_basis(ebook) is None

    from mechanical_librarian.domain.proposal_set import audiobook_review_scope

    # Hardcover admitted the book, with a local running time and no recording.
    work = hardcover_work_report()
    assert audiobook_review_scope(work) == "work"
    assert recording_match_basis(work) is None


def test_a_chapter_basis_recording_states_no_runtime_agreement() -> None:
    report = chapter_runtime_report()

    assert recording_identity_basis(report) is not None
    assert recording_match_basis(report) is None


def test_a_report_without_one_local_runtime_states_nothing() -> None:
    assert (
        recording_match_basis(admitted_audiobook_report(audio_local_claims(None)))
        is None
    )
    with pytest.raises(CorroborationValueError):
        recording_match_basis(object())  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("family", "title", "expected"),
    (
        (
            WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,
            "Plain Work (Example Saga, Book 3)",
            ("Example Saga", "3"),
        ),
        (
            WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,
            "Plain Work (Example Saga)",
            ("Example Saga", None),
        ),
        (
            WorkTitleTransformationFamily.ORDER_INVERTED_SERIES_PREFIX,
            "Example Saga Book 2 - Plain Work",
            ("Example Saga", "2"),
        ),
        (
            WorkTitleTransformationFamily.ORDER_INVERTED_SERIES_PREFIX,
            "Plain Work",
            None,
        ),
    ),
    ids=("paren_position", "paren_name", "inverted", "no_decoration"),
)
def test_the_stripped_series_is_the_one_band_corroboration_reads(
    family: WorkTitleTransformationFamily,
    title: str,
    expected: tuple[str, str | None] | None,
) -> None:
    stripped = band_stripped_series(family, title)
    assert expected == (
        None
        if stripped is None
        else (stripped[0], None if stripped[1] is None else str(stripped[1]))
    )
