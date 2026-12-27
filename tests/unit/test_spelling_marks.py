"""Titles and names that hold an invisible spelling mark (#2554, #2581).

A soft hyphen, a zero-width non-joiner or joiner, a word joiner or a byte
order mark is part of how a name is spelled in several scripts. The value is
kept as spelled; comparisons and keys read it as if the mark were not there;
a value made of marks alone shows nothing and is refused like an empty one.
"""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    _entry as catalogue_entry,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.review_cases import (
    _review_search_pattern as search_pattern,
)
from mechanical_librarian.adapters.persistence.schema import _review_casefold
from mechanical_librarian.adapters.providers import (
    audnexus_metadata,
    hardcover_metadata,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    GenerateMetadataReport,
    InspectionResult,
    ReportRepository,
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.domain import proposal_set, work_identity
from mechanical_librarian.domain.evidence_bounds import (
    SPELLING_MARKS,
    EvidenceValueError,
    validate_projection_text,
    without_spelling_marks,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    ReportValueError,
    TargetDestination,
    TargetField,
    TargetFieldState,
    normalize_file_title,
    normalize_title,
    title_key,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.evidence_led_titles import _fields as title_fields
from tests.support.metadata_report_doubles import (
    FakeInspector,
    FakeReportRepository,
    FakeTarget,
)
from tests.support.proposal_evidence import _claim, _fields, _provider, _report

# One spelled name per mark, each beside the same name without it.
_SPELLED = (
    pytest.param("کتاب\u200cهای برج", "کتابهای برج", id="persian_non_joiner"),
    pytest.param("ශ්\u200dරී ලංකා", "ශ්රී ලංකා", id="sinhala_joiner"),
    pytest.param("Donau\u00addampf\u00adschiff", "Donaudampfschiff", id="soft_hyphen"),
    pytest.param("Turm\u2060saga", "Turmsaga", id="word_joiner"),
    pytest.param("\ufeffTurmsaga", "Turmsaga", id="byte_order_mark"),
    pytest.param(
        "\u05e1\u05e4\u05e8 2\u200f", "\u05e1\u05e4\u05e8 2", id="right_to_left_mark"
    ),
    pytest.param(
        "Book\u200e \u05e1\u05e4\u05e8",
        "Book \u05e1\u05e4\u05e8",
        id="left_to_right_mark",
    ),
    pytest.param(
        "\u0643\u062a\u0627\u0628\u061c 2",
        "\u0643\u062a\u0627\u0628 2",
        id="arabic_letter_mark",
    ),
)

_MOUNT = MediaMountConfiguration("books", "/library", "/media", True)


def _item() -> dict[str, object]:
    """One Audiobookshelf ebook item, as the catalogue reads it."""
    return {
        "id": "item-1",
        "libraryId": "library-1",
        "updatedAt": 1,
        "media": {
            "metadata": {"title": "Title", "authors": [{"name": "Ada"}]},
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode",
                "metadata": {"relPath": "books/title.epub", "size": 7},
            },
        },
    }


_LIBRARY = LibraryConfiguration("books", "primary", "library-1", "ebook", "books", ())


def test_the_marks_are_the_eight_spelling_characters() -> None:
    assert sorted(SPELLING_MARKS) == [
        "\u00ad",
        "\u061c",
        "\u200c",
        "\u200d",
        "\u200e",
        "\u200f",
        "\u2060",
        "\ufeff",
    ]
    assert all(unicodedata.category(mark) == "Cf" for mark in SPELLING_MARKS)


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_a_spelled_title_is_kept_and_keys_as_the_plain_one(
    spelled: str, plain: str
) -> None:
    assert normalize_title(spelled) == spelled
    assert title_key(spelled) == title_key(plain)
    assert title_key(spelled.upper()) == title_key(plain.lower())


@pytest.mark.parametrize(
    "value", ["\u200d", "\u00ad\u2060", " \u200c ", "\ufeff", "\u200f", "\u200e\u061c"]
)
def test_marks_alone_show_nothing_and_are_refused(value: str) -> None:
    with pytest.raises(ReportValueError):
        normalize_title(value)
    with pytest.raises(EvidenceValueError):
        validate_projection_text(value, "value", 64)


@pytest.mark.parametrize("mark", ["\u200b", "\u202e", "\u2066", "\u00a0\u200b"])
def test_other_invisible_characters_are_still_refused(mark: str) -> None:
    with pytest.raises(ReportValueError):
        normalize_title(f"Turm{mark}saga")


def test_an_epub_title_drops_soft_hyphens_and_keeps_other_marks() -> None:
    # Aidan's choices for EPUB titles: drop a soft hyphen (#2522), keep the
    # other spelling marks as spelled (#2554), leave out any other invisible
    # character.
    assert normalize_file_title("Donau\u00addampf") == "Donaudampf"
    assert normalize_file_title("کتاب\u200cهای") == "کتاب\u200cهای"
    assert normalize_file_title("Turm\u2060saga") == "Turm\u2060saga"
    assert normalize_file_title("Turm\u200bsaga") is None
    assert normalize_file_title("\u00ad\u200d") is None


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_a_library_title_with_a_mark_is_listed_as_spelled(
    tmp_path: Path, spelled: str, plain: str
) -> None:
    detail = _item()
    media = cast(dict, detail["media"])
    cast(dict, media["metadata"])["title"] = spelled
    cast(dict, cast(dict, media["ebookFile"])["metadata"])["path"] = (
        "/media/books/title.epub"
    )
    entry = catalogue_entry(
        "primary",
        _LIBRARY,
        _MOUNT,
        {"id": "item-1", "libraryId": "library-1", "updatedAt": 1},
        detail,
    )
    repository = open_repository(tmp_path / "state.sqlite3")
    try:
        repository.request_review_scan("primary", "books", "library-1", "f" * 64, 10)
        discovery = repository.claim_review_pipeline_action(11)
        assert discovery is not None
        repository.complete_review_discovery(discovery, 1, "a" * 64, (entry,), 12)
        work = repository._connection.execute(
            "SELECT item_id FROM review_preparation_work"
        ).fetchall()
    finally:
        repository.close()
    assert (entry.title, entry.eligible, len(work)) == (spelled, True, 1)


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_a_library_author_with_a_mark_is_prepared(spelled: str, plain: str) -> None:
    snapshot = TargetSnapshot(
        "ebook",
        "Turmsaga",
        (TargetFile("a" * 64, "book.epub", "epub"),),
        fields=title_fields(
            "Turmsaga",
            authors=TargetField(
                TargetDestination.AUTHORS, TargetFieldState.VALUE, (spelled,)
            ),
        ),
    )
    reports = FakeReportRepository()
    GenerateMetadataReport(
        target=FakeTarget([snapshot, snapshot]),
        inspector=FakeInspector(InspectionResult("c" * 64, ())),
        repository_factory=lambda: cast("ReportRepository", reports),
        providers=(),
        connection=TargetConnectionConfiguration(
            "primary", "https://example.invalid", "/private/target"
        ),
        library=LibraryConfiguration(
            "ebooks", "primary", "library-id", "ebook", "books", ()
        ),
        mount=MediaMountConfiguration("books", "/media", "/library", True),
        limits=ReportLimits(),
    ).run("item-1", 0)
    (stored,) = reports.values.values()
    authors = next(
        field
        for field in json.loads(stored)["target"]["fields"]
        if field["destination"] == "authors"
    )
    assert authors["value"] == [spelled]


@pytest.mark.parametrize(
    "kind,role",
    [
        (ClaimKind.CREATOR, "author"),
        (ClaimKind.CONTRIBUTOR, "narrator"),
        (ClaimKind.GENRE, None),
        (ClaimKind.SERIES, None),
    ],
)
@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_a_source_name_with_a_mark_is_weighed_not_failed(
    kind: ClaimKind, role: str | None, spelled: str, plain: str
) -> None:
    claim = _claim(
        "catalogue",
        "edition-1",
        kind,
        spelled,
        scope=ClaimScope.WORK,
        role=role,
    )
    title = _claim(
        "catalogue", "edition-1", ClaimKind.TITLE, "Turmsaga", scope=ClaimScope.WORK
    )
    report = _report(
        fields=_fields("Turmsaga"),
        providers=(_provider("catalogue", "edition-1", (title, claim)),),
    )
    # The source name is weighed; it no longer stops the whole book.
    assert evaluate_report(report).results


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_providers_keep_a_name_as_spelled(spelled: str, plain: str) -> None:
    assert audnexus_metadata._field(ClaimKind.GENRE, spelled) == (
        FieldState.VALID,
        spelled,
    )
    assert hardcover_metadata._text(spelled, 512) == spelled
    with pytest.raises(ValueError):
        hardcover_metadata._text("\u200d", 512)
    with pytest.raises(ValueError):
        hardcover_metadata._text("Turm\u200bsaga", 512)


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_every_comparison_reads_the_spelled_name_as_the_plain_one(
    spelled: str, plain: str
) -> None:
    assert work_identity._comparison_text(spelled) == work_identity._comparison_text(
        plain
    )
    assert work_identity._identity_tokens(spelled) == work_identity._identity_tokens(
        plain
    )
    assert work_identity._relation_tokens(spelled) == work_identity._relation_tokens(
        plain
    )
    assert proposal_set._bibliographic_tokens(
        spelled
    ) == proposal_set._bibliographic_tokens(plain)
    assert _review_casefold(spelled) == _review_casefold(plain)


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_library_search_finds_a_spelled_name_by_its_plain_spelling(
    spelled: str, plain: str
) -> None:
    stored = _review_casefold(spelled)
    for typed in (plain, spelled):
        _, pattern = search_pattern(typed)
        assert pattern.strip("%") in stored


def test_two_authors_differing_only_by_a_mark_are_one_author() -> None:
    names = ("Ada Bei\u00adspiel", "Ada Beispiel")
    assert len({title_key(name) for name in names}) == 1
    assert without_spelling_marks(names[0]) == names[1]


@pytest.mark.parametrize("title", ["Real Tigers", "Real Ti\u00adgers"])
def test_a_marked_library_title_still_backs_its_work_lookup(title: str) -> None:
    """A WORK lane planned from the library's title and author is target
    backed whether or not the title is spelled with a soft hyphen (#2554)."""
    from mechanical_librarian.application.metadata_report import (
        MetadataLookup,
        ProviderLaneResult,
        metadata_discovery_plan,
        provider_observation,
        qualify_provider_observation,
    )
    from mechanical_librarian.domain.metadata_report import (
        FileFacts,
        LocalClaim,
        MetadataReport,
        ProviderCandidate,
        ProviderObservation,
        ProviderQueryKind,
        ProviderStatus,
        TargetFacts,
    )
    from mechanical_librarian.domain.proposal_set import (
        _target_backed_lookup_contains,
    )
    from mechanical_librarian.domain.work_identity import (
        WorkDispatchLineage,
        work_query_ladder,
    )

    authors = ("Mick Herron",)
    fields = _fields(
        title,
        authors=TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors),
    )
    local_title = LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed=title,
        canonical=title,
        excerpt=title,
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
        basis="target_metadata",
    )
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", title, (), fields=fields), (local_title,)
    ).lanes[0]
    candidate = ProviderCandidate(
        "edition",
        "work",
        (
            _claim(
                "open-connection",
                "edition",
                ClaimKind.TITLE,
                title,
                scope=ClaimScope.WORK,
            ),
            _claim(
                "open-connection",
                "edition",
                ClaimKind.CREATOR,
                authors[0],
                scope=ClaimScope.WORK,
                role="author",
            ),
        ),
    )
    qualified = qualify_provider_observation(
        ProviderObservation(
            "open-connection",
            ProviderStatus.CANDIDATES,
            (),
            (candidate,),
            ProviderQueryKind.WORK,
            "open_library",
            dispatch_lineage=WorkDispatchLineage.from_query(
                work_query_ladder(title, authors)[0]
            ),
        ),
        MetadataLookup(ProviderQueryKind.WORK, (), title, authors),
    )
    observation = provider_observation(
        "open-connection",
        (
            ProviderLaneResult(
                lane,
                qualified.status,
                qualified.candidates,
                dispatch_lineage=qualified.dispatch_lineage,
                transformation_lineage=qualified.transformation_lineage,
            ),
        ),
        authority="open_library",
    )
    report = MetadataReport.create(
        target=TargetFacts("primary", "ebooks", "item-1", fields),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(local_title,),
        local_reasons=("opening_matter_isbn",),
        providers=(observation,),
    )
    replayed = MetadataReport.from_json(report.to_json())
    retained = replayed.providers[0]
    assert _target_backed_lookup_contains(replayed, retained, retained.candidates[0])
    assert evaluate_report(replayed).results


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_an_owner_link_anchor_keeps_a_marked_name(spelled: str, plain: str) -> None:
    from mechanical_librarian.domain.metadata_report import OwnerLinkFacts

    facts = OwnerLinkFacts(
        "ebook", "work", "hardcover", "4321", "admitted", anchor=(spelled, (spelled,))
    )
    assert facts.anchor == (spelled, (spelled,))
    with pytest.raises(ReportValueError):
        OwnerLinkFacts(
            "ebook",
            "work",
            "hardcover",
            "4321",
            "admitted",
            anchor=(plain, (spelled, plain)),
        )


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_a_sidecar_name_keys_as_the_plain_name(spelled: str, plain: str) -> None:
    from mechanical_librarian.domain.audio_sidecar_association import _text_key

    assert _text_key(spelled) == _text_key(plain) is not None


