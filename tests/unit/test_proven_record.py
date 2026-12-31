"""One proven record fills an empty series, description or genres field (#1311).

Each rule and refusal of `domain/proven_record.py`, for ebooks and audiobooks,
through the real proposal set and rich preview (and, for the adviser, the
description advice input). Every report is synthetic.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any

import pytest

from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceInput,
    DescriptionPreferences,
)
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    ProviderCandidate,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderQueryKind,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    LevelEvidence,
    evaluate_report,
    provider_candidate_represents_target_series_work,
    provider_candidate_represents_target_work,
)
from mechanical_librarian.domain.proven_record import (
    REFUSAL_PRECEDENCE,
    decorated_isbn_proof,
    first_refusal,
    own_identifier_lookup,
    proven_record_refusal,
    record_contradicts_book,
    record_proves_book,
)
from mechanical_librarian.domain.rich_metadata_preview import (
    RichFieldPreview,
    compile_rich_metadata_preview,
)
from mechanical_librarian.domain.shadow_outcome import (
    _rich_field_outcome,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.owner_links import LINKED_AUTHOR
from tests.support.proposal_evidence import _claim
from tests.support.proven_record_reports import (
    _AGREEING_BESIDE_THE_LINK,
    _DESCRIPTION,
    _GENRES,
    _SERIES,
    _TITLE,
    _audio_product,
    _audio_record,
    _audiobook,
    _candidate,
    _ebook,
    _linked,
    _looked_up_ebook,
    _own_asin_audiobook,
    _records,
    _under_an_unread_link,
)

LINKED_NOVEL = "Linked Title: A Novel"
_FIELDS = ("series", "description_fill", "genres")


def _preview(report: MetadataReport) -> dict[str, tuple[object, ...]]:
    options = dict(MetadataPolicyProfile.builtin().options)
    options.update(
        {
            "description_fill": "safe_plain_text",
            "genres": "fill_empty",
            "series": "source_order",
        }
    )
    destinations = dict(MetadataPolicyProfile.builtin().destinations)
    destinations.update({field: "automatic" for field in _FIELDS})
    policy = resolve_policy(
        MetadataPolicyProfile.create("One proven record", options, destinations),
        report.target.library,
    )
    proposal = evaluate_report(report, policy.resolved_id, destinations)
    return {
        field.field: (field.outcome, field.reason, field.desired_value)
        for field in compile_rich_metadata_preview(
            policy, report, proposal, starter_genre_list()
        ).fields
        if field.field in _FIELDS
    }


def _filled(fields: dict[str, tuple[object, ...]]) -> dict[str, str]:
    return {field: str(value[0]) for field, value in fields.items()}


_ALL_FILLED = {field: "projected" for field in _FIELDS}


def _media(
    medium: str, *others: ProviderCandidate, **options: object
) -> MetadataReport:
    if medium == "ebook":
        return _ebook(_candidate("catalogue"), *others, **options)  # type: ignore[arg-type]
    return _audiobook(*others, **options)  # type: ignore[arg-type]


def _other(medium: str, **claims: object) -> ProviderCandidate:
    return (
        _candidate("other-0", **claims)  # type: ignore[arg-type]
        if medium == "ebook"
        else _audio_record("other-0", **claims)
    )


_MEDIA = pytest.mark.parametrize("medium", ("ebook", "audiobook"))


# ------------------------------------------------------------------- rule 1


@_MEDIA
def test_one_proven_record_fills_every_empty_field(medium: str) -> None:
    fields = _preview(_media(medium))

    assert _filled(fields) == _ALL_FILLED
    assert fields["series"][2] == ({"name": _SERIES[0], "sequence": _SERIES[1]},)
    assert fields["genres"][2] == _GENRES
    assert fields["description_fill"][2] == _DESCRIPTION


@_MEDIA
def test_an_agreeing_unprovable_record_neither_proves_nor_blocks(medium: str) -> None:
    """The case main refused as `target_work_applicability_unproved`."""
    agreeing = _other(medium)

    assert _filled(_preview(_media(medium, agreeing))) == _ALL_FILLED


def test_an_unprovable_record_alone_proves_nothing() -> None:
    fields = _preview(_ebook(None, _candidate("other-0")))

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", "target_work_applicability_unproved") for field in _FIELDS
    }


@_MEDIA
def test_a_contradicting_record_stating_the_same_value_blocks_it(medium: str) -> None:
    contradicting = _other(medium, title="Different Book", author="Other Author")

    fields = _preview(_media(medium, contradicting))

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", "target_work_contradicted") for field in _FIELDS
    }


@pytest.mark.parametrize(
    "state",
    (TargetFieldState.MISSING, TargetFieldState.NULL, TargetFieldState.EMPTY),
    ids=("missing", "null", "empty"),
)
def test_one_proven_record_fills_each_empty_target_state(
    state: TargetFieldState,
) -> None:
    fields = _preview(_ebook(_candidate("catalogue"), empty=state))

    assert _filled(fields) == _ALL_FILLED


@_MEDIA
def test_an_unprovable_description_no_longer_competes(medium: str) -> None:
    """Only descriptions a proven record states take part in the choice."""
    other = _other(
        medium,
        description="Another description of some length for another edition.",
    )

    fields = _preview(_media(medium, other))

    assert fields["description_fill"][:3] == ("projected", None, _DESCRIPTION)


@_MEDIA
def test_an_unprovable_different_genre_list_still_competes(medium: str) -> None:
    """No source may disagree: a different list leaves the choice open."""
    other = _other(medium, genres=("Romance",))

    fields = _preview(_media(medium, other))

    assert fields["genres"][:3] == ("abstain", "ambiguous_evidence", None)
    assert fields["description_fill"][0] == "projected"


@_MEDIA
def test_a_different_series_from_any_source_still_abstains(medium: str) -> None:
    other = _other(medium, series=("Other Series", "1"))

    outcome, reason, _ = _preview(_media(medium, other))["series"]

    assert (outcome, reason) == ("abstain", "series_conflicting_membership")


# ------------------------------------------------------------------- rule 3


def test_a_failed_lookup_the_value_depends_on_abstains() -> None:
    fields = _preview(_ebook(_candidate("catalogue"), failed_lookup=True))

    assert {field: value[:2] for field, value in fields.items()} == {
        "series": ("abstain", "series_provider_failure_isbn"),
        "description_fill": ("abstain", "provider_failure_isbn"),
        "genres": ("abstain", "provider_failure_isbn"),
    }


def test_a_failed_audiobook_lookup_the_value_depends_on_abstains() -> None:
    fields = _preview(_audiobook(failed_lookup=True))

    assert {field: value[:2] for field, value in fields.items()} == {
        "series": ("abstain", "series_provider_failure_asin"),
        "description_fill": ("abstain", "provider_failure_asin"),
        "genres": ("abstain", "provider_failure_asin"),
    }


# ----------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("title", "sequence", "reason"),
    (
        ("Real Tigers Omnibus", "3", "series_position_in_collection"),
        ("Real Tigers and Two More Books", "3", "series_position_in_collection"),
        ("Real Tigers Trilogy", "3", "series_position_in_collection"),
        ("Real Tigers Box Set", "2.5", "series_position_in_collection"),
        ("Real Tigers Omnibus", "1-3", None),
        ("Real Tigers Omnibus", None, None),
    ),
    ids=("omnibus", "books_word", "trilogy", "box_set", "range_offer", "no_position"),
)
def test_a_collection_title_refuses_one_books_position(
    title: str, sequence: str | None, reason: str | None
) -> None:
    report = _ebook(
        _candidate("catalogue", title=title, series=("Slough House", sequence)),
        title=title,
    )

    outcome, recorded, _ = _preview(report)["series"]

    assert (outcome, recorded) == (
        ("abstain", reason) if reason is not None else ("projected", None)
    )


def test_a_book_range_title_never_fills_one_position() -> None:
    """A range in the title already leaves no safe combination (#1746)."""
    title = "Real Tigers Books 1-3"
    report = _ebook(_candidate("catalogue", title=title), title=title)

    assert _preview(report)["series"][0] == "abstain"


def test_an_audiobook_collection_title_refuses_one_books_position() -> None:
    title = "Synthetic Journey Omnibus"
    report = _audiobook(target_title=title, product=_audio_product(title=title))

    assert _preview(report)["series"][:2] == (
        "abstain",
        "series_position_in_collection",
    )


@pytest.mark.parametrize(
    ("where", "text"),
    (
        ("title", "Real Tigers: Prologue"),
        ("title", "Real Tigers Part 2"),
        ("subtitle", "An Excerpt"),
        ("record_subtitle", "Free Sample"),
        ("record_edition", "Sampler"),
    ),
    ids=(
        "prologue_title",
        "part_title",
        "excerpt_subtitle",
        "sample_record",
        "sampler_edition",
    ),
)
def test_a_part_of_a_book_refuses_every_field(where: str, text: str) -> None:
    if where == "title":
        report = _ebook(_candidate("catalogue", title=text), title=text)
    elif where == "subtitle":
        report = _ebook(_candidate("catalogue"), subtitle=text)
    elif where == "record_subtitle":
        report = _ebook(_candidate("catalogue", subtitle=text))
    else:
        report = _ebook(
            _candidate(
                "catalogue",
                evidence=(
                    ProviderEvidence(
                        ProviderEvidenceKind.EDITION_STATEMENT, text, ClaimScope.EDITION
                    ),
                ),
            )
        )

    fields = _preview(report)

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", "book_part_or_excerpt") for field in _FIELDS
    }


