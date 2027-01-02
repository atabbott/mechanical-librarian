"""A source name no field value can hold never stops a book (#2948)."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.application.metadata_report import (
    TargetSnapshot,
    metadata_discovery_plan,
    metadata_lookup,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ProviderQueryKind,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    evaluate_report,
    provider_candidate_level_admission,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.audiobook_providers import target_title_claim
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.genre_reports import (
    audiobook_genre_report,
    sourced_genre_report,
)
from tests.support.linked_books import automatic_outcome
from tests.support.owner_values import OwnerStore
from tests.support.proven_record_reports import (
    _ALL_FILLED,
    _also_proven,
    _audio_product,
    _audiobook,
    _candidate,
    _ebook,
    _filled,
    _own_asin_audiobook,
    _preview,
    _refusals,
)

# A name a report keeps and a title or a list entry refuses.
_ODD = ("Dark\u200b", "Dark\u2061", "Dark\u180e")
_ODD_IDS = ("zero-width-space", "function-application", "vowel-separator")


def _report(medium: str, *tags: str) -> MetadataReport:
    if medium == "audiobook":
        return audiobook_genre_report(None, ("Horror Fiction",), tags=tags)
    return sourced_genre_report(("hardcover", "hardcover", ("Horror Fiction",), tags))


def _offered(report: MetadataReport, destination: str) -> list[object]:
    result = next(
        result
        for result in evaluate_report(report).results
        if result.destination.value == destination
    )
    return [alternative.value.value for alternative in result.alternatives]


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
@pytest.mark.parametrize("medium", ["ebook", "audiobook"])
def test_the_rest_of_the_book_is_read_without_the_unusable_tag(
    tmp_path: Path, medium: str, odd: str
) -> None:
    report = MetadataReport.from_json(_report(medium, "Cosy", odd).to_json())

    assert _offered(report, "tags") == _offered(_report(medium, "Cosy"), "tags")
    assert _offered(report, "title") == _offered(_report(medium, "Cosy"), "title")
    _, decided, _ = automatic_outcome(tmp_path / "case", report, "genres", "genres")
    assert "genres" in decided


@pytest.mark.parametrize("medium", ["ebook", "audiobook"])
def test_a_source_whose_only_tag_is_unusable_offers_none(medium: str) -> None:
    assert _offered(_report(medium, _ODD[0]), "tags") == _offered(
        _report(medium), "tags"
    )


@pytest.mark.parametrize(
    "name",
    ["C\u00f3sy", "Cosy \u2013 Dark", "\u5e7b\u60f3"],
    ids=["accent", "dash", "script"],
)
def test_a_usable_name_of_any_script_is_still_offered(name: str) -> None:
    assert _offered(_report("ebook", name), "tags") == [(name,)]


@pytest.mark.parametrize(
    ("destination", "product"),
    [
        pytest.param(
            "narrators",
            {"narrators": [{"name": "Ada Reader"}, {"name": _ODD[0]}]},
            id="narrator",
        ),
        pytest.param(
            "series",
            {"seriesPrimary": {"name": _ODD[0], "position": "3"}},
            id="series",
        ),
    ],
)
def test_a_list_with_an_unusable_person_or_series_is_left_out(
    destination: str, product: dict[str, object]
) -> None:
    """The rest of such a list would misstate the book, so none is offered."""
    report = _audiobook(product=_audio_product(**product))

    assert _offered(report, destination) == []
    assert _offered(report, "title") == ["Synthetic Journey"]


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
@pytest.mark.parametrize("place", ["source", "file"])
def test_an_unusable_author_leaves_that_list_out_and_the_book_is_read(
    tmp_path: Path, place: str, odd: str
) -> None:
    """A partial author list would misstate the book, so the source, or the
    file, gives no authors, and every other field is still read."""
    named = (("Ada Example",), (odd,))
    report = isbn_title_report(
        current="Example Title",
        titles=("Example Title", "Example Title"),
        local_authors=named[place == "file"],
        target_authors=("Ada Example",),
        each_provider_authors=(named[0], named[place == "source"]),
    )

    assert _offered(report, "title") == ["Example Title"]
    assert _offered(report, "authors") == [("Ada Example",)]
    automatic_outcome(tmp_path / "case", report, "title_layout", "title")


@pytest.mark.parametrize(
    "odd", ("Zed Quill\u200b", "Zed Quill\u2061"), ids=_ODD_IDS[:2]
)
def test_a_record_of_another_book_still_counts_against_its_isbn(odd: str) -> None:
    """Were its unreadable author to hide the contradiction, Automatic would
    write the ISBN it asks about beside the same record with a plain name."""

    def isbn(author: str) -> tuple[ProposalOutcome, tuple[str, ...]]:
        other = _candidate("second", title="Another Book Entirely", author=author)
        report = _also_proven(_ebook(_candidate("catalogue")), other)
        result = next(
            result
            for result in evaluate_report(report).results
            if result.destination.value == "isbn"
        )
        return result.outcome, result.reasons

    assert isbn(odd) == isbn("Zed Quill")
    assert isbn(odd)[0] is ProposalOutcome.UNRESOLVED_CHOICE


# ---------------------------------------- the library's own author (#3040)


_TITLE_CLAIM = (target_title_claim("Example Title"),)


def _library_book(*authors: str) -> TargetSnapshot:
    return TargetSnapshot(
        "ebook",
        "Example Title",
        (),
        fields=tuple(
            TargetField(destination, TargetFieldState.VALUE, "Example Title")
            if destination is TargetDestination.TITLE
            else TargetField(destination, TargetFieldState.VALUE, authors)
            if destination is TargetDestination.AUTHORS
            else TargetField(destination, TargetFieldState.MISSING)
            for destination in TargetDestination
        ),
    )


@pytest.mark.parametrize("beside", ((), ("Ada Example",)), ids=("alone", "second"))
@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
def test_a_library_author_no_search_can_ask_for_plans_no_title_search(
    odd: str, beside: tuple[str, ...]
) -> None:
    """As for an author the library names twice, which no search asks for
    either; the file's own ISBN is still looked up."""
    book = _library_book(*beside, odd)

    assert metadata_discovery_plan(book, _TITLE_CLAIM).lanes == ()
    assert metadata_lookup(book, _TITLE_CLAIM) == metadata_lookup(
        _library_book("Ada Example", "Ada Example"), _TITLE_CLAIM
    )


