"""A choice no offered value answers is offered without asking (#2252).

Four shapes leave Attention because every value offered is one the rules would
never write or one that only restates what the library has: several editions'
ISBNs nothing in the file separates, an ASIN for another marketplace beside a
confirmed current one, another date beside a recording's populated year, and
an empty subtitle one source offers. Each stays the owner's choice on the work's
page with one sentence saying why, and a value only one source proposes no
longer asks through Automatic's abstention either (#1310's shape). One domain
rule decides them all: the field facts read it through the SQL function it is
registered as, and the case page reads those facts.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
    RecordHumanDecision,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    human_review_destinations,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.offer_without_asking import offer_rule
from mechanical_librarian.domain.proposal_set import (
    canonical_target_fields,
    evaluate_report,
)
from mechanical_librarian.domain.review_field_classification import (
    OFFER_RULE_REASONS,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    audio_local_claims,
    audio_target_fields,
    audiobook_candidate,
    publish_audiobook_preview,
    qualified_audiobook,
    synthetic_audiobook_original_date_report,
)
from tests.support.genre_reports import genre_report
from tests.support.proposal_evidence import (
    _claim,
    _exact_edition_cover,
    _explicit_local_ebook_isbn,
    _fields,
    _local_isbn,
    _local_subtitle,
    _provider,
    _report,
)
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import bibliographic_source as _source
from tests.unit.test_single_source_choices import _with_publisher

# #1310's sentence, verbatim: the one-source subtitle keeps it.
_SINGLE_SOURCE = (
    "Only one source suggests this, and nothing else confirms it, so it is not "
    "used and there is nothing to decide. You can still choose it."
)
_BUILTIN = dict(MetadataPolicyProfile.builtin().destinations)
_AUTOMATIC = tuple(name for name, value in _BUILTIN.items() if value == "automatic")


# --- The fixtures, one per rule ---------------------------------------------


def _isbn_report(local_families: int) -> MetadataReport:
    """An ebook with an empty ISBN two editions' sources offer.

    `local_families` says how many of the two the file itself states.
    """
    local = (
        _explicit_local_ebook_isbn(),
        _local_isbn("9780140328721", "valid_isbn_13"),
    )[:local_families]
    return _report(
        fields=_fields(
            isbn=TargetField(TargetDestination.ISBN, TargetFieldState.MISSING)
        ),
        local_claims=local,
        providers=tuple(
            _provider(
                name,
                edition,
                (
                    _claim(
                        name,
                        edition,
                        ClaimKind.ISBN,
                        isbn,
                        scope=ClaimScope.EDITION,
                        applicability="ebook",
                    ),
                ),
            )
            for name, edition, isbn in (
                ("catalogue", "edition-1", "9780306406157"),
                ("other", "edition-2", "9780140328721"),
            )
        ),
        covers=(
            _exact_edition_cover(),
            _exact_edition_cover("other", "edition-2", "other-work"),
        ),
    )


def _asin_report(*, confirmed: bool = True) -> MetadataReport:
    """A recording carrying an ASIN, with a second source's other ASIN.

    Confirmed, the recording's own source states the carried ASIN; otherwise
    both sources state other ones, so nothing confirms it.
    """
    claims = audio_local_claims()
    base = admitted_audiobook_report()
    providers = (
        qualified_audiobook(
            claims,
            candidates=(
                audiobook_candidate(claims)
                if confirmed
                else audiobook_candidate(
                    claims, identity="audible-product-B0OTHER001", asin="B0OTHER001"
                ),
            ),
        ),
        qualified_audiobook(
            claims,
            provider="registry",
            authority="audnexus",
            candidates=(
                audiobook_candidate(
                    claims,
                    provider="registry",
                    identity="registry-B0UKSYN000",
                    asin="B0UKSYN000",
                ),
            ),
        ),
    )
    fields = tuple(
        TargetField(TargetDestination.ASIN, TargetFieldState.VALUE, "B0SYNE7P1K")
        if field.destination is TargetDestination.ASIN
        else field
        for field in audio_target_fields()
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", fields),
        file=base.file,
        local_claims=claims,
        local_reasons=base.local_reasons,
        providers=tuple(sorted(providers, key=lambda value: value.provider)),
        audio=base.audio,
    )


def _date_report(current: str | None = "2019") -> MetadataReport:
    """A recording whose source states the book's first publication."""
    return synthetic_audiobook_original_date_report(current, "2001-02-03")