@pytest.mark.parametrize(
    ("title", "filled"),
    (
        ("Part-Time Spies", True),
        ("A Part\u2011Time Life", True),
        ("Real Tigers Part Two", False),
        ("Real Tigers Part-Two", False),
        ("Real Tigers Part-II", False),
        ("Real Tigers Part\u2011Third", False),
        ("Real Tigers Part-2", False),
        ("Real Tigers, Part 2", False),
    ),
    ids=(
        "part_time",
        "part_time_nb_hyphen",
        "part_two",
        "part_two_hyphen",
        "part_roman_hyphen",
        "part_ordinal_nb_hyphen",
        "part_2_hyphen",
        "part_2",
    ),
)
def test_part_heading_a_hyphenated_word_names_no_part(title: str, filled: bool) -> None:
    report = _ebook(_candidate("catalogue", title=title), title=title)

    fields = _preview(report)

    if filled:
        assert _filled(fields) == _ALL_FILLED
    else:
        assert {field: value[:2] for field, value in fields.items()} == {
            field: ("abstain", "book_part_or_excerpt") for field in _FIELDS
        }


def test_an_audiobook_prologue_refuses_every_field() -> None:
    title = "Synthetic Journey: Prologue"
    fields = _preview(
        _audiobook(target_title=title, product=_audio_product(title=title))
    )

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", "book_part_or_excerpt") for field in _FIELDS
    }


@_MEDIA
@pytest.mark.parametrize(
    "shape",
    ({"role": "translator"}, {"role": "adapter"}, {"subtitle": "A Translation"}),
    ids=("translator", "adapter", "translation_subtitle"),
)
def test_an_agreeing_translation_or_adaptation_refuses(
    medium: str, shape: dict[str, str]
) -> None:
    fields = _preview(_media(medium, _other(medium, **shape)))

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", "source_translation_or_adaptation") for field in _FIELDS
    }


@_MEDIA
@pytest.mark.parametrize("title", ("Lost in Adaptation", "Translated from the Night"))
def test_a_name_that_holds_the_word_is_no_adaptation(medium: str, title: str) -> None:
    report = (
        _ebook(
            _candidate("catalogue", title=title),
            _candidate("other-0", title=title),
            title=title,
        )
        if medium == "ebook"
        else _audiobook(target_title=title, product=_audio_product(title=title))
    )

    assert _filled(_preview(report)) == _ALL_FILLED


def test_an_ebook_record_in_another_language_refuses() -> None:
    report = _ebook(
        _candidate("catalogue"), _candidate("other-0", language="fr"), language="en"
    )

    fields = _preview(report)

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", "candidate_language_differs") for field in _FIELDS
    }


def test_an_ebook_with_no_known_language_refuses_no_language() -> None:
    report = _ebook(_candidate("catalogue"), _candidate("other-0", language="fr"))

    assert _filled(_preview(report)) == _ALL_FILLED


def test_an_audiobook_record_in_another_language_refuses_its_series_only() -> None:
    """Its description and genres keep #1317's gate, which leaves it out."""
    report = _audiobook(_audio_record("other-0", language="fr"), language="en")

    fields = _preview(report)

    assert fields["series"][:2] == ("abstain", "candidate_language_differs")
    assert fields["description_fill"][:3] == ("projected", None, _DESCRIPTION)
    assert fields["genres"][:3] == ("projected", None, _GENRES)
    assert _filled(_preview(_audiobook(_audio_record("other-0"), language="en"))) == (
        _ALL_FILLED
    )


@pytest.mark.parametrize(
    "shape",
    ("edition_translator", "translation_statement"),
)
def test_a_proven_record_naming_a_translation_still_refuses(shape: str) -> None:
    """Wider than the work-identity veto, which reads WORK-scope roles only.

    An edition of a translated novel, proven by its own ISBN, that names
    its translator at edition scope or states what it translates loses an
    empty fill while the book's language is unknown: it fails closed
    (#1311). `test_a_translation_in_the_books_language_fills` is the same
    record once both languages are known and agree.
    """
    proven = _candidate("catalogue")
    if shape == "edition_translator":
        proven = replace(
            proven,
            claims=(
                *proven.claims,
                _claim(
                    "catalogue",
                    "edition-1",
                    ClaimKind.CONTRIBUTOR,
                    "Other Person",
                    scope=ClaimScope.EDITION,
                    role="translator",
                    order=40,
                ),
            ),
        )
    else:
        proven = replace(
            proven,
            evidence=(
                ProviderEvidence(
                    ProviderEvidenceKind.TRANSLATION_STATEMENT,
                    "Translated from the Swedish",
                    ClaimScope.EDITION,
                ),
            ),
        )

    fields = _preview(_ebook(proven))

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", "source_translation_or_adaptation") for field in _FIELDS
    }


def _refusals(fields: dict[str, tuple[object, ...]], reason: str) -> bool:
    return {field: value[:2] for field, value in fields.items()} == {
        field: ("abstain", reason) for field in _FIELDS
    }


# --------------------------------------- amendment 1's narrowed refusals


@pytest.mark.parametrize(
    ("subtitle", "position"),
    (
        ("Slough House Part 3", "3"),
        ("Slough House Part Three", "3"),
        ("Slough House Part III", "3"),
        ("Slough House Part-3", "3"),
        ("Slough House Part 2.0", "2"),
    ),
    ids=("digit", "number_word", "roman", "hyphen", "decimal_position"),
)
def test_a_records_part_matching_its_own_series_position_fills(
    subtitle: str, position: str
) -> None:
    """Hardcover's "Sand Part 2: Out of No Man's Land" is book 2 of Sand."""
    report = _ebook(
        _candidate("catalogue", subtitle=subtitle, series=("Slough House", position))
    )

    fields = _preview(report)

    assert _filled(fields) == _ALL_FILLED
    assert fields["series"][2] == ({"name": "Slough House", "sequence": position},)


@pytest.mark.parametrize(
    ("subtitle", "series"),
    (
        ("Slough House Part 2", ("Slough House", "3")),
        ("Slough House Part Two", ("Slough House", "3")),
        ("Slough House Part", ("Slough House", "3")),
        ("Slough House Part 3: Prologue", ("Slough House", "3")),
        ("Slough House Part 3: Sampler", ("Slough House", "3")),
        ("Slough House Part 3.5", ("Slough House", "3")),
        ("Slough House Part 3-4", ("Slough House", "3")),
        ("Slough House Part 3 & 4", ("Slough House", "3")),
        ("Slough House Part Three of Four", ("Slough House", "3")),
    ),
    ids=(
        "other_position",
        "other_number_word",
        "no_number",
        "prologue",
        "sampler",
        "half_number",
        "range",
        "two_parts",
        "one_of_several",
    ),
)
def test_a_records_part_without_its_series_position_still_refuses(
    subtitle: str, series: tuple[str, str]
) -> None:
    report = _ebook(_candidate("catalogue", subtitle=subtitle, series=series))

    assert _refusals(_preview(report), "book_part_or_excerpt")


def test_a_records_part_with_no_series_still_refuses() -> None:
    report = _ebook(
        _candidate("catalogue", subtitle="Slough House Part 3", series=None)
    )

    fields = _preview(report)

    assert fields["description_fill"][:2] == ("abstain", "book_part_or_excerpt")
    assert fields["genres"][:2] == ("abstain", "book_part_or_excerpt")


def test_the_books_own_part_title_still_refuses_beside_a_matching_position() -> None:
    """Only a record's own title or subtitle is read against its series."""
    title = "Real Tigers Part 3"
    report = _ebook(_candidate("catalogue", title=title), title=title)

    fields = _preview(report)

    assert fields["series"][0] == "abstain"
    assert fields["description_fill"][:2] == ("abstain", "book_part_or_excerpt")
    assert fields["genres"][:2] == ("abstain", "book_part_or_excerpt")


def test_a_part_title_the_books_own_isbn_lookup_returned_fills() -> None:
    """The owner's case: "Sand Part 2: Out of No Man's Land" at position 2."""
    report = _looked_up_ebook(
        _candidate("lookup-0", title="Slough House Part 3: Real Tigers")
    )

    assert _filled(_preview(report)) == _ALL_FILLED
    refused = _looked_up_ebook(
        _candidate("lookup-0", title="Slough House Part 2: Real Tigers")
    )
    assert _refusals(_preview(refused), "book_part_or_excerpt")


@pytest.mark.parametrize(
    "subtitle",
    ("Slough House Part 3", "Slough House Part 2"),
    ids=("matching_position", "other_position"),
)
def test_an_audiobook_part_reads_its_records_series_position(subtitle: str) -> None:
    fields = _preview(_audiobook(product=_audio_product(subtitle=subtitle)))

    if subtitle.endswith("3"):
        assert _filled(fields) == _ALL_FILLED
    else:
        assert _refusals(fields, "book_part_or_excerpt")


@pytest.mark.parametrize(
    "lookup",
    (
        {"title": "Slough House: Real Tigers"},
        {"author": "M. Herron"},
        {"title": "Slough House Book 3"},
    ),
    ids=("franchise_prefix", "dotted_initials", "series_book_title"),
)
def test_a_record_the_books_own_isbn_lookup_returned_never_contradicts(
    lookup: dict[str, str],
) -> None:
    report = _looked_up_ebook(_candidate("lookup-0", **lookup))  # type: ignore[arg-type]
    looked_up = next(
        provider for provider in report.providers if provider.provider == "lookup-0"
    )

    assert own_identifier_lookup(report, looked_up, looked_up.candidates[0])
    assert _filled(_preview(report)) == _ALL_FILLED


