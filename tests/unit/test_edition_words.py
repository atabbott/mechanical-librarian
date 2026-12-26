"""Edition words of other languages refuse what the English ones do (#2784)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.adapters.evidence_extractors.audio_local import (
    _performance_type,
)
from mechanical_librarian.domain.edition_words import (
    closing_edition_cut,
    has_closing_edition_label,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    ProviderCandidate,
    ProviderEvidence,
    ProviderEvidenceKind,
    canonical_provider_evidence,
    recording_variant_conflict,
)
from mechanical_librarian.domain.work_identity import (
    admit_provider_work_identity,
    work_title_has_variant_marker,
)
from tests.support.audiobook_providers import audio_claim
from tests.support.audiobook_reports import audio_local_claims, audiobook_candidate
from tests.support.decision_books import Book, Connection, Record, decide


def _recording(statement: str) -> ProviderCandidate:
    candidate = audiobook_candidate(audio_local_claims())
    evidence = ProviderEvidence(
        ProviderEvidenceKind.EDITION_STATEMENT, statement, ClaimScope.EDITION
    )
    return replace(
        candidate,
        evidence=tuple(
            sorted(
                (*candidate.evidence, evidence),
                key=lambda value: (value.scope.value, value.kind.value, value.value),
            )
        ),
    )


@pytest.mark.parametrize(
    "title,kind",
    (
        ("Der Turm (Gekürzte Lesung)", "abridged"),
        ("Der Turm [GEKÜRZT]", "abridged"),
        ("Der Turm, gekürzte Ausgabe", "abridged"),
        ("La Tour (Version abrégée)", "abridged"),
        ("La Tour - version abre\u0301ge\u0301e", "abridged"),
        ("La Torre (Versión abreviada)", "abridged"),
        ("石の塔（抄訳）", "abridged"),
        ("Башня (сокращённая версия)", "abridged"),
        ("Der Turm (Gekürz\u00adte Lesung)", "abridged"),
        ("Der Turm (Gekürzte Lesung)\u200f", "abridged"),
        ("Der Turm (Ungekürzt)", "unabridged"),
        ("La Tour (Version intégrale)", "unabridged"),
        ("Gekürzte Lesung", None),
        ("Das Hörspiel vom Turm", None),
        ("Der Turm (Hörspiel) Teil 2", None),
        ("Mein gekürztes Leben", None),
        ("The Tower (Abridged)", None),
    ),
)
def test_only_a_closing_label_states_the_edition(title: str, kind: str | None) -> None:
    assert closing_edition_cut(title) == kind
    assert kind is None or has_closing_edition_label(title)


@pytest.mark.parametrize(
    "title,statement,reason",
    (
        ("Der Turm (Gekürzte Lesung)", "unabridged", "recording_variant_conflict"),
        ("Der Turm (Gekürzte Lesung)", "abridged", None),
        ("Der Turm (Gekürzte Lesung)", "Gekürzt", None),
        ("Der Turm (Ungekürzt)", "abridged", "recording_variant_conflict"),
        ("Der Turm (Ungekürzt)", "unabridged", None),
        ("The Tower (Abridged)", "Ungekürzte Lesung", "recording_variant_conflict"),
        # Audible's German catalogue lists a radio play as unabridged.
        ("Der Turm (Hörspiel)", "unabridged", None),
        ("Der Turm (Hörspiel)", "Hörspiel", None),
        ("Der Turm (Ungekürzt)", "Hörspiel", "recording_dramatization_conflict"),
        ("De Toren (Onverkort)", "Hoorspel", "recording_dramatization_conflict"),
        ("Der Turm (Gekürzte Lesung)", "Hoorspel", "recording_dramatization_conflict"),
        ("Der Turm", "Gekürzte Lesung", None),
    ),
)
def test_a_label_refuses_a_recording_cut_another_way(
    title: str, statement: str, reason: str | None
) -> None:
    assert recording_variant_conflict(_recording(statement), (), title) == reason


def _listed(cut: str) -> ProviderCandidate:
    """A recording whose Audible listing states only its cut."""
    candidate = audiobook_candidate(audio_local_claims())
    return replace(
        candidate,
        evidence=canonical_provider_evidence(
            [
                *candidate.evidence,
                ProviderEvidence(
                    ProviderEvidenceKind.RECORDING_CUT, cut, ClaimScope.EDITION
                ),
            ]
        ),
    )


@pytest.mark.parametrize(
    "title,cut,refused",
    (
        ("The Tower (Abridged)", "unabridged", True),
        ("The Tower (Abridged)", "abridged", False),
        ("The Tower (Unabridged)", "abridged", True),
        ("The Tower (Unabridged)", "unabridged", False),
        ("Der Turm (Gekürzte Lesung)", "unabridged", True),
        ("Der Turm (Ungekürzt)", "abridged", True),
        ("The Tower", "abridged", False),
        # Audible lists a dramatised recording as unabridged (#2787).
        ("The Tower (Full Cast)", "unabridged", False),
        ("Der Turm (Hörspiel)", "unabridged", False),
    ),
)
def test_a_listed_cut_is_compared_with_the_titles_own_label_only(
    title: str, cut: str, refused: bool
) -> None:
    assert recording_variant_conflict(_listed(cut), (), title) == (
        "recording_variant_conflict" if refused else None
    )


def test_a_listed_cut_never_contradicts_a_dramatised_file() -> None:
    dramatised = audio_claim(ClaimKind.PERFORMANCE_TYPE, "dramatized", 9)
    assert (
        recording_variant_conflict(_listed("unabridged"), (dramatised,), "The Tower")
        is None
    )


def _decided(title: str, cut: str) -> dict[str, object]:
    record = Record(
        1,
        "Twenty-One Lanterns",
        authors=("Ada Example",),
        narrators=("Ben Reader",),
        publisher="Example Audio",
        asin="B000000001",
        minutes=600,
        cut=cut,
    )
    return decide(
        Book(
            "audiobook",
            (("title", title), ("authors", ("Ada Example",))),
            (
                ("title", title, None),
                ("creator", "Ada Example", "author"),
                ("duration", "36000.000", None),
                ("asin", "B000000001", None),
            ),
            (Connection("audible_catalog", "audible_catalog", (record,)),),
        )
    ).written()


@pytest.mark.parametrize(
    "title,cut,written",
    (
        ("Twenty-One Lanterns (Abridged)", "unabridged", False),
        ("Twenty-One Lanterns (Gekürzte Lesung)", "unabridged", False),
        ("Twenty-One Lanterns (Unabridged)", "abridged", False),
        ("Twenty-One Lanterns (Abridged)", "abridged", True),
        ("Twenty-One Lanterns", "abridged", True),
        ("Twenty-One Lanterns (Full Cast)", "unabridged", True),
        ("Twenty-One Lanterns (Hörspiel)", "unabridged", True),
    ),
)
def test_automatic_writes_nothing_from_an_audible_recording_cut_another_way(
    title: str, cut: str, written: bool
) -> None:
    values = _decided(title, cut)
    assert (values.get("publisher") == "Example Audio") is written
    assert written or not values


def test_only_an_abridged_label_marks_a_title_variant() -> None:
    assert work_title_has_variant_marker("Der Turm (Gekürzte Lesung)")
    assert not work_title_has_variant_marker("Der Turm (Ungekürzte Lesung)")
    assert not work_title_has_variant_marker("Der Turm (Hörspiel)")


@pytest.mark.parametrize(
    "title", ("Der Turm (Hörspiel)", "Der Turm: Hörspiel", "De Toren (Hoorspel)")
)
def test_a_radio_play_is_a_label_but_no_cut(title: str) -> None:
    assert has_closing_edition_label(title)
    assert closing_edition_cut(title) is None


def _admitted(local: str, provider: str) -> bool:
    return admit_provider_work_identity(
        local_title=local,
        local_authors=("Ada Example",),
        provider_title=provider,
        provider_authors=("Ada Example",),
        provider_work_identity="work-1",
        audiobook=True,
    ).admitted


def test_a_label_is_never_ignored_to_match_a_title() -> None:
    assert _admitted("Der Turm (Unabridged)", "Der Turm")
    assert not _admitted("Der Turm (Ungekürzt)", "Der Turm")
    assert not _admitted("Der Turm (Gekürzt)", "Der Turm")
    assert _admitted("Der Turm (Ungekürzt)", "Der Turm (ungekürzt)")


def test_a_files_performance_tag_is_read_in_other_languages() -> None:
    assert _performance_type("performancetype", "Gekürzte Lesung") == (
        "Gekürzte Lesung",
        "abridged",
    )
    assert _performance_type("performancetype", "Hörspiel") is None
    assert _performance_type("performancetype", "Taschenbuch") is None
