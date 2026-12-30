"""An ebook title one stray record would have left asking (#2999).

The first rule keeps the title the file and two sources state while only one
source states another. The second asks nothing when no other title is offered.
Neither ever writes a title.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest

from mechanical_librarian.application.cover_policy import _title_conflict
from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetSeries,
)
from mechanical_librarian.domain.owner_link import link_record_identity
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    canonical_target_fields,
    evaluate_report,
)
from tests.support import evidence_led_titles
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.owner_links import link_lane
from tests.support.proposal_evidence import _claim, consensus_local_title
from tests.support.proven_record_reports import _with_link

_TITLE = "Example Title"
_AGREE = (_TITLE, _TITLE, _TITLE)
# One source also returns another book for the same ISBN.
_STRAY = {
    "current": _TITLE,
    "titles": _AGREE,
    "second_work": True,
    "second_work_source": 2,
    "second_work_title": "Another Work",
}


def _result(report: MetadataReport, destination: str = "title") -> ProposalResult:
    return next(
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination(destination)
    )


def _title(**options: object) -> ProposalResult:
    return _result(isbn_title_report(**{**_STRAY, **options}))  # type: ignore[arg-type]  # reason: the builder's keywords are typed one by one.


def _rebuilt(
    report: MetadataReport,
    *,
    local_claims: Callable[
        [tuple[LocalClaim, ...]], tuple[LocalClaim, ...]
    ] = lambda claims: claims,
    providers: Callable[
        [tuple[ProviderObservation, ...]], tuple[ProviderObservation, ...]
    ] = lambda providers: providers,
) -> MetadataReport:
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=local_claims(report.local_claims),
        local_reasons=report.local_reasons,
        providers=providers(report.providers),
    )


@pytest.mark.parametrize(
    "options",
    (
        {},
        {"second_work_authors": ("Bo Other",)},
        # The stray source agrees nowhere.
        {"titles": (_TITLE, _TITLE, "Another Work"), "second_work": False},
        {
            "titles": (_TITLE, _TITLE, "Another Work"),
            "second_work": False,
            "provider_languages": ("eng", "eng", "fra"),
        },
        # Its two records name two other titles.
        {"titles": (_TITLE, _TITLE, "A Third Work")},
        {"opening_authors": ("Ada Author",)},
        {"content_title": "example title"},
    ),
    ids=(
        "second_record",
        "second_record_other_author",
        "only_disagrees",
        "only_disagrees_other_language",
        "two_other_titles",
        "opening_author_agrees",
        "opening_title_agrees",
    ),
)
def test_one_source_with_another_title_does_not_make_the_title_ask(options) -> None:
    result = _title(**options)
    assert result.outcome is ProposalOutcome.KEEP
    assert result.reasons == ("current_title_most_stated",)
    assert [value.value.value for value in result.alternatives] == [_TITLE]
    assert result.selected_alternative_id is None


@pytest.mark.parametrize(
    "options",
    (
        {"titles": (_TITLE, "A Third Work", _TITLE)},
        {"titles": (_TITLE, None, "Another Work"), "second_work": False},
        {"content_title": "Quite Another Heading"},
        {"provider_languages": ("eng", "fra", None)},
        {"local_language": "fra", "provider_languages": ("eng", None, None)},
        # The record that looks like a translation credits a translator among
        # its authors, or nobody at all.
        *(
            {
                "local_language": "eng",
                "provider_languages": ("eng", "eng", "fra"),
                "each_provider_authors": (("Ada Author",), ("Ada Author",), authors),
                "second_work_authors": ("Ada Author",),
            }
            for authors in (("Ada Author", "Tom Translator"), ())
        ),
        {"opening_authors": ("Cy Third",)},
        {"provider_authors": ("Bo Other",)},
    ),
    ids=(
        "two_sources_disagree",
        "one_source_agrees",
        "the_file_states_another",
        "agreeing_records_differ_in_language",
        "the_file_differs_in_language",
        "a_translation_with_other_authors",
        "a_translation_without_authors",
        "an_opening_author_is_missing",
        "the_records_name_other_authors",
    ),
)
def test_each_condition_still_asks(options) -> None:
    result = _title(**options)
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert result.reasons == ("isbn_title_material_conflict",)


def test_a_title_the_file_does_not_state_still_asks(monkeypatch) -> None:
    """The library's title alone is not the file's own."""
    monkeypatch.setattr(
        evidence_led_titles,
        "consensus_local_title",
        lambda _title: consensus_local_title("File Title"),
    )
    assert _title().outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_a_file_that_states_no_title_still_asks() -> None:
    """Two sources and the library agree, but the file says nothing."""
    report = _rebuilt(
        isbn_title_report(**_STRAY),  # type: ignore[arg-type]  # reason: the builder's keywords are typed one by one.
        local_claims=lambda claims: tuple(
            claim for claim in claims if claim.kind is not ClaimKind.TITLE
        ),
    )
    assert _result(report).outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_records_not_found_by_the_books_own_isbn_still_ask() -> None:
    """Two sources agree, but no record came from the book's own ISBN."""
    report = isbn_title_report(**_STRAY)  # type: ignore[arg-type]  # reason: the builder's keywords are typed one by one.
    targets = canonical_target_fields(report.target.fields)
    titles = proposal_set._written_titles(report, targets)
    assert proposal_set._one_source_disagrees(report, targets, _TITLE, titles)
    unbacked = replace(titles, isbn_backed={})
    assert not proposal_set._one_source_disagrees(report, targets, _TITLE, unbacked)


