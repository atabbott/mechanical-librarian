"""An ebook with no series gets every series of the one list (ADR-0119, #3074)."""

from __future__ import annotations

from typing import Any

import pytest

from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ProviderCandidate,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.rich_metadata_preview import (
    RichFieldPreview,
    compile_rich_metadata_preview,
)
from tests.support.proven_record_reports import (
    _also_proven,
    _audio_product,
    _audio_record,
    _audiobook,
    _candidate,
    _ebook,
    _with_series,
)

type _Pair = tuple[str, str | None]
_HOUSE: _Pair = ("Slough House", "3")
_FILLS = ("source_order", "primary_narrative", "all_qualified")


def _series(report: MetadataReport, option: str = "source_order") -> RichFieldPreview:
    builtin = MetadataPolicyProfile.builtin()
    options = {**dict(builtin.options), "series": option}
    destinations = {**dict(builtin.destinations), "series": "automatic"}
    policy = resolve_policy(
        MetadataPolicyProfile.create("Whole list", options, destinations),
        report.target.library,
    )
    proposal = evaluate_report(report, policy.resolved_id, destinations)
    return next(
        field
        for field in compile_rich_metadata_preview(
            policy, report, proposal, starter_genre_list()
        ).fields
        if field.field == "series"
    )


def _listed(*series: _Pair, title: str = "Real Tigers") -> MetadataReport:
    """An ebook whose one record, found by its ISBN, gives this list."""
    return _ebook(
        _with_series(_candidate("catalogue", title=title), *series), title=title
    )


def _pairs(field: RichFieldPreview) -> tuple[_Pair, ...] | None:
    value = field.desired_value
    return (
        tuple((item["name"], item["sequence"]) for item in value)
        if type(value) is tuple
        else None
    )


@pytest.mark.parametrize(
    "offered",
    [
        pytest.param(
            (_HOUSE, ("Real Tigers", "2")), id="a-later-number-in-its-own-name"
        ),
        pytest.param((_HOUSE, ("The Split Worlds", "7")), id="split-is-no-label"),
        pytest.param((_HOUSE, ("Adaptation", "7")), id="adaptation-is-the-name"),
        pytest.param(
            (_HOUSE, ("Slough House (Chronological)", "5")), id="reading-order-list"
        ),
        pytest.param(
            (_HOUSE, ("Slough House Trilogy", "1")), id="a-trilogy-inside-the-series"
        ),
        pytest.param((_HOUSE, ("London Rules Universe", "7")), id="a-shared-world"),
        pytest.param((_HOUSE, ("Spook Street", None)), id="one-without-a-number"),
        pytest.param(
            (_HOUSE, ("Spook Street", "2"), ("River Tales", "4.5")), id="three"
        ),
        pytest.param(
            tuple((f"Series {index}", str(index)) for index in range(1, 17)),
            id="as-many-as-a-write-may-hold",
        ),
    ],
)
def test_every_series_of_the_list_is_written(offered: tuple[_Pair, ...]) -> None:
    field = _series(_listed(*offered))

    assert (field.outcome, field.reason, _pairs(field)) == ("projected", None, offered)


@pytest.mark.parametrize(
    ("second", "reason"),
    [
        pytest.param("Mick Herron Collection", "series_author_grouping", id="name"),
        pytest.param("The Herronverse", "series_author_grouping", id="verse"),
        pytest.param("Herron's Universe", "series_author_grouping", id="universe"),
        pytest.param("SLOUGH HOUSE", "series_several_offered", id="one-name-twice"),
        *(
            pytest.param(name, "series_other_edition", id=name)
            for name in (
                "Slough House (Dramatized) [5 Parts]",
                "Slough House Dramatisations",
                "Slough House [GraphicAudio]",
                "Slough House - Dramatised Adaptation",
                "Slough House (Adapted)",
                "Slough House, Full Cast",
                "Slough House: Audio Drama",
                "Slough House (Radio Plays)",
                "Slough House (Audio Dramas)",
                "Slough House (Hörspiel)",
                "Slough House (Alternate Split)",
                "Slough House (Split-Volume Edition)",
                "Slough House (UK split volumes)",
            )
        ),
    ],
)
def test_a_list_with_one_series_to_hold_is_asked_whole(
    second: str, reason: str
) -> None:
    field = _series(_listed(_HOUSE, (second, "7")))

    assert (field.outcome, field.reason, field.desired_value) == (
        "abstain",
        reason,
        None,
    )


@pytest.mark.parametrize("option", _FILLS)
def test_a_subtitle_giving_a_later_series_another_number_asks(option: str) -> None:
    record = _with_series(_candidate("catalogue"), _HOUSE, ("Spook Street", "2"))

    field = _series(_ebook(record, subtitle="Spook Street Book 4"), option)

    assert (field.outcome, field.reason) == (
        "abstain",
        "series_conflicting_membership",
    )