def _subtitle_report(
    title: str, subtitle: str, *, series: str | None = None, local: bool = False
) -> MetadataReport:
    """An ebook with an empty subtitle one source offers."""
    return _bibliographic_report(
        current_title=title,
        providers=(
            _source(
                "catalogue",
                "edition-1",
                titles=(title,),
                subtitle=subtitle,
                series=series,
                sequence=None if series is None else "3",
            ),
        ),
        local_claims=(_local_subtitle(subtitle, ClaimScope.WORK),) if local else (),
    )


_SUBTITLE_REPEATS_TITLE = ("Secret History Rising", "Secret History")
_SUBTITLE_RESTATES_SERIES = ("Secret History", "Mistborn, Book 3")
_SUBTITLE_ONE_SOURCE = ("Secret History", "A Tale of Courage")


def _single_source_report() -> MetadataReport:
    """An ebook whose one source proposes another publisher (#1310)."""
    return _with_publisher(
        genre_report(current=("Mystery",), genres=("Fantasy",)),
        "Old Mill Books",
        ("Harbor Light Audio",),
    )


# The fixture, the field and the policy category that sets it to Ask me.
_RULES: dict[str, tuple[Callable[[], MetadataReport], str, tuple[str, ...]]] = {
    "isbn_editions": (lambda: _isbn_report(2), "isbn", ("isbn_form",)),
    "asin_confirmed": (_asin_report, "asin", ("asin",)),
    "date_year_kept": (_date_report, "publishedDate", ("date_precision",)),
    "subtitle_repeats_title": (
        lambda: _subtitle_report(*_SUBTITLE_REPEATS_TITLE),
        "subtitle",
        ("title_layout", "subtitle"),
    ),
    "subtitle_restates_series": (
        lambda: _subtitle_report(*_SUBTITLE_RESTATES_SERIES, series="Mistborn"),
        "subtitle",
        ("title_layout", "subtitle"),
    ),
    "subtitle_single_source": (
        lambda: _subtitle_report(*_SUBTITLE_ONE_SOURCE),
        "subtitle",
        ("title_layout", "subtitle"),
    ),
    "single_source": (_single_source_report, "publisher", ("publisher_preference",)),
}


# --- Publishing and reading ---------------------------------------------------


def _publish(
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    *,
    ask: tuple[str, ...] = (),
) -> tuple[str, ResolvedMetadataPolicy]:
    """Publish under the built-in policy, `ask` set to Ask me, with Automatic's
    outcome persisted as preparation persists it."""
    case_id, resolved = publish_audiobook_preview(
        repository, report, tuple(name for name in _AUTOMATIC if name not in ask)
    )
    repository.persist_shadow_outcome(case_id, 4)
    return case_id, resolved


def _republish(
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    resolved: ResolvedMetadataPolicy,
    current: MetadataReport,
) -> str:
    """Prepare the same work again under the same policy: a new case."""
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish(report, lambda: True, expected_current=current.report_id)
    repository.publish_proposal(proposal)
    case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
    repository.persist_shadow_outcome(case_id, 5)
    return case_id


def _read_field(database: Path, case_id: str, destination: str) -> dict[str, object]:
    """Read one field through the case page, Attention, its count, Library and
    the persisted facts, which must agree on whether it asks."""
    with closing(open_repository(database, create=False)) as repository:
        detail = InspectCurrentReviewCase(repository).run(case_id)
        field = next(f for f in detail["fields"] if f["destination"] == destination)
        attention = BrowseReviewLibrary(repository).attention(
            search=None, limit=50, cursor=None
        )
        library = BrowseReviewLibrary(repository).library(
            lens="all", search=None, limit=50, cursor=None
        )
        fact = repository._connection.execute(
            "SELECT offer_rule,unresolved_choice FROM review_case_field_facts "
            "WHERE review_case_id=? AND destination=?",
            (case_id, destination),
        ).fetchone()
        total = repository.count_current_attention_fields(None)
    queued = {
        item["destination"]
        for item in attention["items"]
        if item["review_case_id"] == case_id
    }
    work = next(item for item in library["items"] if item["review_case_id"] == case_id)
    assert attention["total"] == total
    # Library counts the work's fields Attention lists, and the work's count.
    assert work["attention_count"] == len(queued)
    assert library["counts"]["needs_attention"] == (1 if queued else 0)
    assert field["needs_attention"] is (destination in queued)
    return {
        "field": field,
        "queued": destination in queued,
        "offer_rule": fact[0],
        "unresolved_choice": fact[1],
    }


