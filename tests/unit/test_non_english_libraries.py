"""Books that are not in English: matching, names, opening pages and search.

The books are public domain or invented. Each case states what a reader of
that language would say, for behaviour that already holds.
"""

from __future__ import annotations

import types
import unicodedata
import zipfile
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.review_web import _review_search
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.proposal_set import ProposalSet
from mechanical_librarian.domain.work_identity import (
    WorkDispatchLineage,
    replay_provider_work_identity_admission,
    work_query_ladder,
)
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.epub_opening import _extract
from tests.support.epub_packages import _opening_epub, _opening_package, _xhtml
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.review_cases import _report


def _matches(local: str, provider: str, author: str, provider_author: str) -> bool:
    """Whether any search this ebook sends admits the provider's work."""
    return any(
        replay_provider_work_identity_admission(
            local_title=local,
            local_authors=(author,),
            provider_title=provider,
            provider_authors=(provider_author,),
            provider_work_identity="work-1",
            dispatch_lineage=WorkDispatchLineage.from_query(query),
            audiobook=False,
        ).admitted
        for query in work_query_ladder(local, (author,), audiobook=False)
    )


@pytest.mark.parametrize(
    ("local", "provider", "author", "provider_author"),
    (
        pytest.param(
            "Das Schloß", "Das Schloss", "Franz Kafka", "Franz Kafka", id="german_sz"
        ),
        pytest.param(
            "Der steinerne Turm (Turmsaga, Band 3)",
            "Der steinerne Turm",
            "Ada Beispiel",
            "Ada Beispiel",
            id="german_series_label",
        ),
        pytest.param(
            unicodedata.normalize("NFD", "Die Räuber"),
            "Die Räuber",
            "Friedrich Schiller",
            "Friedrich Schiller",
            id="german_decomposed",
        ),
        pytest.param(
            "Les Miserables",
            "Les Misérables",
            "Victor Hugo",
            "Victor Hugo",
            id="french_accents_missing",
        ),
        pytest.param(
            "L\u2019Assommoir",
            "L'Assommoir",
            "Emile Zola",
            "Émile Zola",
            id="french_apostrophe_and_author_accent",
        ),
        pytest.param(
            "La Tour (Pierre, Tome 3)",
            "La Tour",
            "Ada Exemple",
            "Ada Exemple",
            id="french_series_label",
        ),
        pytest.param(
            "La torre (Edición ilustrada)",
            "La torre",
            "Ada Ejemplo",
            "Ada Ejemplo",
            id="spanish_edition_label",
        ),
        pytest.param(
            "İSTANBUL", "istanbul", "Ada Örnek", "Ada Örnek", id="turkish_dotted_i"
        ),
        pytest.param(
            unicodedata.normalize("NFD", "ガラスの塔"),
            "ガラスの塔",
            "見本太郎",
            "見本太郎",
            id="japanese_decomposed",
        ),
    ),
)
def test_the_same_book_is_matched(
    local: str, provider: str, author: str, provider_author: str
) -> None:
    assert _matches(local, provider, author, provider_author)


@pytest.mark.parametrize(
    ("local", "provider"),
    (
        pytest.param("Turmsaga, Band 1", "Turmsaga, Band 2", id="german_band"),
        pytest.param("Faust Teil 1", "Faust Teil 2", id="german_teil"),
        pytest.param(
            "Les Misérables, Tome I", "Les Misérables, Tome II", id="french_tome"
        ),
        pytest.param("La torre, Volumen 1", "La torre, Volumen 2", id="spanish"),
        pytest.param("Chłopi, Tom 1", "Chłopi, Tom 2", id="polish"),
        pytest.param("Kule, Cilt 1", "Kule, Cilt 2", id="turkish"),
        pytest.param("돌의 탑 1권", "돌의 탑 2권", id="korean"),
        pytest.param("塔の物語 第1巻", "塔の物語 第2巻", id="japanese_number"),
        pytest.param("塔の物語 上", "塔の物語 下", id="japanese_upper_and_lower"),
        pytest.param("ハハ", "パパ", id="japanese_voicing"),
        pytest.param("石之歌 第一卷", "石之歌 第二卷", id="chinese"),
        pytest.param("Башня. Том 1", "Башня. Том 2", id="russian_volume"),
        pytest.param("Мой край", "Мои край", id="russian_short_i"),
        pytest.param("البرج، الجزء 1", "البرج، الجزء 2", id="arabic"),
        pytest.param("המגדל, כרך 1", "המגדל, כרך 2", id="hebrew"),
    ),
)
def test_another_volume_or_word_is_not_matched(local: str, provider: str) -> None:
    author = "Ada Example"
    assert _matches(local, local, author, author)
    assert not _matches(local, provider, author, author)