@pytest.mark.parametrize(
    "name", ["Ad\u00e9 Example", "Example, Ada", "Ada\u00ad Example", "\u5e7b\u60f3"]
)
def test_a_readable_library_author_is_still_searched(name: str) -> None:
    lanes = metadata_discovery_plan(_library_book(name), _TITLE_CLAIM).lanes

    assert {lane.kind for lane in lanes} == {ProviderQueryKind.WORK}


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
def test_a_book_with_such_an_author_is_read_and_fills_nothing_by_it(odd: str) -> None:
    """No record can be shown to have this author, so none proves the book."""
    author = "Mick Herron"
    plain, unusable = (
        _ebook(_candidate("catalogue", author=author), authors=(name,))
        for name in (author, author + odd.removeprefix("Dark"))
    )

    assert _filled(_preview(plain)) == _ALL_FILLED
    assert _refusals(_preview(unusable), "target_work_applicability_unproved")
    assert _offered(unusable, "title") == _offered(plain, "title")


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
@pytest.mark.parametrize("level", tuple(WorkIdentityLevel))
def test_no_book_matching_level_stops_on_such_an_author(
    level: WorkIdentityLevel, odd: str
) -> None:
    report = _ebook(_candidate("catalogue"), authors=(odd,))
    provider = report.providers[0]
    record = provider_candidate_level_admission(
        report, provider, provider.candidates[0], level
    )

    assert record is None or record.admission is None


@pytest.mark.parametrize("credit", ("", " - Example Audio"), ids=("name", "credit"))
@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
def test_an_audiobook_with_such_an_author_is_still_found_by_its_asin(
    odd: str, credit: str
) -> None:
    """The ASIN alone proves it, and the producer's credit is read past."""
    hidden = odd.removeprefix("Dark")
    report = _own_asin_audiobook(authors=(f"Corin Halloway{hidden}{credit}",))

    assert _filled(_preview(report)) == _ALL_FILLED


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
@pytest.mark.parametrize("source", ["Real Tigers", "The Real Tigers", "Reel Tigers"])
def test_a_library_subtitle_or_series_with_a_hidden_character_stops_nothing(
    source: str, odd: str
) -> None:
    """Each is compared with every title a source offers in the title's place."""
    record = _candidate("catalogue", title=source)
    plain = _offered(_ebook(record), "title")

    assert _offered(_ebook(record, subtitle=f"A {odd} Novel"), "title") == plain
    report = _ebook(record)
    fields = tuple(
        TargetField(
            TargetDestination.SERIES, TargetFieldState.VALUE, (TargetSeries(odd, "3"),)
        )
        if field.destination is TargetDestination.SERIES
        else field
        for field in report.target.fields
    )
    held = MetadataReport.create(
        target=replace(report.target, fields=fields),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
    )
    assert _offered(held, "title") == plain


@pytest.mark.parametrize("odd", _ODD, ids=_ODD_IDS)
def test_the_owner_can_correct_such_an_author(tmp_path: Path, odd: str) -> None:
    stored = "Ada Example" + odd.removeprefix("Dark")
    store = OwnerStore(
        tmp_path,
        isbn_title_report(
            current="Example Title",
            titles=("Example Title", "Example Title"),
            local_authors=("Ada Example",),
            target_authors=(stored,),
            each_provider_authors=(("Ada Example",), ("Ada Example",)),
        ),
    )
    try:
        decided = store.decide(
            "owner_entered",
            {"kind": "list", "value": ["Ada Example"]},
            destination="authors",
        )
        plan = store.plan(decided).plan
        assert (plan.pre_value, plan.desired_value) == ([stored], ["Ada Example"])
        assert store.service.apply(plan.plan_id).state == "verified"
    finally:
        store.close()