def _python_rule(
    report: MetadataReport,
    resolved: ResolvedMetadataPolicy,
    destination: str,
    *,
    asking: bool,
) -> str | None:
    """The domain rule over the evaluated result, as the facts should read it."""
    proposal = evaluate_report(
        report, resolved.resolved_id, human_review_destinations(resolved)
    )
    result = next(
        value.to_data()
        for value in proposal.results
        if value.destination.value == destination
    )
    return offer_rule(
        result,
        cast("list[dict[str, object]]", result["alternatives"]),
        media_kind=proposal.media_kind,
        asking=asking,
        split_asking=False,
        current_title=canonical_target_fields(report.target.fields)[
            TargetDestination.TITLE
        ].value,
    )


def _stored(rule: str) -> str:
    """The code the facts store for a rule's sentence: a one-source subtitle
    that restates the series is stored as one source, and the work's page
    names the series (#2252, O1)."""
    return "subtitle_single_source" if rule == "subtitle_restates_series" else rule


def _non_preserving_value(
    report: MetadataReport, destination: str
) -> dict[str, object]:
    result = next(
        value
        for value in evaluate_report(report).results
        if value.destination.value == destination
    )
    return next(
        alternative.value.to_data()
        for alternative in result.alternatives
        if alternative.assessment.value != "preserves_target"
    )


# --- Each rule leaves Attention and stays the owner's ------------------------


@pytest.mark.parametrize("rule", tuple(_RULES))
def test_each_rule_leaves_attention_and_can_still_be_chosen(
    tmp_path: Path, rule: str
) -> None:
    """Under the built-in policy every surface reads the field as not asking,
    with the rule's one sentence and its offers kept; choosing one records a
    decision that applies."""
    build, destination, _ask = _RULES[rule]
    report = build()
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, resolved = _publish(repository, report)
    read = _read_field(database, case_id, destination)
    assert read["offer_rule"] == _stored(rule)
    assert _python_rule(report, resolved, destination, asking=False) == _stored(rule)
    assert read["queued"] is False
    field = read["field"]
    assert field["classification"] == "owner_choosable"
    assert field["classification_cause"] == "owner_choosable"
    assert field["classification_reason"] == OFFER_RULE_REASONS[rule]
    # Its one reason stands alone: no line on why Automatic withheld a value
    # (experience review finding 1).
    assert field.get("automatic_withheld_reason") is None
    assert field.get("automatic_withheld_condition") is None
    assert "accept" in field["decision_actions"]
    with closing(open_repository(database, create=False)) as repository:
        recorded = RecordHumanDecision(repository, clock=lambda: 10).run(
            case_id,
            proposal_id=field["proposal_id"],
            target_fingerprint=field["target_fingerprint"],
            destination=destination,
            actor="owner",
            outcome="accept",
            selected_value=_non_preserving_value(report, destination),
            idempotency_key=f"offer-without-asking-{rule}",
        )
        assert recorded["application"] == "apply"
    chosen = _read_field(database, case_id, destination)["field"]
    assert chosen["classification"] == "human_recorded"


def test_the_rule_sentences_are_the_drafts_and_one_source_is_1310s() -> None:
    """Each sentence is defined once; a one-source subtitle keeps #1310's."""
    assert set(OFFER_RULE_REASONS) == set(_RULES)
    assert OFFER_RULE_REASONS["subtitle_single_source"] == _SINGLE_SOURCE
    assert OFFER_RULE_REASONS["single_source"] == _SINGLE_SOURCE
    assert len(set(OFFER_RULE_REASONS.values())) == 6