@pytest.mark.parametrize(
    "lookup",
    ({"title": "Slough House: Real Tigers"}, {"author": "M. Herron"}),
    ids=("franchise_prefix", "dotted_initials"),
)
def test_the_same_record_no_identifier_lookup_returned_still_contradicts(
    lookup: dict[str, str],
) -> None:
    """A title search keeps no record its title or creators contradict.

    A report refuses a title-search lane holding one ("provider work identity
    lineage is inconsistent"), so the record here is one no lane of the
    book's returned, as an unlinked catalogue reports it.
    """
    report = _ebook(_candidate("catalogue"), _candidate("other-0", **lookup))  # type: ignore[arg-type]
    other = next(
        provider for provider in report.providers if provider.provider == "other-0"
    )

    assert not own_identifier_lookup(report, other, other.candidates[0])
    assert _refusals(_preview(report), "target_work_contradicted")


def test_a_series_book_title_against_the_books_own_asin_lookup_fills() -> None:
    """The owner's case: "Culture Book 8" where Audible names the book."""
    report = _own_asin_audiobook(target_title="Ember Tide Book 8")
    product = report.providers[0]

    assert own_identifier_lookup(report, product, product.candidates[0])
    assert _filled(_preview(report)) == _ALL_FILLED


def test_an_own_isbn_record_that_proves_nothing_leaves_the_empty_genres_alone() -> None:
    """Main reads it as another book: its list neither fills nor competes."""
    report = _looked_up_ebook(
        _candidate(
            "lookup-0",
            title="Different Book",
            author="Other Author",
            genres=("Romance",),
        )
    )
    looked_up = next(
        provider for provider in report.providers if provider.provider == "lookup-0"
    )

    assert own_identifier_lookup(report, looked_up, looked_up.candidates[0])
    assert not record_proves_book(report, looked_up, looked_up.candidates[0])
    assert _preview(report)["genres"][:3] == ("projected", None, _GENRES)


def test_an_own_asin_record_that_proves_the_book_still_competes_for_genres() -> None:
    """Main reads "Ember Tide Book 8" as another book; the ASIN proves it."""
    report = _own_asin_audiobook(
        _audio_other(title="Ember Tide Book 8", genres=("Romance",)),
        target_title="Ember Tide Book 8",
    )
    product = report.providers[0]

    assert own_identifier_lookup(report, product, product.candidates[0])
    assert record_proves_book(report, product, product.candidates[0])
    assert _preview(report)["genres"][:3] == ("abstain", "ambiguous_evidence", None)


def test_an_asin_the_target_only_asserts_is_not_the_books_own_lookup() -> None:
    """A target's ASIN names a product to look up and never settles identity."""
    asserted = _own_asin_audiobook(asin_basis="target_metadata")
    product = asserted.providers[0]

    assert not own_identifier_lookup(asserted, product, product.candidates[0])


def test_an_asin_lookup_a_title_search_fed_is_not_the_books_own_lookup() -> None:
    report = _audiobook()
    fed = next(
        provider for provider in report.providers if provider.provider == "audnexus"
    )

    assert fed.lanes and all(lane.kind is ProviderQueryKind.ASIN for lane in fed.lanes)
    assert not own_identifier_lookup(report, fed, fed.candidates[0])


def test_a_record_only_the_link_reached_is_not_the_books_own_lookup() -> None:
    report = _linked()

    assert not any(
        own_identifier_lookup(report, provider, candidate)
        for provider in report.providers
        if provider.provider == "open_library"
        for candidate in provider.candidates
    )


@_MEDIA
@pytest.mark.parametrize(
    "shape",
    ({"role": "translator"}, {"subtitle": "A Translation"}),
    ids=("translator", "translation_subtitle"),
)
def test_a_translation_in_the_books_language_fills(
    medium: str, shape: dict[str, str]
) -> None:
    """An English record of an English book that names its translator."""
    report = _media(medium, _other(medium, language="en", **shape), language="en")

    assert _filled(_preview(report)) == _ALL_FILLED


@pytest.mark.parametrize(
    ("record", "book"),
    ((None, "en"), ("fr", "en"), ("en", None)),
    ids=("record_states_none", "record_in_another", "book_language_unknown"),
)
def test_a_translation_outside_the_books_language_still_refuses(
    record: str | None, book: str | None
) -> None:
    report = _ebook(
        _candidate("catalogue"),
        _candidate("other-0", role="translator", language=record),
        language=book,
    )

    assert _refusals(_preview(report), "source_translation_or_adaptation")


@pytest.mark.parametrize(
    "shape",
    ("edition_translator", "translation_statement"),
)
def test_a_proven_translation_in_the_books_language_fills(shape: str) -> None:
    proven = _candidate("catalogue", language="en")
    if shape == "edition_translator":
        proven = replace(
            proven,
            claims=(
                *proven.claims,
                _claim(
                    "catalogue",
                    "edition-1",
                    ClaimKind.CONTRIBUTOR,
                    "Other Person",
                    scope=ClaimScope.EDITION,
                    role="translator",
                    order=40,
                ),
            ),
        )
    else:
        proven = replace(
            proven,
            evidence=(
                ProviderEvidence(
                    ProviderEvidenceKind.TRANSLATION_STATEMENT,
                    "Translated from the Swedish",
                    ClaimScope.EDITION,
                ),
            ),
        )

    assert _filled(_preview(_ebook(proven, language="en"))) == _ALL_FILLED


@_MEDIA
@pytest.mark.parametrize(
    "shape",
    ({"role": "adapter"}, {"subtitle": "An Adaptation"}),
    ids=("adapter", "adaptation_subtitle"),
)
def test_an_adaptation_in_the_books_language_still_refuses(
    medium: str, shape: dict[str, str]
) -> None:
    report = _media(medium, _other(medium, language="en", **shape), language="en")

    assert _refusals(_preview(report), "source_translation_or_adaptation")


_FRENCH_STORE = (
    ProviderEvidence(ProviderEvidenceKind.ASIN_MARKETPLACE, "fr", ClaimScope.EDITION),
)


def test_a_stated_language_outranks_the_store_for_a_series_only() -> None:
    """Audible's French store lists an English recording as `english`."""
    report = _audiobook(
        _audio_record("other-0", language="english", evidence=_FRENCH_STORE),
        language="eng",
    )
    other = next(
        provider for provider in report.providers if provider.provider == "other-0"
    )
    record = ((other, other.candidates[0]),)

    assert _filled(_preview(report)) == _ALL_FILLED
    assert proven_record_refusal(report, record, "series") != (
        "candidate_language_differs"
    )
    assert proven_record_refusal(report, record, "genres") == (
        "candidate_language_differs"
    )


def test_a_french_store_record_stating_no_language_still_refuses_a_series() -> None:
    report = _audiobook(
        _audio_record("other-0", evidence=_FRENCH_STORE), language="eng"
    )

    assert _preview(report)["series"][:2] == ("abstain", "candidate_language_differs")


def test_a_stated_language_outside_the_books_still_refuses_a_series() -> None:
    report = _audiobook(
        _audio_record("other-0", language="fr", evidence=_FRENCH_STORE),
        language="eng",
    )

    assert _preview(report)["series"][:2] == ("abstain", "candidate_language_differs")


# -------------------------- initials and a series-position library title


def test_initials_with_or_without_full_stops_never_contradict_an_ebook() -> None:
    """The owner's "George R R Martin" against "George R. R. Martin"."""
    authors = ("Mick R R Herron",)
    report = _ebook(
        _candidate("catalogue", author=authors[0]),
        _candidate("other-0", author="Mick R. R. Herron"),
        authors=authors,
    )

    assert _filled(_preview(report)) == _ALL_FILLED
    other = _ebook(
        _candidate("catalogue", author=authors[0]),
        _candidate("other-0", author="Other Author"),
        authors=authors,
    )
    assert _refusals(_preview(other), "target_work_contradicted")


def _audio_other(**claims: object) -> ProviderCandidate:
    values: dict[str, object] = {
        "title": "Ember Tide Protocol",
        "author": "Corin Halloway",
    }
    values.update(claims)
    return _audio_record("other-0", **values)


def test_initials_with_or_without_full_stops_never_contradict_an_audiobook() -> None:
    authors = ("Corin R R Halloway",)
    report = _own_asin_audiobook(
        _audio_other(author="Corin R. R. Halloway"), authors=authors
    )

    assert _filled(_preview(report)) == _ALL_FILLED
    other = _own_asin_audiobook(_audio_other(author="Other Author"), authors=authors)
    assert _refusals(_preview(other), "target_work_contradicted")
    initials = _own_asin_audiobook(
        _audio_other(author="Corin R. A. Halloway"), authors=authors
    )
    assert _refusals(_preview(initials), "target_work_contradicted")


@pytest.mark.parametrize(
    "title",
    ("Slough House Book 3", "Slough House, Book 3", "Slough House #3"),
    ids=("book", "comma_book", "hash"),
)
def test_a_series_position_title_agrees_with_the_records_own_series(
    title: str,
) -> None:
    """The owner's "Culture Book 8", which Audible calls "Matter"."""
    report = _ebook(
        _candidate("catalogue", title=title), _candidate("other-0"), title=title
    )

    assert _filled(_preview(report)) == _ALL_FILLED


@pytest.mark.parametrize(
    "title",
    ("Slough House 3", "Slough House Vol. 3", "Slough House, 3"),
    ids=("bare", "vol", "comma_bare"),
)
def test_a_series_title_without_book_or_hash_still_contradicts(title: str) -> None:
    """Only "Book N", ", Book N" and "#N" were accepted as a series title."""
    report = _ebook(
        _candidate("catalogue", title=title), _candidate("other-0"), title=title
    )

    assert _refusals(_preview(report), "target_work_contradicted")


def test_a_series_part_title_still_refuses_as_a_part() -> None:
    title = "Slough House Part 3"
    report = _ebook(
        _candidate("catalogue", title=title), _candidate("other-0"), title=title
    )

    assert all(value[0] == "abstain" for value in _preview(report).values())


