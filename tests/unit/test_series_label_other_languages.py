"""A title replacement that deletes a series label asks in every language,
not only when the label is written in English (#2557). The guard only asks,
so it widens no match and writes nothing."""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.proposal_set import title_strip_series_label
from tests.support.audiobook_reports import synthetic_audiobook_bibliographic_report
from tests.support.recording_review_reports import _recording_outcomes, _routing


@pytest.mark.parametrize(
    "current,source",
    (
        pytest.param("Saltmarsh (Marsh Saga, Book 3)", "Saltmarsh", id="english"),
        pytest.param("Salzwiese (Marschsaga, Band 3)", "Salzwiese", id="german"),
        pytest.param("Le marais (Saga du sel, Tome 3)", "Le marais", id="french"),
        pytest.param("塩の沼 (沼の物語 第3巻)", "塩の沼", id="japanese"),
        pytest.param("Болото (Сага соли, Книга 3)", "Болото", id="russian"),
        pytest.param("Bagno (Saga soli, Tom 3)", "Bagno", id="polish"),
        pytest.param(
            "El pantano (Saga de la sal, Libro 3)", "El pantano", id="spanish"
        ),
    ),
)
def test_an_audiobook_title_that_loses_a_series_label_asks(
    current: str, source: str
) -> None:
    report = synthetic_audiobook_bibliographic_report(
        title=current, source_title=source, source_subtitle=None, target_series=None
    )
    title = _recording_outcomes(report, ("title_layout",))["title"]

    assert _routing(title) == ("automatic", "abstention", "title_and_subtitle")


@pytest.mark.parametrize(
    "current,desired,removed",
    (
        ("Salzwiese - Marschsaga Band 3", "Salzwiese", "Marschsaga Band 3"),
        ("A láp (Sósaga 3. kötet)", "A láp", "Sósaga 3. kötet"),
        ("Bažina (Sága soli, díl 3)", "Bažina", "Sága soli, díl 3"),
        ("늪 (소금 이야기 제3권)", "늪", "소금 이야기 제3권"),
        ("盐沼 (盐之传说 第三卷)", "盐沼", "盐之传说 第三卷"),
        ("Ο βάλτος (Τόμος 3)", "Ο βάλτος", "Τόμος 3"),
        ("المستنقع (الجزء 3)", "المستنقع", "الجزء 3"),
        ("Het moeras (Zoutsaga, deel 3)", "Het moeras", "Zoutsaga, deel 3"),
        ("Le marais (Tome IV)", "Le marais", "Tome IV"),
    ),
)
def test_other_languages_name_the_series_label_a_replacement_deletes(
    current: str, desired: str, removed: str
) -> None:
    assert title_strip_series_label(current, desired, ()) == removed


@pytest.mark.parametrize(
    "current,desired",
    (
        ("Salzwiese (Hörspiel)", "Salzwiese"),
        ("Le marais (Édition illustrée)", "Le marais"),
        ("Salzwiese (Bandit)", "Salzwiese"),
        ("Le marais (Tombeau)", "Le marais"),
        ("Salzwiese", "Salzwiese"),
        ("Case Pending - A Novel by Christopher Dell", "Case Pending"),
        ("Steve Irwin's Legacy: Bindi", "Steve Irwin's Legacy"),
        ("Saltmarsh (Tomic)", "Saltmarsh"),
    ),
)
def test_text_that_is_no_series_position_names_nothing(
    current: str, desired: str
) -> None:
    assert title_strip_series_label(current, desired, ()) is None