@pytest.mark.parametrize("rule", tuple(_RULES))
def test_these_fields_ask_on_the_main_line(tmp_path: Path, rule: str) -> None:
    """The shape is reachable, and before #2252 every one of these asked: the
    persisted choice or Automatic's abstention put it in Attention."""
    build, destination, _ask = _RULES[rule]
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, build())
        asked_before = repository._connection.execute(
            "SELECT result.unresolved_choice=1 OR result.manual_bibliographic_attention=1 "
            "OR EXISTS (SELECT 1 FROM shadow_outcome_field_facts outcome "
            "WHERE outcome.review_case_id=result.review_case_id "
            "AND outcome.destination=result.destination "
            "AND outcome.disposition='abstention') "
            "FROM review_case_field_facts result "
            "WHERE result.review_case_id=? AND result.destination=?",
            (case_id, destination),
        ).fetchone()[0]
    assert asked_before == 1


@pytest.mark.parametrize("rule", tuple(_RULES))
def test_ask_me_keeps_asking_except_for_the_asin(tmp_path: Path, rule: str) -> None:
    """A field the owner set to Ask me keeps asking, through the policy or the
    persisted choice. ASIN is Ask me by default, so its rule holds there too,
    and #1310's single source keeps its own reading (it asks only where the
    policy's Ask names its field)."""
    build, destination, ask = _RULES[rule]
    report = build()
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, resolved = _publish(repository, report, ask=ask)
    read = _read_field(database, case_id, destination)
    expected = rule if rule in {"asin_confirmed", "single_source"} else None
    assert read["offer_rule"] == expected
    assert _python_rule(report, resolved, destination, asking=True) == expected
    if expected is None:
        assert read["queued"] is True
        assert read["field"]["classification"] == "needs_attention"
    else:
        assert read["queued"] is False
        assert read["field"]["classification_reason"] == OFFER_RULE_REASONS[rule]


def _split_subtitle_report() -> MetadataReport:
    """An ebook whose decorated title one source splits: a new title and the
    subtitle taken out of it."""
    return _bibliographic_report(
        current_title="Secret History: A Tale of Courage",
        providers=(
            _source(
                "catalogue",
                "edition-1",
                titles=("Secret History",),
                subtitle="A Tale of Courage",
            ),
        ),
    )


def test_a_subtitle_one_source_splits_from_a_decorated_title_leaves_attention(
    tmp_path: Path,
) -> None:
    """The proposed-change shape of a subtitle that repeats the title: one
    source splits the current decorated title, and Automatic abstains because
    nothing in the file attests the subtitle. The rule answers that
    abstention, so the field does not ask (review finding 1)."""
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, _split_subtitle_report())
    read = _read_field(database, case_id, "subtitle")
    assert read["offer_rule"] == "subtitle_repeats_title"
    assert read["queued"] is False
    assert read["field"]["classification"] == "owner_choosable"
    assert (
        read["field"]["classification_reason"]
        == OFFER_RULE_REASONS["subtitle_repeats_title"]
    )


@pytest.mark.parametrize("ask", [("subtitle",), ("title_layout",)])
def test_a_split_subtitle_asks_while_either_control_is_on_ask_me(
    tmp_path: Path, ask: tuple[str, ...]
) -> None:
    """A split is written only when both controls are Automatic, so Title and
    subtitle on Ask me asks about the subtitle a split takes out of the title,
    beside the title itself (#2766)."""
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, _split_subtitle_report(), ask=ask)
    read = _read_field(database, case_id, "subtitle")
    assert read["offer_rule"] is None
    assert read["queued"] is True
    if ask == ("title_layout",):
        assert _read_field(database, case_id, "title")["queued"] is True


_SUBTITLE_RULES = (
    "subtitle_repeats_title",
    "subtitle_restates_series",
    "subtitle_single_source",
)