@pytest.mark.parametrize("option", _FILLS)
def test_another_proven_list_with_a_series_this_one_lacks_asks(option: str) -> None:
    report = _also_proven(
        _listed(_HOUSE, ("Spook Street", "2")),
        _with_series(_candidate("second"), _HOUSE, ("River Tales", "4")),
    )

    assert _series(report, option).outcome == "abstain"


@pytest.mark.parametrize("option", _FILLS)
def test_a_series_only_an_unproven_record_gives_asks_too(option: str) -> None:
    """The title holds its name, so no safe combination offers it."""
    title = "River Tales and Real Tigers"
    report = _ebook(
        _with_series(
            _candidate("catalogue", title=title), _HOUSE, ("Spook Street", "2")
        ),
        _candidate("other-0", title=title, series=("River Tales", "4"), isbn=False),
        title=title,
    )

    assert _series(report, option).outcome == "abstain"


@pytest.mark.parametrize("option", ["source_order", "primary_narrative"])
@pytest.mark.parametrize("other", [f"River Tales {letter}" for letter in "ABCDEFGH"])
def test_two_lists_that_share_the_agreed_series_ask(option: str, other: str) -> None:
    """Whichever list is read first, neither is the only one."""
    report = _ebook(
        _with_series(_candidate("catalogue"), _HOUSE, ("Spook Street", "2")),
        _with_series(_candidate("other-0", isbn=False), _HOUSE, (other, "4")),
    )

    field = _series(report, option)

    assert (field.outcome, field.reason) == ("abstain", "series_several_offered")


def test_a_shorter_list_the_whole_one_covers_does_not_ask() -> None:
    report = _also_proven(
        _listed(_HOUSE, ("Spook Street", "2")),
        _with_series(_candidate("second"), _HOUSE),
    )

    assert _pairs(_series(report)) == (_HOUSE, ("Spook Street", "2"))


def test_an_author_universe_two_sources_give_is_a_series() -> None:
    """ADR-0119, decision 11: one source alone is what makes it doubtful."""
    offered = (_HOUSE, ("Herronverse", "7"))
    report = _also_proven(
        _listed(*offered), _with_series(_candidate("second"), *offered)
    )

    assert _pairs(_series(report)) == offered


@pytest.mark.parametrize("option", ["source_order", "primary_narrative"])
def test_the_agreed_series_brings_its_whole_list(option: str) -> None:
    """The agreed series is offered only with another, in the one list."""
    offered = (_HOUSE, ("Spook Street", "2"))
    report = _also_proven(
        _listed(*offered), _with_series(_candidate("second"), *offered)
    )

    assert _pairs(_series(report, option)) == offered


@pytest.mark.parametrize("option", ["source_order", "all_qualified"])
def test_an_audiobook_still_gets_the_first_series(option: str) -> None:
    report = _audiobook(
        product=_audio_product(seriesSecondary={"name": "Wider World", "position": "8"})
    )

    assert _pairs(_series(report, option)) == (_HOUSE,)


@pytest.mark.parametrize("second", ["SLOUGH HOUSE", "Slough House Trilogy"])
def test_an_audiobook_list_that_names_one_series_twice_still_asks(second: str) -> None:
    report = _audiobook(
        product=_audio_product(seriesSecondary={"name": second, "position": "1"})
    )

    field = _series(report)

    assert (field.outcome, field.reason) == (
        "abstain",
        "series_conflicting_membership",
    )


def test_one_dramatised_series_alone_asks_on_an_ebook_only() -> None:
    name = "Slough House (Dramatized)"
    field = _series(_listed((name, "3")))

    assert (field.outcome, field.reason) == ("abstain", "series_other_edition")
    audio = _audiobook(
        product=_audio_product(seriesPrimary={"name": name, "position": "3"})
    )
    assert _pairs(_series(audio)) == ((name, "3"),)


@pytest.mark.parametrize("option", _FILLS)
@pytest.mark.parametrize("name", ["Real Tigers", "The Real Tigers Trilogy"])
def test_number_one_of_a_series_named_as_the_book_asks(name: str, option: str) -> None:
    """A volume of three parts is listed as its own first part."""
    field = _series(_listed(_HOUSE, (name, "1")), option)

    assert (field.outcome, field.reason) == ("abstain", "series_several_books")


def test_a_series_named_as_the_book_alone_is_written() -> None:
    assert _pairs(_series(_listed(("Real Tigers", "1")))) == (("Real Tigers", "1"),)


_BOTH = (_HOUSE, ("Spook Street", "2"))


