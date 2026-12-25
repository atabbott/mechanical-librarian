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
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.proven_record import (
    REFUSAL_PRECEDENCE,
    first_refusal,
    proven_record_refusal,
)
from mechanical_librarian.domain.rich_metadata_preview import (
    compile_rich_metadata_preview,
)
from tests.support.audiobook_reports import synthetic_audiobook_product_lookup_report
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
) -> MetadataReport:
    """A recording-admitted audiobook; each other record has no lane."""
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
    return MetadataReport.create(
        target=TargetFacts(
            base.target.connection, base.target.library, base.target.item, fields
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=tuple(
            sorted((*base.providers, *extra), key=lambda value: value.provider)
        ),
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


@_MEDIA
def test_a_populated_field_keeps_mains_rule(medium: str) -> None:
    """Nothing the library holds is replaced, and main's rules decide there."""
    contradicting = _other(medium, title="Different Book", author="Other Author")
    report = (
        _ebook(_candidate("catalogue"), contradicting, populated=True)
        if medium == "ebook"
        else _audiobook(contradicting, populated=True)
    )

    fields = _preview(report)

    assert all(value[0] != "projected" for value in fields.values())
    assert all(
        value[1]
        not in {
            "target_work_contradicted",
            "source_translation_or_adaptation",
            "book_part_or_excerpt",
        }
        for value in fields.values()
    )


# ----------------------------------------------------------- the adviser


def test_the_adviser_reads_a_description_one_proven_record_states() -> None:
    report = _ebook(_candidate("catalogue"), _candidate("other-0"))

    advice = DescriptionAdviceInput.from_report(report, DescriptionPreferences())

    assert advice.descriptions == (_DESCRIPTION,)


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