@pytest.mark.parametrize("rule", _SUBTITLE_RULES)
def test_subtitle_on_ask_me_keeps_it_asking(tmp_path: Path, rule: str) -> None:
    """With Subtitle on Ask me no rule applies and the field reads as it does
    without #2252 (review finding 2), whatever Title and subtitle is."""
    build, destination, _ = _RULES[rule]
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, build(), ask=("subtitle",))
    read = _read_field(database, case_id, destination)
    assert read["offer_rule"] is None
    assert read["queued"] is True
    assert read["field"]["classification"] == "needs_attention"


@pytest.mark.parametrize("rule", _SUBTITLE_RULES)
def test_title_and_subtitle_on_ask_me_leaves_an_unsplit_subtitle_offered(
    tmp_path: Path, rule: str
) -> None:
    """A subtitle no source pairs with a new title follows Subtitle alone, so
    with only Title and subtitle on Ask me it reads as with both on Automatic
    (#2766)."""
    build, destination, _ = _RULES[rule]
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, build(), ask=("title_layout",))
    read = _read_field(database, case_id, destination)
    assert read["offer_rule"] == _stored(rule)
    assert read["queued"] is False
    assert read["field"]["classification"] == "owner_choosable"
    assert read["field"]["classification_reason"] == OFFER_RULE_REASONS[rule]
    assert "accept" in read["field"]["decision_actions"]


@pytest.mark.parametrize(
    "current_title",
    ("Hidden Chronicle", "Secrat History", "Secret History (Unabridged)"),
)
def test_a_corrected_title_is_not_a_split(tmp_path: Path, current_title: str) -> None:
    """A source may offer a new title and a subtitle the current title never
    held. Nothing is split, so with only Title and subtitle on Ask me the
    subtitle does not ask (#2766)."""
    report = _bibliographic_report(
        current_title=current_title,
        providers=(
            _source(
                "catalogue",
                "edition-1",
                titles=("Secret History",),
                subtitle="A Tale of Courage",
            ),
        ),
    )
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, report, ask=("title_layout",))
        assert repository._connection.execute(
            "SELECT "
            + schema._title_and_subtitle_pair_sql("review_cases.document")
            + " FROM review_cases"
        ).fetchall() == [(1,)]
    read = _read_field(database, case_id, "subtitle")
    assert read["offer_rule"] == "subtitle_single_source"
    assert read["queued"] is False


def test_a_safety_pause_keeps_asking(tmp_path: Path) -> None:
    """Automatic paused holds a rule's field for the owner, as before."""
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, _isbn_report(2))
        assert (
            repository._connection.execute(
                "UPDATE automatic_safety_state SET paused=1"
            ).rowcount
            == 1
        )
    read = _read_field(database, case_id, "isbn")
    assert read["offer_rule"] == "isbn_editions"
    assert read["queued"] is True
    assert read["field"]["classification_cause"] == "automatic_safety_suspended"


def test_a_single_source_value_does_not_ask_through_automatics_abstention(
    tmp_path: Path,
) -> None:
    """Under the built-in Automatic posture Automatic abstains on a value only
    one source proposes; that abstention no longer asks, as
    docs/operations/proposal-set.md says (#1310, settlement 1)."""
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        case_id, _ = _publish(repository, _single_source_report())
        assert repository._connection.execute(
            "SELECT disposition FROM shadow_outcome_field_facts "
            "WHERE review_case_id=? AND destination='publisher'",
            (case_id,),
        ).fetchall() == [("abstention",)]
    read = _read_field(database, case_id, "publisher")
    assert read["queued"] is False
    assert read["unresolved_choice"] == 0
    assert read["field"]["classification"] == "owner_choosable"
    assert read["field"]["classification_reason"] == _SINGLE_SOURCE


