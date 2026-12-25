"""One proven record fills an empty series, description or genres field (#1311).

Each rule and refusal of `domain/proven_record.py`, for ebooks and audiobooks,
through the real proposal set and rich preview (and, for the adviser, the
description advice input). Every report is synthetic.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.application.metadata_report import (
    ProviderLaneResult,
    TargetSnapshot,
    metadata_discovery_plan,
    provider_observation,
)
from mechanical_librarian.domain import proven_record as proven_record_module
from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceInput,
    DescriptionPreferences,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    LocalClaim,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderLaneDispatch,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
    lane_dispatch_outcome,
)
from mechanical_librarian.domain.proposal_set import (
    LevelEvidence,
    evaluate_report,
    owner_link_reached,
    owner_link_records,
    provider_candidate_represents_target_work,
)
from mechanical_librarian.domain.proven_record import (
    OWNER_LINK_ONLY,
    REFUSAL_PRECEDENCE,
    first_refusal,
    proof_records,
    proven_record_refusal,
)
from mechanical_librarian.domain.reviewer_decision_summary import owner_link_only
from mechanical_librarian.domain.rich_metadata_preview import (
    RichFieldPreview,
    compile_rich_metadata_preview,
)
from mechanical_librarian.domain.shadow_outcome import (
    OWNER_LINK_WOULD_ADMIT_RULE,
    _rich_field_outcome,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.audiobook_reports import synthetic_audiobook_product_lookup_report
from tests.support.owner_links import (
    LINKED_AUTHOR,
    LINKED_TITLE,
    WORK_LINK,
    link_lane,
    linked_candidate,
)
from tests.support.proposal_evidence import _claim, _fields, _local_isbn, _report

_TITLE = "Real Tigers"
_AUTHOR = "Mick Herron"
_DESCRIPTION = (
    "A kidnapping draws a team of failed spies into a plot that reaches far "
    "above them, and only their own stubbornness keeps them alive."
)
_SERIES = ("Slough House", "3")
_GENRES = ("Mystery", "Thriller")
_FIELDS = ("series", "description_fill", "genres")


# ---------------------------------------------------------------- builders


def _claims(
    provider: str,
    identity: str,
    *,
    title: str = _TITLE,
    author: str = _AUTHOR,
    series: tuple[str, str | None] | None = _SERIES,
    description: str = _DESCRIPTION,
    genres: tuple[str, ...] = _GENRES,
    isbn: bool = True,
    language: str | None = None,
    subtitle: str | None = None,
    role: str | None = None,
) -> tuple[ProviderClaim, ...]:
    claims = [
        _claim(provider, identity, ClaimKind.TITLE, title, scope=ClaimScope.WORK),
        _claim(
            provider,
            identity,
            ClaimKind.CREATOR,
            author,
            scope=ClaimScope.WORK,
            role="author",
            order=1,
        ),
        _claim(
            provider,
            identity,
            ClaimKind.DESCRIPTION,
            description,
            scope=ClaimScope.WORK,
            order=2,
        ),
    ]
    if isbn:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.ISBN,
                "9780306406157",
                scope=ClaimScope.EDITION,
                applicability="ebook",
                order=3,
            )
        )
    for index, genre in enumerate(genres):
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.GENRE,
                genre,
                scope=ClaimScope.WORK,
                order=10 + index,
            )
        )
    if series is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.SERIES,
                series[0],
                scope=ClaimScope.WORK,
                order=20,
            )
        )
        if series[1] is not None:
            claims.append(
                _claim(
                    provider,
                    identity,
                    ClaimKind.SERIES_SEQUENCE,
                    series[1],
                    scope=ClaimScope.WORK,
                    order=21,
                )
            )
    if language is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.LANGUAGE,
                language,
                scope=ClaimScope.EDITION,
                order=30,
            )
        )
    if subtitle is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.SUBTITLE,
                subtitle,
                scope=ClaimScope.WORK,
                order=31,
            )
        )
    if role is not None:
        claims.append(
            _claim(
                provider,
                identity,
                ClaimKind.CONTRIBUTOR,
                "Other Person",
                scope=ClaimScope.WORK,
                role=role,
                order=32,
            )
        )
    return tuple(claims)


def _candidate(
    provider: str,
    identity: str = "edition-1",
    *,
    evidence: tuple[ProviderEvidence, ...] = (),
    **claims: object,
) -> ProviderCandidate:
    return ProviderCandidate(
        identity,
        f"{provider}-work",
        _claims(provider, identity, **claims),  # type: ignore[arg-type]
        evidence,
    )


def _local_language(value: str) -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.LANGUAGE,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.EDITION,
        basis="opening_matter",
    )


def _ebook(
    proven: ProviderCandidate | None,
    *others: ProviderCandidate,
    title: str = _TITLE,
    subtitle: str | None = None,
    authors: tuple[str, ...] = (_AUTHOR,),
    language: str | None = None,
    populated: bool = False,
    failed_lookup: bool = False,
    empty: TargetFieldState = TargetFieldState.MISSING,
) -> MetadataReport:
    """An ebook whose ISBN lane proves `proven`; each other record has no lane."""
    held = TargetFieldState.VALUE if populated else empty
    fields = _fields(
        title,
        subtitle=TargetField(TargetDestination.SUBTITLE, TargetFieldState.MISSING)
        if subtitle is None
        else TargetField(TargetDestination.SUBTITLE, TargetFieldState.VALUE, subtitle),
        authors=TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors),
        description=TargetField(
            TargetDestination.DESCRIPTION, held, "Kept." if populated else None
        ),
        series=TargetField(
            TargetDestination.SERIES,
            held,
            (TargetSeries("Kept", "1"),) if populated else None,
        ),
        genres=TargetField(
            TargetDestination.GENRES, held, ("Kept",) if populated else None
        ),
        tags=TargetField(TargetDestination.TAGS, TargetFieldState.MISSING),
    )
    local = (
        _local_isbn("0306406152", "valid_isbn_10"),
        _local_isbn("9780306406157", "valid_isbn_13"),
        *(() if language is None else (_local_language(language),)),
    )
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", title, (), fields=fields), local[:2]
    ).lanes[0]
    providers: list[ProviderObservation] = []
    if proven is not None:
        observation = provider_observation(
            "catalogue",
            (ProviderLaneResult(lane, ProviderStatus.CANDIDATES, (proven,)),),
            authority="hardcover",
        )
        if failed_lookup:
            first = observation.lanes[0]
            failed = ProviderLaneObservation(
                "lane_" + "b" * 64,
                first.kind,
                ProviderStatus.UNAVAILABLE,
                first.input_references,
                first.matched_family,
            )
            observation = replace(
                observation,
                query_kind=ProviderQueryKind.DISCOVERY,
                lanes=tuple(sorted((first, failed), key=lambda value: value.identity)),
            )
        providers.append(observation)
    for index, other in enumerate(others):
        providers.append(
            ProviderObservation(
                f"other-{index}",
                ProviderStatus.CANDIDATES,
                candidates=(other,),
                authority="inventaire",
            )
        )
    return _report(
        title=title, fields=fields, local_claims=local, providers=tuple(providers)
    )


def _audio_product(**overrides: object) -> dict[str, object]:
    product: dict[str, object] = {
        "asin": "B000000001",
        "runtimeLengthMin": 970,
        "title": "Synthetic Journey",
        "authors": [{"name": "Example Author"}],
        "summary": _DESCRIPTION,
        "genres": [{"type": "genre", "name": name} for name in _GENRES],
        "seriesPrimary": {"name": _SERIES[0], "position": _SERIES[1]},
    }
    product.update(overrides)
    return product


def _audiobook(
    *others: ProviderCandidate,
    target_title: str = "Synthetic Journey",
    product: dict[str, object] | None = None,
    populated: bool = False,
    language: str | None = None,
    failed_lookup: bool = False,
) -> MetadataReport:
    """A recording-admitted audiobook; each other record has no lane.

    ``language`` is the book's own local language claim; ``failed_lookup``
    adds a failed retry of the Audnexus ASIN lane that found the product.
    """
    base = synthetic_audiobook_product_lookup_report(
        (product or _audio_product(),),
        recording_runtime="58200.000",
        target_title=target_title,
    )
    held: dict[TargetDestination, str | tuple[str, ...] | tuple[TargetSeries, ...]] = {
        TargetDestination.SERIES: (TargetSeries("Kept", "1"),),
        TargetDestination.GENRES: ("Kept",),
        TargetDestination.DESCRIPTION: "Kept as it is.",
    }
    fields = tuple(
        (
            TargetField(
                field.destination, TargetFieldState.VALUE, held[field.destination]
            )
            if populated
            else TargetField(field.destination, TargetFieldState.MISSING)
        )
        if field.destination in held
        else field
        for field in base.target.fields
    )
    extra = tuple(
        ProviderObservation(
            f"other-{index}",
            ProviderStatus.CANDIDATES,
            candidates=(other,),
            authority="inventaire",
        )
        for index, other in enumerate(others)
    )
    providers = list(base.providers)
    if failed_lookup:
        index = next(
            index
            for index, value in enumerate(providers)
            if value.provider == "audnexus"
        )
        first = providers[index].lanes[0]
        failed = replace(
            first,
            identity="lane_" + "b" * 64,
            status=ProviderStatus.UNAVAILABLE,
            candidates=(),
            dispatch=None,
        )
        outcome = lane_dispatch_outcome(failed, starved=False)
        assert outcome is not None
        failed = replace(failed, dispatch=ProviderLaneDispatch(outcome))
        providers[index] = replace(
            providers[index],
            query_kind=ProviderQueryKind.DISCOVERY,
            lanes=tuple(sorted((first, failed), key=lambda value: value.identity)),
        )
    return MetadataReport.create(
        target=TargetFacts(
            base.target.connection, base.target.library, base.target.item, fields
        ),
        file=base.file,
        local_claims=(
            *base.local_claims,
            *(() if language is None else (_local_language(language),)),
        ),
        local_reasons=base.local_reasons,
        providers=tuple(sorted((*providers, *extra), key=lambda value: value.provider)),
        audio=base.audio,
    )


def _audio_record(provider: str = "inventaire", **claims: object) -> ProviderCandidate:
    values: dict[str, object] = {
        "title": "Synthetic Journey",
        "author": "Example Author",
        "isbn": False,
    }
    values.update(claims)
    return _candidate(provider, **values)  # type: ignore[arg-type]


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
        for field in compile_rich_metadata_preview(policy, report, proposal).fields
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

    An English edition of a translated novel, proven by its own ISBN, that
    names its translator at edition scope or states what it translates
    loses an empty fill. Kept on purpose: it fails closed (#1311).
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
    """A list of several series is not widened; it waits for #987."""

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