def test_a_title_component_of_marks_alone_preserves_no_series() -> None:
    """A valid title can end in a bracket holding marks alone; its component
    then matches no series name, and the evaluation goes on (#2554)."""
    from mechanical_librarian.domain.metadata_report import TargetSeries

    series = TargetField(
        TargetDestination.SERIES,
        TargetFieldState.VALUE,
        (TargetSeries("The Sequence", None),),
    )
    report = _report(fields=_fields("Foo (\u00ad)", series=series))
    targets = {field.destination: field for field in report.target.fields}
    assert normalize_title("Foo (\u00ad)") == "Foo (\u00ad)"
    for component in ("\u00ad", "\u200d", "The Se\u2060quence"):
        preserved = proposal_set._series_component_is_preserved(
            component, report, targets
        )
        assert preserved is (component == "The Se\u2060quence")


def test_a_marked_target_title_is_not_an_explicit_contradiction() -> None:
    """The level path compares the title queries with marks folded on both
    sides, as it does without them."""
    from mechanical_librarian.domain.metadata_report import (
        ProviderCandidate,
        WorkIdentityContradiction,
        provider_candidate_work_identity_contradiction,
    )

    record = ProviderCandidate(
        "record-1",
        "work-0000000001",
        (
            _claim(
                "hardcover",
                "record-1",
                ClaimKind.TITLE,
                "Synthetic Title",
                scope=ClaimScope.WORK,
            ),
            _claim(
                "hardcover",
                "record-1",
                ClaimKind.CREATOR,
                "R.F. Example",
                scope=ClaimScope.WORK,
                role="author",
                order=1,
            ),
        ),
    )
    for title in ("Synthetic Title", "Syn\u00adthetic Title", "Synthetic\u200d Title"):
        assert (
            provider_candidate_work_identity_contradiction(
                record, title, ("R. F. Example",), fold_initials=True
            )
            is WorkIdentityContradiction.UNAVAILABLE
        ), ascii(title)


