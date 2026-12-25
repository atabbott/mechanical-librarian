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
    ClaimScope,
    ProviderCandidate,
    ProviderEvidence,
    ProviderEvidenceKind,
    recording_variant_conflict,
)
from mechanical_librarian.domain.work_identity import (
    admit_provider_work_identity,
    work_title_has_variant_marker,
)
from tests.support.audiobook_reports import audio_local_claims, audiobook_candidate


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
