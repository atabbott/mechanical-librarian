"""An ISBN-linked source never leaves a volume with only its series' name (#2768)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain import dropped_volume
from mechanical_librarian.domain.dropped_volume import leaves_only_the_series
from mechanical_librarian.domain.metadata_report import TargetSeries
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.evidence_led_titles import isbn_title_report, publish_title_case


@pytest.mark.parametrize(
    "current",
    (
        "Stone Saga, Book 2",
        "The Stone Saga 2",
        "Stone Saga (2)",
        "Stone Saga #2.5",
        "Stone Saga: Part Two",
        "Stone Saga II",
        "Stone Saga, Band 2",
        "Stone Saga, Tome II",
        "Stone Saga, 2. kötet",
        "Stone Saga. Том 2",
        "Stone Saga I",
        "Stone Saga Ⅱ",
        "Stone Saga T. 2",
        "Stone Saga v2",
        "Stone Saga, Bk. 2",
        "Stone Saga, Book Twelve",
        "Stone Saga, Book 2 of 3",
        "Stone Saga (Teil 2 von 3)",
        "Stone Saga, Nr. 2",
        "Stone Saga, Vol. 1A",
        "Stone Saga «Tome 2»",
        "Stone Saga / Band 2",
        pytest.param("Stone_Saga_2", id="underscores_for_spaces"),
        "Stone-Saga 2",
        "Stöne Saga: 2",
        "Stone Saga, Books 1-3",
        "Stone Saga’Book 2",
    ),
)
def test_a_number_after_the_whole_candidate_is_a_dropped_volume(current: str) -> None:
    assert leaves_only_the_series(current, "Stone Saga", ())
    for series in ("The Stone Saga", "Die Stone-Saga", "Stöne Saga (2)"):
        assert leaves_only_the_series(current, "Stone Saga", (series,))
    # A series of another name says the candidate is the book's own title.
    assert not leaves_only_the_series(current, "Stone Saga", ("Example Cycle",))


@pytest.mark.parametrize(
    "current,candidate",
    (
        ("塔の物語 第2巻", "塔の物語"),
        ("塔の物語2", "塔の物語"),
        ("塔の物語（上）", "塔の物語"),
        ("塔の物語２", "塔の物語"),
        ("塔の物語（２）", "塔の物語"),
        ("塔の物語 第２巻", "塔の物語"),
        ("石塔 第二卷", "石塔"),
        ("돌의 탑 제3권", "돌의 탑"),
        ("البرج: الجزء 2", "البرج"),
        ("البرج: الجزء ٢", "البرج"),
        ("البرج، الجزء 2", "البرج"),
        ("البرج ٢", "البرج"),
        ("石塔、第二卷", "石塔"),
        ("塔の物語〈2〉", "塔の物語"),
        ("המגדל: כרך 2", "המגדל"),
    ),
)
def test_a_dropped_volume_is_read_in_other_scripts(
    current: str, candidate: str
) -> None:
    assert leaves_only_the_series(current, candidate, ())
    assert leaves_only_the_series(current, candidate, (candidate,))


@pytest.mark.parametrize(
    "current,candidate,series",
    (
        ("Stone Saga Series, Book 2", "Stone Saga Series", "Stone Saga"),
        ("The Stone Saga Trilogy, Book 2", "The Stone Saga Trilogy", "Stone Saga"),
        ("Stone Saga 1: Stone Saga", "Stone Saga", "Stone Saga"),
        ("Stone Saga Series 1 (Stone Saga Series)", "Stone Saga Series", "Example"),
        ("Stone & Saga 2", "Stone and Saga", "Stone & Saga"),
        ("Vitamin A 2", "Vitamin A", "Vitamin A"),
        ("Stone’s Saga 2", "Stone's Saga", "Stones Saga"),
    ),
)
def test_a_series_is_known_by_its_loosely_read_name(
    current: str, candidate: str, series: str
) -> None:
    assert leaves_only_the_series(current, candidate, (series,))


@pytest.mark.parametrize("current", ("_", "ﷺ" * 30, "½" * 200, "2", "Stone Saga"))
def test_an_odd_title_drops_no_volume(current: str) -> None:
    for candidate in ("Stone Saga", "_", "The"):
        assert not leaves_only_the_series(current, candidate, ("Stone Saga",))


def test_a_long_title_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    read = dropped_volume._letters

    def counted(character: str) -> str:
        nonlocal calls
        calls += 1
        return read(character)

    monkeypatch.setattr(dropped_volume, "_letters", counted)
    for tail in (" a" * 250, " (" + "a " * 248 + ")", " Stone Saga" * 45):
        leaves_only_the_series("Stone Saga" + tail, "Stone Saga", ("Stone Saga",))
    assert calls < 12_000


def test_a_series_name_without_spaces_is_found_inside_a_longer_one() -> None:
    assert leaves_only_the_series("塔の物語2", "塔の物語", ("塔の物語シリーズ",))
    assert leaves_only_the_series("塔の物語シリーズ2", "塔の物語", ())
    assert not leaves_only_the_series("塔の物語嵐2", "塔の物語", ())


@pytest.mark.parametrize(
    "current",
    (
        "Stone Saga #2 (Stone Saga #2)",
        "Stone Saga, Book 2 (Stone Saga)",
        "Stone Saga, Book 2 of the Stone Saga",
        "Stone Saga 2 (Stone Saga Series)",
        "Stone Saga (Stone Saga, Book 2)",
        "Stone Saga 02 - Stone Saga",
        "Book 2 of the Stone Saga",
        "Stone Saga Series, Book 2",
        "Stone Saga Trilogy 2",
        "Stone Saga-Reihe, Band 2",
        "Stone Saga Trilogía, Libro 2",
        "Stone Saga Serisi 2. Kitap",
        "Stone Saga-sorozat 2. kötet",
        "Stone Saga-reeks, deel 2",
        "Stone Saga -sarja, osa 2",
        "Stone Saga. Цикл, книга 2",
        "Stone Saga (трилогия), книга 2",
        "Stone Saga σειρά, βιβλίο 2",
        "Stone Saga, trylogia, tom 2",
        "Stone Saga Üçlemesi, Cilt 2",
        "Stone Saga السلسلة الكتاب 2",
        "02 - Stone Saga Series",
        "Stone Saga 2: Stone Saga and the Tower",
    ),
)
def test_a_title_that_names_its_series_itself_keeps_its_number(current: str) -> None:
    for series in ((), ("Stone Saga",), ("Example Cycle",)):
        assert leaves_only_the_series(current, "Stone Saga", series)


@pytest.mark.parametrize(
    "current",
    ("02 - Stone Saga", "2. Stone Saga", "Book 2 - Stone Saga", "(2) Stone_Saga"),
)
def test_a_number_before_the_name_of_a_series_is_a_dropped_volume(current: str) -> None:
    assert leaves_only_the_series(current, "Stone Saga", ("The Stone Saga",))
    # Nothing says "Stone Saga" is a series, so it may be the book's own title.
    assert not leaves_only_the_series(current, "Stone Saga", ())
    assert not leaves_only_the_series(current, "Stone Saga", ("Example Cycle",))


@pytest.mark.parametrize(
    "current,candidate,series",
    (
        pytest.param("Stormfall (Stone Saga, Book 2)", "Stormfall", (), id="label"),
        pytest.param("Stone Saga 02 - Stormfall", "Stormfall", (), id="prefix"),
        pytest.param("2. Stormfall", "Stormfall", (), id="leading_number"),
        pytest.param(
            "Stormfall (Stone Saga Series, Book 2)", "Stormfall", (), id="series_word"
        ),
        pytest.param(
            "Stormfall: 2 (Stone Saga)", "Stormfall", ("Stone Saga",), id="number_first"
        ),
        pytest.param(
            "Stormfall: Book 1 of the Stormfall Saga",
            "Stormfall",
            ("Stormfall",),
            id="series_named_for_its_first_book",
        ),
        pytest.param(
            "Stormfall: 1 (Stormfall Chronicles)",
            "Stormfall",
            ("Stormfall Chronicles",),
            id="bracketed_series_named_for_its_first_book",
        ),
        pytest.param(
            "Stormfall (Stormfall, Book 1)",
            "Stormfall",
            ("Stormfall",),
            id="first_book_with_its_series_in_brackets",
        ),
        pytest.param("Stone Saga: Book Ivory", "Stone Saga", (), id="word_after_book"),
        pytest.param("Stone Saga, Book 2", "Stone Saga, Book 2", (), id="same"),
        pytest.param("Stone Saga, Book 2", "Stone Saga, Volume 2", (), id="kept"),
        pytest.param("Stone Saga: A Novel", "Stone Saga", (), id="no_number"),
        pytest.param("Stone Saga 2049", "Stone Saga", (), id="year"),
        pytest.param("Fallbuch 3", "Fall", (), id="inside_a_word"),
        pytest.param("Area 51", "Area 5", (), id="inside_a_number"),
    ),
)
def test_other_changes_drop_no_volume(
    current: str, candidate: str, series: tuple[str, ...]
) -> None:
    assert not leaves_only_the_series(current, candidate, series)


def test_a_volume_with_its_own_name_is_not_reduced_to_its_series() -> None:
    current = "Stone Saga, Book 2: Stormfall"

    assert leaves_only_the_series(current, "Stone Saga", ("Stone Saga",))
    # The book's own name may hold the series' name, whole or inside a word.
    for own in ("Earthfall", "Earth-Born", "The Earth Returns", "In Earth"):
        assert leaves_only_the_series(f"Earth, Book 2: {own}", "Earth", ("Earth",))
    assert leaves_only_the_series("탑 제3권 탑돌이", "탑", ("탑",))
    # Nothing says "Stone Saga" is a series, so the rest may be a subtitle.
    assert not leaves_only_the_series(current, "Stone Saga", ())


@pytest.mark.parametrize(
    "current,titles,series,reason",
    (
        pytest.param(
            "Stone Saga, Book 2",
            ("Stone Saga",),
            None,
            "isbn_title_material_conflict",
            id="one_source",
        ),
        pytest.param(
            "Stone Saga, Book 2",
            ("Stone Saga", "Stone Saga"),
            None,
            "isbn_title_material_conflict",
            id="two_sources",
        ),
        pytest.param(
            "Stone Saga, Book 2: Stormfall",
            ("Stone Saga",),
            "Stone Saga",
            "isbn_title_material_conflict",
            id="library_names_the_series",
        ),
        pytest.param(
            "塔の物語２",
            ("塔の物語",),
            None,
            "isbn_title_material_conflict",
            id="full_width_number",
        ),
        pytest.param(
            "Turmsaga, Band 2",
            ("Turmsaga",),
            "Die Turmsaga",
            "isbn_title_material_conflict",
            id="series_named_with_its_article",
        ),
        pytest.param(
            "Earth, Book 2: Earthfall",
            ("Earth",),
            "Earth",
            "isbn_title_material_conflict",
            id="series_name_inside_a_longer_word",
        ),
        pytest.param(
            "Stone Saga, Book 2 (Stone Saga)",
            ("Stone Saga",),
            "Stone Saga",
            "isbn_title_material_conflict",
            id="label_repeats_the_series",
        ),
        pytest.param(
            "Stone_Saga_2",
            ("Stone Saga",),
            "Stone Saga",
            "isbn_title_material_conflict",
            id="underscores",
        ),
        pytest.param(
            "02 - Stone Saga",
            ("Stone Saga",),
            "Stone Saga",
            "isbn_title_material_conflict",
            id="number_before_the_series",
        ),
        pytest.param(
            "Stone Sa\u200cga, Bo\u200fok 2",
            ("Stone Saga",),
            None,
            "isbn_title_material_conflict",
            id="spelling_marks_in_the_current_title",
        ),
        pytest.param(
            "Turmsaga, Band 2",
            ("Turm\u00adsaga",),
            "Turmsa\u200cga",
            "isbn_title_material_conflict",
            id="spelling_marks_in_the_source_and_the_series",
        ),
        pytest.param(
            "سنگ\u200cنامه ۲",
            ("سنگ نامه",),
            "سنگ نامه",
            "isbn_title_material_conflict",
            id="a_space_for_a_joiner",
        ),
        pytest.param(
            "Stormfall (2)",
            ("Stormfall",),
            "Stone Saga",
            "unique_supported_candidate",
            id="own_title_in_a_named_series",
        ),
        pytest.param(
            "Stone Saga 02 - Stormfall",
            ("Stormfall",),
            None,
            "unique_supported_candidate",
            id="own_title_after_a_label",
        ),
    ),
)
def test_a_dropped_volume_is_left_to_the_owner(
    tmp_path: Path,
    current: str,
    titles: tuple[str, ...],
    series: str | None,
    reason: str,
) -> None:
    report = isbn_title_report(
        current=current,
        titles=titles,
        target_series=() if series is None else (TargetSeries(series, "2"),),
    )
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        _, proposal = publish_title_case(repository, report)
        packet = ShadowReviewPacket.create(
            ReviewCase.create(proposal, report), proposal, report
        )
        decision = next(
            value
            for value in decide_shadow_packet(packet).decisions
            if value.destination == "title"
        )
        written = [
            json.loads(row[0])
            for row in repository._connection.execute(
                "SELECT document FROM automatic_decisions WHERE destination='title'"
            )
        ]
    finally:
        repository.close()

    withheld = reason == "isbn_title_material_conflict"
    assert decision.reason_code == reason
    assert decision.recommendation == ("manual" if withheld else "recommend_candidate")
    assert bool(written) is not withheld
