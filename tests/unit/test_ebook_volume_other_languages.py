"""An ebook's bracketed volume is another work than the bare title in every
language, as "(Volume 2)" is in English (#2562). The check only refuses."""

from __future__ import annotations

import pytest

from tests.unit.test_work_identity import _band_replay


@pytest.mark.parametrize(
    "local_title,provider_title",
    (
        pytest.param("Tower Saga (Volume 2)", "Tower Saga", id="english"),
        pytest.param("Turmsaga (Band 2)", "Turmsaga", id="german"),
        pytest.param("Faust (Teil 2)", "Faust", id="german_part"),
        pytest.param("Les Misérables (Tome 2)", "Les Misérables", id="french"),
        pytest.param("Chłopi (Tom 2)", "Chłopi", id="polish"),
        pytest.param("Башня (Том 2)", "Башня", id="russian"),
        pytest.param("塔の物語 (第2巻)", "塔の物語", id="japanese"),
        pytest.param("탑 (제2권)", "탑", id="korean"),
        pytest.param("塔 (第二卷)", "塔", id="chinese"),
        pytest.param("La torre (Libro 2)", "La torre", id="spanish"),
        pytest.param("De toren (Deel 2)", "De toren", id="dutch"),
        pytest.param("Turmsaga (Bd. 2)", "Turmsaga", id="german_abbreviated"),
        pytest.param("Башня (Кн. 2)", "Башня", id="russian_abbreviated"),
        pytest.param("A torony (2. kötet)", "A torony", id="hungarian_number_first"),
        pytest.param("Turmsaga (Band, #2)", "Turmsaga", id="german_word_as_name"),
        pytest.param("Le donjon (Tome, 2)", "Le donjon", id="french_word_as_name"),
    ),
)
def test_a_bracketed_volume_is_not_the_bare_title(
    local_title: str, provider_title: str
) -> None:
    assert _band_replay(local_title, provider_title, series=(), audiobook=False) is None


@pytest.mark.parametrize(
    "local_title,provider_title",
    (
        pytest.param("Plain Work (Example Saga)", "Plain Work", id="english"),
        pytest.param("Turm (Turmsaga)", "Turm", id="german_series_name"),
        pytest.param("Turm (Turmsaga, #2)", "Turm", id="german_series_position"),
        pytest.param("Le donjon (Tom et Lou)", "Le donjon", id="name_word_alone"),
        pytest.param("Kitchen (Mom and Deli)", "Kitchen", id="word_inside_a_name"),
    ),
)
def test_a_bracketed_series_name_still_admits_the_bare_title(
    local_title: str, provider_title: str
) -> None:
    assert (
        _band_replay(local_title, provider_title, series=(), audiobook=False)
        == "band_parenthesized_series_name"
    )