@pytest.mark.parametrize("sources", (1, 2, 3))
def test_a_title_every_record_states_is_not_asked(sources: int) -> None:
    """Two works of one source share the title and differ in their authors."""
    result = _title(
        titles=(_TITLE,) * sources,
        second_work_source=0,
        second_work_title=None,
        second_work_authors=("Bo Other",),
    )
    assert result.outcome is ProposalOutcome.KEEP
    assert len(result.alternatives) == 1


def test_another_title_from_the_books_own_isbn_still_asks() -> None:
    """The file may be the book its ISBN names."""
    result = _title(titles=(_TITLE,), second_work_source=0)
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_a_title_the_books_own_isbn_gives_still_asks_when_it_is_not_offered() -> None:
    """The record writes its work and its edition title apart, so the current
    title is the only choice. The file may still be the other book."""
    source = "hardcover"
    report = _rebuilt(
        isbn_title_report(current=_TITLE, titles=("Another Work",)),
        providers=lambda providers: tuple(
            replace(
                provider,
                candidates=tuple(
                    replace(
                        record,
                        claims=(
                            *record.claims,
                            _claim(
                                source,
                                record.identity,
                                ClaimKind.TITLE,
                                "Another Work: A Novel",
                                scope=ClaimScope.EDITION,
                                order=9,
                            ),
                        ),
                    )
                    for record in provider.candidates
                ),
            )
            for provider in providers
        ),
    )
    result = _result(report)
    assert [value.value.value for value in result.alternatives] == [_TITLE]
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


@pytest.mark.parametrize(
    "options",
    (
        {"local_language": "fra", "provider_languages": ("eng",)},
        {"opening_authors": ("Cy Third",)},
        {
            "local_variant": "Abe One",
            "local_role": "abridger",
            "role": "abridger",
        },
    ),
    ids=("translation", "missing_opening_author", "another_abridger"),
)
def test_a_title_with_no_rival_asks_when_the_file_may_be_another_edition(
    options,
) -> None:
    result = _result(isbn_title_report(current=_TITLE, titles=(_TITLE,), **options))
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert len(result.alternatives) == 1


