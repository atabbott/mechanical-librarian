"""A supported current title never becomes a write, or stops other books.

Two sources that spell one title differently used to take turns: each write
made the other spelling the replacement (#2634). A source that states the
current title in other letter case was recorded as a change with no evidence
bundle, which suspended automatic titles for every book (#2635).
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Literal, cast

import pytest

from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
)
from mechanical_librarian.domain.automatic_decision import (
    AutomaticDecision,
    AutomaticSafetyState,
)
from mechanical_librarian.domain.automatic_refusal import AUTOMATIC_REFUSAL_TEXT
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    audio_local_claims,
    audiobook_candidate,
    recorded_dispatch,
    synthetic_audiobook_bibliographic_report,
)
from tests.support.automatic_title import automatic_decisions
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.owner_values import OwnerStore
from tests.support.proposal_evidence import (
    _claim,
    _fields,
    _provider,
    _report,
    consensus_local_title,
)
from tests.support.title_and_series import audiobook, ebook, read_again

ASIN = "B0SYNE7P1K"
BARE = "Ember Tide Protocol"
CURRENT = "The Ember Tide Protocol"
LONGER = "The Ember Tide Protocol: A Novel"


def _automatic_store(root: Path, report: MetadataReport) -> OwnerStore:
    """A real store in Automatic under the built-in policy, before the report."""
    store = OwnerStore(root, None)
    builtin = MetadataPolicyProfile.builtin()
    profile = MetadataPolicyProfile.create(
        "Titles", dict(builtin.options), dict(builtin.destinations)
    )
    store.activate(profile, report.target.library)
    return store


def _title_decision(store: OwnerStore) -> AutomaticDecision | None:
    row = store.repository._connection.execute(
        "SELECT document FROM automatic_decisions WHERE destination='title' "
        "AND review_case_id=?",
        (store.case.review_case_id,),
    ).fetchone()
    return None if row is None else AutomaticDecision.from_json(row[0])


def _audiobook(
    current: str,
    *titles: str,
    series: Literal["to_fill", "held", "unstated"] = "to_fill",
    subtitle: str | None = None,
    file_title: bool = True,
    second_duration: str = "58200.000",
) -> MetadataReport:
    """One recording titled `current` whose two sources state `titles`.

    The library lacks the series both state, or already holds it: with nothing
    left to fill, no combination covers the current title.
    """
    claims = (
        *(
            claim
            for claim in audio_local_claims()
            if file_title or claim.kind is not ClaimKind.TITLE
        ),
        LocalClaim.create(
            kind=ClaimKind.ASIN,
            observed=ASIN,
            canonical=ASIN,
            excerpt=ASIN,
            applicability="not_applicable",
            basis="embedded_tag",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            occurrence=3,
        ),
    )
    observations = tuple(
        recorded_dispatch(
            ProviderObservation(
                name,
                ProviderStatus.CANDIDATES,
                (),
                (
                    audiobook_candidate(
                        claims,
                        asin=ASIN,
                        provider=name,
                        title=title,
                        series=None if series == "unstated" else ("Tide Cycle", "2"),
                        duration=duration,
                    ),
                ),
                ProviderQueryKind.ASIN,
                authority,
            )
        )
        for name, authority, title, duration in zip(
            ("catalogue", "recordings"),
            ("audible_catalog", "audnexus"),
            titles,
            ("58200.000", second_duration),
            strict=True,
        )
    )
    base = admitted_audiobook_report(claims)
    held: dict[TargetDestination, str | tuple[TargetSeries, ...]] = {
        TargetDestination.TITLE: current
    }
    if subtitle is not None:
        held[TargetDestination.SUBTITLE] = subtitle
    if series == "held":
        held[TargetDestination.SERIES] = (TargetSeries("Tide Cycle", "2"),)
    return MetadataReport.create(
        target=replace(
            base.target,
            fields=tuple(
                TargetField(
                    field.destination, TargetFieldState.VALUE, held[field.destination]
                )
                if field.destination in held
                else field
                for field in base.target.fields
            ),
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=observations,
        audio=base.audio,
    )


def _settled(store: OwnerStore) -> AutomaticDecision | None:
    assert store.repository.automatic_safety_state() == AutomaticSafetyState(
        False, None, ()
    )
    return _title_decision(store)


def _asks_for_the_title(store: OwnerStore) -> bool:
    """Whether Attention lists the title, with every safety switch clear."""
    assert _settled(store) is None
    page = BrowseReviewLibrary(store.repository).attention(
        search=None, limit=50, cursor=None
    )
    items = cast("list[dict[str, object]]", page["items"])
    return "title" in {item["destination"] for item in items}


@pytest.mark.parametrize(
    "titles",
    [(BARE, LONGER), (LONGER, BARE)],
    ids=["bare_first", "longer_first"],
)
@pytest.mark.parametrize("series", ["to_fill", "held"])
def test_a_title_a_source_supports_is_not_replaced_by_another_source(
    tmp_path: Path, titles: tuple[str, str], series: Literal["to_fill", "held"]
) -> None:
    """Either spelling could replace the other, so neither does."""
    store = _automatic_store(tmp_path, _audiobook(CURRENT, *titles))
    for current in (CURRENT, LONGER, BARE):
        store.publish(_audiobook(current, *titles, series=series))
        assert _settled(store) is None, current
    store.close()


def test_the_plain_title_two_sources_share_is_kept(tmp_path: Path) -> None:
    """The decoration rule still keeps a plain title beside a longer form."""
    report = _audiobook(CURRENT, CURRENT, LONGER)
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    decision = _settled(store)
    assert decision is not None
    assert decision.outcome == "keep_current"
    store.close()


def test_a_title_no_source_supports_is_replaced_once(tmp_path: Path) -> None:
    report = _audiobook("Tide Protocl", CURRENT, CURRENT)
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    decision = _settled(store)
    assert decision is not None
    assert store.write(decision).plan.desired_value == CURRENT
    store.publish(_audiobook(CURRENT, CURRENT, CURRENT))
    settled = _settled(store)
    assert settled is not None
    assert settled.outcome == "keep_current"
    store.close()


def _ebook(current: str | None, local: str, *titles: str) -> MetadataReport:
    return _report(
        fields=_fields(
            current,
            subtitle=TargetField(TargetDestination.SUBTITLE, TargetFieldState.MISSING),
            series=TargetField(TargetDestination.SERIES, TargetFieldState.MISSING),
        ),
        local_claims=(consensus_local_title(local),),
        providers=tuple(
            _provider(
                name := f"catalogue_{index}",
                "edition",
                (
                    _claim(
                        name, "edition", ClaimKind.TITLE, title, scope=ClaimScope.WORK
                    ),
                ),
            )
            for index, title in enumerate(titles)
        ),
    )


def test_a_title_stated_in_other_letter_case_is_kept(tmp_path: Path) -> None:
    report = _ebook(
        "Synthetic Work",
        "synthetic work",
        "SYNTHETIC WORK",
        "Synthetic Work (Unabridged)",
    )
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    decision = _settled(store)
    assert decision is not None
    assert decision.outcome == "keep_current"
    store.close()


@pytest.mark.parametrize(
    ("current", "stated"),
    [
        ("Synthetic Work: A Novel", "SYNTHETIC WORK: A NOVEL"),
        ("Synthetic Work (Unabridged)", "Synthetic Work (Unabridged)"),
        (None, "Synthetic Work"),
    ],
    ids=["capitals", "unabridged", "no_title"],
)
def test_an_ebook_title_no_operation_may_write_asks(
    tmp_path: Path, current: str | None, stated: str
) -> None:
    """The owner is asked, and automatic titles carry on for other books."""
    report = _ebook(current, "Synthetic Work", stated, "Synthetic Work")
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    assert _asks_for_the_title(store)
    store.close()


def test_a_recording_title_without_recording_support_asks(tmp_path: Path) -> None:
    """The plain title comes from a listing whose running time is minutes off."""
    subtitle = "Essays on Salt and Water"
    report = _audiobook(
        f"{BARE}: {subtitle}",
        f"{BARE}: {subtitle}",
        BARE,
        subtitle=subtitle,
        series="unstated",
        file_title=False,
        second_duration="61000.000",
    )
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    assert _asks_for_the_title(store)
    store.close()


@pytest.mark.parametrize("medium", ["ebook", "audiobook"])
@pytest.mark.parametrize("held", [False, True], ids=["series_lost", "series_held"])
def test_a_title_that_would_lose_the_series_asks_on_both_media(
    tmp_path: Path, medium: str, held: bool
) -> None:
    """The title is neither written nor dropped in silence: Attention lists it
    and the work's page says why (#2992)."""
    report = _title_with_a_series_label(medium, held)
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    if held:
        decision = _settled(store)
        assert decision is not None
        assert decision.outcome == "candidate"
    else:
        assert _asks_for_the_title(store)
        detail = InspectCurrentReviewCase(store.repository).run(
            store.case.review_case_id
        )
        title = next(f for f in detail["fields"] if f["destination"] == "title")
        assert title["needs_attention"] is True
        assert AUTOMATIC_REFUSAL_TEXT["title_drops_series"] in json.dumps(title)
    store.close()