@pytest.mark.parametrize(
    "title", ["Foo: \u00ad", "Foo: \u200d\u2060", "\u00ad: Foo", "Foo (\u00ad)"]
)
def test_a_title_part_of_marks_alone_is_no_component(title: str) -> None:
    """A valid title can hold a subtitle or bracket of marks alone; that part
    is no subtitle segment or series name, so nothing keys it (#2554)."""
    assert normalize_title(title) == title
    assert all(
        match.preserved_component is None
        or without_spelling_marks(match.preserved_component).strip()
        for match in work_identity.work_title_election_matches(title, ())
    )
    proposal_set.subtitle_segment_evidence(
        _report(
            providers=(
                _provider(
                    "catalogue",
                    "edition-1",
                    (
                        _claim(
                            "catalogue",
                            "edition-1",
                            ClaimKind.TITLE,
                            title,
                            scope=ClaimScope.WORK,
                        ),
                    ),
                ),
            )
        ),
        "foo",
    )


@pytest.mark.parametrize(
    "credit", ["\u00ad - GraphicAudio", "\u200d\u2060 \u2014 Graphic Audio"]
)
def test_marks_before_a_producer_suffix_are_no_name(credit: str) -> None:
    """A credit whose name before the producer suffix is marks alone is
    compared as it stands, never by an empty name (#2554, #1880)."""
    from mechanical_librarian.domain.metadata_report import (
        TargetFacts,
        target_work_identity_context,
    )

    assert (
        work_identity.split_credit_suffix(
            credit, work_identity.PRODUCER_CREDIT_SUFFIXES
        )
        is None
    )
    assert work_identity.comparison_author(credit) == credit
    target = TargetFacts(
        "primary",
        "ebooks",
        "item-1",
        _fields(
            "Dune",
            authors=TargetField(
                TargetDestination.AUTHORS, TargetFieldState.VALUE, (credit,)
            ),
        ),
    )
    target_work_identity_context(target)