@pytest.mark.parametrize(
    "claims",
    (
        {"series": ("Slough House", "4")},
        {"series": ("Other Series", "3")},
        {"author": "Other Author"},
    ),
    ids=("other_position", "other_series", "other_author"),
)
def test_a_series_position_title_still_contradicts_another_record(
    claims: dict[str, object],
) -> None:
    title = "Slough House Book 3"
    series = claims.get("series", _SERIES)
    report = _ebook(
        _candidate("catalogue", title=title, series=series),
        _candidate("other-0", **claims),  # type: ignore[arg-type]
        title=title,
    )

    assert _refusals(_preview(report), "target_work_contradicted")


def test_a_series_position_title_with_no_series_on_the_record_contradicts() -> None:
    title = "Slough House Book 3"
    report = _ebook(
        _candidate("catalogue", title=title, series=None),
        _candidate("other-0", series=None),
        title=title,
    )

    fields = _preview(report)

    assert fields["description_fill"][:2] == ("abstain", "target_work_contradicted")
    assert fields["genres"][:2] == ("abstain", "target_work_contradicted")


def test_an_audiobook_series_position_title_agrees_with_the_records_series() -> None:
    title = "Slough House Book 3"

    assert _filled(
        _preview(_own_asin_audiobook(_audio_other(), target_title=title))
    ) == (_ALL_FILLED)
    other = _own_asin_audiobook(
        _audio_other(series=("Slough House", "4")), target_title=title
    )
    fields = _preview(other)
    assert fields["description_fill"][:2] == ("abstain", "target_work_contradicted")
    assert fields["genres"][:2] == ("abstain", "target_work_contradicted")
    unstated = _own_asin_audiobook(_audio_other(series=None), target_title=title)
    assert _preview(unstated)["description_fill"][:2] == (
        "abstain",
        "target_work_contradicted",
    )


# ------------------------------------- a decorated title, its own ISBN (#2900)


def _decorated_proof(report: MetadataReport, provider: str = "catalogue") -> bool:
    observation = next(
        value for value in report.providers if value.provider == provider
    )
    return decorated_isbn_proof(report, observation, observation.candidates[0])


@pytest.mark.parametrize(
    "title",
    (
        "Real Tigers (Slough House Book 3)",
        "Real Tigers (Slough House, #3)",
        "Real Tigers: A Novel",
        "Real Tigers: A Thriller of Failed Spies",
        "Real Tigers (2016)",
    ),
    ids=("series_book", "series_number", "a_novel", "colon_blurb", "year"),
)
def test_a_decorated_library_title_its_own_isbn_record_proves_fills(
    title: str,
) -> None:
    report = _ebook(_candidate("catalogue"), title=title)

    assert _decorated_proof(report)
    fields = _preview(report)
    assert _filled(fields) == _ALL_FILLED
    assert fields["series"][2] == ({"name": _SERIES[0], "sequence": _SERIES[1]},)
    assert fields["description_fill"][2] == _DESCRIPTION


def test_a_decorated_record_title_never_proves_the_plain_library_title() -> None:
    """Only the book's own title may carry the decoration (#2900)."""
    report = _ebook(_candidate("catalogue", title="Real Tigers: A Novel"))

    assert not _decorated_proof(report)
    assert _refusals(_preview(report), "target_work_applicability_unproved")


@pytest.mark.parametrize(
    ("author", "authors"),
    (("Herron, Mick", ("Mick Herron",)), ("M. Herron", ("M Herron",))),
    ids=("surname_first", "dotted_initials"),
)
def test_the_decorated_proof_reads_authors_as_the_same_people(
    author: str, authors: tuple[str, ...]
) -> None:
    report = _ebook(
        _candidate("catalogue", author=author),
        title="Real Tigers: A Novel",
        authors=authors,
    )

    assert _decorated_proof(report)
    assert _filled(_preview(report)) == _ALL_FILLED


def test_the_decorated_proof_needs_the_same_authors() -> None:
    report = _ebook(
        _candidate("catalogue", author="Other Author"), title="Real Tigers: A Novel"
    )

    assert not _decorated_proof(report)
    assert _refusals(_preview(report), "target_work_applicability_unproved")


@pytest.mark.parametrize(
    "title",
    (
        "Real Tigers (Slough House Box Set)",
        "Real Tigers: The Omnibus",
    ),
    ids=("box_set", "omnibus"),
)
def test_an_omnibus_against_one_volume_never_proves(title: str) -> None:
    report = _ebook(_candidate("catalogue"), title=title)

    assert not _decorated_proof(report)
    fields = _preview(report)
    assert fields["description_fill"][:2] == (
        "abstain",
        "target_work_applicability_unproved",
    )
    assert fields["genres"][:2] == ("abstain", "target_work_applicability_unproved")
    assert fields["series"][0] == "abstain"


@pytest.mark.parametrize(
    "title",
    ("Real Tigers (Volume 2)", "Real Tigers (2)", "Real Tigers: Part One"),
    ids=("volume", "bare_number", "colon_part"),
)
def test_a_numbered_part_of_a_split_book_never_proves(title: str) -> None:
    report = _ebook(_candidate("catalogue"), title=title)

    assert not _decorated_proof(report)
    fields = _preview(report)
    assert all(value[0] == "abstain" for value in fields.values())


@pytest.mark.parametrize(
    "title",
    (
        "Real Tigers (Preview)",
        "Real Tigers: Free Preview",
        "Real Tigers: Two Novels",
        "Real Tigers: And Other Stories",
        "Real Tigers: Eleven Stories",
        "Real Tigers: Twelve Novellas",
        "Real Tigers: Twenty Novels",
        "Real Tigers: 13 Stories",
    ),
    ids=(
        "bracketed_preview",
        "colon_preview",
        "two_novels",
        "other_stories",
        "eleven_stories",
        "twelve_novellas",
        "twenty_novels",
        "digits_stories",
    ),
)
def test_a_preview_or_several_stories_never_proves_decorated(title: str) -> None:
    report = _ebook(_candidate("catalogue"), title=title)

    assert not _decorated_proof(report)
    fields = _preview(report)
    assert all(value[0] == "abstain" for value in fields.values())


def test_a_bracketed_series_the_record_does_not_state_never_proves() -> None:
    report = _ebook(_candidate("catalogue"), title="Real Tigers (Other Series Book 3)")

    assert not _decorated_proof(report)
    assert _refusals(_preview(report), "target_work_applicability_unproved")


def test_a_record_no_isbn_lookup_of_the_books_returned_never_proves_decorated() -> None:
    """A title search keeps its own admission; this proof reads only ISBN."""
    report = _ebook(None, _candidate("other-0"), title="Real Tigers: A Novel")

    assert not _decorated_proof(report, "other-0")
    assert _refusals(_preview(report), "target_work_applicability_unproved")


def test_an_audiobooks_own_asin_record_is_not_read_for_decoration() -> None:
    report = _own_asin_audiobook(target_title="Ember Tide Protocol: A Novel")
    product = report.providers[0]

    assert not decorated_isbn_proof(report, product, product.candidates[0])


def test_a_populated_field_keeps_mains_rule_beside_a_decorated_title() -> None:
    fields = _preview(
        _ebook(_candidate("catalogue"), title="Real Tigers: A Novel", populated=True)
    )

    assert {field: value[:2] for field, value in fields.items()} == {
        field: ("no_op", "target_preserved") for field in _FIELDS
    }


def test_several_series_keep_the_strict_proof_beside_a_decorated_title() -> None:
    candidate = _candidate("catalogue")
    candidate = replace(
        candidate,
        claims=(
            *candidate.claims,
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.SERIES,
                "Second Series",
                scope=ClaimScope.WORK,
                order=22,
            ),
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.SERIES_SEQUENCE,
                "1",
                scope=ClaimScope.WORK,
                order=23,
            ),
        ),
    )
    report = _ebook(candidate, title="Real Tigers: A Novel")

    assert _decorated_proof(report)
    fields = _preview(report)
    assert fields["series"][:2] == ("abstain", "target_work_applicability_unproved")
    assert fields["description_fill"][0] == "projected"


# ---------------------------- several labels, or a name written another way (#2998)


@pytest.mark.parametrize(
    "title",
    (
        "Real Tigers: Slough House Book 3 (Slough House)",
        "Real Tigers: A Novel (Slough House Book 3)",
        "Real Tigers: The Prize-Winning Thriller: A Novel (Slough House, #3) [retail]",
        "Slough House 03 - Real Tigers",
        "Real Tigers (The Slough House)",
        "Real Tigers (Slough House Series Book 3)",
        "R\u00e9al Tigers",
        "Real Tigers: A (Mostly) True Story",
        "Real Tigers: Slough House No. 3 (Slough House)",
        "Real Tigers: A Slough House Novel of 1916",
        "Real Tigers: A Novel [Slough House]",
    ),
    ids=(
        "colon_series_and_bracket",
        "a_novel_and_bracket",
        "four_labels",
        "series_in_front",
        "leading_the",
        "closing_series",
        "accent",
        "bracket_inside_the_colon_text",
        "colon_numbered_another_way",
        "colon_year",
        "square_bracket_in_the_colon_text",
    ),
)
def test_labels_around_the_records_title_never_stop_its_own_isbn_record(
    title: str,
) -> None:
    report = _ebook(_candidate("catalogue"), title=title)

    assert _decorated_proof(report)
    fields = _preview(report)
    assert _filled(fields) == _ALL_FILLED
    assert fields["series"][2] == ({"name": _SERIES[0], "sequence": _SERIES[1]},)


