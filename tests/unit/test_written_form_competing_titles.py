"""Written-form titles where the records were not found by the book's ISBN.

These reports reach the #2250 title rules with `competing_evidence`: the
records carry the book's authors but no lane looked them up by its own ISBN,
so rule 3 may only drop one closed decoration or change how the title is
written, and an earlier election's guard still asks.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FileFacts,
    LocalClaim,
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    evaluate_report,
)
from tests.support.metadata_report_doubles import single_track_audio_facts
from tests.support.proposal_evidence import _claim, _fields, _provider
from tests.support.proposal_evidence import consensus_local_title as _local_title

_PROVIDERS = ("open_library", "hardcover", "google_books")


def _record(name: str, title: str):
    candidate = f"{name}-edition"
    return _provider(
        name,
        candidate,
        (
            _claim(name, candidate, ClaimKind.TITLE, title, scope=ClaimScope.WORK),
            _claim(
                name,
                candidate,
                ClaimKind.CREATOR,
                "Ada Author",
                scope=ClaimScope.WORK,
                role="author",
                order=1,
            ),
        ),
        authority=name,
    )


def _report(
    current: str,
    titles: tuple[str, ...],
    *,
    series: str | None = None,
    file_format: str = "epub",
) -> MetadataReport:
    overrides = {
        "title": TargetField(TargetDestination.TITLE, TargetFieldState.VALUE, current),
        "authors": TargetField(
            TargetDestination.AUTHORS, TargetFieldState.VALUE, ("Ada Author",)
        ),
    }
    if series is not None:
        overrides["series"] = TargetField(
            TargetDestination.SERIES,
            TargetFieldState.VALUE,
            (TargetSeries(series, None),),
        )
    author = LocalClaim.create(
        kind=ClaimKind.CREATOR,
        observed="Ada Author",
        canonical="Ada Author",
        excerpt="Ada Author",
        scope=ClaimScope.WORK,
        role="author",
        basis="package_metadata",
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
    )
    records = (_record(_PROVIDERS[i], title) for i, title in enumerate(titles))
    return MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-1", _fields(current, **overrides)
        ),
        file=FileFacts(0, "a" * 64, "b" * 64, file_format),
        local_claims=(_local_title(current), author),
        local_reasons=("opening_matter_creator",),
        providers=tuple(sorted(records, key=lambda value: value.provider)),
        audio=(single_track_audio_facts("b" * 64) if file_format == "m4b" else None),
    )


def _title(current: str, titles: tuple[str, ...], **options) -> ProposalResult:
    proposal = evaluate_report(_report(current, titles, **options))
    return next(r for r in proposal.results if r.destination is TargetDestination.TITLE)


def _values(result: ProposalResult) -> list[object]:
    return [a.value.value for a in result.alternatives]


@pytest.mark.parametrize(
    ("current", "titles", "reasons"),
    (
        ("The Plain Work Companion", ("Plain Work", "Plain Work"), ()),
        (
            "Plain Work: A Second Look",
            ("Plain Work", "Plain Work"),
            ("provider_consensus_title_colon_unused",),
        ),
        (
            "Plain Work (The Sequence)",
            ("Plain Work", "Plain Work"),
            ("provider_consensus_title_series_unpreserved",),
        ),
        (
            "Plain Work (The Sequence)",
            ("Plain Work", "Plain Work", "Plain Work (The Sequence)"),
            ("decoration_tidy_series_unpreserved",),
        ),
        (
            "Plain Work (Unabridged)",
            ("Plain Work", "Plain Work", "Plain Work (Unabridged)"),
            ("decoration_tidy_series_unpreserved",),
        ),
    ),
    ids=(
        "longer_title",
        "subtitle_unused",
        "series_unpreserved",
        "three_records_series_unpreserved",
        "unabridged",
    ),
)
def test_a_title_the_sources_only_contain_still_asks(current, titles, reasons):
    result = _title(current, titles)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("competing_evidence", *reasons),
    )
    assert result.selected_alternative_id is None
    assert set(_values(result)) == {current, "Plain Work"}


def test_rule_2_keeps_the_title_most_sources_state() -> None:
    result = _title("Plain Work", ("Plain Work", "Plain Work", "Other Work"))

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("current_title_most_stated",),
    )
    assert _values(result) == ["Plain Work"]


@pytest.mark.parametrize(
    ("current", "titles", "written"),
    (
        (
            "Saga 05 - Plain Cafe",
            ("Plain Caf\u00e9", "Plain Caf\u00e9"),
            "Plain Caf\u00e9",
        ),
        ("05 - Plain Work", ("Plain Work", "Plain Work"), "Plain Work"),
        ("Saga 05 - Plain Work", ("PLAIN WORK", "PLAIN WORK"), "Plain Work"),
    ),
    ids=("accent_less_series_prefix", "less_sequence_token", "capitals"),
)
def test_rule_3_takes_the_current_title_less_one_decoration(current, titles, written):
    result = _title(current, titles)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("sources_agree_title",),
    )
    assert _values(result) == [written]


def test_rule_4_takes_the_clean_title() -> None:
    current = "Saga 05 - Plain Work"
    result = _title(current, ("Plain Work", "Plain Work", current))

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.PROPOSE_CHANGE,
        ("decoration_tidy_order_inverted_series_prefix",),
    )
    assert _values(result) == ["Plain Work"]


@pytest.mark.parametrize(
    ("current", "titles", "series", "reason"),
    (
        (
            "Saga Omnibus 05 - Plain Work",
            ("Plain Work", "Plain Work"),
            None,
            "title_edition_named",
        ),
        ("Saga 05 - Saga", ("Saga", "Saga"), "Saga", "title_is_series_name"),
        (
            "Saga 05 - Plain Work",
            ("Plain Work", "Plain Work", "Other Work"),
            None,
            "decoration_equivalence_provider_dissent",
        ),
    ),
    ids=("edition", "series_name", "provider_dissent"),
)
def test_each_refusal_still_asks(current, titles, series, reason) -> None:
    result = _title(current, titles, series=series)

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.UNRESOLVED_CHOICE,
        ("competing_evidence", reason),
    )
    assert result.selected_alternative_id is None


@pytest.mark.parametrize(
    ("current", "others", "outcome"),
    (
        (
            "Plain Work",
            ("Plain Work: A Story", "Plain Work (Movie Tie-in)"),
            ProposalOutcome.KEEP,
        ),
        (
            "Plain Work (eBook)",
            ("Plain Work", "Plain Work: A Story"),
            ProposalOutcome.PROPOSE_CHANGE,
        ),
        (
            "Plain Work: A Tide Cycle Novel",
            ("Plain Work", "Plain Work: A Story"),
            ProposalOutcome.UNRESOLVED_CHOICE,
        ),
    ),
)
def test_a_recordings_added_text_is_read_as_an_ebooks_is(
    monkeypatch, current, others, outcome
) -> None:
    """Text only added to a title is decided for both media (#3076)."""
    titles = ("Plain Work", *others)
    election = proposal_set._added_text_title_election
    calls: list[tuple] = []

    def recorded(*arguments):
        calls.append(arguments)
        return election(*arguments)

    monkeypatch.setattr(proposal_set, "_added_text_title_election", recorded)
    evaluate_report(_report(current, titles))
    ((_, targets, before, observations),) = calls
    recording = _report(current, titles, file_format="m4b")
    decided, _ = election(recording, targets, before, observations)

    assert before.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert decided.outcome is outcome


def test_an_audiobook_title_is_decided_as_an_ebooks_is(monkeypatch) -> None:
    """The written-form rules decide a recording's title too (#2992)."""
    # The evidence the ebook's title rules decide, read for a recording.
    current, titles = "Saga 05 - Plain Cafe", ("Plain Caf\u00e9", "Plain Caf\u00e9")
    election = proposal_set._written_form_title_election
    calls: list[tuple] = []

    def recorded(*arguments):
        calls.append(arguments)
        return election(*arguments)

    monkeypatch.setattr(proposal_set, "_written_form_title_election", recorded)
    evaluate_report(_report(current, titles))
    (arguments,) = calls
    _, targets, before, observations, _ = arguments
    decided, _ = election(*arguments)
    recording = _report(current, titles, file_format="m4b")

    assert decided.reasons == ("sources_agree_title",)
    assert election(recording, targets, before, observations) == (
        decided,
        election(*arguments)[1],
    )
    assert before.outcome is ProposalOutcome.UNRESOLVED_CHOICE