_TAIL_MARKS = ("\u200f", "\u200e", "\u00ad", "\u200d")


@pytest.mark.parametrize("mark", _TAIL_MARKS)
@pytest.mark.parametrize(
    "family,title,clean",
    [
        ("bracket_source_tag", "Title [retail]", "Title"),
        ("edition_label", "Title - 2nd Edition", "Title"),
        ("parenthesized_year", "Title (2001)", "Title"),
        ("parenthesized_series_name", "Title (Saga)", "Title"),
        ("trailing_series_sequence", "Title, Book 2", "Title"),
    ],
)
def test_a_mark_after_a_title_tail_still_lets_it_be_read(
    mark: str, family: str, title: str, clean: str
) -> None:
    """A right-to-left mark after a closing bracket is how many Hebrew and
    Arabic titles end; the tail is still read, with the mark before it or
    after it."""
    from mechanical_librarian.domain.work_identity import (
        WorkTitleTransformationFamily,
        apply_work_title_transformation,
    )

    kind = WorkTitleTransformationFamily(family)
    assert apply_work_title_transformation(kind, title, ("Ada",)) == clean
    for marked in (
        title + mark,
        title.replace(" (", f" {mark}("),
        title.replace(" [", f" {mark}["),
    ):
        assert apply_work_title_transformation(kind, marked, ("Ada",)) == clean, ascii(
            marked
        )