@pytest.mark.parametrize(
    "title",
    (
        "Real Tigers: A: B: C: D: E",
        "Real Tigers: Slough House Book 4 (Slough House)",
        "Real Tigers: A Novel (Slough House Book 4)",
        "Slough House 04 - Real Tigers",
        "Other Series 03 - Real Tigers",
        "Real Tigers: A Novel (Other Series)",
        "Real Tigers: The Bestseller (Other Series)",
        "Real Tigers: 3 (Slough House)",
        "Real Tigers: 4 (Slough House)",
        "Real Tigers: Part One (Slough House)",
        "Real Tigers: Free Preview (Slough House)",
        "Real Tigers: Two Novels (Slough House)",
        "Real Tigers: A Novel (Slough House Box Set)",
        "Real Tigers: The Omnibus (Slough House)",
        "Slough House Collection 03 - Real Tigers",
        "Dead Lions: A Novel (Slough House Book 3)",
        "Real Tigers: A Translation (Slough House)",
        "Real Tigers: Slough House No. 4 (Slough House)",
        "Real Tigers: Slough House Band 4 (Slough House)",
        "Real Tigers: The Slough House, Bk 4 (Slough House)",
        "Real Tigers: A Slough House Novel #4 (Slough House)",
        "Real Tigers: Slough House Boxset (Slough House)",
        "Real Tigers: Slough House Bundle (Slough House)",
        "Real Tigers: 3 Short Stories (Slough House)",
        "Real Tigers: Two Slough House Novels (Slough House)",
        "Real Tigers: Sneak Peek (Slough House)",
        "Real Tigers: Three Full-Length Novels (Slough House)",
        "Real Tigers: Two O'Neill Novels (Slough House)",
        "Real Tigers: Slough House #4, A Novel (Slough House)",
        "Real Tigers: Slough House #4 - A Novel (Slough House)",
        "Real Tigers: Slough House 4th (Slough House)",
        "Real Tigers: Slough House 4 & 3 (Slough House)",
        "Real Tigers: A Novel (Other Series)\u200e",
        "Real Tigers: A Novel (Other Series) ISBN 080442957X",
        "Real Tigers: Slough House Vol.4 (Slough House)",
        "Real Tigers: Slough House Bk4 (Slough House)",
        "Real Tigers: Slough House 3 & 4 (Slough House)",
        "Real Tigers: Slough House 3, 4 (Slough House)",
        "Real Tigers: Slough House 3 and 4 (Slough House)",
        "Real Tigers: Slough House #3 & #4 (Slough House)",
        "Real Tigers: Slough House 3rd & 4th (Slough House)",
        "Real Tigers: Slough House 3 to 4 (Slough House)",
        "Real Tigers: Slough House 3; 4 (Slough House)",
        "Real Tigers: Slough House 3-4 Edition [retail]",
        "Real Tigers: Slough House 3 - 4 (Slough House)",
        "Real Tigers: Slough House 3\u20134 (Slough House)",
        "Real Tigers: Slough House 3/4 (Slough House)",
        "Real Tigers: Slough House 3/4 Edition [retail]",
        "Real Tigers: Slough House 3 & 4 Edition [retail]",
        "Real Tigers: Slough House 3rd, 4th (Slough House)",
        "Real Tigers: Extract (Slough House)",
        "Real Tigers: Teaser",
        "Slough House Part 3 - Real Tigers",
        "Real Tigers: A Novel: A Thriller (Slough House) [retail] (2016)",
    ),
    ids=(
        "more_labels_than_four",
        "colon_and_bracket_at_another_position",
        "bracket_at_another_position",
        "prefix_at_another_position",
        "prefix_of_another_series",
        "bracket_of_another_series",
        "blurb_and_another_series",
        "bare_number",
        "bare_other_number",
        "part",
        "preview",
        "two_novels",
        "box_set",
        "omnibus",
        "collection_in_front",
        "another_title",
        "translation",
        "colon_no",
        "colon_band",
        "colon_bk",
        "colon_novel_number",
        "boxset",
        "bundle",
        "short_stories",
        "two_series_novels",
        "sneak_peek",
        "hyphenated_novels",
        "apostrophe_novels",
        "colon_number_then_text",
        "colon_number_then_dash",
        "colon_ordinal",
        "colon_two_numbers",
        "mark_after_another_series",
        "isbn_after_another_series",
        "joined_volume_number",
        "joined_book_number",
        "list_ampersand",
        "list_comma",
        "list_and",
        "list_hash",
        "list_ordinals",
        "list_to",
        "list_semicolon",
        "range_hyphen",
        "range_spaced_hyphen",
        "range_en_dash",
        "range_slash",
        "range_slash_edition",
        "list_edition",
        "list_ordinals_comma",
        "extract",
        "teaser_alone",
        "part_in_front",
        "five_labels",
    ),
)
def test_a_label_that_names_another_book_never_proves(title: str) -> None:
    report = _ebook(_candidate("catalogue"), title=title)

    assert not _decorated_proof(report)
    fields = _preview(report)
    assert all(value[0] == "abstain" for value in fields.values())


def test_a_bracket_that_names_a_part_never_proves_beside_no_series() -> None:
    record = _candidate("catalogue", series=None)

    assert not _decorated_proof(_ebook(record, title="Real Tigers (Preview)"))
    assert _decorated_proof(_ebook(record, title="Real Tigers (A Novel)"))


@pytest.mark.parametrize(
    ("author", "authors"),
    (
        ("Mick James Herron", ("Mick Herron",)),
        ("Mick Herron", ("Mick James Herron",)),
        ("M. J. Herron", ("MJ Herron",)),
        ("M.J. Herron", ("M. J. Herron",)),
        ("Mick Herr\u00f3n", ("Mick Herron",)),
        ("Herron, Mick James", ("Mick Herron",)),
    ),
    ids=(
        "record_gives_a_middle_name",
        "book_gives_a_middle_name",
        "joined_initials",
        "spaced_initials",
        "accent",
        "surname_first_and_middle_name",
    ),
)
@pytest.mark.parametrize(
    "title", ("Real Tigers", "Real Tigers: A Novel"), ids=("equal_title", "labelled")
)
def test_an_author_written_another_way_is_the_same_person(
    title: str, author: str, authors: tuple[str, ...]
) -> None:
    report = _ebook(
        _candidate("catalogue", author=author), title=title, authors=authors
    )

    assert _decorated_proof(report)
    assert _filled(_preview(report)) == _ALL_FILLED


@pytest.mark.parametrize(
    "authors",
    (
        ("Mick Heron",),
        ("Mike Herron",),
        ("Herron",),
        ("Mick Herron", "Second Author"),
        ("Mick Herron and James Herron",),
    ),
    ids=(
        "another_surname",
        "another_given_name",
        "surname_only",
        "added_author",
        "two_people_in_one_name",
    ),
)
def test_an_author_only_one_side_names_never_proves(authors: tuple[str, ...]) -> None:
    report = _ebook(_candidate("catalogue"), authors=authors)

    assert not _decorated_proof(report)


@pytest.mark.parametrize(
    ("series", "title"),
    (
        (None, "Slough House: Real Tigers (Slough House Book 3)"),
        ((_SERIES[0], None), "Slough House: Real Tigers (Slough House Book 3)"),
        (_SERIES, "Slough House: Real Tigers (Slough House)"),
        (_SERIES, "Slough House: Real Tigers: A Novel"),
        (None, "Slough House: Real Tigers (Slough House Book 3) [retail]"),
        (None, "Slough House: Real Tigers (Slough House Book 3) (2016)"),
        (None, "Slough House: Real Tigers: Slough House #3"),
        (None, "Slough House 03 - Slough House: Real Tigers"),
        ((_SERIES[0], None), "Slough House 03 - Slough House: Real Tigers"),
        (_SERIES, "Slough House 03 - Slough House: Real Tigers"),
    ),
    ids=(
        "no_series",
        "unnumbered_series",
        "numbered_series",
        "a_novel",
        "source_tag_last",
        "year_last",
        "colon_series",
        "in_front",
        "in_front_unnumbered",
        "in_front_numbered",
    ),
)
def test_a_record_named_for_the_series_never_proves_a_labelled_volume(
    series: tuple[str, str | None] | None, title: str
) -> None:
    """The text after the colon is the book's own title, not a label."""
    report = _ebook(
        _candidate("catalogue", title="Slough House", series=series), title=title
    )

    assert not _decorated_proof(report)
    first = _ebook(
        _candidate("catalogue", title="Slough House", series=("Slough House", "1")),
        title="Slough House: A Novel (Slough House Book 1)",
    )
    assert _decorated_proof(first)


@pytest.mark.parametrize(
    "label",
    ("Slough House Book 3", "The Slough House Book 3", "Slough House Series Book 3"),
    ids=("same", "leading_the", "closing_series"),
)
def test_a_numbered_label_proves_beside_a_record_that_gives_no_number(
    label: str,
) -> None:
    report = _ebook(
        _candidate("catalogue", series=(_SERIES[0], None)),
        title=f"Real Tigers ({label})",
    )

    assert _decorated_proof(report)


@pytest.mark.parametrize(
    ("series", "label"),
    (
        (("87th Precinct", "4"), ": 87th Precinct Book 4"),
        (("87th Precinct", "4"), ": An 87th Precinct Novel"),
        (("87th Precinct", "4"), " (87th Precinct Series Book 4)"),
        (("Area 51", "2"), ": Area 51 #2"),
        (_SERIES, ": Slough House 3, 2nd Edition"),
        (_SERIES, ": Slough House 3 Edition [retail]"),
        (_SERIES, ": Slough House 3 - A Novel [retail]"),
        (("The 100 Kingdoms", "3"), ": The 100 Kingdoms Book 3 (100 Kingdoms)"),
    ),
    ids=(
        "ordinal_name",
        "ordinal_name_alone",
        "ordinal_name_in_brackets",
        "name_ends_in_a_number",
        "second_edition",
        "position_then_edition",
        "position_then_dash",
        "name_with_the",
    ),
)
def test_a_number_that_is_not_the_position_never_refuses_a_label(
    series: tuple[str, str], label: str
) -> None:
    report = _ebook(_candidate("catalogue", series=series), title=f"Real Tigers{label}")

    assert _decorated_proof(report)


