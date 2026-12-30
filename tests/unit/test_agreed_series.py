"""One series the evidence agrees on fills an empty series field (#1746, #1748).

Each term and refusal of `domain/agreed_series.py`, then the fill through the
real proposal set and rich preview. Every report is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from mechanical_librarian.application.metadata_report import (
    ProviderLaneResult,
    TargetSnapshot,
    metadata_discovery_plan,
    provider_observation,
)
from mechanical_librarian.domain.agreed_series import agreed_series
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.level_proposal_set import live_proposal_set
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    ProviderCandidate,
    ProviderStatus,
    TargetDestination,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalResult,
    evaluate_report,
    keeps_combinations,
    level_evidence,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.rich_metadata_preview import (
    RichFieldPreview,
    compile_rich_metadata_preview,
)
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import (
    ShadowFieldOutcome,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.owner_links import LINKED_TITLE
from tests.support.proposal_evidence import _claim
from tests.support.proven_record_reports import (
    _AGREEING_BESIDE_THE_LINK,
    _SERIES,
    _audio_record,
    _audiobook,
    _candidate,
    _ebook,
    _linked,
)

_NAMED_TITLE = "Real Tigers: Slough House Book 3"


def _from(report: MetadataReport, **authorities: str) -> MetadataReport:
    """The report with the named beside-the-lane records from these sources.

    `_ebook` gives every record beside the proven one to one source.
    """
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            replace(provider, authority=authorities[key])
            if (key := provider.provider.replace("-", "_")) in authorities
            else provider
            for provider in report.providers
        ),
        audio=report.audio,
    )


def _agreed(report: MetadataReport) -> tuple[str, str] | None:
    found = agreed_series(report)
    return None if found is None else (found.basis, str(found.number))


def _series(report: MetadataReport, option: str = "source_order") -> RichFieldPreview:
    builtin = MetadataPolicyProfile.builtin()
    options = {**dict(builtin.options), "series": option}
    destinations = {**dict(builtin.destinations), "series": "automatic"}
    policy = resolve_policy(
        MetadataPolicyProfile.create("Agreed series", options, destinations),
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


def _cited(report: MetadataReport, field: RichFieldPreview) -> set[str]:
    """The sources whose records a fill cites."""
    return {
        provider.provider
        for provider in report.providers
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.reference in field.source_evidence_references
    }


def _with_series(
    candidate: ProviderCandidate, *series: tuple[str, str]
) -> ProviderCandidate:
    """The record with this list of series in place of its own."""
    claims = tuple(
        _claim(
            candidate.work_identity.removesuffix("-work"),
            candidate.identity,
            kind,
            value,
            scope=ClaimScope.WORK,
            order=20 + 2 * index + offset,
        )
        for index, pair in enumerate(series)
        for offset, (kind, value) in enumerate(
            zip((ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE), pair, strict=True)
        )
    )
    kinds = {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
    return replace(
        candidate,
        claims=(
            *(claim for claim in candidate.claims if claim.kind not in kinds),
            *claims,
        ),
    )


def _two(
    first: tuple[str, str | None] | None,
    second: tuple[str, str | None] | None,
    *,
    title: str = "Real Tigers",
) -> MetadataReport:
    return _ebook(
        _candidate("catalogue", series=first),
        _candidate("other-0", series=second, isbn=False),
        title=title,
    )


def test_two_sources_that_give_one_series_and_number_agree() -> None:
    report = _two(("Slough House", "3"), ("Slough House", "3.0"))

    assert _agreed(report) == ("sources_agree", "3")


def test_one_source_is_not_two() -> None:
    assert _agreed(_two(("Slough House", "3"), None)) is None


def test_a_missing_number_is_no_vote_and_no_objection() -> None:
    assert _agreed(_two(("Slough House", "3"), ("Slough House", None))) is None


@pytest.mark.parametrize("second", ["4", "3.5"])
def test_another_number_refuses(second: str) -> None:
    assert _agreed(_two(("Slough House", "3"), ("Slough House", second))) is None


def test_a_number_that_is_not_whole_stays_with_the_owner() -> None:
    assert _agreed(_two(("Slough House", "2.5"), ("Slough House", "2.5"))) is None


def test_as_many_sources_for_another_series_is_a_tie() -> None:
    report = _ebook(
        _candidate("catalogue"),
        _candidate("other-0", isbn=False),
        _candidate("other-1", series=("River Cartwright", "1"), isbn=False),
        _candidate("other-2", series=("River Cartwright", "1"), isbn=False),
    )

    assert _agreed(report) == ("sources_agree", "3")
    assert _agreed(_from(report, other_2="google_books")) is None


def test_audible_and_audnexus_are_one_source() -> None:
    report = _ebook(
        None, _candidate("other-0", isbn=False), _candidate("other-1", isbn=False)
    )

    def agreed(second: str) -> object:
        spread = _from(report, other_0="audible_catalog", other_1=second)
        level = level_evidence(spread, WorkIdentityLevel.TITLE_AND_CREATOR)
        return agreed_series(spread, level)

    assert agreed("audnexus") is None
    assert agreed("hardcover") is not None


def test_the_title_names_the_one_source_series_beside_its_own_title() -> None:
    report = _ebook(_candidate("catalogue", title=_NAMED_TITLE), title=_NAMED_TITLE)

    assert _agreed(report) == ("title_names_series", "3")


@pytest.mark.parametrize(
    "title",
    [
        "Slough House 3: Real Tigers",
        "Real Tigers (Slough House #3)",
        "Real Tigers - The Slough House Series, Book Three",
        "Real Tigers: Slough House III",
        "Real Tigers: The Third Slough House Novel",
        "Real Tigers: A Slough House Novel",
        # A year is never a series number.
        "Real Tigers: Slough House Book 3 (Winner of the 2016 Prize)",
    ],
)
def test_a_title_may_name_the_series_beside_it_in_many_ways(title: str) -> None:
    report = _ebook(_candidate("catalogue", title=title), title=title)

    assert _agreed(report) == ("title_names_series", "3")


@pytest.mark.parametrize(
    ("title", "series"),
    [
        # The series is the book's own name, or a word inside it.
        ("Real Tigers: A Novel", ("Real Tigers", "3")),
        ("Children of Dune", ("Dune", "1")),
        ("Dune Messiah: A Novel", ("Dune", "2")),
        ("Slough House: Real Tigers", ("Slough House", "3")),
        # The title gives another number, or one that is not whole or not read.
        ("Real Tigers: Slough House Book 4", ("Slough House", "3")),
        ("Real Tigers: Slough House IV", ("Slough House", "3")),
        ("Real Tigers: Slough House Book V", ("Slough House", "3")),
        ("Real Tigers: Slough House Book Thirteen", ("Slough House", "3")),
        ("Real Tigers: Slough House Book Thirty", ("Slough House", "3")),
        ("Real Tigers: Slough House Book 3.5", ("Slough House", "3")),
        ("Real Tigers: Slough House Book 3\u00bd", ("Slough House", "3")),
        ("Real Tigers: Slough House Book Three and a Half", ("Slough House", "3")),
        ("Real Tigers: Slough House Book Zero", ("Slough House", "3")),
        ("Real Tigers: Slough House Book \u00b2", ("Slough House", "3")),
        ("Real Tigers: Slough House Book \u2462", ("Slough House", "3")),
        ("Real Tigers: Book 4 of Slough House", ("Slough House", "3")),
        ("Real Tigers: Slough House, Book the Fourth", ("Slough House", "3")),
        ("Real Tigers: The 4th Slough House Novel", ("Slough House", "3")),
        ("Real Tigers: Slough House: Book 4", ("Slough House", "3")),
        ("Slough House 4: Real Tigers", ("Slough House", "3")),
    ],
)
def test_a_title_that_does_not_name_the_series_and_number_refuses(
    title: str, series: tuple[str, str]
) -> None:
    report = _ebook(_candidate("catalogue", title=title, series=series), title=title)

    assert _agreed(report) is None


@pytest.mark.parametrize(
    "title", ["Real Tigers: Slough House Book 4", "Slough House 4"]
)
def test_the_title_number_also_binds_two_sources_by_any_spelling(title: str) -> None:
    report = _ebook(
        _candidate("catalogue", title=title, series=("Slough House Series", "3")),
        _candidate("other-0", title=title, series=("Slough House", "3"), isbn=False),
        title=title,
    )

    assert _agreed(report) is None


def test_a_subtitle_with_another_number_refuses() -> None:
    report = _ebook(
        _candidate("catalogue"),
        _candidate("other-0", isbn=False),
        subtitle="Slough House Book 4",
    )

    assert _agreed(report) is None


def test_a_record_title_naming_a_collection_refuses() -> None:
    report = _ebook(
        _candidate("catalogue"),
        _candidate("other-0", isbn=False, subtitle="Books 1-3 Box Set"),
    )

    assert _agreed(report) is None


def test_an_author_universe_refuses() -> None:
    assert _agreed(_two(("Herronverse", "3"), ("Herronverse", "3"))) is None


def test_a_record_of_another_book_has_no_vote_and_refuses_the_same_value() -> None:
    def report(*others: ProviderCandidate) -> MetadataReport:
        return _from(_ebook(_candidate("catalogue"), *others), other_1="google_books")

    def other_book(name: str, number: str) -> ProviderCandidate:
        return _candidate(
            name,
            title="Quite Another Book",
            author="Someone Else",
            series=("Slough House", number),
            isbn=False,
        )

    agreeing = _candidate("other-0", isbn=False)
    assert _agreed(report(other_book("other-0", "3"))) is None
    assert _agreed(report(agreeing, other_book("other-1", "3"))) is None
    assert _agreed(report(agreeing, other_book("other-1", "1"))) == (
        "sources_agree",
        "3",
    )


def test_an_offer_must_start_with_the_series_and_number() -> None:
    found = agreed_series(_two(("Slough House", "3"), ("Slough House", "3")))

    assert found is not None and found.number == Decimal(3)
    assert found.leads((TargetSeries("The Slough House", "3.0"),))
    assert found.leads((TargetSeries("Slough House", "3"), TargetSeries("X", "1")))
    assert not found.leads((TargetSeries("X", "1"), TargetSeries("Slough House", "3")))
    assert not found.leads((TargetSeries("Slough House", "4"),))
    assert not found.leads(())


@pytest.mark.parametrize("option", ["source_order", "primary_narrative"])
def test_the_agreed_series_fills_where_the_lists_differ(option: str) -> None:
    report = _ebook(
        _candidate("catalogue"),
        _candidate("other-0", isbn=False),
        _candidate("other-1", series=("River Cartwright", "1"), isbn=False),
    )

    field = _series(report, option)

    assert (field.outcome, field.desired_value) == (
        "projected",
        ({"name": "Slough House", "sequence": "3"},),
    )
    assert _cited(report, field) == {"catalogue", "other-0"}


def _also_proven(report: MetadataReport, record: ProviderCandidate) -> MetadataReport:
    """The report with one more record the book's own ISBN lookup returned."""
    claims = tuple(
        claim for claim in report.local_claims if claim.kind is ClaimKind.ISBN
    )
    lane = metadata_discovery_plan(
        TargetSnapshot("ebook", _NAMED_TITLE, (), fields=report.target.fields), claims
    ).lanes[0]
    second = provider_observation(
        "second",
        (ProviderLaneResult(lane, ProviderStatus.CANDIDATES, (record,)),),
        authority="open_library",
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


def test_the_agreed_series_replaces_another_choice_of_the_offered_lists() -> None:
    """The title names the agreed series, so no title combination offers it, and
    the one that is left holds another proven record's own series."""
    report = _also_proven(
        _ebook(
            _candidate(
                "catalogue", title=_NAMED_TITLE, series=("River Cartwright", "1")
            ),
            _candidate("other-0", title=_NAMED_TITLE, isbn=False),
            title=_NAMED_TITLE,
        ),
        _candidate("second", title=_NAMED_TITLE),
    )

    field = _series(report, "primary_narrative")

    assert field.desired_value == ({"name": "Slough House", "sequence": "3"},)
    assert _cited(report, field) == {"second", "other-0"}


@pytest.mark.parametrize(
    ("second", "outcome", "value"),
    [
        pytest.param(("River Cartwright", "1"), "abstain", None, id="another-series"),
        pytest.param(
            ("Slough House", "3"),
            "projected",
            ({"name": "Slough House", "sequence": "3"},),
            id="the-same-series",
        ),
        pytest.param(
            None,
            "projected",
            ({"name": "Slough House", "sequence": "3"},),
            id="no-series",
        ),
    ],
)
@pytest.mark.parametrize("named", [0, 1], ids=["first-named", "second-named"])
@pytest.mark.parametrize("option", ["source_order", "primary_narrative"])
def test_two_proven_records_that_give_different_series_ask(
    option: str,
    named: int,
    second: tuple[str, str] | None,
    outcome: str,
    value: tuple[dict[str, str], ...] | None,
) -> None:
    """A title that holds one series' name leaves only the other in a safe
    combination, which says nothing for either (#3014)."""
    title = ("The Tigers of Slough House", "River Cartwright and the Tigers")[named]
    report = _also_proven(
        _ebook(_candidate("catalogue", title=title), title=title),
        _candidate("second", title=title, series=second),
    )

    field = _series(report, option)

    assert (field.outcome, field.desired_value) == (outcome, value)


def test_a_number_too_long_to_read_leaves_the_series_to_the_owner() -> None:
    title = "Real Tigers: Slough House Book " + "9" * 309
    report = _ebook(_candidate("catalogue", title=title), title=title)

    assert _agreed(report) is None


@pytest.mark.parametrize(
    ("title", "outcome", "reason"),
    (
        ("Real Tigers: Slough House Book 3", "projected", None),
        ("Real Tigers", "projected", None),
        (
            "Real Tigers: Slough House Book 2",
            "abstain",
            "series_conflicting_membership",
        ),
    ),
    ids=("same_number", "no_number", "other_number"),
)
def test_a_title_giving_the_series_another_number_stops_one_records_fill(
    title: str, outcome: str, reason: str | None
) -> None:
    """The book's own title is evidence against the number one record states."""
    report = _ebook(_candidate("catalogue"), title=title)

    field = _series(report)

    assert (field.outcome, field.reason) == (outcome, reason)


def test_a_direction_mark_after_a_bracket_is_no_part_of_a_title() -> None:
    title = "Real Tigers (Slough House)\u200e"
    report = _ebook(_candidate("catalogue", title=title), title=title)

    assert _agreed(report) == ("title_names_series", "3")


def test_a_series_named_only_by_an_apostrophe_does_not_fail_the_preview() -> None:
    report = _ebook(_candidate("catalogue", series=("\u2019", "3")))

    assert _agreed(report) is None


def test_an_ebook_offered_the_agreed_series_only_with_another_asks() -> None:
    """Automatic could not add the other later (ADR-0119), and it does not fall
    back to the series the evidence agrees less on."""
    both = (("Slough House", "3"), ("Spook Street", "2"))
    report = _also_proven(
        _ebook(
            _candidate(
                "catalogue", title=_NAMED_TITLE, series=("River Cartwright", "1")
            ),
            _with_series(_candidate("other-0", title=_NAMED_TITLE, isbn=False), *both),
            title=_NAMED_TITLE,
        ),
        _with_series(_candidate("second", title=_NAMED_TITLE), *both),
    )

    assert _agreed(report) == ("title_names_series", "3")
    field = _series(report, "primary_narrative")
    assert (field.outcome, field.reason) == ("abstain", "series_several_offered")


def test_an_ebook_whose_longer_list_holds_the_agreed_series_says_why() -> None:
    """The one-series list is not offered beside a longer one that covers it."""
    report = _from(
        _ebook(
            _candidate("catalogue"),
            _candidate("other-0", isbn=False),
            _with_series(
                _candidate("other-1", isbn=False),
                ("Slough House", "3"),
                ("River Cartwright", "1"),
            ),
        ),
        other_1="google_books",
    )

    assert _agreed(report) == ("sources_agree", "3")
    field = _series(report)
    assert (field.outcome, field.reason) == ("abstain", "series_several_offered")


def test_an_audiobook_fill_cites_the_record_proven_to_be_the_book() -> None:
    """The proven record's list holds the one series; the lists that start with
    it and hold more rest on records no lookup proved."""
    both = (_SERIES, ("River Cartwright", "1"))
    report = _from(
        _audiobook(
            _with_series(_audio_record("other-0"), *both),
            _with_series(_audio_record("other-1"), *both),
        ),
        other_1="google_books",
    )

    field = _series(report)

    assert field.desired_value == ({"name": _SERIES[0], "sequence": _SERIES[1]},)
    assert _cited(report, field) == {"audnexus", "other-0", "other-1"}
    _, outcome = _live_outcome(report, WorkIdentityLevel.IDENTIFIER)
    assert outcome.disposition == "candidate"
    assert set(outcome.citation_ids) == set(field.source_evidence_references)


def test_a_series_is_filled_when_no_title_combination_offers_it() -> None:
    """`primary_narrative` finds no candidate there, and the rule still reads."""
    report = _from(
        _ebook(
            None,
            _candidate("other-0", title=_NAMED_TITLE, isbn=False),
            _candidate("other-1", title=_NAMED_TITLE, isbn=False),
            title=_NAMED_TITLE,
        ),
        other_1="google_books",
    )

    filled, outcome = _live_outcome(report, WorkIdentityLevel.TITLE_AND_CREATOR)

    assert (filled, outcome.disposition) == (True, "candidate")


def test_a_populated_series_is_left_as_it_is() -> None:
    report = _ebook(
        _candidate("catalogue"),
        _candidate("other-0", isbn=False),
        _candidate("other-1", series=("River Cartwright", "1"), isbn=False),
        populated=True,
    )

    assert _series(report).outcome != "projected"


def test_level_records_count_only_at_the_level() -> None:
    report = _from(
        _ebook(
            None, _candidate("other-0", isbn=False), _candidate("other-1", isbn=False)
        ),
        other_1="google_books",
    )
    level = level_evidence(report, WorkIdentityLevel.TITLE_AND_CREATOR)

    assert _agreed(report) is None
    assert agreed_series(report, level) is not None


def _live_outcome(
    report: MetadataReport, level: WorkIdentityLevel
) -> tuple[bool, ShadowFieldOutcome]:
    """Whether the level filled the series, and the decided series outcome."""
    builtin = MetadataPolicyProfile.builtin()
    policy = resolve_policy(
        MetadataPolicyProfile.create(
            "Agreed series",
            dict(builtin.options),
            {**dict(builtin.destinations), "series": "automatic"},
        ),
        report.target.library,
    )
    live = live_proposal_set(report, policy, level, 0)
    case = ReviewCase.create(live, report)
    packet = ShadowReviewPacket.create(case, live, report, include_policy_ignored=True)
    outcome = next(
        value
        for value in ShadowOutcomeSet.create(
            case,
            decide_shadow_packet(packet),
            policy,
            1,
            report,
            live,
            media_kind=live.media_kind,
            genre_list=starter_genre_list(),
        ).outcomes
        if value.destination == "series"
    )
    fills = live.level_fills
    return (
        fills is not None and TargetDestination.SERIES in fills.destinations
    ), outcome


def test_the_level_fills_a_series_two_of_its_records_agree_on() -> None:
    report = _from(
        _ebook(
            None, _candidate("other-0", isbn=False), _candidate("other-1", isbn=False)
        ),
        other_1="google_books",
    )

    filled, outcome = _live_outcome(report, WorkIdentityLevel.TITLE_AND_CREATOR)

    assert (filled, outcome.disposition) == (True, "candidate")
    asked, outcome = _live_outcome(report, WorkIdentityLevel.IDENTIFIER)
    assert (asked, outcome.disposition) == (False, "abstention")


def test_one_record_of_the_level_leaves_its_series_to_the_owner() -> None:
    report = _ebook(None, _candidate("other-0", isbn=False))

    filled, outcome = _live_outcome(report, WorkIdentityLevel.TITLE_AND_CREATOR)

    assert (filled, outcome.disposition) == (False, "abstention")


def test_competing_lists_fill_with_the_agreed_series_and_the_title_stays() -> None:
    report = _ebook(
        _candidate("catalogue"),
        _candidate("other-0", isbn=False),
        _candidate("other-1", series=("River Cartwright", "1"), isbn=False),
    )

    _, outcome = _live_outcome(report, WorkIdentityLevel.IDENTIFIER)

    assert outcome.disposition == "candidate"
    assert outcome.policy_destination == "automatic"


def test_a_level_series_may_not_undo_a_live_title_combination() -> None:
    first = _ebook(_candidate("catalogue"), title="Real Tigers: A Novel")
    other = _ebook(
        _candidate("catalogue", series=("River Cartwright", "1")),
        title="Real Tigers: A Novel",
    )

    def series(report: MetadataReport) -> tuple[ProposalResult, ...]:
        return tuple(
            value
            for value in evaluate_report(report).results
            if value.destination is TargetDestination.SERIES
        )

    live = evaluate_report(first)
    assert any(
        selection.destination is TargetDestination.SERIES and selection.alternative_id
        for combination in live.bibliographic_combinations
        for selection in combination.selections
    )
    assert keeps_combinations(live, series(first))
    assert not keeps_combinations(live, series(other))


@pytest.mark.parametrize(
    ("title", "linked_title", "agreeing", "expected"),
    (
        ("Slough House 5: Wrong", LINKED_TITLE, True, ("sources_agree", "3")),
        ("Slough House 5: Wrong", LINKED_TITLE, False, None),
        ("Slough House 3: Wrong", LINKED_TITLE, False, ("title_names_series", "3")),
        (
            "Wrong",
            f"{LINKED_TITLE}: Slough House Book 3",
            False,
            ("title_names_series", "3"),
        ),
    ),
    ids=(
        "sources_outweigh_the_file",
        "file_says_another",
        "file_says_it",
        "link_says_it",
    ),
)
def test_a_linked_books_series_is_not_refused_by_the_files_title(
    title: str, linked_title: str, agreeing: bool, expected: tuple[str, str] | None
) -> None:
    """The owner's link names the book, so the number in the file's title may
    be another's: it counts for the series, never against it (#2893)."""
    others = (_AGREEING_BESIDE_THE_LINK,) if agreeing else ()

    assert _agreed(_linked(*others, title=title, linked_title=linked_title)) == expected


@pytest.mark.parametrize(
    ("title", "linked_title", "outcome"),
    (
        ("Joe Country: Slough House Book 6", "Real Tigers", "projected"),
        ("Real Tigers", "Real Tigers: Slough House Book 2", "abstain"),
    ),
    ids=("file_names_another_book", "link_gives_another_number"),
)
def test_a_linked_books_own_number_is_read_from_the_linked_title(
    title: str, linked_title: str, outcome: str
) -> None:
    field = _series(_linked(title=title, linked_title=linked_title))

    assert field.outcome == outcome
