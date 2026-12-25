"""A supported current title never becomes a write, or stops other books.

Two sources that spell one title differently used to take turns: each write
made the other spelling the replacement (#2634). A source that states the
current title in other letter case was recorded as a change with no evidence
bundle, which suspended automatic titles for every book (#2635).
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Literal, cast

import pytest

from mechanical_librarian.application.review_web import BrowseReviewLibrary
from mechanical_librarian.domain.automatic_decision import (
    AutomaticDecision,
    AutomaticSafetyState,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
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
)
from tests.support.owner_values import OwnerStore
from tests.unit.test_bibliographic_bundles import _bibliographic_report, _source
from tests.unit.test_shadow_decision import _local_title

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
    library = report.target.library
    resolved = store.resolved = resolve_policy(profile, library)
    repository = store.repository
    repository.enter_shadow_preview(1, ())
    repository.create_metadata_policy_draft(profile.canonical_json)
    repository.activate_metadata_policy(
        profile.policy_id,
        builtin.policy_id,
        ((library, resolved.resolved_id, resolved.canonical_json),),
        2,
        expected_active_generation=1,
    )
    repository.activate_qualified_automatic(3)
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
    return _bibliographic_report(
        current_title=current,
        local_claims=(_local_title(local),),
        providers=tuple(
            _source(f"catalogue_{index}", f"edition-{index}", titles=(title,))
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