def test_a_label_in_a_numbered_named_series_at_another_position_refuses() -> None:
    report = _ebook(
        _candidate("catalogue", series=("87th Precinct", "4")),
        title="Real Tigers: 87th Precinct Book 5 (87th Precinct)",
    )

    assert not _decorated_proof(report)


def test_one_colon_label_at_another_position_leaves_only_the_series_to_the_owner() -> (
    None
):
    """The title's number is weighed against the record's by the series field."""
    fields = _preview(
        _ebook(_candidate("catalogue"), title="Real Tigers: Slough House Book 4")
    )

    assert fields["series"][:2] == ("abstain", "series_conflicting_membership")
    assert fields["description_fill"][0] == "projected"


def test_a_record_written_exactly_as_the_book_keeps_mains_proof() -> None:
    """Main's proof also asks that the lookup found one work, so nothing here
    may excuse a record whose title and author already agree."""
    assert not _decorated_proof(_ebook(_candidate("catalogue")))


@pytest.mark.parametrize(
    ("title", "author", "proves"),
    (
        ("Real Tigers", "Mick James Herron", False),
        ("Real Tigers: A Novel", "Mick James Herron", False),
        ("Real Tigers", "Mick Herr\u00f3n", False),
        ("Real Tigers: A Novel", "Mick Herron", True),
    ),
    ids=("middle_name", "label_and_middle_name", "accent", "label_as_before"),
)
@pytest.mark.parametrize("other", ("Mick Herron", "Tom Black"), ids=("same", "another"))
def test_a_name_written_another_way_needs_a_lookup_that_found_one_work(
    title: str, author: str, proves: bool, other: str
) -> None:
    """An ISBN that names two works leaves them to the owner (ADR-0070)."""
    second = replace(
        _candidate("catalogue", "edition-2", author=other),
        work_identity="catalogue-work-2",
    )
    report = _ebook(
        _candidate("catalogue", author=author), title=title, same_isbn=(second,)
    )

    assert len(report.providers[0].lanes[0].candidates) == 2
    assert _decorated_proof(report) is proves


@pytest.mark.parametrize(
    ("title", "record_title"),
    (("R\u00e9al Tigers", "Real Tigers"), ("Real & Tigers", "Real and Tigers")),
    ids=("accent", "ampersand"),
)
def test_a_title_written_another_way_needs_a_lookup_that_found_one_work(
    title: str, record_title: str
) -> None:
    first = _candidate("catalogue", title=record_title)
    second = replace(
        _candidate("catalogue", "edition-2", title=title),
        work_identity="catalogue-work-2",
    )

    assert _decorated_proof(_ebook(first, title=title))
    assert not _decorated_proof(_ebook(first, title=title, same_isbn=(second,)))


def test_a_turned_author_name_proves_where_the_lookup_found_that_work_alone() -> None:
    """Some sources give no record a work, so main's one-work lane never
    proves them, and its strict proof does not read "Family, Given"."""
    record = replace(_candidate("catalogue"), work_identity="unresolved")
    other = replace(_candidate("catalogue", "edition-2"), work_identity="unresolved")
    turned = _ebook(record, authors=("Herron, Mick",))

    assert _decorated_proof(turned)
    assert _preview(turned)["series"][0] == "projected"
    for second in (other, replace(other, work_identity="catalogue-work-2")):
        assert not _decorated_proof(
            _ebook(record, authors=("Herron, Mick",), same_isbn=(second,))
        )
    middle = _ebook(record, authors=("Mick James Herron",), same_isbn=(other,))
    assert not _decorated_proof(middle)


def test_a_series_label_proves_beside_a_record_that_states_none() -> None:
    report = _ebook(
        _candidate("catalogue", series=None),
        title="Real Tigers: A Novel (Slough House)",
    )

    assert _decorated_proof(report)


def test_a_record_no_isbn_lookup_returned_never_proves_a_name_written_another_way() -> (
    None
):
    report = _ebook(
        None, _candidate("other-0", author="Mick James Herron"), title="Real Tigers"
    )

    assert not _decorated_proof(report, "other-0")


@pytest.mark.parametrize(
    "series",
    ("Mick Herron Collection", "The Herron, Mick Books", "Mick Herron"),
    ids=("collection", "inverted", "bare_name"),
)
def test_a_series_that_groups_one_authors_books_refuses(series: str) -> None:
    name = "Herron, Mick" if series == "The Herron, Mick Books" else series
    report = _ebook(_candidate("catalogue", series=(name, "3")))

    assert _preview(report)["series"][:2] == ("abstain", "series_author_grouping")


def test_an_audiobook_author_grouping_series_refuses() -> None:
    report = _audiobook(
        product=_audio_product(
            seriesPrimary={"name": "Example Author Universe", "position": "3"}
        )
    )

    assert _preview(report)["series"][:2] == ("abstain", "series_author_grouping")


# ------------------------------------------------------- limits of the rule


def test_several_series_keep_the_every_record_proven_rule() -> None:
    """A list of several series fills an ebook only where every record that
    gives it is proven (ADR-0119, #3074)."""

    def two(provider: str) -> ProviderCandidate:
        candidate = _candidate(provider)
        extra = (
            _claim(
                provider,
                "edition-1",
                ClaimKind.SERIES,
                "Second Series",
                scope=ClaimScope.WORK,
                order=22,
            ),
            _claim(
                provider,
                "edition-1",
                ClaimKind.SERIES_SEQUENCE,
                "1",
                scope=ClaimScope.WORK,
                order=23,
            ),
        )
        return replace(candidate, claims=(*candidate.claims, *extra))

    alone = _preview(_ebook(two("catalogue")))["series"]
    beside = _preview(_ebook(two("catalogue"), two("other-0")))["series"]

    assert alone[0] == "projected"
    assert alone[2] == (
        {"name": "Slough House", "sequence": "3"},
        {"name": "Second Series", "sequence": "1"},
    )
    assert beside[:2] == ("abstain", "target_work_applicability_unproved")


def test_several_series_never_prove_through_a_book_matching_level() -> None:
    """Main's several-series check never read the level; one series may."""
    report = _ebook(_candidate("catalogue"), _candidate("other-0", isbn=False))
    records = tuple(
        (provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
    )
    unproved = next(record for record in records if record[0].provider == "other-0")
    level = LevelEvidence(
        report,
        WorkIdentityLevel.TITLE_AND_CREATOR,
        tuple(() for _ in report.providers),
        tuple(
            frozenset({unproved[1].identity})
            if provider is unproved[0]
            else frozenset()
            for provider in report.providers
        ),
        {},
    )
    two = (TargetSeries(*_SERIES), TargetSeries("Second Series", "1"))

    assert level.admits(*unproved)
    assert proven_record_refusal(report, (unproved,), "series", level=level) is None
    assert (
        proven_record_refusal(
            report, (unproved,), "series", level=level, offered=two, every=True
        )
        == "target_work_applicability_unproved"
    )
    assert (
        proven_record_refusal(
            report, records, "series", level=level, offered=two, every=True
        )
        == "target_work_applicability_unproved"
    )


def _populated(case: str) -> MetadataReport:
    """The reports main's outcomes were taken from (below), by case name."""
    medium, _, name = case.partition("-")
    if name in {"alone", "failed_lookup", "omnibus_title", "prologue_title"}:
        if medium == "audiobook":
            title = "Synthetic Journey: Prologue" if name == "prologue_title" else None
            return (
                _audiobook(populated=True)
                if title is None
                else _audiobook(populated=True, target_title=title)
            )
        return _ebook(
            _candidate("catalogue"),
            populated=True,
            failed_lookup=name == "failed_lookup",
            title={
                "omnibus_title": "Slough House Omnibus",
                "prologue_title": "Real Tigers: Prologue",
            }.get(name, _TITLE),
        )
    other = _other(
        medium,
        **{  # type: ignore[arg-type]
            "contradicting": {"title": "Different Book", "author": "Other Author"},
            "agreeing_unprovable": {},
            "translation": {"role": "translator"},
            "other_language": {"language": "fr"},
            "different_series": {"series": ("Other Series", "2")},
            "different_genres": {"genres": ("Romance",)},
            "author_series": {
                "series": (
                    "Mick Herron Books"
                    if medium == "ebook"
                    else "Example Author Books",
                    "1",
                )
            },
        }[name],
    )
    if medium == "ebook":
        return _ebook(
            _candidate("catalogue"),
            other,
            populated=True,
            language="en" if name == "other_language" else None,
        )
    return _audiobook(other, populated=True)


_POPULATED_OPTIONS = {
    "fill": {
        "description_fill": "safe_plain_text",
        "genres": "fill_empty",
        "series": "source_order",
    },
    "add": {
        "description_fill": "replace_safe_plain_text",
        "genres": "add",
        "series": "all_qualified",
    },
    "replace": {
        "description_fill": "replace_safe_plain_text",
        "genres": "replace",
        "series": "primary_narrative",
    },
}
# Taken from the base commit's own code (main ab181e3) over the same reports
# and options: (outcome, reason, desired value) for series, description and
# genres. The source references matched too.
_MAINS_POPULATED_OUTCOMES = {
    "audiobook-agreeing_unprovable:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "audiobook-agreeing_unprovable:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-agreeing_unprovable:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "audiobook-alone:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "audiobook-alone:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-alone:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "audiobook-author_series:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "audiobook-author_series:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-author_series:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "audiobook-contradicting:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "audiobook-contradicting:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-contradicting:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "audiobook-different_genres:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("abstain", "ambiguous_evidence", None),
    ),
    "audiobook-different_genres:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-different_genres:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("abstain", "ambiguous_evidence", None),
    ),
    "audiobook-different_series:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "audiobook-different_series:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-different_series:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "audiobook-other_language:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "audiobook-other_language:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-other_language:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "audiobook-prologue_title:add": (
        ("abstain", "no_candidate", None),
        ("no_op", "target_preserved", "Kept as it is."),
        ("abstain", "no_candidate", None),
    ),
    "audiobook-prologue_title:fill": (
        ("abstain", "no_candidate", None),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-prologue_title:replace": (
        ("abstain", "no_candidate", None),
        ("no_op", "target_preserved", "Kept as it is."),
        ("abstain", "no_candidate", None),
    ),
    "audiobook-translation:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "audiobook-translation:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "audiobook-translation:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept as it is."),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-agreeing_unprovable:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-agreeing_unprovable:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-agreeing_unprovable:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-alone:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-alone:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-alone:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-author_series:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-author_series:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-author_series:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-contradicting:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-contradicting:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-contradicting:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-different_genres:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("abstain", "ambiguous_evidence", None),
    ),
    "ebook-different_genres:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-different_genres:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("abstain", "ambiguous_evidence", None),
    ),
    "ebook-different_series:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-different_series:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-different_series:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-failed_lookup:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-failed_lookup:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-failed_lookup:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-omnibus_title:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("abstain", "target_work_contradicted", None),
    ),
    "ebook-omnibus_title:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-omnibus_title:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("abstain", "target_work_contradicted", None),
    ),
    "ebook-other_language:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-other_language:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-other_language:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-prologue_title:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-prologue_title:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-prologue_title:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
    "ebook-translation:add": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Kept", "Mystery", "Thriller"]),
    ),
    "ebook-translation:fill": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("no_op", "target_preserved", "Kept."),
        ("no_op", "target_preserved", ["Kept"]),
    ),
    "ebook-translation:replace": (
        ("no_op", "target_preserved", [{"name": "Kept", "sequence": "1"}]),
        ("abstain", "automatic_unqualified", None),
        ("projected", None, ["Mystery", "Thriller"]),
    ),
}