@pytest.mark.parametrize("mark", _TAIL_MARKS)
def test_an_election_reads_a_marked_tail(mark: str) -> None:
    from mechanical_librarian.domain.work_identity import (
        direct_work_title_election_matches,
    )

    def cleaned(value: str) -> list[str]:
        return sorted(
            title_key(match.clean_title)
            for match in direct_work_title_election_matches(value, ())
        )

    def exact(value: str) -> list[str]:
        return sorted(
            match.clean_title for match in direct_work_title_election_matches(value, ())
        )

    for title in ("Title (Book 1)", "Dune (Unabridged)", "Title [retail]"):
        assert cleaned(title), title
        for marked in (
            title + mark,
            title.replace(" (", f" {mark}("),
            title.replace(" [", f" {mark}["),
        ):
            assert exact(marked) == exact(title), ascii(marked)


@pytest.mark.parametrize("mark", _TAIL_MARKS)
def test_a_marked_series_label_is_still_a_label(mark: str) -> None:
    from mechanical_librarian.domain.proposal_set import subtitle_restates_series
    from mechanical_librarian.domain.work_identity import (
        other_language_position,
        series_label_name,
        series_label_segment,
    )

    for label in ("Saga #3", "Saga No. 4", "Saga, Book 2"):
        for marked in (
            label + mark,
            mark + label,
            label.replace(" #", f" {mark}#").replace(" No.", f" {mark}No."),
        ):
            assert series_label_segment(marked), ascii(marked)
            assert series_label_name(marked) == "Saga", ascii(marked)
    for position in ("#4", "Book 2"):
        assert series_label_segment(mark + position), ascii(position)
        assert series_label_name(mark + position) == "", ascii(position)
    assert other_language_position("Saga Band 3" + mark)
    for subtitle in ("Saga 4", "Saga #2", "A Saga Novel", "The Saga Story"):
        for marked in (subtitle + mark, mark + subtitle):
            assert subtitle_restates_series(marked, ("Saga",)), ascii(marked)


def test_library_search_keys_collapse_space_around_a_mark() -> None:
    assert _review_casefold("a \u200f b") == _review_casefold("a b") == "a b"
    assert _review_casefold("\u200f Title") == _review_casefold("Title \u200f")
    assert _review_casefold(_review_casefold("a \u200f b")) == "a b"
    _, pattern = search_pattern("a \u200f b")
    assert pattern == "%a b%"
    # A letter that folds away between two spaces leaves one space (#2790).
    title = "نور \u0640 القمر"
    _, pattern = search_pattern(title)
    assert pattern == f"%{_review_casefold(title)}%" == "%نور القمر%"


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_an_audiobook_series_keys_as_the_plain_series(spelled: str, plain: str) -> None:
    from mechanical_librarian.domain.audiobook_corroboration import _series_key

    assert _series_key(spelled) == _series_key(plain)


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_searched_text_folds_the_marks(spelled: str, plain: str) -> None:
    """Library, Activity and History search share one fold."""
    from mechanical_librarian.domain.search_fold import search_fold

    assert search_fold(spelled) == search_fold(plain)
    assert search_fold(search_fold(spelled)) == search_fold(spelled)


@pytest.mark.parametrize("spelled,plain", _SPELLED)
def test_a_provider_is_asked_for_the_plain_spelling(spelled: str, plain: str) -> None:
    """A WORK query never carries a mark, and a mark adds no rung."""
    from mechanical_librarian.domain.work_identity import work_query_ladder

    marked = work_query_ladder(spelled, (spelled,))
    assert marked == work_query_ladder(plain, (plain,))
    assert not any(
        mark in text
        for query in marked
        for text in (query.title, *query.authors)
        for mark in SPELLING_MARKS
    )