def _second_series(provider: str, identity: str = "edition-1") -> ProviderCandidate:
    """A record stating `_SERIES` and a second series, so the list has two."""
    candidate = _candidate(provider, identity)
    extra = (
        _claim(
            provider,
            identity,
            ClaimKind.SERIES,
            "Second Series",
            scope=ClaimScope.WORK,
            order=22,
        ),
        _claim(
            provider,
            identity,
            ClaimKind.SERIES_SEQUENCE,
            "1",
            scope=ClaimScope.WORK,
            order=23,
        ),
    )
    return replace(candidate, claims=(*candidate.claims, *extra))


def _two_proven(*, several: bool = False) -> MetadataReport:
    """Two records, each kept by its own lookup by the book's ISBN."""
    report = _ebook(_second_series("catalogue") if several else _candidate("catalogue"))
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", _TITLE, (), fields=report.target.fields),
        report.local_claims[:2],
    ).lanes[0]
    record = _second_series("hardcover-b") if several else _candidate("hardcover-b")
    second = provider_observation(
        "hardcover-b",
        (ProviderLaneResult(lane, ProviderStatus.CANDIDATES, (record,)),),
        authority="hardcover",
    )
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            sorted((*report.providers, second), key=lambda value: value.provider)
        ),
    )


def _reached_through_link(monkeypatch: pytest.MonkeyPatch, *providers: str) -> None:
    """Mark these providers' records as reached only through the owner's link.

    The synthetic builders cannot stand a link beside a record proven by the
    book's own title: while a link stands, records are compared with its
    anchor, so such a record contradicts it. In a real report the mix comes
    from the link's own lanes (#1477). Only `proven_record` reads the stub.
    """

    def reached(
        report: MetadataReport,
        provider: ProviderObservation,
        candidate: ProviderCandidate,
    ) -> str | None:
        return "owner_link_anchor" if provider.provider in providers else None

    monkeypatch.setattr(proven_record_module, "owner_link_reached", reached)