def _plain(value: object) -> object:
    """A preview value as its JSON reads: tuples as lists."""
    if isinstance(value, (list, tuple)):
        return [_plain(member) for member in value]
    if isinstance(value, dict):
        return {key: _plain(member) for key, member in value.items()}
    return value


@pytest.mark.parametrize(
    ("case", "expected"),
    tuple(
        (case, tuple(list(value) for value in values))
        for case, values in _MAINS_POPULATED_OUTCOMES.items()
    ),
    ids=str,
)
def test_a_populated_field_keeps_mains_rule(
    case: str, expected: tuple[tuple[object, ...], ...]
) -> None:
    """Nothing the library holds is decided differently from main."""
    name, _, label = case.partition(":")
    report = _populated(name)
    options = dict(MetadataPolicyProfile.builtin().options)
    options.update(_POPULATED_OPTIONS[label])
    destinations = dict(MetadataPolicyProfile.builtin().destinations)
    destinations.update({field: "automatic" for field in _FIELDS})
    policy = resolve_policy(
        MetadataPolicyProfile.create("Populated", options, destinations),
        report.target.library,
    )
    proposal = evaluate_report(report, policy.resolved_id, destinations)
    fields = {
        field.field: (field.outcome, field.reason, field.desired_value)
        for field in compile_rich_metadata_preview(
            policy, report, proposal, starter_genre_list()
        ).fields
        if field.field in _FIELDS
    }

    assert tuple(_plain(fields[field]) for field in _FIELDS) == expected


# ------------------------------------------------------- the owner's link

_DESTINATIONS = {
    "series": TargetDestination.SERIES,
    "description_fill": TargetDestination.DESCRIPTION,
    "genres": TargetDestination.GENRES,
}


def _rich_fields(report: MetadataReport) -> dict[str, RichFieldPreview]:
    options = dict(MetadataPolicyProfile.builtin().options)
    options.update(
        {
            "description_fill": "safe_plain_text",
            "genres": "fill_empty",
            "series": "source_order",
        }
    )
    destinations = dict(MetadataPolicyProfile.builtin().destinations)
    destinations.update({field: "automatic" for field in _FIELDS})
    policy = resolve_policy(
        MetadataPolicyProfile.create("Linked", options, destinations),
        report.target.library,
    )
    proposal = evaluate_report(report, policy.resolved_id, destinations)
    return {
        field.field: field
        for field in compile_rich_metadata_preview(
            policy, report, proposal, starter_genre_list()
        ).fields
        if field.field in _FIELDS
    }


_BESIDE = pytest.mark.parametrize(
    "others", ((), (_AGREEING_BESIDE_THE_LINK,)), ids=("alone", "beside_agreeing")
)
_FILE_TITLES = pytest.mark.parametrize(
    "title",
    ("Wrong Local Title", "Prologue: Wrong Local Title", "Wrong Local Books 1-3"),
    ids=("another_title", "part", "collection"),
)


@_BESIDE
@_FILE_TITLES
def test_a_value_the_owners_link_proves_fills_an_empty_field(
    title: str, others: tuple[ProviderCandidate, ...]
) -> None:
    """A linked book's record fills what any search match would (#2893).

    The records name the linked book and the file's title names another, a part
    or several books. The fill cites only the records that prove it.
    """
    report = _linked(*others, title=title)
    proven = {
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        if record_proves_book(report, provider, candidate)
        for claim in candidate.claims
    }
    expected = {
        "series": [{"name": _SERIES[0], "sequence": _SERIES[1]}],
        "description_fill": _DESCRIPTION,
        "genres": list(_GENRES),
    }

    for name, field in _rich_fields(report).items():
        assert field.outcome == "projected", (name, field.reason)
        assert _plain((field.desired_value,)) == _plain((expected[name],)), name
        assert set(field.source_evidence_references) <= proven, name
        outcome = _rich_field_outcome(
            field,
            category=name,
            destination=_DESTINATIONS[name].value,
            policy_destination="automatic",
            proposal_id="review_proposal_" + "c" * 64,
            catalogue_sha256="d" * 64,
        )
        assert outcome.disposition == "candidate", name
        assert outcome.candidate_id == field.source_candidate_id


@pytest.mark.parametrize(
    "linked_isbn", (None, "9780441172719"), ids=("work", "edition")
)
@pytest.mark.parametrize("title", (_TITLE, f"{_TITLE} (Slough House)"))
def test_the_files_own_isbn_fills_nothing_from_a_book_the_owner_did_not_link(
    title: str, linked_isbn: str | None
) -> None:
    """The file names another book by title, authors and ISBN alike (#2893).

    Without the link that record proves the book and fills all three fields.
    While the link stands it is another work, whatever lookup found it.
    """
    found = _candidate("catalogue")
    unlinked = _ebook(found, title=title)
    assert proven_record_refusal(unlinked, _records(unlinked), "description") is None

    report = _linked(found=found, title=title, linked_isbn=linked_isbn)

    record = next(
        value for value in _records(report) if value[0].provider == "catalogue"
    )
    assert not own_identifier_lookup(report, *record)
    assert not record_proves_book(report, *record)
    for name, field in _rich_fields(report).items():
        assert field.outcome != "projected", name
    with pytest.raises(ValueError):
        DescriptionAdviceInput.from_report(report, DescriptionPreferences())


@pytest.mark.parametrize(
    ("linked_isbn", "own"),
    (("9780306406157", True), ("9780441172719", False), (None, False)),
    ids=("the_linked_edition", "another_edition", "a_work_link"),
)
def test_the_files_isbn_is_the_books_where_the_link_names_it(
    linked_isbn: str | None, own: bool
) -> None:
    """A record found by the ISBN the edition link names never contradicts
    the book by its spelling, as without a link; a work link names no ISBN."""
    found = _candidate("catalogue", title="Linkd Title, Reissue", author=LINKED_AUTHOR)
    report = _linked(found=found, linked_isbn=linked_isbn)
    record = next(
        value for value in _records(report) if value[0].provider == "catalogue"
    )

    assert own_identifier_lookup(report, *record) is own
    assert record_contradicts_book(report, *record) is not own


@pytest.mark.parametrize("record", ("Linked Title", LINKED_NOVEL), ids=("bare", "same"))
def test_a_linked_editions_record_proves_a_title_its_other_source_decorates(
    record: str,
) -> None:
    """Two sources hold the linked ISBN and write its title differently. The
    file states another book's ISBN, and the link's lookup is the book's own."""
    copy = _candidate("linked-copy", title=record, author=LINKED_AUTHOR)
    report = _linked(
        found=_candidate(
            "catalogue",
            series=None,
            description="Another book's description, of some length.",
            genres=("Romance",),
        ),
        copy=copy,
        linked_title=LINKED_NOVEL,
        linked_isbn="9780441172719",
    )

    linked = next(
        value for value in _records(report) if value[0].provider == "linked-copy"
    )
    assert own_identifier_lookup(report, *linked)
    for name, field in _rich_fields(report).items():
        assert field.outcome == "projected", (name, field.reason)