def _record(
    provider: str,
    said: dict[str, str],
    series: _Pair | None = _HOUSE,
    *,
    isbn: bool = True,
) -> ProviderCandidate:
    given: dict[str, Any] = {"series": series, "isbn": isbn, **said}
    return _candidate(provider, **given)


@pytest.mark.parametrize(
    "said",
    [
        pytest.param({"subtitle": "The First Half of Slough"}, id="half"),
        pytest.param({"subtitle": "Books One and Two of the Slough Tales"}, id="books"),
        pytest.param({"subtitle": "Volumes I through III"}, id="volumes"),
        pytest.param({"subtitle": "Books 1 to 3"}, id="to"),
        pytest.param({"subtitle": "Two Novels in One Volume"}, id="one-volume"),
        pytest.param({"subtitle": "Two Complete Novels in One"}, id="in-one"),
        pytest.param({"subtitle": "A Slough 2-in-1"}, id="2-in-1"),
        pytest.param({"subtitle": "3-in-1 Edition"}, id="3-in-1-edition"),
        pytest.param({"subtitle": "The Slough Boxed Set"}, id="boxed-set"),
        pytest.param({"subtitle": "A Slough House Omnibus"}, id="omnibus"),
        pytest.param(
            {
                "description": "A caper. This brings together the first two books of "
                "the tetralogy in one volume. Out now."
            },
            id="description-in-one-volume",
        ),
        pytest.param(
            {"description": "This single volume holds Books 1-2 of the tales."},
            id="description-single-volume",
        ),
        pytest.param(
            {"description": "This single volume book holds both of the novels."},
            id="description-single-volume-book",
        ),
        pytest.param(
            {"description": "All three novels are gathered in this one volume."},
            id="description-this-one-volume",
        ),
        pytest.param(
            {"description": "A caper.\nBoth novels,\nin this single\nvolume."},
            id="description-wrapped",
        ),
        pytest.param(
            {"description": "This one-volume edition collects all three novels."},
            id="description-one-volume-edition",
        ),
        pytest.param(
            {"description": "Real Tigers is an omnibus of the first two books."},
            id="description-omnibus",
        ),
    ],
)
@pytest.mark.parametrize("cited", [True, False], ids=["cited", "another-proven"])
def test_a_volume_a_source_says_holds_several_books_asks(
    said: dict[str, str], cited: bool
) -> None:
    record = _with_series(_record("catalogue", said if cited else {}), *_BOTH)
    report = _ebook(record)
    if not cited:
        report = _also_proven(report, _record("second", said, series=None))

    field = _series(report)

    assert (field.outcome, field.reason) == ("abstain", "series_several_books")


@pytest.mark.parametrize(
    ("said", "offered"),
    [
        pytest.param({"subtitle": "Book Two of the Slough Trilogy"}, _BOTH, id="two"),
        pytest.param({"subtitle": "Two Novels in One Year"}, _BOTH, id="one-year"),
        pytest.param({"subtitle": "A Three-in-One God"}, _BOTH, id="three-in-one"),
        pytest.param(
            {"description": "A single-volume novel by the author of the Tide trilogy."},
            _BOTH,
            id="a-standalone",
        ),
        pytest.param(
            {"description": "A single volume novel by the author of the Tide trilogy."},
            _BOTH,
            id="a-standalone-without-a-hyphen",
        ),
        pytest.param(
            {"description": '"Like all three books."\nNow in one volume'},
            _BOTH,
            id="a-quotation-above",
        ),
        pytest.param(
            {"description": "By the author of the Tide trilogy\n\nIn one volume"},
            _BOTH,
            id="two-paragraphs",
        ),
        pytest.param(
            {"description": "All three books are out. An omnibus follows."},
            _BOTH,
            id="two-sentences",
        ),
        pytest.param(
            {"subtitle": "A Slough House Omnibus"},
            (("Slough House", None), ("Spook Street", None)),
            id="no-number",
        ),
    ],
)
def test_one_book_beside_its_series_words_is_written(
    said: dict[str, str], offered: tuple[_Pair, ...]
) -> None:
    record = _with_series(_record("catalogue", said), *offered)

    assert _pairs(_series(_ebook(record))) == offered


@pytest.mark.parametrize("option", _FILLS)
def test_two_records_that_swap_the_numbers_of_joined_names_ask(option: str) -> None:
    """The names differ by "Trilogy" alone, so both lists are one offer."""
    report = _also_proven(
        _listed(_HOUSE, ("Slough House Trilogy", "1")),
        _with_series(
            _candidate("second"), ("Slough House", "1"), ("Slough House Trilogy", "3")
        ),
    )

    field = _series(report, option)

    assert (field.outcome, field.reason) == (
        "abstain",
        "series_conflicting_membership",
    )


