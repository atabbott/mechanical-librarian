"""The fold a stored value and a typed search share (#2556)."""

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
        pytest.param("Räuber", "Rauber", id="umlaut"),
        pytest.param("ガラス", "カラス", id="voicing_mark"),
        pytest.param("Мой", "Мои", id="breve"),
    ],
)
def test_a_missing_mark_still_tells_two_words_apart(stored: str, typed: str) -> None:
    assert search_fold(stored) != search_fold(typed)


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