@pytest.mark.parametrize("several", (False, True), ids=("one_series", "several"))
def test_a_record_proven_by_itself_settles_beside_one_the_link_reached(
    monkeypatch: pytest.MonkeyPatch, several: bool
) -> None:
    """Delta review of review 1's fix: a mixed proof is a proof, as on main.

    With a list of several series every record must prove the book; one only
    the link reached still counts beside one that proves it by itself. Before
    the fix, such a list was left to the link gate citing only the link's
    record, so it was withheld where main admits it.
    """
    report = _two_proven(several=several)
    records = tuple(
        (provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
    )
    offered = (
        (TargetSeries(*_SERIES), TargetSeries("Second Series", "1"))
        if several
        else (TargetSeries(*_SERIES),)
    )

    _reached_through_link(monkeypatch, "hardcover-b")
    assert (
        proven_record_refusal(report, records, "series", offered=offered, every=several)
        is None
    )
    assert proof_records(report, records, every=several) == records
    assert proof_records(report, records, every=several, link_only=True) == (
        records[1],
    )

    _reached_through_link(monkeypatch, "catalogue", "hardcover-b")
    assert (
        proven_record_refusal(report, records, "series", offered=offered, every=several)
        == OWNER_LINK_ONLY
    )


@pytest.mark.parametrize("several", (False, True), ids=("one_series", "several"))
def test_a_proven_record_beside_one_the_link_reached_still_fills(
    monkeypatch: pytest.MonkeyPatch, several: bool
) -> None:
    """The fill cites both records, so the link gate does not withhold it."""
    report = _two_proven(several=several)
    _reached_through_link(monkeypatch, "hardcover-b")
    cited = {
        provider.provider: {claim.reference for claim in candidate.claims}
        for provider in report.providers
        for candidate in provider.candidates
    }

    fields = _rich_fields(report)

    names = ("series",) if several else tuple(fields)
    for name in names:
        field = fields[name]
        assert field.outcome == "projected", name
        references = set(field.source_evidence_references)
        assert references & cited["catalogue"], name
        assert references & cited["hardcover-b"], name
        assert not owner_link_only(
            report,
            field.source_evidence_references,
            _DESTINATIONS[name],
            field.desired_value,
            field.current_value,
        ), name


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
        for field in compile_rich_metadata_preview(policy, report, proposal).fields
        if field.field in _FIELDS
    }

    assert tuple(_plain(fields[field]) for field in _FIELDS) == expected