def test_an_abstention_no_rule_answers_keeps_the_field_asking(
    tmp_path: Path,
) -> None:
    """A one-source subtitle that only the owner's link supports: Automatic
    abstains because it cannot qualify the link, a reason the subtitle's rule
    does not answer, so the rule is void and the field asks as before."""
    from tests.integration.test_owner_link_close_recording import _LINK_ALONE
    from tests.support.close_recordings import _NAMED, CLOSE, _case, _report

    report = _report(tmp_path / "report", CLOSE, current=_NAMED)
    _, outcomes, fields = _case(tmp_path / "case", report)
    assert outcomes["subtitle"] == ("abstention", "owner_link_unqualified")
    assert fields["subtitle"]["automatic_withheld_reason"] == _LINK_ALONE
    database = tmp_path / "case" / "state.sqlite3"
    with closing(open_repository(database, create=False)) as repository:
        (case_id,) = repository._connection.execute(
            "SELECT review_case_id FROM review_cases"
        ).fetchone()
    read = _read_field(database, case_id, "subtitle")
    # The shape is the rule's; the abstention's reason is not.
    assert read["offer_rule"] == "subtitle_single_source"
    assert read["queued"] is True
    assert read["field"]["classification"] == "manual_fallback"


# --- New evidence makes the question useful again ----------------------------


@pytest.mark.parametrize(
    ("before", "after", "destination"),
    (
        # A source contradicting the current ASIN: nothing confirms it now.
        (_asin_report, lambda: _asin_report(confirmed=False), "asin"),
        # The file attests the series-restating subtitle (#1616's abstention).
        (
            lambda: _subtitle_report(*_SUBTITLE_RESTATES_SERIES, series="Mistborn"),
            lambda: _subtitle_report(
                *_SUBTITLE_RESTATES_SERIES, series="Mistborn", local=True
            ),
            "subtitle",
        ),
    ),
)
def test_a_new_case_with_new_evidence_asks_again(
    tmp_path: Path,
    before: Callable[[], MetadataReport],
    after: Callable[[], MetadataReport],
    destination: str,
) -> None:
    database = tmp_path / "application.sqlite3"
    earlier = before()
    with closing(open_repository(database)) as repository:
        first, resolved = _publish(repository, earlier)
    assert _read_field(database, first, destination)["queued"] is False
    with closing(open_repository(database, create=False)) as repository:
        second = _republish(repository, after(), resolved, earlier)
    assert second != first
    read = _read_field(database, second, destination)
    assert read["offer_rule"] is None
    assert read["queued"] is True


# --- The rule's truth table, in Python and in SQL ----------------------------


def _alternative(
    assessment: str,
    correlations: int = 1,
    references: tuple[str, ...] = ("provider_a",),
    value: object = "value",
) -> dict[str, object]:
    return {
        "assessment": assessment,
        "correlations": [f"correlation_{index}" for index in range(correlations)],
        "evidence_references": list(references),
        "value": {"kind": "text", "value": value},
    }


_MVR = ["manifestation_verification_required"]
_ISBN_FILL = _alternative("fills_empty", 2, ("provider_a",))
_ISBN_LOCAL = _alternative("fills_empty", 2, ("local_a", "provider_a"))
_ASIN_KEPT = _alternative("preserves_target", 1, ("provider_a",))
_ASIN_OTHER = _alternative("replaces_target", 1, ("provider_b",))
_TITLE = "Secret History Rising"


def _subtitle(value: str, correlations: int = 1, references=("provider_a",)):
    return _alternative("fills_empty", correlations, references, value)


_UTC = ("propose_change", ["unique_typed_candidate"])
_NO_SAFE = ("unresolved_choice", ["no_safe_bibliographic_combination"])
_IIC = ("unresolved_choice", ["insufficient_independent_corroboration"])
_CE = ("unresolved_choice", ["competing_evidence"])