def test_a_linked_record_of_two_editions_is_not_the_books_own_lookup() -> None:
    """A record stating another edition's ISBN too keeps the ordinary proof,
    as the file's own ISBN lookup does (ADR-0070, amendment 1)."""
    single = _candidate("linked-copy", title="Linked Title", author=LINKED_AUTHOR)
    double = replace(
        single,
        claims=(
            *single.claims,
            _claim(
                "linked-copy",
                single.identity,
                ClaimKind.ISBN,
                "9781861972712",
                scope=ClaimScope.EDITION,
                applicability="ebook",
                order=40,
            ),
        ),
    )
    own = {}
    for name, copy in (("single", single), ("double", double)):
        report = _linked(
            found=_candidate("catalogue", series=None, genres=()),
            copy=copy,
            linked_title=LINKED_NOVEL,
            linked_isbn="9780441172719",
        )
        record = next(
            value for value in _records(report) if value[0].provider == "linked-copy"
        )
        own[name] = (
            own_identifier_lookup(report, *record),
            record_proves_book(report, *record),
        )

    assert own == {"single": (True, True), "double": (False, False)}


@pytest.mark.parametrize(
    "unlinked",
    (
        lambda: _ebook(_candidate("catalogue")),
        lambda: _ebook(_candidate("catalogue"), title=f"{_TITLE} (Slough House)"),
        lambda: _own_asin_audiobook(),
    ),
    ids=("ebook", "decorated_ebook", "audiobook"),
)
def test_nothing_the_file_names_proves_a_book_whose_link_could_not_be_read(
    unlinked: Callable[[], MetadataReport],
) -> None:
    """With no work read to compare with, the file may name another book."""
    alone = unlinked()
    assert all(record_proves_book(alone, *value) for value in _records(alone))

    report = _under_an_unread_link(alone)

    assert not any(record_proves_book(report, *value) for value in _records(report))
    for name, field in _rich_fields(report).items():
        assert field.outcome != "projected", name
    if report.audio is None:
        assert not any(
            provider_candidate_represents_target_series_work(report, *value)
            for value in _records(report)
        )


def test_a_files_asin_is_not_the_books_own_beside_a_work_link() -> None:
    """A file may carry another book's ASIN, as it may another's ISBN (#2893)."""
    alone = _own_asin_audiobook()
    (record,) = _records(alone)

    assert own_identifier_lookup(alone, *record)
    assert not own_identifier_lookup(_under_an_unread_link(alone), *record)


def test_a_subtitle_is_not_read_as_a_missing_title() -> None:
    book = _ebook(_candidate("catalogue"), subtitle="Books 1-3")
    report = MetadataReport.create(
        target=replace(
            book.target,
            fields=tuple(
                TargetField(TargetDestination.TITLE, TargetFieldState.MISSING)
                if field.destination is TargetDestination.TITLE
                else field
                for field in book.target.fields
            ),
        ),
        file=book.file,
        local_claims=book.local_claims,
        local_reasons=book.local_reasons,
        providers=book.providers,
    )

    assert (
        proven_record_refusal(
            report, _records(report), "series", offered=(TargetSeries(*_SERIES),)
        )
        == "target_work_applicability_unproved"
    )


def test_the_adviser_reads_a_description_the_link_proves() -> None:
    report = _linked(_AGREEING_BESIDE_THE_LINK)

    projected = DescriptionAdviceInput.from_report(report, DescriptionPreferences())

    assert projected.descriptions == (_DESCRIPTION,)


# ----------------------------------------------------------- the adviser


def test_the_adviser_reads_a_description_one_proven_record_states() -> None:
    report = _ebook(_candidate("catalogue"), _candidate("other-0"))

    advice = DescriptionAdviceInput.from_report(report, DescriptionPreferences())

    assert advice.descriptions == (_DESCRIPTION,)


def test_the_adviser_reads_an_audiobook_description_past_another_language() -> None:
    """The adviser applies #1317's gate before the rule, as the preview does.

    An agreeing record in another language is left out, so the same text the
    book's own-language proven record states is still read.
    """
    report = _audiobook(_audio_record("other-0", language="fr"), language="en")

    advice = DescriptionAdviceInput.from_report(report, DescriptionPreferences())

    assert advice.descriptions == (_DESCRIPTION,)
    assert _preview(report)["description_fill"][:3] == (
        "projected",
        None,
        _DESCRIPTION,
    )


def test_the_adviser_drops_a_description_a_contradicting_record_states() -> None:
    other = _candidate(
        "other-0",
        title="Different Book",
        author="Other Author",
        description=_DESCRIPTION,
    )
    second = "A second proven description of the same book for the adviser."
    proven = replace(
        _candidate("catalogue"),
        claims=(
            *_candidate("catalogue").claims,
            _claim(
                "catalogue",
                "edition-1",
                ClaimKind.DESCRIPTION,
                second,
                scope=ClaimScope.WORK,
                order=40,
            ),
        ),
    )

    advice = DescriptionAdviceInput.from_report(
        _ebook(proven, other), DescriptionPreferences()
    )

    assert advice.descriptions == (second,)


def test_the_adviser_reads_nothing_new_beside_a_held_description() -> None:
    other = _candidate("other-0", title="Different Book", author="Other Author")

    advice = DescriptionAdviceInput.from_report(
        _ebook(_candidate("catalogue"), other, populated=True),
        DescriptionPreferences(),
    )

    # Main's input: every description a strictly proven record states.
    assert advice.descriptions == (_DESCRIPTION,)


# ------------------------------------------------------ the function itself


def _mains_adviser_texts(report: MetadataReport) -> tuple[str, ...]:
    """Main's adviser input: every text a strictly proven record states."""
    return tuple(
        sorted(
            {
                claim.value
                for provider in report.providers
                for candidate in provider.candidates
                if provider_candidate_represents_target_work(
                    report, provider, candidate
                )
                for claim in candidate.claims
                if claim.kind is ClaimKind.DESCRIPTION
                and claim.scope is ClaimScope.WORK
                and claim.state is FieldState.VALID
                and type(claim.value) is str
            }
        )
    )


_ADVISER_UNCHANGED = {
    "one_proven": lambda: _ebook(_candidate("catalogue")),
    "agreeing": lambda: _ebook(_candidate("catalogue"), _candidate("other-0")),
    "other_text": lambda: _ebook(
        _candidate("catalogue"),
        _candidate("other-0", description="Another description of some length."),
    ),
    "linked": lambda: _linked(_AGREEING_BESIDE_THE_LINK),
    "audiobook": lambda: _audiobook(_audio_record("other-0")),
}
_ADVISER_REFUSED = {
    "translation": lambda: _ebook(
        _candidate("catalogue"), _candidate("other-0", role="translator")
    ),
    "language": lambda: _ebook(
        _candidate("catalogue"), _candidate("other-0", language="fr"), language="en"
    ),
    "contradiction": lambda: _ebook(
        _candidate("catalogue"),
        _candidate("other-0", title="Different Book", author="Other Author"),
    ),
    "failed_lookup": lambda: _ebook(_candidate("catalogue"), failed_lookup=True),
}


@pytest.mark.parametrize("case", tuple(_ADVISER_UNCHANGED))
def test_the_adviser_request_is_mains_where_the_rule_refuses_nothing(
    case: str,
) -> None:
    """Review 1, m5: the request digest an owner's chosen description is
    carried by (ADR-0108, step 5) does not move for these empty fields."""
    report = _ADVISER_UNCHANGED[case]()

    projected = DescriptionAdviceInput.from_report(report, DescriptionPreferences())

    assert projected.descriptions == _mains_adviser_texts(report) != ()


@pytest.mark.parametrize("case", tuple(_ADVISER_REFUSED))
def test_the_adviser_has_nothing_to_advise_where_the_rule_refuses(case: str) -> None:
    """Review 1, m5, the documented consequence: main advised here; now the
    report asks no description question, so a chosen description recorded on
    an earlier case is not carried and the record still holds the field."""
    report = _ADVISER_REFUSED[case]()

    assert _mains_adviser_texts(report) == (_DESCRIPTION,)
    with pytest.raises(ValueError):
        DescriptionAdviceInput.from_report(report, DescriptionPreferences())


def test_the_function_needs_a_cited_record() -> None:
    report = _ebook(_candidate("catalogue"))

    assert proven_record_refusal(report, (), "genres") == (
        "target_work_applicability_unproved"
    )


def test_first_refusal_follows_the_check_order() -> None:
    assert first_refusal(()) is None
    assert (
        first_refusal(
            ("target_work_applicability_unproved", "target_work_contradicted")
        )
        == "target_work_contradicted"
    )
    assert len(set(REFUSAL_PRECEDENCE)) == len(REFUSAL_PRECEDENCE)


@pytest.mark.parametrize(
    ("proven", "others", "book", "outcome"),
    [
        (_candidate("catalogue"), (), {}, "projected"),
        (_candidate("catalogue"), (), {"failed_lookup": True}, "abstain"),
        (
            _candidate("catalogue", subtitle="Slough House Part 3", series=None),
            (),
            {},
            "abstain",
        ),
        (
            _candidate("catalogue", title="Real Tigers Part 3"),
            (),
            {"title": "Real Tigers Part 3"},
            "abstain",
        ),
        (
            _candidate("catalogue", title="Slough House Book 3", series=None),
            (_candidate("other-0", series=None),),
            {"title": "Slough House Book 3"},
            "abstain",
        ),
    ],
    ids=("proven", "failed_lookup", "part_subtitle", "own_part_title", "contradicted"),
)
def test_an_ebook_placeholder_needs_the_record_an_empty_description_needs(
    proven: ProviderCandidate,
    others: tuple[ProviderCandidate, ...],
    book: dict[str, Any],
    outcome: str,
) -> None:
    """A placeholder counts as empty, so what refuses an empty description
    refuses it too (#1311, #2992)."""
    empty = _preview(_ebook(proven, *others, **book))["description_fill"]
    placeholder = _preview(
        _ebook(proven, *others, **book, description="No description available")
    )["description_fill"]
    assert placeholder[:2] == empty[:2]
    assert empty[0] == outcome