# ------------------------------------------------------- the owner's link

_DESTINATIONS = {
    "series": TargetDestination.SERIES,
    "description_fill": TargetDestination.DESCRIPTION,
    "genres": TargetDestination.GENRES,
}


def _linked(*others: ProviderCandidate) -> MetadataReport:
    """A work link whose anchor, not the book's own title, a record matches.

    The catalogue record names the linked book, so only the anchor proves it
    (`owner_link_anchor`); the link lane's own record is `owner_link`.
    """
    base = _ebook(
        _candidate("catalogue", title=LINKED_TITLE, author=LINKED_AUTHOR),
        *others,
        title="Wrong Local Title",
    )
    kept = linked_candidate(
        "open_library", "open-library-edition-1", "open-library-work-OL1W"
    )
    link = ProviderObservation(
        "open_library",
        ProviderStatus.CANDIDATES,
        (),
        (kept,),
        ProviderQueryKind.LINK,
        authority="open_library",
        lanes=(
            link_lane(
                "open_library",
                WORK_LINK.identity,
                kept,
                status=ProviderStatus.CANDIDATES,
            ),
        ),
    )
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=tuple(
            sorted((*base.providers, link), key=lambda value: value.provider)
        ),
        owner_link=OwnerLinkFacts(
            "ebook",
            "work",
            "open_library",
            WORK_LINK.identity,
            "admitted",
            anchor=(LINKED_TITLE, (LINKED_AUTHOR,)),
        ),
    )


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
        for field in compile_rich_metadata_preview(policy, report, proposal).fields
        if field.field in _FIELDS
    }