# (destination, (outcome, reasons), alternatives, medium, asking, expected)
# fmt: off
_TABLE: tuple[tuple[str, tuple[str, list[str]], list, str, bool, str | None], ...] = (
    # ISBN: several editions nothing in the file separates.
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_FILL, _ISBN_FILL], "ebook", False, "isbn_editions"),
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_LOCAL, _ISBN_LOCAL], "ebook", False, "isbn_editions"),
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_FILL, _ISBN_FILL, _ISBN_FILL], "ebook", False, "isbn_editions"),
    # The file states exactly one family: #2253's, which still asks.
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_LOCAL, _ISBN_FILL], "ebook", False, None),
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_LOCAL, _ISBN_FILL, _ISBN_FILL], "ebook", False, None),
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_FILL], "ebook", False, None),
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_FILL, _ISBN_FILL], "ebook", True, None),
    ("isbn", ("unresolved_choice", _MVR), [_ISBN_FILL, _ISBN_FILL], "audiobook", False, None),
    ("isbn", ("unresolved_choice", _MVR), [_alternative("replaces_target"), _alternative("replaces_target")], "ebook", False, None),
    ("isbn", ("unresolved_choice", ["competing_evidence"]), [_ISBN_FILL, _ISBN_FILL], "ebook", False, None),
    ("isbn", ("propose_change", _MVR), [_ISBN_FILL, _ISBN_FILL], "ebook", False, None),
    # ASIN: the current one confirmed for the recording, under any posture.
    ("asin", _CE, [_ASIN_KEPT, _ASIN_OTHER], "audiobook", False, "asin_confirmed"),
    ("asin", _CE, [_ASIN_KEPT, _ASIN_OTHER], "audiobook", True, "asin_confirmed"),
    ("asin", _CE, [_ASIN_KEPT, _ASIN_OTHER, _ASIN_OTHER], "audiobook", True, "asin_confirmed"),
    ("asin", _CE, [_ASIN_KEPT, _ASIN_OTHER], "ebook", False, None),
    ("asin", _CE, [_alternative("preserves_target", 1, ("local_a",)), _ASIN_OTHER], "audiobook", False, None),
    ("asin", _CE, [_ASIN_OTHER, _ASIN_OTHER], "audiobook", False, None),
    ("asin", _CE, [_ASIN_KEPT], "audiobook", False, None),
    ("asin", ("unresolved_choice", ["competing_evidence", "x"]), [_ASIN_KEPT, _ASIN_OTHER], "audiobook", False, None),
    ("asin", ("propose_change", ["competing_evidence"]), [_ASIN_KEPT, _ASIN_OTHER], "audiobook", False, None),
    # Date: a recording's populated year is kept, whatever the offer.
    ("publishedDate", ("unresolved_choice", ["work_publication_cannot_replace"]), [_alternative("replaces_target")], "audiobook", False, "date_year_kept"),
    ("publishedDate", _CE, [_alternative("preserves_target"), _alternative("replaces_target")], "audiobook", False, "date_year_kept"),
    ("publishedDate", _IIC, [_alternative("replaces_target")], "audiobook", False, "date_year_kept"),
    ("publishedDate", ("unresolved_choice", ["work_publication_cannot_replace"]), [_alternative("replaces_target")], "audiobook", True, None),
    ("publishedDate", _CE, [_alternative("fills_empty"), _alternative("fills_empty")], "audiobook", False, None),
    ("publishedDate", ("unresolved_choice", ["work_publication_cannot_replace"]), [_alternative("replaces_target")], "ebook", False, None),
    ("publishedDate", ("propose_change", ["unique_typed_candidate"]), [_alternative("replaces_target")], "audiobook", False, None),
    ("publishedYear", ("unresolved_choice", ["work_publication_cannot_replace"]), [_alternative("replaces_target")], "audiobook", False, None),
    # Subtitle: an empty one only one source offers.
    ("subtitle", _UTC, [_subtitle("Secret History")], "ebook", False, "subtitle_repeats_title"),
    ("subtitle", _UTC, [_subtitle("Secret History")], "audiobook", False, "subtitle_repeats_title"),
    ("subtitle", _NO_SAFE, [_subtitle("Secret History")], "ebook", False, "subtitle_repeats_title"),
    ("subtitle", _UTC, [_subtitle("Mistborn, Book 3")], "ebook", False, "subtitle_single_source"),
    ("subtitle", _UTC, [_subtitle("A Mistborn Novella")], "ebook", False, "subtitle_single_source"),
    ("subtitle", _UTC, [_subtitle("A Tale of Courage")], "ebook", False, "subtitle_single_source"),
    # A no-safe subtitle that does not repeat the title is a non-goal.
    ("subtitle", _NO_SAFE, [_subtitle("A Tale of Courage")], "ebook", False, None),
    ("subtitle", _NO_SAFE, [_subtitle("Mistborn, Book 3")], "ebook", False, None),
    # Nor is one unresolved for another reason, though it repeats the title.
    ("subtitle", _CE, [_subtitle("Secret History")], "ebook", False, None),
    ("subtitle", _IIC, [_subtitle("Secret History")], "ebook", False, "single_source"),
    ("subtitle", _UTC, [_subtitle("A Tale of Courage", 2)], "ebook", False, None),
    ("subtitle", _UTC, [_subtitle("Mistborn, Book 3", 1, ("local_a", "provider_a"))], "ebook", False, None),
    ("subtitle", _UTC, [_subtitle("A Tale of Courage"), _subtitle("Another")], "ebook", False, None),
    ("subtitle", _UTC, [_alternative("replaces_target", 1, ("provider_a",), "A Tale")], "ebook", False, None),
    ("subtitle", _UTC, [_subtitle("A Tale of Courage")], "ebook", True, None),
    ("subtitle", ("propose_change", ["unique_typed_candidate", "x"]), [_subtitle("A Tale")], "ebook", False, None),
    # #1310's single source, on any field and posture.
    ("publisher", _IIC, [_alternative("replaces_target")], "ebook", False, "single_source"),
    ("publisher", _IIC, [_alternative("replaces_target")], "audiobook", True, "single_source"),
    ("subtitle", _IIC, [_alternative("preserves_target", 2), _alternative("replaces_target")], "ebook", True, "single_source"),
    ("publisher", _IIC, [_alternative("replaces_target", 2)], "ebook", False, None),
    ("publisher", _IIC, [_alternative("replaces_target"), _alternative("replaces_target")], "ebook", False, None),
    ("publisher", ("propose_change", ["insufficient_independent_corroboration"]), [_alternative("replaces_target")], "ebook", False, None),
)
# fmt: on