@pytest.mark.parametrize("medium", ["ebook", "audiobook"])
def test_a_title_held_for_its_series_is_written_once_the_series_is_set(
    tmp_path: Path, medium: str
) -> None:
    """The sentence on the work's page holds: with the series in the library,
    the title question ends by itself (#2992)."""
    report = _title_with_a_series_label(medium, False)
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    assert _asks_for_the_title(store)
    store.publish(_title_with_a_series_label(medium, True))
    decision = _title_decision(store)
    assert decision is not None
    assert decision.outcome == "candidate"
    store.close()


@pytest.mark.parametrize("medium", ["ebook", "audiobook"])
def test_a_refused_series_write_leaves_the_series_in_the_title(
    tmp_path: Path, medium: str
) -> None:
    """One read fills the series and offers the title without it. The title is
    not written beside the fill, so a refused fill loses nothing, and the title
    is tidied once the library reads the series back (#3087)."""
    title, plain = "Low Water (Tide Cycle Book 2)", "Low Water"
    stated = ("Tide Cycle", "2")
    report = (
        ebook(title, plain, plain, series=((stated,), (stated,)))
        if medium == "ebook"
        else audiobook(title, plain, series=stated)
    )
    store = _automatic_store(tmp_path, report)
    store.publish(report)
    (fill,) = automatic_decisions(store, "series")
    assert fill.outcome == "candidate"
    assert _asks_for_the_title(store)

    operation = store.plan(fill)
    store.target.fail_next = True
    assert store.service.apply(operation.plan.plan_id).state != "verified"
    assert _title_decision(store) is None
    assert _asks_for_the_title(store)

    store.publish(read_again(report, series=(TargetSeries(*stated),)))
    decision = _title_decision(store)
    assert decision is not None
    assert decision.outcome == "candidate"
    store.close()


def _title_with_a_series_label(medium: str, held: bool) -> MetadataReport:
    return (
        isbn_title_report(
            current="Example Title (Saga Book 2)",
            titles=("Example Title",),
            target_series=(TargetSeries("Saga", "2"),) if held else (),
        )
        if medium == "ebook"
        else synthetic_audiobook_bibliographic_report(
            title="Saltmarsh: Saltmarsh Chronicles, Book 1",
            source_title="Saltmarsh",
            source_subtitle=None if held else "Saltmarsh Chronicles, Book 1",
            source_series=("Saltmarsh Chronicles", "1") if held else None,
            target_series=("Saltmarsh Chronicles", "1") if held else None,
        )
    )
