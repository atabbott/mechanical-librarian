"""Why a review case's recording was accepted (#1300).

A recording a stated runtime admitted carries its admission basis in what the
report already keeps: the product's running time beside the file's, the tight
band they agree within, and the work-identity production that matched. These
cases prove the read model states it, and only where it is true. Every title,
name and identifier here is synthetic.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.application.metadata_report import (
    MetadataLookup,
    qualify_provider_observation,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    RUNTIME_BAND_TIGHT_SECONDS,
    CorroborationValueError,
    recording_admission_basis,
    recording_identity_basis,
    recording_match_basis,
)
from mechanical_librarian.domain.metadata_report import (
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
) -> MetadataReport:
    """One recording the band-first title production admitted (ADR-0067)."""
    claims = _claims(title, local_seconds)
    audio = single_track_audio_facts("b" * 64)
    rung = next(
        query
        for query in work_query_ladder(title, (_AUTHOR,), audiobook=True)
        if query.transformations == (family,)
    )
    observation = qualify_provider_observation(
        ProviderObservation(
            "catalogue",
            ProviderStatus.CANDIDATES,
            (),
            (audiobook_candidate(claims, title="Plain Work", series=series),),
            ProviderQueryKind.WORK,
            "audible_catalog",
            dispatch_lineage=WorkDispatchLineage.from_query(rung),
        ),
        MetadataLookup(ProviderQueryKind.WORK, claims, title, (_AUTHOR,), audio=audio),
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
            providers=(observation,),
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


def test_an_inverted_series_prefix_names_the_series_it_set_aside() -> None:
    basis = recording_match_basis(
        _band_report(
            _INVERTED,
            family=WorkTitleTransformationFamily.ORDER_INVERTED_SERIES_PREFIX,
            series=("Example Saga", "3"),
        )
    )

    assert basis is not None
    assert "band_order_inverted_series_prefix" == basis["title_match"]
    assert "Example Saga" == basis["series_name"]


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
    assert (58244, 58200, False, None, None, False) == (
        basis["file_seconds"],
        basis["provider_seconds"],
        basis["whole_minutes"],
        basis["title_match"],
        basis["series_name"],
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