@pytest.mark.parametrize(
    ("current", "sources", "written"),
    (
        pytest.param(
            "Goethe, Johann Wolfgang von",
            "Johann Wolfgang von Goethe",
            True,
            id="german_particle_turned_round",
        ),
        pytest.param(
            "Pérez Galdós, Benito",
            "Benito Pérez Galdós",
            True,
            id="spanish_two_family_names_turned_round",
        ),
        pytest.param("Чехов, Антон", "Антон Чехов", True, id="russian_turned_round"),
        pytest.param("Örnek, Işıl", "Işıl Örnek", True, id="turkish_turned_round"),
        pytest.param("נגיד, מוסא", "מוסא נגיד", True, id="hebrew_turned_round"),
        pytest.param("Zoë Example", "Zoe Example", False, id="marks_kept"),
        pytest.param("Αλέξης Παπάς", "Αλεξης Παπας", False, id="greek_marks_kept"),
        pytest.param("İpek Örnek", "Ipek Örnek", False, id="turkish_dot_kept"),
        pytest.param("Bolesław Prus", "Boleslaw Prus", False, id="polish_letter_kept"),
        pytest.param(
            "Jørgen Eksempel", "Jorgen Eksempel", False, id="danish_letter_kept"
        ),
    ),
)
def test_agreeing_sources_turn_a_name_round_and_never_strip_its_letters(
    tmp_path: Path, current: str, sources: str, written: bool
) -> None:
    report = isbn_title_report(
        current="Example",
        titles=("Example",) * 3,
        local_authors=(current,),
        provider_authors=(sources,),
        target_authors=(current,),
    )
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        decisions = _automatic_decisions(
            types.SimpleNamespace(repository=repository),
            report,
            "contributor_names",
            "canonical",
            qualified=True,
        )
        (document,) = repository._connection.execute(
            "SELECT document FROM proposal_sets"
        ).fetchone()
    finally:
        repository.close()
    names = {
        alternative.alternative_id: alternative.value.value
        for result in ProposalSet.from_json(document).results
        if result.destination is TargetDestination.AUTHORS
        for alternative in result.alternatives
    }
    chosen = [
        names[decision.candidate_id]
        for decision in decisions
        if decision.destination == "authors" and decision.candidate_id is not None
    ]
    assert chosen == ([(sources,)] if written else [])


@pytest.mark.parametrize(
    ("title", "imprint", "contents", "dedication"),
    (
        pytest.param(
            "Der steinerne Turm", "Impressum", "Inhalt", "Widmung", id="german"
        ),
        pytest.param(
            "La Tour de pierre",
            "Mentions légales",
            "Table des matières",
            "Dédicace",
            id="french",
        ),
        pytest.param(
            "La torre de piedra", "Créditos", "Índice", "Dedicatoria", id="spanish"
        ),
        pytest.param(
            "Kamienna wieża",
            "Strona redakcyjna",
            "Spis treści",
            "Dedykacja",
            id="polish",
        ),
        pytest.param("石の塔", "奥付", "目次", "献辞", id="japanese"),
        pytest.param("石塔", "版权页", "目录", "献词", id="chinese"),
        pytest.param(
            "Каменная башня",
            "Выходные данные",
            "Содержание",
            "Посвящение",
            id="russian",
        ),
        pytest.param("برج الحجر", "حقوق النشر", "المحتويات", "إهداء", id="arabic"),
        pytest.param(
            "מגדל האבן", "זכויות יוצרים", "תוכן העניינים", "הקדשה", id="hebrew"
        ),
    ),
)
def test_only_the_title_page_names_the_title(
    title: str, imprint: str, contents: str, dedication: str
) -> None:
    pages = (
        ("titlepage", title),
        ("copyright-page", imprint),
        ("dedication", dedication),
        ("toc", contents),
    )
    items = tuple(
        (kind, f"{kind}.xhtml", "application/xhtml+xml", "") for kind, _ in pages
    )
    report = _extract(
        _opening_epub(
            package=_opening_package(items=items, spine=tuple(k for k, _ in pages)),
            entries=tuple(
                (
                    f"EPUB/{kind}.xhtml",
                    _xhtml(
                        f'<section epub:type="{kind}"><h1>{heading}</h1>'
                        "<p>1920</p></section>"
                    ),
                    zipfile.ZIP_DEFLATED,
                )
                for kind, heading in pages
            ),
        )
    )
    titles = {
        claim.raw_value for claim in report.claims if claim.field.value == "title"
    }
    assert titles == {title}


@pytest.mark.parametrize(
    ("stored", "typed"),
    (
        pytest.param("Die Räuber", "RÄUBER", id="german_umlaut"),
        pytest.param("Das Schloß", "schloss", id="german_sz"),
        pytest.param("L'Été", "été", id="french"),
        pytest.param("Żółw", "żółw", id="polish"),
        pytest.param("ガラスの塔", "ガラス", id="japanese"),
        pytest.param("돌의 탑", "돌의", id="korean"),
        pytest.param("紅樓夢", "樓夢", id="chinese"),
        pytest.param("ВОЙНА И МИР", "война", id="russian"),
        pytest.param("ΣΊΣΥΦΟΣ", "Σίσυφος", id="greek_final_sigma"),
        pytest.param("كتاب البرج", "البرج", id="arabic"),
        pytest.param("המגדל 3 בחורף", "המגדל 3", id="hebrew_with_digit"),
    ),
)
def test_search_finds_part_of_a_title_in_any_case(
    tmp_path: Path, stored: str, typed: str
) -> None:
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        repository.publish(_report(title=stored), lambda: True)
        found, missed = (
            repository.read_current_library_page(
                _review_search(query), 50, 0, None
            ).rows
            for query in (typed, "Another Work")
        )
    finally:
        repository.close()
    assert (len(found), len(missed)) == (1, 0)