@pytest.mark.parametrize(
    ("destination", "shape", "alternatives", "medium", "asking", "expected"), _TABLE
)
def test_the_rule_reads_one_shape_in_python_and_sql(
    destination: str,
    shape: tuple[str, list[str]],
    alternatives: list[dict[str, object]],
    medium: str,
    asking: bool,
    expected: str | None,
) -> None:
    """`offer_rule` and the `ml_offer_rule` the facts call agree; neither
    reads a report, so open-time validation parses nothing for them."""
    result = {
        "destination": destination,
        "outcome": shape[0],
        "reasons": shape[1],
        "alternatives": alternatives,
    }
    assert (
        offer_rule(
            result,
            alternatives,
            media_kind=medium,
            asking=asking,
            split_asking=False,
            current_title=_TITLE,
        )
        == expected
    )
    connection = sqlite3.connect(":memory:")
    schema._register_casefold(connection)
    assert connection.execute(
        "SELECT ml_offer_rule(?,?,?,?,?,?)",
        (
            json.dumps(result),
            json.dumps(alternatives),
            medium,
            int(asking),
            0,
            _TITLE if destination == "subtitle" else None,
        ),
    ).fetchone() == (expected,)


_REFUSED_RESULT = json.dumps(
    {
        "destination": "publisher",
        "outcome": "unresolved_choice",
        "reasons": [],
        "alternatives": [],
    }
)


@pytest.mark.parametrize(
    "arguments",
    (
        pytest.param((1, "[]", "ebook", 0, 0, None), id="result_not_text"),
        pytest.param((_REFUSED_RESULT, "[]", "paperback", 0, 0, None), id="medium"),
        pytest.param((_REFUSED_RESULT, "[]", "ebook", 2, 0, None), id="asking"),
        pytest.param((_REFUSED_RESULT, "[]", "ebook", 0, 2, None), id="split_asking"),
        pytest.param((_REFUSED_RESULT, "{}", "ebook", 0, 0, None), id="alternatives"),
    ),
)
def test_the_sql_function_refuses_what_the_facts_never_pass(
    arguments: tuple[object, ...],
) -> None:
    connection = sqlite3.connect(":memory:")
    schema._register_casefold(connection)
    with pytest.raises(sqlite3.OperationalError):
        connection.execute("SELECT ml_offer_rule(?,?,?,?,?,?)", arguments)