def test_a_title_with_no_rival_never_outvotes_the_linked_book() -> None:
    """The linked record writes its edition's title differently, so its title
    is not offered and the current one is the only choice."""
    provider, edition, work = "open_library", "linked-edition", "/works/OL9W"
    facts = OwnerLinkFacts(
        medium="ebook",
        scope="work",
        provider=provider,
        identity=work,
        outcome="admitted",
        reason=None,
        anchor=("Linked Title", ("Ada Author",)),
    )
    linked = link_record_identity(facts.lookup)
    assert linked is not None
    record = ProviderCandidate(
        edition,
        linked,
        tuple(
            _claim(provider, edition, kind, value, scope=scope, role=role, order=order)
            for order, (kind, value, scope, role) in enumerate(
                (
                    (ClaimKind.TITLE, "Linked Title", ClaimScope.WORK, None),
                    (ClaimKind.CREATOR, "Ada Author", ClaimScope.WORK, "author"),
                    (
                        ClaimKind.TITLE,
                        "Linked Title: A Novel",
                        ClaimScope.EDITION,
                        None,
                    ),
                )
            )
        ),
    )
    lane = link_lane(provider, work, record, status=ProviderStatus.CANDIDATES)
    report = _with_link(
        isbn_title_report(current=_TITLE, titles=(_TITLE,)),
        facts,
        ProviderObservation(
            provider,
            ProviderStatus.CANDIDATES,
            (),
            (record,),
            ProviderQueryKind.LINK,
            authority=provider,
            lanes=(lane,),
        ),
    )
    result = _result(report)
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert [value.value.value for value in result.alternatives] == [_TITLE]


def _another_record(report: MetadataReport) -> MetadataReport:
    """The report with a source whose record writes its work and its edition
    title apart, so neither is offered."""
    provider, edition = "inventaire", "stray-edition"
    record = ProviderCandidate(
        edition,
        "stray-work",
        tuple(
            _claim(provider, edition, kind, value, scope=scope, role=role, order=order)
            for order, (kind, value, scope, role) in enumerate(
                (
                    (ClaimKind.TITLE, "Another Work", ClaimScope.WORK, None),
                    (ClaimKind.CREATOR, "Ada Author", ClaimScope.WORK, "author"),
                    (
                        ClaimKind.TITLE,
                        "Another Work: A Novel",
                        ClaimScope.EDITION,
                        None,
                    ),
                )
            )
        ),
    )
    observation = ProviderObservation(
        provider,
        ProviderStatus.CANDIDATES,
        candidates=(record,),
        query_kind=ProviderQueryKind.DISCOVERY,
        authority=provider,
    )
    return _rebuilt(
        report,
        providers=lambda providers: tuple(
            sorted((*providers, observation), key=lambda value: value.provider)
        ),
    )


@pytest.mark.parametrize(
    ("options", "unoffered_record", "held"),
    (
        ({}, False, True),
        # The current title is the only one offered, and a record of the same
        # name has another author.
        (
            {
                "titles": (_TITLE,),
                "second_work_source": 0,
                "second_work_title": None,
                "second_work_authors": ("Bo Other",),
            },
            False,
            True,
        ),
        # The rules of #2250 and #1497 keep these titles, and never held a cover.
        (
            {"second_work": False, "titles": (_TITLE, _TITLE, "Another Work")},
            False,
            False,
        ),
        ({"second_work": False, "titles": (_TITLE, _TITLE)}, True, False),
        (
            {
                "second_work": False,
                "titles": (_TITLE, "Another Work"),
                "local_language": "eng",
                "provider_languages": ("eng", "fra"),
            },
            False,
            False,
        ),
        ({"second_work": False}, False, False),
    ),
    ids=(
        "stray_work",
        "no_rival",
        "outnumbered",
        "never_offered",
        "other_language",
        "all_agree",
    ),
)
def test_a_title_kept_over_another_work_still_holds_that_works_cover(
    options, unoffered_record, held
) -> None:
    """The cover is held exactly where it was before #2999 (ADR-0093)."""
    report = isbn_title_report(**{**_STRAY, **options})
    if unoffered_record:
        report = _another_record(report)
    assert _result(report).outcome is ProposalOutcome.KEEP
    assert _title_conflict(report) is held


def test_the_authors_of_a_kept_title_still_ask() -> None:
    """Keeping the title settles nothing else."""
    report = isbn_title_report(
        current=_TITLE,
        titles=(_TITLE, _TITLE),
        each_provider_authors=(("Bo Other",), ("Cy Third",)),
    )
    assert _result(report).outcome is ProposalOutcome.KEEP
    assert _result(report, "authors").outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_a_kept_title_beside_a_series_label_stays_the_owners() -> None:
    """The current title carries a series label only it states."""
    result = _title(
        current="Example Title (Example Series)",
        target_series=(TargetSeries("Example Series", "1"),),
    )
    assert result.outcome is not ProposalOutcome.KEEP