@pytest.mark.parametrize(
    "own",
    [
        pytest.param({"subtitle": "Two Tales in One Volume"}, id="subtitle"),
        pytest.param(
            {"description": "Both novels, now in one volume."}, id="description"
        ),
    ],
)
def test_the_book_itself_says_it_holds_several_books(own: dict[str, str]) -> None:
    record = _with_series(_candidate("catalogue"), *_BOTH)
    given: dict[str, Any] = own

    field = _series(_ebook(record, **given))

    assert (field.outcome, field.reason) == ("abstain", "series_several_books")


def test_a_record_not_proven_to_be_the_book_does_not_make_it_several() -> None:
    """A search finds the omnibus beside the book it holds."""
    report = _ebook(
        _with_series(_candidate("catalogue"), *_BOTH),
        _record(
            "other-0",
            {"description": "An omnibus of the first two books."},
            series=None,
            isbn=False,
        ),
    )

    assert _pairs(_series(report)) == _BOTH


@pytest.mark.parametrize(("number", "outcome"), [("1", "abstain"), ("2", "projected")])
def test_the_books_own_name_is_its_title_before_a_label(
    number: str, outcome: str
) -> None:
    record = _with_series(_candidate("catalogue"), _HOUSE, ("Real Tigers", number))

    field = _series(_ebook(record, title="Real Tigers (Slough House)"))

    assert field.outcome == outcome


@pytest.mark.parametrize("option", ["source_order", "primary_narrative"])
def test_an_agreed_dramatised_series_asks_on_an_ebook(option: str) -> None:
    """Two sources agree on it, and another offers a different one."""
    series = ("Slough House (Dramatized)", "3")
    report = _ebook(
        _with_series(_candidate("catalogue"), series),
        _with_series(_candidate("other-0", isbn=False), series),
        _with_series(_candidate("other-1", isbn=False), ("River Tales", "4")),
    )

    field = _series(report, option)

    assert (field.outcome, field.reason) == ("abstain", "series_other_edition")


def test_an_agreed_dramatised_series_is_an_audiobooks_own() -> None:
    series = ("Slough House (Dramatized)", "3")
    report = _audiobook(
        _with_series(_audio_record("other-0"), series, ("Wider World", "8")),
        _with_series(_audio_record("other-1"), series, ("Wider World", "8")),
        product=_audio_product(seriesPrimary={"name": series[0], "position": "3"}),
    )

    assert _pairs(_series(report)) == (series,)


@pytest.mark.parametrize("option", _FILLS)
def test_the_books_own_name_can_hold_a_colon(option: str) -> None:
    field = _series(_listed(("Tide: Dawn", "1"), _HOUSE, title="Tide: Dawn"), option)

    assert (field.outcome, field.reason) == ("abstain", "series_several_books")


@pytest.mark.parametrize("name", ["Slough House Series", "The Slough House"])
def test_records_that_name_one_series_two_ways_agree(name: str) -> None:
    report = _also_proven(
        _listed(*_BOTH),
        _with_series(_candidate("second"), (name, "3"), ("Spook Street", "2")),
    )

    field = _series(report)

    assert (field.outcome, len(_pairs(field) or ())) == ("projected", 2)


def test_a_leading_the_is_no_other_series_in_joined_lists() -> None:
    offered = (_HOUSE, ("Slough House Trilogy", "1"))
    report = _also_proven(
        _listed(*offered),
        _with_series(_candidate("second"), ("The Slough House", "3"), offered[1]),
    )

    field = _series(report)

    assert (field.outcome, len(_pairs(field) or ())) == ("projected", 2)


@pytest.mark.parametrize("option", _FILLS)
@pytest.mark.parametrize(
    ("series", "outcome", "reason"),
    [
        pytest.param((_HOUSE,), "projected", None, id="one"),
        pytest.param(
            (("Slough House (Dramatised)", "3"),),
            "abstain",
            "series_other_edition",
            id="one-of-another-edition",
        ),
        pytest.param(
            (_HOUSE, ("River Tales", "7")),
            "abstain",
            "target_work_applicability_unproved",
            id="several",
        ),
    ],
)
def test_a_record_proven_by_its_main_title_alone_adds_one_series_only(
    series: tuple[_Pair, ...], outcome: str, reason: str | None, option: str
) -> None:
    """The main title proves a record for one series (#3075), never for a list
    (ADR-0070, amendment 1 item 5)."""
    record = _candidate("catalogue", title="Real Tigers: A Thriller of Failed Spies")
    report = _ebook(_with_series(record, *series), isbn_basis="package_metadata")

    field = _series(report, option)

    assert (field.outcome, field.reason) == (outcome, reason)
    assert _pairs(field) == (series if outcome == "projected" else None)