_AGREEING_BESIDE_THE_LINK = _candidate(
    "other-0", title=LINKED_TITLE, author=LINKED_AUTHOR, isbn=False
)


@pytest.mark.parametrize(
    "others", ((), (_AGREEING_BESIDE_THE_LINK,)), ids=("alone", "beside_agreeing")
)
def test_a_value_only_the_owners_link_proves_is_left_to_the_link_gate(
    others: tuple[ProviderCandidate, ...],
) -> None:
    """Review 1, B1: an agreeing unprovable record no longer lets it through.

    The fill cites only the records that prove it, all reached through the
    link, so the gate withholds it with ADR-0092's would-admit note and the
    owner is offered it. Before the fix, the series and genres cited the
    agreeing record too, so the gate let them be decided automatically.
    """
    report = _linked(*others)
    reached = {
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        if owner_link_reached(report, provider, candidate) is not None
        for claim in candidate.claims
    }
    unreached = {
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        if owner_link_reached(report, provider, candidate) is None
        for claim in candidate.claims
    }

    for name, field in _rich_fields(report).items():
        assert field.outcome == "projected", name
        assert set(field.source_evidence_references) <= reached, name
        assert not set(field.source_evidence_references) & unreached, name
        gate = owner_link_only(
            report,
            field.source_evidence_references,
            _DESTINATIONS[name],
            field.desired_value,
            field.current_value,
        )
        assert gate, name
        outcome = _rich_field_outcome(
            field,
            category=name,
            destination=_DESTINATIONS[name].value,
            policy_destination="automatic",
            proposal_id="review_proposal_" + "c" * 64,
            catalogue_sha256="d" * 64,
            link_only=gate,
        )
        assert (outcome.disposition, outcome.reason_code) == (
            "abstention",
            "owner_link_unqualified",
        ), name
        assert outcome.candidate_id is None
        assert outcome.to_data()["would_admit"] == {
            "alternative_reference": field.source_candidate_id,
            "rule": OWNER_LINK_WOULD_ADMIT_RULE,
        }


@pytest.mark.parametrize("field", ("series", "description", "genres"))
@pytest.mark.parametrize(
    "others", ((), (_AGREEING_BESIDE_THE_LINK,)), ids=("alone", "beside_agreeing")
)
def test_a_record_only_the_link_reached_proves_nothing_by_itself(
    field: str, others: tuple[ProviderCandidate, ...]
) -> None:
    """Review 1, B1, the second layer: the check itself names the link."""
    report = _linked(*others)
    records = tuple(
        (provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
        if provider.provider != "open_library"
    )
    offered = (TargetSeries(*_SERIES),) if field == "series" else ()

    assert (
        proven_record_refusal(report, records, field, offered=offered)  # type: ignore[arg-type]
        == OWNER_LINK_ONLY
    )


def test_the_adviser_still_reads_a_description_only_the_link_proves() -> None:
    """As on main: advice only suggests, and is never applied beside the link."""
    report = _linked(_AGREEING_BESIDE_THE_LINK)

    projected = DescriptionAdviceInput.from_report(report, DescriptionPreferences())

    assert projected.descriptions == (_DESCRIPTION,)
    # `admit_by_automatic_policy` applies nothing beside such a record.
    assert owner_link_records(report)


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
