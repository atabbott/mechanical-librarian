"""Titles and names a source spells another way in the same script (#2790)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from mechanical_librarian.domain.field_value_comparison import with_library_spelling
from mechanical_librarian.domain.metadata_report import (
    ProviderWorkIdentitySetAdmission,
    TargetDestination,
    provider_candidate_set_exact_work_identity_admission,
)
from mechanical_librarian.domain.proposal_set import (
    mark_stripped_letters,
    mark_stripped_member,
    mark_stripped_title,
)
from mechanical_librarian.domain.work_identity import (
    WorkIdentityAdmission,
    admit_provider_work_identity,
)
from tests.support.audiobook_reports import audiobook_candidate
from tests.support.decision_books import (
    Book,
    Connection,
    FieldDecision,
    Record,
    decide,
    generated_book,
)

AUTHOR = "Ada Beispiel"


def _admit(
    local: str,
    provider: str,
    local_author: str = AUTHOR,
    provider_author: str = AUTHOR,
) -> WorkIdentityAdmission:
    return admit_provider_work_identity(
        local_title=local,
        local_authors=(local_author,),
        provider_title=provider,
        provider_authors=(provider_author,),
        provider_work_identity="work-1",
    )


SAME_TITLE = {
    "umlaut_spelled_out": ("Die Räuber", "Die Raeuber"),
    "umlaut_beside_a_dropped_accent": ("Café Müller", "Cafe Mueller"),
    "ligature": ("Œuvres choisies", "Oeuvres choisies"),
    "nordic_ligature": ("Æbler", "Aebler"),
    "polish_stroke": ("Chłopi", "Chlopi"),
    "danish_stroke": ("Søster", "Soster"),
    "english_article": ("Example Tower, The", "The Example Tower"),
    "german_article": ("Verwandlung, Die", "Die Verwandlung"),
    "elided_article": ("Assommoir, L’", "L'Assommoir"),
    "german_low_quotes": ("Der Fall „Anna“", 'Der Fall "Anna"'),
    "german_angled_quotes": ("»Ja« und »Nein«", '"Ja" und "Nein"'),
    "french_quotes": ("Le mot « liberté »", 'Le mot "liberté"'),
    "book_title_marks": ("《紅樓夢》", "紅樓夢"),
    "inverted_marks": ("¿Dónde está la torre?", "Dónde está la torre?"),
    "full_width_digit": ("塔の物語 ３", "塔の物語 3"),
    "half_width_katakana": ("ﾄﾛｯｺ ﾊﾞｽ", "トロッコ バス"),
    "arabic_vowel_marks": ("كَلِيلَة وَدِمْنَة", "كليلة ودمنة"),
    "arabic_tatweel": ("كتـــاب البرج", "كتاب البرج"),
    "hebrew_points": ("שִׁיר הַשִּׁירִים", "שיר השירים"),
    "russian_yo": ("Полёт", "Полет"),
}


@pytest.mark.parametrize("pair", SAME_TITLE.values(), ids=SAME_TITLE.keys())
def test_one_title_spelled_two_ways_is_one_work(pair: tuple[str, str]) -> None:
    for local, provider in (pair, pair[::-1]):
        admission = _admit(local, provider)
        assert admission.admitted
        assert admission.transformation is not None
        assert admission.transformation.production == "script_spelling"
        # The author still has to agree.
        assert not _admit(local, provider, AUTHOR, "Bea Anders").admitted


@pytest.mark.parametrize(
    "local,provider",
    (
        ("Jörg Müller", "Joerg Mueller"),
        ("Bolesław Prus", "Boleslaw Prus"),
        ("夏目漱石", "夏目 漱石"),
        ("夏目漱石", "夏目\u3000漱石"),
    ),
)
def test_one_name_spelled_two_ways_is_one_author(local: str, provider: str) -> None:
    admission = _admit("Turm", "Turm", local, provider)
    assert admission.admitted
    assert admission.transformation is not None
    assert {
        (value.field.value, value.ordinal)
        for value in admission.transformation.applications
    } == {("authors", 0)}


@pytest.mark.parametrize(
    "local,provider",
    (
        ("Die Muller", "Die Mueller"),
        ("Turmsaga, Band 1", "Turmsaga, Band 2"),
        ("塔の物語 １", "塔の物語 2"),
        ("ハハ", "パパ"),
        ("ﾊﾊ", "パパ"),
        ("Мой край", "Мои край"),
        # A space in a title may part two words, so only a name drops it.
        ("塔 物語", "塔物語"),
        # Only a known article moves, and only from behind the last comma.
        ("Tower, Example", "Example Tower"),
        ("The, Tower", "Tower The"),
        ("Der Turm, Die Burg", "Die Burg Der Turm"),
        # A veto word in full-width brackets still vetoes.
        ("Turm（Abridged）", "Turm (Abridged)"),
        ("Turm (Gekürzt)", "Turm (Gekuerzt)"),
        # An article that is another word in its own language stays a word.
        ("Turm, Dera", "Dera Turm"),
        # Marks alone are no title.
        ("¿", "¡"),
    ),
)
def test_different_titles_stay_different(local: str, provider: str) -> None:
    assert not _admit(local, provider).admitted
    assert not _admit(provider, local).admitted


@pytest.mark.parametrize(
    "held,stated,kept",
    (
        ("Die Räuber", "Die Raeuber", True),
        ("Die Raeuber", "Die Räuber", True),
        ("Le mot « liberté »", 'Le mot "liberté"', True),
        ("¿Dónde está?", "Dónde está?", True),
        ("Полёт", "Полет", True),
        ("كَلِيلَة وَدِمْنَة", "كليلة ودمنة", True),
        ("《紅樓夢》", "紅樓夢", True),
        ("L’Œuvre", "L'Oeuvre", True),
        # The library may want these corrected, so they are still offered.
        ("Example Tower, The", "The Example Tower", False),
        ("塔の物語 ３", "塔の物語 3", False),
        # The same two the wrong way round correct nothing.
        ("The Example Tower", "Example Tower, The", True),
        ("Der Räuber", "Raeuber, Der", True),
        ("塔の物語 3", "塔の物語 ３", True),
        ("Example Tower, The", "Ｅｘａｍｐｌｅ Tower, The", True),
        ("Die Rauber", "Die Räuber", False),
        ("DIE RÄUBER", "Die Räuber", False),
        ("Die  Räuber", "Die Räuber", False),
        ("DIE RÄUBER", "Die Raeuber", True),
    ),
)
def test_the_library_keeps_its_own_spelling_of_a_title(
    held: str, stated: str, kept: bool
) -> None:
    assert with_library_spelling(TargetDestination.TITLE, held, stated) == (
        held if kept else stated
    )


HELD = "Räuber"
_ONE_PRODUCT = "audible-product-B0SYNE7P1K"
_ANOTHER = "audible-product-B0SYNE7P1L"


def _set(*titles: tuple[str, str]) -> ProviderWorkIdentitySetAdmission:
    return provider_candidate_set_exact_work_identity_admission(
        tuple(
            audiobook_candidate((), identity=identity, title=title)
            for identity, title in titles
        ),
        HELD,
        ("Corin Halloway",),
        audiobook=True,
    )


def test_another_spelling_never_displaces_or_blocks_the_same_spelling() -> None:
    beside = _set((_ONE_PRODUCT, HELD), (_ANOTHER, "Raeuber"))
    assert [value.identity for value in beside.candidates] == [_ONE_PRODUCT]
    assert beside.transformation is None

    alone = _set((_ANOTHER, "Raeuber"))
    assert alone.admitted
    assert alone.transformation is not None
    assert alone.transformation.production == "script_spelling"
    # Two works spelled another way name neither.
    assert not _set((_ONE_PRODUCT, "Raeuber"), (_ANOTHER, "Raeuber")).admitted


def test_the_library_keeps_its_own_spelling_of_each_author() -> None:
    held = ("Jörg Müller", "夏目漱石")
    assert with_library_spelling(
        TargetDestination.AUTHORS, held, ("夏目 漱石", "Joerg Mueller", "Bea Anders")
    ) == ("夏目漱石", "Jörg Müller", "Bea Anders")
    assert with_library_spelling(
        TargetDestination.AUTHORS, ("JÖRG MÜLLER",), ("Jörg Müller",)
    ) == ("Jörg Müller",)
    # Only a title and its authors are matched this way.
    assert (
        with_library_spelling(TargetDestination.SUBTITLE, "Räuber", "Raeuber")
        == "Raeuber"
    )


@pytest.mark.parametrize(
    "current,candidate,stripped",
    (
        ("Die Räuber (epub)", "Die Raeuber", True),
        ("Die Räuber", "Die Raeuber: Ein Schauspiel", True),
        ("Œuvres (epub)", "Oeuvres", True),
        ("Die Raeuber (epub)", "Die Räuber", False),
        ("Die Räuber (epub)", "Die Räuber", False),
        ("Die Räuber", "Ｄｉｅ Ｒａｕｂｅｒ", True),
        ("Ｄｉｅ Räuber", "Die Räuber", False),
    ),
)
def test_spelling_out_a_letter_drops_its_mark(
    current: str, candidate: str, stripped: bool
) -> None:
    assert mark_stripped_title(current, candidate) is stripped


def test_spelling_out_a_letter_of_a_name_drops_its_mark() -> None:
    assert mark_stripped_letters("Jörg O'Müller", "Joerg O’Mueller")
    assert not mark_stripped_letters("Joerg Mueller", "Jörg Müller")


def _book(title: str, author: str, stated: str, credited: str) -> Book:
    return Book(
        "audiobook",
        (("title", title), ("authors", (author,))),
        (("asin", "B0G8PHTH4X", None), ("duration", "73260.000", None)),
        (
            Connection(
                "audnexus",
                "audnexus",
                (
                    Record(
                        12,
                        stated,
                        authors=(credited,),
                        asin="B0G8PHTH4X",
                        minutes=1221,
                    ),
                ),
            ),
        ),
    )


def test_a_source_spelling_never_replaces_or_questions_the_librarys() -> None:
    fields = decide(
        _book("Die Räuber", "Jörg Müller", "Die Raeuber", "Joerg Mueller")
    ).fields
    for name in ("title", "authors"):
        assert not fields[name].writes
        assert fields[name].destination != "ask"


def test_authors_the_library_holds_in_two_spellings_keep_their_own() -> None:
    held = ("Joerg Mueller", "Jörg Müller")
    kept = with_library_spelling(TargetDestination.AUTHORS, held, held[::-1])
    assert kept == held[::-1]


@pytest.mark.parametrize(
    "held,stated,kept",
    (
        # Neither stated name is held, so each takes a held one of its own.
        (
            ("Joerg Mueller", "Jörg Müller"),
            ("Joerg Müller", "Jörg Mueller"),
            ("Joerg Mueller", "Jörg Müller"),
        ),
        # The name held as stated stays, wherever the source lists it.
        (
            ("Joerg Mueller", "Jörg Müller"),
            ("Joerg Müller", "Joerg Mueller"),
            ("Jörg Müller", "Joerg Mueller"),
        ),
        (
            ("Jörg Müller",),
            ("Joerg Mueller", "Joerg Müller"),
            ("Jörg Müller", "Joerg Müller"),
        ),
    ),
)
def test_a_held_author_stands_for_one_stated_name(
    held: tuple[str, ...], stated: tuple[str, ...], kept: tuple[str, ...]
) -> None:
    assert with_library_spelling(TargetDestination.AUTHORS, held, stated) == kept


@pytest.mark.parametrize(
    "title,stated",
    (
        ("Die Räuber von Rom", "Die Raeuber von Rom"),
        ("The Quill Tower", "Quill Tower, The"),
        ("Le « mot »", 'Le "mot"'),
    ),
)
@pytest.mark.parametrize("minutes", (258, 700))
def test_a_catalogue_listing_spelled_another_way_makes_a_report(
    title: str, stated: str, minutes: int
) -> None:
    """The catalogue's walk and the report's replay read such a listing alike.

    With the running time and narrator the corroborated rule keeps it. With
    another running time only the spelling can, and the title is not asked
    about, as it is not where the listing spells it the library's way.
    """
    decision = decide(
        Book(
            "audiobook",
            (("title", title), ("authors", (AUTHOR,)), ("narrators", ("Ilsa Brandt",))),
            (
                ("contributor", "Ilsa Brandt", "narrator"),
                ("duration", "15492.000", None),
            ),
            (
                Connection(
                    "audible_catalog",
                    "audible_catalog",
                    (
                        Record(
                            11,
                            stated,
                            authors=(AUTHOR,),
                            narrators=("Ilsa Brandt",),
                            asin="B0ZN8Y9H6J",
                            minutes=minutes,
                        ),
                    ),
                ),
            ),
        )
    )
    kept = decision.fields.get("title")
    assert kept is None or (not kept.writes and kept.destination != "ask")


def test_sources_that_set_the_article_behind_never_move_the_librarys() -> None:
    title = "The Example Tower"
    fields = decide(
        Book(
            "ebook",
            (("title", title), ("authors", (AUTHOR,))),
            (("title", title, None), ("creator", AUTHOR, "author")),
            tuple(
                Connection(
                    name,
                    name,
                    (Record(number, "Example Tower, The", authors=(AUTHOR,)),),
                )
                for number, name in enumerate(("hardcover", "open_library"), 11)
            ),
        )
    ).fields
    assert not fields["title"].writes
    assert fields["title"].destination != "ask"


def _retitled(book: Book, title: Callable[[str], str]) -> tuple[Connection, ...]:
    return tuple(
        replace(
            source,
            records=tuple(
                replace(record, title=title(record.title)) for record in source.records
            ),
        )
        for source in book.sources
    )


def _isbn_ebook(held: str, filed: str, *stated: str) -> Book:
    """An ebook two sources find by its ISBN, with its titles automatic."""
    isbn = "9789455621404"
    return Book(
        "ebook",
        (("title", held), ("authors", (AUTHOR,))),
        (("title", filed, None), ("creator", AUTHOR, "author"), ("isbn", isbn, None)),
        tuple(
            Connection(
                name,
                name,
                (Record(number, title, authors=(AUTHOR,), isbn=isbn),),
            )
            for number, (name, title) in enumerate(
                zip(("hardcover", "open_library"), stated, strict=True), 11
            )
        ),
        destinations=(("title_layout", "automatic"),),
    )


@pytest.mark.parametrize(
    "held,filed",
    (
        pytest.param(
            "The Senora of Quill Street", "The Señora of Quill Street", id="accent"
        ),
        pytest.param("The Quill Tower", "The Quill Tower", id="same"),
    ),
)
def test_automatic_never_puts_an_article_behind(held: str, filed: str) -> None:
    behind = f"{filed.removeprefix('The ')}, The"
    title = decide(_isbn_ebook(held, filed, behind, behind)).fields["title"]
    assert not title.writes
    corrected = decide(_isbn_ebook(held, filed, filed, filed)).fields["title"]
    assert corrected.writes is (held != filed)


@pytest.mark.parametrize(
    "respelled",
    ("Die Raeuber von Rom", "Räuber von Rom, Die"),
    ids=("letters", "article"),
)
def test_capitals_beside_another_spelling_keep_the_librarys(respelled: str) -> None:
    """An ISBN conflict keeps the title once, however its sources spell it."""
    held = "Die Räuber von Rom"
    book = generated_book(527, "ebook")
    fields = {"title": held}
    title = decide(
        replace(
            book,
            current=tuple((k, fields.get(k, value)) for k, value in book.current),
            stated=tuple((k, fields.get(k, value), r) for k, value, r in book.stated),
            sources=_retitled(
                book,
                lambda stated: (
                    held.upper()
                    if stated.isupper()
                    else respelled
                    if "Quill" in stated
                    else stated
                ),
            ),
        )
    ).fields["title"]
    assert (title.disposition, title.writes) == ("keep_current", False)


def test_a_title_with_its_article_behind_still_counts_against_another() -> None:
    """Refusing "Glass Harbour, The" never elects the one other title stated."""
    book = generated_book(613, "audiobook")
    behind = replace(
        book,
        sources=_retitled(
            book,
            lambda stated: (
                "Glass Harbour, The" if stated == "The Glass Harbour" else stated
            ),
        ),
        destinations=(("title_layout", "automatic"),),
    )
    titles = {record.title for source in behind.sources for record in source.records}
    assert titles == {"Nightjar", "Glass Harbour, The", "Glass Harbour"}
    title = decide(behind).fields["title"]
    assert not title.writes
    assert title.reason == "no_eligible_action"


@pytest.mark.parametrize(
    "after", (": A Novel", " (Unabridged)", " - A Novel", ", Book 3", "：A Novel")
)
def test_an_article_behind_is_read_before_a_subtitle_or_label(after: str) -> None:
    """An audiobook whose sources all state "Señora of Quill Street, The: …"."""
    book = generated_book(312, "audiobook")
    held = "The Señora of Quill Street"
    assert dict(book.current)["title"] == held

    def writes(stated: str) -> bool:
        return (
            decide(
                replace(
                    book,
                    sources=_retitled(
                        book, lambda title: stated if title == held else title
                    ),
                    destinations=(("title_layout", "automatic"),),
                )
            )
            .fields["title"]
            .writes
        )

    assert not writes(f"Señora of Quill Street, The{after}")


@pytest.mark.parametrize(
    "held,stated",
    (
        ("The Ｇｌａｓｓ Harbour", "Ｇｌａｓｓ Harbour, The"),
        ("Glass Harbour", "Ｇｌａｓｓ Harbour"),
    ),
    ids=("article", "width"),
)
def test_the_librarys_title_stands_in_the_width_it_has(held: str, stated: str) -> None:
    assert with_library_spelling(TargetDestination.TITLE, held, stated) == held


def test_a_label_beside_the_title_never_lets_a_spelled_out_letter_in() -> None:
    title = decide(_book("Die Räuber (epub)", AUTHOR, "Die Raeuber", AUTHOR)).fields[
        "title"
    ]
    assert not title.writes


def test_a_label_in_full_width_letters_refuses_a_name_spelled_another_way() -> None:
    title = "Turm （ａｂｒｉｄｇｅｄ）"
    assert not _admit(title, title, "Jörg Müller", "Joerg Mueller").admitted


@pytest.mark.parametrize(
    "current,candidate,stripped",
    (
        ("Jörg Müller", "Joerg Mueller", True),
        ("Æsa Lind", "Aesa Lind", True),
        ("Joerg Mueller", "Jörg Müller", False),
        ("Jörg Müller", "Jörg Müller", False),
        ("Jörg Müller", "Joerg Miller", False),
    ),
)
def test_a_name_that_spells_out_a_letter_is_mark_stripped(
    current: str, candidate: str, stripped: bool
) -> None:
    assert mark_stripped_member(current, candidate) is stripped


def test_a_source_that_spells_out_a_narrator_never_replaces_the_name() -> None:
    book = _book("Turm", AUTHOR, "Turm", AUTHOR)
    source = book.sources[0]

    def writes(stated: str) -> bool:
        record = replace(source.records[0], narrators=(stated,))
        heard = replace(
            book,
            current=(*book.current, ("narrators", ("Jörg Müller",))),
            sources=(replace(source, records=(record,)),),
        )
        return decide(heard).fields["narrators"].writes

    assert not writes("Joerg Mueller")


@pytest.mark.parametrize("last", ("Penhalloew", "Penhallow"))
def test_a_family_first_listing_never_drops_a_mark_of_the_author(last: str) -> None:
    """One source credits the name in order and another its family first."""
    book = replace(
        _book("Turm", "J R Penhallöw", "Turm", f"J. R. {last}"),
        destinations=(("contributor_names", "automatic"),),
    )
    (record,) = book.sources[0].records
    turned = replace(record, number=11, authors=(f"{last}, J. R.",))
    audible = Connection("audible_catalog", "audible_catalog", (turned,))
    for sources in ((audible, *book.sources), (audible,), book.sources):
        authors = decide(replace(book, sources=sources)).fields["authors"]
        assert not authors.writes
        assert authors.reason == "candidate_strips_marks"


@pytest.mark.parametrize("field", ("authors", "narrators"))
@pytest.mark.parametrize(
    ("refused", "reason"),
    (
        (("Harold Finch Jr", "Ada Marlowe"), "candidate_strips_marks"),
        (("Ｈａｒöｌｄ Ｆｉｎｃｈ Ｊｒ", "Ａｄａ Ｍａｒｌöｗｅ"), "no_eligible_action"),
    ),
)
def test_a_list_refused_for_its_marks_still_names_its_people(
    field: str, refused: tuple[str, str], reason: str
) -> None:
    """Refusing one list never lets another remove a person it names (#2820)."""
    first, second = "Haröld Finch Jr.", "Ada Marlöwe"
    book = _book("Turm", AUTHOR, "Turm", AUTHOR)
    (record,) = book.sources[0].records

    def listed(number: int, names: tuple[str, ...]) -> Record:
        if field == "authors":
            return replace(record, number=number, authors=names)
        return replace(record, number=number, narrators=names)

    def decided(held: tuple[str, ...], stated: tuple[str, ...]) -> FieldDecision:
        lists: dict[str, tuple[str, ...]] = {
            "audible_catalog": refused,
            "audnexus": stated,
        }
        current = {**dict(book.current), field: held}
        return decide(
            replace(
                book,
                current=tuple(current.items()),
                destinations=(("contributor_names", "automatic"),),
                sources=tuple(
                    Connection(name, name, (listed(number, names),))
                    for number, (name, names) in enumerate(lists.items(), 11)
                ),
            )
        ).fields[field]

    # The other list leaves the second name out, or gives it other letters.
    for stated in ((first,), (first, "Ada M. Marlöwe")):
        withheld = decided((first, second), stated)
        assert not withheld.writes
        assert withheld.reason == reason
    # Only the capitals change, or the refused list does not have the current
    # name that goes.
    for held in (
        (first.upper(), second),
        (first, second, "Lucy Ng"),
        (first, "A. Marlöwe"),
    ):
        assert decided(held, (first, second)).disposition == "candidate"


@pytest.mark.parametrize("field", ("authors", "narrators"))
@pytest.mark.parametrize(
    ("held", "stated", "reason"),
    (
        ("J R Penhallöw", "Ｊ． Ｒ． Ｐｅｎｈａｌｌｏｗ", "candidate_strips_marks"),
        ("J R Penhallöw", "Ｐｅｎｈａｌｌｏｗ， Ｊ． Ｒ．", "candidate_strips_marks"),
        ("J R Penhallöw", "Ｊ． Ｒ． Ｐｅｎｈａｌｌöｗ", "no_eligible_action"),
        ("Ｊ． Ｒ． Ｐｅｎｈａｌｌｏｗ", "J. R. Penhallow", None),
        ("Ｊ． Ｒ． Ｐｅｎｈａｌｌöｗ", "J. R. Penhallow", "candidate_strips_marks"),
        # The library's own name is already full-width, or the name is another.
        ("Ｊ． Ｒ． Penhallow", "Ｊ． Ｒ． Ｐｅｎｈａｌｌｏｗ", None),
        ("J R Penhallow", "Ａｄａ Ｍａｒｌｏｗｅ", None),
    ),
)
def test_a_full_width_name_never_replaces_the_ordinary_one(
    field: str, held: str, stated: str, reason: str | None
) -> None:
    """A name's width neither hides a dropped mark nor is written (#2823)."""
    book = _book("Turm", AUTHOR, "Turm", AUTHOR)
    (source,) = book.sources
    (record,) = source.records
    listed = (
        replace(record, authors=(stated,))
        if field == "authors"
        else replace(record, narrators=(stated,))
    )
    decision = decide(
        replace(
            book,
            current=tuple({**dict(book.current), field: (held,)}.items()),
            destinations=(("contributor_names", "automatic"),),
            sources=(replace(source, records=(listed,)),),
        )
    ).fields[field]
    assert (None if decision.writes else decision.reason) == reason


@pytest.mark.parametrize(
    ("held", "whole", "chosen", "written"),
    (
        (("Harold Finch", "Ada Marlowe"), None, ("Harold Finch",), False),
        (("H. Finch",), None, ("Harold Finch",), False),
        # No source names everyone, or the chosen list only adds a person.
        (("Harold Finch", "Ada Marlowe"), ("Harold Finch",), ("Harold Finch",), True),
        (("Harold Finch",), None, ("Harold Finch", "Ada Marlowe"), True),
        # A credit line is not a name, in the library or in a source.
        (("Read by Ada Marlowe",), None, ("Ada Marlowe",), True),
        (
            ("Read by Ada Marlowe", "Harold Finch"),
            None,
            ("Ada Marlowe", "Harold Finch"),
            True,
        ),
        (("Read by Ada Marlowe", "Harold Finch"), None, ("Lucy Ng",), False),
    ),
)
def test_a_source_with_every_current_author_keeps_them(
    held: tuple[str, ...],
    whole: tuple[str, ...] | None,
    chosen: tuple[str, ...],
    written: bool,
) -> None:
    """The record tied to the recording does not outvote it (#2824)."""
    book = _book("Turm", AUTHOR, "Turm", AUTHOR)
    (tied,) = book.sources[0].records
    tied = replace(tied, authors=chosen)
    other = replace(
        tied, number=11, asin="B0G8PHTH5X", minutes=1900, authors=whole or held
    )
    decision = decide(
        replace(
            book,
            current=(("title", "Turm"), ("authors", held)),
            destinations=(("contributor_names", "automatic"),),
            sources=(
                Connection("audible_catalog", "audible_catalog", (other,)),
                Connection("audnexus", "audnexus", (tied,)),
            ),
        )
    ).fields["authors"]
    assert decision.writes is written
    if not written:
        assert decision.reason == "no_eligible_action"


@pytest.mark.parametrize(
    ("held", "whole", "chosen", "written"),
    (
        (("Narrated by Harold Finch",), None, ("Harold Finch",), True),
        # The added credit line does not hide the names beside it.
        (
            ("Harold Finch", "Ada Marlowe"),
            ("Harold Finch", "Ada Marlowe", "Narrated by Lucy Ng"),
            ("Harold Finch",),
            False,
        ),
    ),
)
def test_a_credit_line_is_not_a_narrators_name(
    held: tuple[str, ...],
    whole: tuple[str, ...] | None,
    chosen: tuple[str, ...],
    written: bool,
) -> None:
    """Two sources list one recording, and one adds a credit line (#2824)."""
    book = _book("Turm", AUTHOR, "Turm", AUTHOR)
    (tied,) = book.sources[0].records
    lists = {"audible_catalog": whole or held, "audnexus": chosen}
    decision = decide(
        replace(
            book,
            current=(*book.current, ("narrators", held)),
            destinations=(("contributor_names", "automatic"),),
            sources=tuple(
                Connection(name, name, (replace(tied, number=number, narrators=names),))
                for number, (name, names) in enumerate(lists.items(), 11)
            ),
        )
    ).fields["narrators"]
    assert decision.writes is written
    if not written:
        assert decision.reason == "no_eligible_action"
