"""The fold a stored value and a typed search share (#2556, #2794)."""

from __future__ import annotations

import sys
import unicodedata
from typing import Literal

import pytest

from mechanical_librarian.domain.search_fold import search_fold


@pytest.mark.parametrize(
    ("stored", "typed"),
    [
        pytest.param("Die Räuber", "die räuber", id="german"),
        pytest.param("ガラスの塔", "ガラスの塔", id="japanese"),
        pytest.param("돌의 탑", "돌의 탑", id="korean"),
        pytest.param("Мой край", "мой край", id="russian"),
        pytest.param("Żółw", "żółw", id="polish"),
        pytest.param("İstanbul", "istanbul", id="turkish_dotted"),
        pytest.param("Kızıl", "KIZIL", id="turkish_dotless"),
    ],
)
@pytest.mark.parametrize("stored_form", ["NFC", "NFD"])
@pytest.mark.parametrize("typed_form", ["NFC", "NFD"])
def test_either_unicode_form_folds_alike(
    stored: str,
    typed: str,
    stored_form: Literal["NFC", "NFD"],
    typed_form: Literal["NFC", "NFD"],
) -> None:
    assert search_fold(unicodedata.normalize(stored_form, stored)) == search_fold(
        unicodedata.normalize(typed_form, typed)
    )


@pytest.mark.parametrize(
    ("stored", "typed"),
    [
        pytest.param("Die Räuber", "die rauber", id="german"),
        pytest.param("Das Schloß", "schloss", id="german_sharp_s"),
        pytest.param("L'Été", "l'ete", id="french"),
        pytest.param("Œuvres", "oeuvres", id="ligature"),
        pytest.param("Łódź", "lodz", id="polish"),
        pytest.param("Smørrebrød", "smorrebrod", id="danish"),
        pytest.param("Kızıl Şehir", "kizil sehir", id="turkish"),
        pytest.param("Tháp đá", "thap da", id="vietnamese"),
        pytest.param("Полёт", "полет", id="russian"),
        pytest.param("Σίσυφος", "σισυφος", id="greek"),
        pytest.param("كَلِيلَة", "كليلة", id="arabic_vowel_marks"),
        pytest.param("שִׁיר", "שיר", id="hebrew_points"),
    ],
)
def test_an_accent_left_out_is_still_found(stored: str, typed: str) -> None:
    assert search_fold(typed) in search_fold(stored)


@pytest.mark.parametrize(
    ("stored", "typed"),
    [
        pytest.param("ガラス", "カラス", id="japanese_voicing"),
        pytest.param("की", "क", id="devanagari_vowel"),
        pytest.param("돌", "도", id="korean_syllable"),
        pytest.param("أمل", "امل", id="arabic_hamza"),
        pytest.param("Räuber", "Raeuber", id="spelled_out_umlaut"),
    ],
)
def test_a_mark_that_makes_another_letter_still_counts(stored: str, typed: str) -> None:
    assert search_fold(stored) != search_fold(typed)


def test_titles_sort_with_their_base_letter() -> None:
    ordered = ["Adler", "Ährenfeld", "apfel", "Çınar", "Dach", "Étoile", "Łuk"]
    ordered += ["Mond", "Ofen", "Öl", "Świt", "Tal", "Über den Turm", "Zebra"]
    assert sorted(reversed(ordered), key=search_fold) == ordered


def test_folding_twice_changes_nothing_for_any_character() -> None:
    """The web boundary and the store both fold a typed Activity search."""
    changed = [
        hex(point)
        for point in range(sys.maxunicode + 1)
        if not 0xD800 <= point <= 0xDFFF
        for once in (search_fold(chr(point)),)
        if search_fold(once) != once
    ]
    assert changed == []
    # A dot stated twice folds away whole.
    assert search_fold("i\u0307\u0307") == "i"
