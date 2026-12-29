"""Policy settings in combination, on made-up books.

Twenty-seven policies hold every pair of settings two fields can have. Each is
applied to each book, and the decisions are checked against three promises of
the policy page: Automatic acts only on a field set to Automatic, one field's
setting changes nothing about another field (title, subtitle and series are
decided together), and Preview names what Automatic decides.
"""

from __future__ import annotations

import json
from dataclasses import replace
from itertools import product
from pathlib import Path
from random import Random

import pytest

from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_policy import (
    PolicyFieldComparison,
    preview_policy,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.cover_qualification_policy import (
    cover_aware_qualified_policy_options,
)
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    human_review_destinations,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from tests.support.audiobook_reports import (
    publish_audiobook_preview,
    synthetic_audiobook_bibliographic_report,
)
from tests.support.decision_books import (
    Book,
    FieldDecision,
    decide,
    generated_book,
    policy_profile,
    report_for,
)
from tests.support.policy_preview import _Capture

# Adult content has one setting.
FIELDS = tuple(field for field in OPTION_CATALOGUE if field != "explicit")
SETTINGS = ("automatic", "ask", "ignore")
# The policy field that governs each library field.
GOVERNED_BY = {
    "title": "title_layout",
    "subtitle": "subtitle",
    "authors": "contributor_names",
    "narrators": "contributor_names",
    "publishedDate": "date_precision",
    "publisher": "publisher_preference",
    "language": "language_rendering",
    "series": "series",
    "genres": "genres",
    "tags": "tags",
    "description": "description_fill",
    "isbn": "isbn_form",
    "asin": "asin",
}
LISTS = {"series", "genres", "tags"}
# Decided together: a title that drops its series label asks unless the series is
# kept or filled, or a subtitle split keeps the label.
JOINED = {"title": "title_layout", "subtitle": "subtitle", "series": "series"}
# Between them Automatic writes each field on at least one medium.
BOOKS = tuple(
    pytest.param(media, seed, id=f"{media}-{seed}")
    for media, seeds in (("audiobook", (1, 5, 21, 27)), ("ebook", (0, 1, 5, 8)))
    for seed in seeds
)


def _rows() -> tuple[tuple[str, ...], ...]:
    """Twenty-seven rows of settings holding all nine pairs for any two fields.

    Each field is a direction in three-dimensional space over the integers
    modulo three, and each row a point. No two directions are multiples of one
    another, so any two fields take every pair of settings in three rows.
    """
    directions = [
        line
        for line in product(range(3), repeat=3)
        if any(line) and next(filter(None, line)) == 1
    ]
    return tuple(
        tuple(
            SETTINGS[sum(a * b for a, b in zip(line, point, strict=True)) % 3]
            for line in directions[: len(FIELDS)]
        )
        for point in product(range(3), repeat=3)
    )


def _policies(book: Book, seed: int) -> tuple[Book, ...]:
    """The book under each row, with one option the page offers per setting."""
    draw = Random(seed)
    offered = cover_aware_qualified_policy_options()
    options = {
        (field, setting): draw.choice(
            [
                option
                for option in OPTION_CATALOGUE[field]
                if setting != "automatic" or f"{field}:{option}" in offered
            ]
        )
        for field, setting in product(FIELDS, SETTINGS)
    }
    return tuple(
        replace(
            book,
            options=tuple(
                (field, options[field, setting])
                for field, setting in zip(FIELDS, row, strict=True)
            ),
            destinations=tuple(zip(FIELDS, row, strict=True)),
        )
        for row in _rows()
    )


def _same(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=list)


def _previewed_write(row: PolicyFieldComparison) -> str | None:
    """The value Preview says Automatic writes to the row's field."""
    side = row.draft
    value = _same(side.desired_value)
    writes = side.outcome == "projected" and row.draft_destination == "automatic"
    return value if writes and value != _same(side.current_value) else None


def test_every_pair_of_settings_is_in_the_table() -> None:
    rows = _rows()

    assert len(FIELDS) == 13
    for left in range(len(FIELDS)):
        for right in range(left):
            assert len({(row[left], row[right]) for row in rows}) == 9


@pytest.mark.parametrize(("media", "seed"), BOOKS)
def test_settings_in_combination_keep_the_policy_page_promises(
    media: str, seed: int
) -> None:
    ignored = tuple((field, "ignore") for field in FIELDS)
    decided: dict[tuple[str, ...], FieldDecision] = {}
    written = set()
    for book in _policies(generated_book(seed, media), seed):
        settings = dict(book.destinations)
        outcome = decide(book)
        profile = policy_profile(book)
        active = MetadataPolicyProfile.create(
            "Ignored",
            dict(profile.options),
            {**dict(profile.destinations), **dict(ignored)},
        )
        (library,) = preview_policy(
            profile,
            (outcome.report.target.library,),
            {},
            _Capture((outcome.report,), active),
        ).libraries
        previewed = {
            row.destination: _previewed_write(row)
            for row in library.comparisons[0].fields
        }
        for name, field in GOVERNED_BY.items():
            decision = outcome.fields.get(name)
            if decision is None:
                assert previewed.get(name) is None, name
                continue
            if decision.writes:
                written.add(name)
            # Automatic acts only on a field set to Automatic, and a field set
            # to Ignore is left alone, a subtitle too (#2729).
            assert not decision.writes or settings[field] == "automatic", name
            if settings[field] == "ignore":
                assert decision.disposition == "ignore", name
            # Preview names what Automatic decides. A list is written joined to
            # the members the library holds, so its value is not compared.
            preview = previewed.get(name)
            if name in LISTS:
                assert not decision.writes or preview is not None, name
                assert preview is None or (
                    decision.destination == "automatic"
                    and decision.disposition == "candidate"
                ), name
            else:
                value = _same(decision.value) if decision.writes else None
                assert preview == value, name
            # Another field's setting changes nothing about this one. Subtitle
            # or Series on Ignore decides the rest of the group as on Ask me
            # (#2722); Title and subtitle on Ignore keeps the title as it is.
            beside = JOINED.values() if name in JOINED else (field,)
            own = (
                name,
                *(
                    "ask"
                    if other != field
                    and other in {"subtitle", "series"}
                    and settings[other] == "ignore"
                    else settings[other]
                    for other in beside
                ),
            )
            assert decided.setdefault(own, decision) == decision, own
    assert written


@pytest.mark.parametrize("subtitle", SETTINGS)
@pytest.mark.parametrize("option", ("fill_empty", "corroborated_split"))
def test_a_subtitle_with_nothing_to_split_leaves_the_title_decided(
    tmp_path: Path, option: str, subtitle: str
) -> None:
    """ "Use a confirmed split" stops the title only when there is a split (#2810)."""
    report = report_for(generated_book(67, "audiobook"))
    repository = open_repository(tmp_path / "state.sqlite3")
    case_id, policy = publish_audiobook_preview(
        repository,
        report,
        ("title_layout",),
        selected_options={"subtitle": option},
        selected_destinations={"subtitle": subtitle},
    )
    previewed = {
        row.destination: _previewed_write(row)
        for row in _preview_against_ignored(policy, report)
    }

    outcome = ShadowOutcomeSet.from_json(repository.persist_shadow_outcome(case_id, 4))
    proposal = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    case = ReviewCase.create(proposal, report)
    written = {
        decision.destination: _automatic_decision_value(
            decision, case, report, proposal, outcome, starter_genre_list()
        )
        for document in repository.get_review_case_decisions(case_id)
        for decision in (AutomaticDecision.from_json(document),)
        if decision.outcome == "candidate"
    }
    repository.close()

    assert previewed["title"] == _same("Winter’s Ledger")
    assert written == {"title": {"kind": "text", "value": "Winter’s Ledger"}}


@pytest.mark.parametrize("stored", (None, "Another Subtitle", "of Courage"))
@pytest.mark.parametrize("subtitle", SETTINGS)
@pytest.mark.parametrize("layout", ("preserve", "title_and_subtitle"))
@pytest.mark.parametrize(
    "current,source_title,source_subtitle",
    (
        pytest.param(
            "Synthetic Journey: A Tale of Courage",
            "Synthetic Journey",
            "A Tale of Courage",
            id="confirmed",
        ),
        pytest.param(
            "Synthetic Journey: A Tale of Courage",
            "Synthetic Journey",
            "A Voyage Beyond",
            id="another_subtitle",
        ),
        pytest.param(
            "Synthetic Journey: A Tale of Courage",
            "Synthetic Journey",
            None,
            id="no_subtitle",
        ),
        pytest.param(
            "旅の物語勇気の話", "旅の物語", "勇気の話", id="no_spaces_between_words"
        ),
        pytest.param(
            "Synthetic Journey: Courage",
            "Synthetic Journey Again",
            "Courage",
            id="as_many_words",
        ),
        pytest.param(
            "Synthetic Journey: Courage",
            "Synthetic Journey The Complete Saga",
            "Courage",
            id="more_words",
        ),
    ),
)
def test_a_title_never_loses_a_subtitle_the_split_does_not_write(
    tmp_path: Path,
    current: str,
    source_title: str,
    source_subtitle: str | None,
    layout: str,
    subtitle: str,
    stored: str | None,
) -> None:
    """Half a split is never decided, whatever Subtitle is set to (#2810), nor
    beside a stored subtitle that says something else (#2838)."""
    report = synthetic_audiobook_bibliographic_report(
        title=current,
        source_title=source_title,
        source_subtitle=source_subtitle,
        target_subtitle=stored,
    )
    repository = open_repository(tmp_path / "state.sqlite3")
    case_id, _ = publish_audiobook_preview(
        repository,
        report,
        ("title_layout",),
        selected_options={"title_layout": layout, "subtitle": "corroborated_split"},
        selected_destinations={"subtitle": subtitle},
    )
    outcome = ShadowOutcomeSet.from_json(repository.persist_shadow_outcome(case_id, 4))
    title = next(field for field in outcome.outcomes if field.destination == "title")
    decided = {
        decision.destination
        for document in repository.get_review_case_decisions(case_id)
        for decision in (AutomaticDecision.from_json(document),)
        if decision.outcome == "candidate"
    }
    repository.close()

    assert title.disposition == "candidate"
    assert decided in (set(), {"title", "subtitle"})


@pytest.mark.parametrize("stored", ("Another Subtitle", "A Tale of Courage"))
def test_a_respelled_title_beside_an_ignored_subtitle_is_decided(
    tmp_path: Path, stored: str
) -> None:
    """A change of case, spacing or punctuation loses no word (#2838)."""
    report = synthetic_audiobook_bibliographic_report(
        title="Synthetic's_Journey",
        source_title="Synthetics Journey",
        source_subtitle=None,
        target_subtitle=stored,
    )
    assert _decided_beside_a_split(tmp_path, report, "ignore") == {"title"}


@pytest.mark.parametrize("subtitle", SETTINGS)
@pytest.mark.parametrize("stored", ("A Tale of Courage", "a tale of courage!"))
def test_a_title_that_repeats_an_ignored_subtitle_is_decided_alone(
    tmp_path: Path, stored: str, subtitle: str
) -> None:
    """Leaving out what the ignored subtitle already says loses nothing (#2838);
    the other settings decide the pair, so they still hold the title."""
    report = synthetic_audiobook_bibliographic_report(target_subtitle=stored)
    decided = _decided_beside_a_split(tmp_path, report, subtitle)
    assert decided == ({"title"} if subtitle == "ignore" else set())


@pytest.mark.parametrize(
    ("title", "subtitle"),
    (
        ("automatic", "automatic"),
        ("automatic", "ask"),
        ("automatic", "ignore"),
        ("ask", "automatic"),
    ),
)
@pytest.mark.parametrize("layout", ("preserve", "title_and_subtitle"))
@pytest.mark.parametrize("stored", (None, "Another Subtitle", "A Tale of Courage"))
def test_preview_leaves_a_split_automatic_holds_back_to_the_owner(
    tmp_path: Path, stored: str | None, layout: str, title: str, subtitle: str
) -> None:
    """Preview says Automatic writes exactly the title and subtitle it decides. What
    it holds back is left to the owner, with its value (#2846)."""
    report = synthetic_audiobook_bibliographic_report(target_subtitle=stored)
    repository = open_repository(tmp_path / "state.sqlite3")
    case_id, policy = publish_audiobook_preview(
        repository,
        report,
        (),
        selected_options={"title_layout": layout, "subtitle": "corroborated_split"},
        selected_destinations={"title_layout": title, "subtitle": subtitle},
    )
    repository.persist_shadow_outcome(case_id, 4)
    decided = {
        decision.destination
        for document in repository.get_review_case_decisions(case_id)
        for decision in (AutomaticDecision.from_json(document),)
        if decision.outcome == "candidate"
    }
    repository.close()
    rows = {
        row.destination: row
        for row in _preview_against_ignored(policy, report)
        if row.destination in {"title", "subtitle"}
    }

    assert {name for name, row in rows.items() if _previewed_write(row)} == decided
    if "title" not in decided:
        shown = rows["title"].draft
        assert (shown.outcome, shown.desired_value, shown.reason) == (
            "suggested",
            "Synthetic Journey",
            None,
        )
    if "subtitle" not in decided and subtitle == "automatic" and stored is None:
        shown = rows["subtitle"].draft
        assert (shown.outcome, shown.desired_value, shown.reason) == (
            "suggested",
            {"title": "Synthetic Journey", "subtitle": "A Tale of Courage"},
            None,
        )


def _preview_against_ignored(
    policy: ResolvedMetadataPolicy, report: MetadataReport
) -> tuple[PolicyFieldComparison, ...]:
    """The rows Preview shows for this policy in place of one that ignores all."""
    options, destinations = dict(policy.options), dict(policy.destinations)
    ignored = {**destinations, **{field: "ignore" for field in FIELDS}}
    (library,) = preview_policy(
        MetadataPolicyProfile.create("Draft", options, destinations),
        (report.target.library,),
        {},
        _Capture((report,), MetadataPolicyProfile.create("Ignored", options, ignored)),
    ).libraries
    return library.comparisons[0].fields


def _decided_beside_a_split(
    tmp_path: Path, report: MetadataReport, subtitle: str
) -> set[str]:
    """What Automatic decides with "Use a confirmed split" and this setting."""
    repository = open_repository(tmp_path / "state.sqlite3")
    case_id, _ = publish_audiobook_preview(
        repository,
        report,
        ("title_layout",),
        selected_options={"subtitle": "corroborated_split"},
        selected_destinations={"subtitle": subtitle},
    )
    repository.persist_shadow_outcome(case_id, 4)
    decided = {
        decision.destination
        for document in repository.get_review_case_decisions(case_id)
        for decision in (AutomaticDecision.from_json(document),)
        if decision.outcome == "candidate"
    }
    repository.close()
    return decided
