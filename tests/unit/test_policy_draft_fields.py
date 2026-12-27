"""The draft preview's title, contributor, date, publisher, language and cover rows."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace

import pytest

from mechanical_librarian.application import metadata_policy as policy_application
from mechanical_librarian.application.metadata_policy import (
    PolicyFieldComparison,
    PolicyPreviewCover,
    preview_policy,
)
from mechanical_librarian.domain import shadow_outcome
from mechanical_librarian.domain.automatic_decision import (
    audiobook_title_subtitle_bundle,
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
    ProviderClaim,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
    finalize_candidate_comparisons,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.rich_metadata_preview import RichFieldPreview
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import (
    ShadowFieldOutcome,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.audiobook_reports import (
    audio_local_claims,
    audiobook_candidate,
    corroborated_audiobook_report,
    qualified_audiobook,
    synthetic_audiobook_bibliographic_report,
    synthetic_audiobook_original_date_report,
    synthetic_audiobook_product_lookup_report,
)
from tests.support.cover_producers import adapter_cover_value
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.language_reports import language_report
from tests.support.policy_preview import BUILTIN, _Capture
from tests.support.proposal_evidence import _fields, _report


def _draft(
    options: dict[str, str] | None = None,
    destinations: dict[str, str] | None = None,
    active: MetadataPolicyProfile = BUILTIN,
) -> MetadataPolicyProfile:
    return MetadataPolicyProfile.create(
        "Draft",
        dict(active.options) | (options or {}),
        dict(active.destinations) | (destinations or {}),
    )


def _rows(
    draft: MetadataPolicyProfile,
    report: MetadataReport,
    *,
    active: MetadataPolicyProfile = BUILTIN,
    covers: tuple[PolicyPreviewCover | None, ...] = (),
    overrides: dict[str, dict[str, object]] | None = None,
) -> dict[str, PolicyFieldComparison]:
    """The one sampled work's rows beyond the rich eight, by library field."""
    library = report.target.library
    preview = preview_policy(
        draft, (library,), overrides or {}, _Capture((report,), active, covers)
    )
    (case,) = preview.libraries[0].comparisons
    return {field.destination: field for field in case.fields[8:]}


def _result(side) -> tuple[object, ...]:
    return (side.outcome, side.current_value, side.desired_value, side.reason)


def _publisher_report() -> MetadataReport:
    """An ebook with no publisher whose own file states one."""
    return _report(
        fields=_fields(),
        local_claims=(
            LocalClaim.create(
                kind=ClaimKind.PUBLISHER,
                observed="Lantern Row Press",
                canonical="Lantern Row Press",
                excerpt="Lantern Row Press",
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                scope=ClaimScope.EDITION,
            ),
        ),
    )


def test_a_contributor_names_option_leaves_a_filled_narrator_to_the_owner() -> None:
    rows = _rows(
        _draft({"contributor_names": "preserve"}), corroborated_audiobook_report()
    )

    assert {"authors", "narrators"} == set(rows)
    narrators = rows["narrators"]
    assert narrators.changed
    assert ("contributor_names", "automatic", "automatic") == (
        narrators.draft.field,
        narrators.active_destination,
        narrators.draft_destination,
    )
    assert ("projected", None, ["Ilsa Brandt"], None) == _result(narrators.active)
    # Left to you: Automatic was asked for and is not offered for this change.
    assert ("suggested", None, ["Ilsa Brandt"], "automatic_unqualified") == _result(
        narrators.draft
    )
    # The authors are kept under both options, so their row is not a change.
    assert not rows["authors"].changed
    assert "no_op" == rows["authors"].draft.outcome


def test_a_date_precision_option_fills_an_empty_date() -> None:
    rows = _rows(
        _draft({"date_precision": "full_date"}),
        synthetic_audiobook_original_date_report(),
    )

    assert {"publishedDate"} == set(rows)
    date = rows["publishedDate"]
    assert date.changed
    assert ("suggested", None, "2025-02-03", "automatic_unqualified") == _result(
        date.active
    )
    # Filled: Automatic writes a value where none is set.
    assert ("projected", None, "2025-02-03", None) == _result(date.draft)


def test_a_title_setting_changes_a_current_title_only_under_automatic() -> None:
    active = _draft(destinations={"title_layout": "ask"})
    rows = _rows(BUILTIN, isbn_title_report(), active=active)

    assert {"title"} == set(rows)
    title = rows["title"]
    assert title.changed
    current = "Example Series 03 - Example Title"
    assert ("suggested", current, "Example Title", None) == _result(title.active)
    # Changed: Automatic replaces the current value.
    assert ("projected", current, "Example Title", None) == _result(title.draft)


def test_a_language_setting_of_ignore_leaves_a_filled_language_alone() -> None:
    rows = _rows(
        _draft(destinations={"language_rendering": "ignore"}),
        language_report(("en",)),
    )

    assert {"language"} == set(rows)
    language = rows["language"]
    assert language.changed
    assert ("projected", None, "English", None) == _result(language.active)
    # No change: the draft leaves the field alone where the active policy fills.
    assert ("no_op", None, None, "policy_ignored") == _result(language.draft)


def test_a_publisher_setting_of_ask_leaves_a_filled_publisher_to_the_owner() -> None:
    rows = _rows(
        _draft(destinations={"publisher_preference": "ask"}), _publisher_report()
    )

    assert {"publisher"} == set(rows)
    publisher = rows["publisher"]
    assert publisher.changed
    assert ("projected", None, "Lantern Row Press", None) == _result(publisher.active)
    # Left to you: the draft asks.
    assert ("suggested", None, "Lantern Row Press", None) == _result(publisher.draft)


@pytest.mark.parametrize(
    "report",
    (
        corroborated_audiobook_report,
        synthetic_audiobook_original_date_report,
        isbn_title_report,
        lambda: language_report(("en",)),
    ),
)
def test_an_unchanged_draft_lists_no_field_beyond_the_rich_eight(report) -> None:
    assert {} == _rows(_draft(), report())


def test_an_override_that_pins_the_field_lists_none_for_that_library() -> None:
    report = corroborated_audiobook_report()
    pinned: dict[str, dict[str, object]] = {
        report.target.library: {
            "options": {"contributor_names": "canonical"},
            "destinations": {},
        }
    }

    assert {} == _rows(
        _draft({"contributor_names": "preserve"}), report, overrides=pinned
    )


def test_a_narrators_row_is_compiled_only_for_an_audiobook() -> None:
    rows = _rows(_draft(destinations={"contributor_names": "ask"}), isbn_title_report())

    assert {"authors"} == set(rows)


def test_the_preview_shows_a_title_and_subtitle_pair_that_no_longer_binds() -> None:
    """Under ``title_and_subtitle`` Automatic writes this recording's title and
    subtitle as one pair; under ``preserve`` no pair binds, so it writes neither
    and Preview leaves both to the owner (ADR-0048, #2846).
    """
    report = synthetic_audiobook_bibliographic_report()
    active = _draft({"subtitle": "corroborated_split"}, {"subtitle": "automatic"})
    draft = _draft({"title_layout": "preserve"}, active=active)

    def pair(profile: MetadataPolicyProfile) -> str | None:
        policy = resolve_policy(profile, report.target.library)
        proposal = evaluate_report(
            report, policy.resolved_id, dict(policy.destinations)
        )
        case = ReviewCase.create(proposal, report)
        decisions = decide_shadow_packet(
            ShadowReviewPacket.create(
                case, proposal, report, include_policy_ignored=True
            )
        )
        outcomes = ShadowOutcomeSet.create(
            case, decisions, policy, 2, report, proposal, media_kind="audiobook"
        ).outcomes
        return audiobook_title_subtitle_bundle(
            tuple(
                outcome
                for outcome in outcomes
                if outcome.destination in {"title", "subtitle"}
            )
        )

    assert pair(active) is not None
    assert pair(draft) is None
    rows = _rows(draft, report, active=active)
    assert {"title"} == set(rows)
    assert rows["title"].changed
    assert ("projected", "suggested") == (
        rows["title"].active.outcome,
        rows["title"].draft.outcome,
    )


def test_a_draft_that_changes_only_subtitle_lists_the_title_it_holds_back() -> None:
    """The title and subtitle are decided together, so a draft that stops the
    subtitle stops the title too, and Preview says so (#2846)."""
    report = synthetic_audiobook_bibliographic_report()
    active = _draft({"subtitle": "corroborated_split"}, {"subtitle": "automatic"})
    rows = _rows(_draft({}, {"subtitle": "ask"}, active=active), report, active=active)
    assert {"title"} == set(rows)
    assert rows["title"].changed
    assert ("projected", "suggested") == (
        rows["title"].active.outcome,
        rows["title"].draft.outcome,
    )


def test_outcomes_compile_at_most_twice_a_work(
    monkeypatch,
) -> None:
    # Only the last one's split is read by the subtitle's row as well as the title's.
    reports = (
        corroborated_audiobook_report(),
        synthetic_audiobook_original_date_report(),
        synthetic_audiobook_bibliographic_report(),
    )
    library = reports[0].target.library
    assert {library} == {report.target.library for report in reports}
    compiled: list[str] = []
    create = ShadowOutcomeSet.create

    def counting(case, *args, **kwargs):
        compiled.append(case.report_id)
        return create(case, *args, **kwargs)

    monkeypatch.setattr(policy_application.ShadowOutcomeSet, "create", counting)

    def preview(draft: MetadataPolicyProfile, overrides=None) -> list[str]:
        compiled.clear()
        preview_policy(draft, (library,), overrides or {}, _Capture(reports))
        return sorted(compiled)

    twice = sorted(report.report_id for report in reports for _ in range(2))
    assert twice == preview(_draft({"contributor_names": "preserve"}))
    assert twice == preview(
        _draft(
            {"contributor_names": "preserve", "date_precision": "full_date"},
            {"title_layout": "ask", "cover_order": "ask"},
        )
    )
    # A split read by both the subtitle's row and the title's compiles once each.
    assert twice == preview(
        _draft(
            {"subtitle": "corroborated_split"},
            {"subtitle": "automatic", "title_layout": "ask"},
        )
    )
    # The resolved draft equals the resolved active policy: nothing compiles.
    assert [] == preview(_draft())
    assert [] == preview(
        _draft({"contributor_names": "preserve"}),
        {library: {"options": {"contributor_names": "canonical"}, "destinations": {}}},
    )
    # A draft that changes only a rich field or the cover needs no outcome set.
    assert [] == preview(_draft(destinations={"genres": "ask", "cover_order": "ask"}))


_FILLABLE = PolicyPreviewCover(False, "fill", None, True)


@pytest.mark.parametrize(
    "cover,active,draft,changed",
    (
        # Filled: Automatic fills an empty ebook cover; Ask me suggests it.
        (
            _FILLABLE,
            ("suggested", "Suggests a confirmed cover", None),
            ("projected", "Fills the empty cover", None),
            True,
        ),
        # A fill the comparison does not recommend for a known-empty cover.
        (
            PolicyPreviewCover(False, "fill", None, False),
            ("suggested", "Suggests a confirmed cover", None),
            ("suggested", "Suggests a confirmed cover", None),
            False,
        ),
        # No replacement is automatic in this release.
        (
            PolicyPreviewCover(False, "replace", "below_floor", False),
            ("suggested", "Suggests a replacement", "below_floor"),
            ("suggested", "Suggests a replacement", "below_floor"),
            False,
        ),
        (
            PolicyPreviewCover(False, "suggest", "sharper_copy", False),
            ("suggested", "Suggests a replacement", "sharper_copy"),
            ("suggested", "Suggests a replacement", "sharper_copy"),
            False,
        ),
        (
            PolicyPreviewCover(False, "keep", None, False),
            ("no_op", "Current cover kept", "current_cover_kept"),
            ("no_op", "Current cover kept", "current_cover_kept"),
            False,
        ),
        (
            PolicyPreviewCover(False, "hold", None, False),
            ("no_op", "Current cover kept", None),
            ("no_op", "Current cover kept", None),
            False,
        ),
        (
            PolicyPreviewCover(False, "empty", None, False),
            ("no_op", None, "no_confirmed_candidates"),
            ("no_op", None, "no_confirmed_candidates"),
            False,
        ),
        # The three reasons a cover row is not previewed.
        (
            None,
            ("not_previewed", None, "cover_not_compared"),
            ("not_previewed", None, "cover_not_compared"),
            False,
        ),
        (
            PolicyPreviewCover(True, "fill", None, True),
            ("not_previewed", None, "provider_fetching"),
            ("not_previewed", None, "provider_fetching"),
            False,
        ),
        (
            PolicyPreviewCover(False, None, None, False),
            ("not_previewed", None, "cover_compared_next_scan"),
            ("not_previewed", None, "cover_compared_next_scan"),
            False,
        ),
    ),
)
def test_a_cover_row_is_words_from_the_stored_stage(
    cover, active, draft, changed
) -> None:
    """Ask me is active and Automatic is the draft, over one ebook."""
    rows = _rows(
        BUILTIN,
        isbn_title_report(),
        active=_draft(destinations={"cover_order": "ask"}),
        covers=(cover,),
    )

    assert {"cover"} == set(rows)
    row = rows["cover"]
    assert "cover_order" == row.draft.field
    assert active == (row.active.outcome, row.active.desired_value, row.active.reason)
    assert draft == (row.draft.outcome, row.draft.desired_value, row.draft.reason)
    assert changed == row.changed
    assert row.draft.current_value in {None, "Has a cover"}


def test_ignore_leaves_a_suggested_cover_alone_and_an_audiobook_fill_is_suggested() -> (
    None
):
    ignored = _rows(
        _draft(destinations={"cover_order": "ignore"}),
        isbn_title_report(),
        covers=(PolicyPreviewCover(False, "suggest", "sharper_copy", False),),
    )["cover"]
    assert ignored.changed
    assert ("suggested", "Suggests a replacement", "sharper_copy") == (
        ignored.active.outcome,
        ignored.active.desired_value,
        ignored.active.reason,
    )
    # No change: the draft leaves the cover alone where the active policy asks.
    assert ("no_op", None, "policy_ignored") == (
        ignored.draft.outcome,
        ignored.draft.desired_value,
        ignored.draft.reason,
    )

    # An audiobook fill is not qualified, so Automatic suggests it as Ask me does.
    audiobook = _rows(
        BUILTIN,
        corroborated_audiobook_report(),
        active=_draft(destinations={"cover_order": "ask"}),
        covers=(_FILLABLE,),
    )["cover"]
    assert not audiobook.changed
    assert "Suggests a confirmed cover" == audiobook.draft.desired_value


@pytest.mark.parametrize("stage", ("keep", "hold"))
@pytest.mark.parametrize("ignored", ("active", "draft"))
def test_a_kept_cover_is_not_a_change_when_one_policy_ignores_it(
    stage: str, ignored: str
) -> None:
    """Two results that leave the cover alone are equal, whatever their words."""
    ignore = _draft(destinations={"cover_order": "ignore"})
    source = isbn_title_report()
    # A kept cover is one the work has, and "Current" says so in words.
    report = MetadataReport.create(
        target=replace(
            source.target,
            fields=tuple(
                TargetField(
                    field.destination, TargetFieldState.VALUE, adapter_cover_value()
                )
                if field.destination is TargetDestination.COVER
                else field
                for field in source.target.fields
            ),
        ),
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=source.cover_sources,
    )
    row = _rows(
        ignore if ignored == "draft" else BUILTIN,
        report,
        active=ignore if ignored == "active" else BUILTIN,
        covers=(PolicyPreviewCover(False, stage, None, False),),
    )["cover"]

    sides = {"active": row.active, "draft": row.draft}
    kept = sides.pop("draft" if ignored == "active" else "active")
    assert ("no_op", "Has a cover", "Current cover kept") == _result(kept)[:3]
    assert ("no_op", None, "policy_ignored") == _result(sides[ignored])[::2] + (
        sides[ignored].reason,
    )
    assert not row.changed


def test_an_ask_and_an_automatic_that_is_not_offered_read_the_same() -> None:
    """The same value left to the owner under both policies is not a change."""
    report = corroborated_audiobook_report()
    active = _draft({"contributor_names": "preserve"})
    row = _rows(
        _draft(destinations={"contributor_names": "ask"}, active=active),
        report,
        active=active,
    )["narrators"]

    assert ("suggested", ["Ilsa Brandt"], "automatic_unqualified") == (
        row.active.outcome,
        row.active.desired_value,
        row.active.reason,
    )
    assert ("suggested", ["Ilsa Brandt"], None) == (
        row.draft.outcome,
        row.draft.desired_value,
        row.draft.reason,
    )
    assert not row.changed


def test_a_publication_year_is_the_current_date_the_pipeline_compares() -> None:
    """Audiobookshelf's year stands for a missing date, as in the pipeline."""
    source = synthetic_audiobook_original_date_report()
    report = MetadataReport.create(
        target=replace(
            source.target,
            fields=tuple(
                TargetField(field.destination, TargetFieldState.VALUE, "2025")
                if field.destination is TargetDestination.PUBLISHED_YEAR
                else field
                for field in source.target.fields
            ),
        ),
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=source.cover_sources,
        audio=source.audio,
    )
    active = _draft(destinations={"date_precision": "ignore"})
    date = _rows(
        _draft(destinations={"date_precision": "ask"}, active=active),
        report,
        active=active,
    )["publishedDate"]

    assert date.changed
    assert ("no_op", "2025", None, "policy_ignored") == _result(date.active)
    assert ("suggested", "2025", "2025-02-03", None) == _result(date.draft)
    assert "value" == date.draft.target_state


@pytest.mark.parametrize("setting,changed", (("ignore", True), ("ask", False)))
def test_a_title_conflict_is_left_to_the_owner_with_no_value(
    setting: str, changed: bool
) -> None:
    """Review asks the owner to settle conflicting titles; Ignore does not.

    One source each: two stating the current title would keep it (#2250)."""
    report = isbn_title_report(
        current="Example Title", titles=("Example Title", "Other Work")
    )
    title = _rows(_draft(destinations={"title_layout": setting}), report)["title"]

    conflict = ("suggested", "Example Title", None, "isbn_title_material_conflict")
    assert conflict == _result(title.active)
    assert changed == title.changed
    if setting == "ignore":
        assert ("no_op", "Example Title", None, "policy_ignored") == _result(
            title.draft
        )
    else:
        assert conflict == _result(title.draft)


_CURRENT_ORDER = (("Reading Order", "2"), ("Umbrella", "5"))
_OTHER_ORDER = _CURRENT_ORDER[::-1]


def _with_current(
    source: MetadataReport,
    destination: TargetDestination,
    current: str | tuple[str, ...] | tuple[TargetSeries, ...] | None,
) -> MetadataReport:
    """The report with this current value, or as it is without one."""
    return MetadataReport.create(
        target=replace(
            source.target,
            fields=tuple(
                TargetField(field.destination, TargetFieldState.VALUE, current)
                if field.destination is destination and current
                else field
                for field in source.target.fields
            ),
        ),
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        audio=source.audio,
    )


def _recording(
    destination: TargetDestination,
    current: str | tuple[str, ...] | tuple[TargetSeries, ...] | None,
    *sources: tuple[tuple[ClaimKind, str], ...],
) -> MetadataReport:
    """A recording with this current value, and one admitted product per source."""
    claims = audio_local_claims()
    providers = []
    for (provider, authority), stated in zip(
        (("catalogue", "audible_catalog"), ("registry", "audnexus")),
        sources,
        strict=False,
    ):
        product = audiobook_candidate(claims, provider=provider)
        product = finalize_candidate_comparisons(
            replace(
                product,
                claims=(
                    *product.claims,
                    *(
                        ProviderClaim.create(
                            provider=provider,
                            candidate=product.identity,
                            kind=kind,
                            value=value,
                            state=FieldState.VALID,
                            scope=ClaimScope.WORK,
                            applicability="not_applicable",
                            raw_order=len(product.claims) + order,
                        )
                        for order, (kind, value) in enumerate(stated)
                    ),
                ),
            ),
            claims,
            provider,
        )
        providers.append(
            qualified_audiobook(
                claims, authority=authority, provider=provider, candidates=(product,)
            )
        )
    source = corroborated_audiobook_report()
    return _with_current(
        MetadataReport.create(
            target=source.target,
            file=source.file,
            local_claims=claims,
            local_reasons=source.local_reasons,
            providers=tuple(providers),
            audio=source.audio,
        ),
        destination,
        current,
    )


def _series_recording(
    current: tuple[tuple[str, str], ...], *sources: tuple[tuple[str, str], ...]
) -> MetadataReport:
    return _recording(
        TargetDestination.SERIES,
        tuple(TargetSeries(*member) for member in current),
        *(
            tuple(
                pair
                for name, sequence in memberships
                for pair in (
                    (ClaimKind.SERIES, name),
                    (ClaimKind.SERIES_SEQUENCE, sequence),
                )
            )
            for memberships in sources
        ),
    )


def _preview_and_stored(
    report: MetadataReport, draft: MetadataPolicyProfile, destination: str
) -> tuple[RichFieldPreview, ShadowFieldOutcome]:
    """One field as the preview shows it and as its outcome is stored."""
    library = report.target.library
    preview = preview_policy(draft, (library,), {}, _Capture((report,)))
    (case,) = preview.libraries[0].comparisons
    row = next(field for field in case.fields if field.destination == destination)

    policy = resolve_policy(draft, library)
    proposal = evaluate_report(report, policy.resolved_id, dict(policy.destinations))
    review = ReviewCase.create(proposal, report)
    stored = ShadowOutcomeSet.create(
        review,
        decide_shadow_packet(
            ShadowReviewPacket.create(
                review, proposal, report, include_policy_ignored=True
            )
        ),
        policy,
        2,
        report,
        proposal,
        media_kind=review.media_kind,
    )
    return row.draft, next(
        outcome for outcome in stored.outcomes if outcome.destination == destination
    )


@pytest.mark.parametrize("close_link", [False, True], ids=["no_link", "close_link"])
@pytest.mark.parametrize(
    ("option", "current", "sources", "left_to_owner"),
    (
        (
            "replace_qualified",
            (("Reading Order", "2"),),
            (_OTHER_ORDER, _OTHER_ORDER),
            True,
        ),
        ("replace_qualified", (), (_OTHER_ORDER, _OTHER_ORDER), False),
        (
            "replace_qualified",
            (("Old Shelf", "1"),),
            (_OTHER_ORDER, _OTHER_ORDER),
            False,
        ),
        (
            "add_qualified",
            (("Reading Order", "2"),),
            (_OTHER_ORDER, _OTHER_ORDER),
            False,
        ),
    ),
    ids=(
        "replace_only_adds",
        "fill",
        "replace",
        "add",
    ),
)
def test_the_preview_leaves_a_series_to_the_owner_where_the_stored_outcome_does(
    option: str,
    current: tuple[tuple[str, str], ...],
    sources: tuple[tuple[tuple[str, str], ...], ...],
    left_to_owner: bool,
    close_link: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replace never only reorders a recording's series or adds to it (#2230).

    Beside a recording only the owner's link keeps, that stays the reason, and
    a change Automatic is offered for is left to the owner too (#2220).
    """
    if close_link:
        monkeypatch.setattr(
            shadow_outcome, "recording_identity_decides", lambda _: False
        )
        monkeypatch.setattr(
            shadow_outcome, "owner_band_recordings", lambda _: {"linked"}
        )
    report = _series_recording(current, *sources)
    row, stored = _preview_and_stored(
        report, _draft({"series": option}, {"series": "automatic"}), "series"
    )

    assert row.desired_value
    assert row.desired_value != row.current_value
    assert (row.outcome, row.reason) == (
        ("suggested", "automatic_unqualified")
        if left_to_owner
        else ("suggested" if close_link else "projected", None)
    )
    assert (stored.disposition, stored.reason_code == "automatic_unqualified") == (
        ("manual", True)
        if left_to_owner
        else ("manual" if close_link else "candidate", False)
    )


@pytest.mark.parametrize(
    ("current", "sources"),
    (
        (_CURRENT_ORDER, (_OTHER_ORDER,)),
        (_CURRENT_ORDER, (_OTHER_ORDER, _OTHER_ORDER)),
        (_OTHER_ORDER, (_OTHER_ORDER, _CURRENT_ORDER)),
    ),
    ids=("one_source_reorders", "two_sources_reorder", "sources_differ_on_order"),
)
def test_a_list_that_only_reorders_the_series_is_no_change(
    current: tuple[tuple[str, str], ...],
    sources: tuple[tuple[tuple[str, str], ...], ...],
) -> None:
    """Even under Replace, the preview and the stored outcome keep it (#2364)."""
    row, stored = _preview_and_stored(
        _series_recording(current, *sources),
        _draft({"series": "replace_qualified"}, {"series": "automatic"}),
        "series",
    )

    assert (row.outcome, row.reason) == ("no_op", "unchanged")
    assert row.desired_value == row.current_value
    assert stored.disposition == "keep_current"


_SPACE_AND_SHIPS = ((ClaimKind.TAG, "Space"), (ClaimKind.TAG, "Ships"))
_TIDE = ((ClaimKind.SUBTITLE, "A Novel of the Tide"),)


def _isbn_recording(current: str | None) -> MetadataReport:
    """A recording whose one admitted product states an ISBN."""
    return _with_current(
        synthetic_audiobook_product_lookup_report(
            (
                {
                    "asin": "B000000001",
                    "title": "Synthetic Journey",
                    "authors": [{"name": "Example Author"}],
                    "narrators": [{"name": "Example Narrator"}],
                    "isbn": "9781250077004",
                    "runtimeLengthMin": 970,
                },
            ),
            recording_runtime="58200.000",
        ),
        TargetDestination.ISBN,
        current,
    )


def _described_recording(recording_runtime: str | None) -> MetadataReport:
    """A recording described by a product only its running time can admit."""
    return synthetic_audiobook_product_lookup_report(
        (
            {
                "asin": "B000000001",
                "title": "Synthetic Journey",
                "authors": [{"name": "Example Author"}],
                "narrators": [{"name": "Example Narrator"}],
                "summary": "A voyage reveals a hidden city.",
                "runtimeLengthMin": 970,
            },
        ),
        recording_runtime=recording_runtime,
    )


@pytest.mark.parametrize(
    ("category", "option", "destination", "report", "left_to_owner"),
    (
        *(
            pytest.param(
                "tags",
                option,
                "tags",
                lambda current=current: _recording(
                    TargetDestination.TAGS, current, _SPACE_AND_SHIPS
                ),
                left,
                id=f"tags_{option}_{name}",
            )
            for option, name, current, left in (
                ("fill_empty", "fill", (), False),
                ("add", "fill", (), True),
                ("add", "add", ("Old",), False),
                ("replace", "fill", (), True),
                ("replace", "add", ("Space",), True),
                ("replace", "replace", ("Old",), True),
            )
        ),
        *(
            pytest.param(
                "subtitle",
                option,
                "subtitle",
                lambda: _recording(TargetDestination.SUBTITLE, None, _TIDE, _TIDE),
                left,
                id=f"subtitle_{option}_fill",
            )
            for option, left in (("fill_empty", False), ("replace_descriptive", True))
        ),
        *(
            pytest.param(
                "isbn_form",
                option,
                "isbn",
                lambda current=current: _isbn_recording(current),
                left,
                id=f"isbn_{option}_{name}",
            )
            for option, name, current, left in (
                ("preserve_exact", "fill", None, False),
                # The ISBN-10 of the product's own ISBN-13.
                ("preserve_exact", "reformat", "1250077001", True),
                ("preserve_exact", "replace", "9780593135204", True),
                ("prefer_isbn13", "replace", "9780593135204", False),
                # A current ISBN that is not valid waits for its own record
                # under either option (#2429).
                (
                    "preserve_exact",
                    "invalid",
                    "1250077005",
                    "malformed_isbn_unqualified",
                ),
                (
                    "prefer_isbn13",
                    "invalid",
                    "1250077005",
                    "malformed_isbn_unqualified",
                ),
            )
        ),
        *(
            pytest.param(
                "asin",
                "preserve_exact",
                "asin",
                lambda current=current: _recording(
                    TargetDestination.ASIN, current, (), ()
                ),
                left,
                id=f"asin_{name}",
            )
            for name, current, left in (
                ("fill", None, False),
                ("another_recording", "B0SYNE7P9Z", True),
                ("invalid", "not-an-asin", True),
            )
        ),
        *(
            pytest.param(
                "description_fill",
                "safe_plain_text",
                "description",
                lambda runtime=runtime: _described_recording(runtime),
                left,
                id=f"description_{name}",
            )
            for name, runtime, left in (
                ("admitted_recording", "58200.000", False),
                ("no_admitted_recording", None, True),
            )
        ),
    ),
)
def test_the_preview_leaves_a_field_to_the_owner_where_its_stored_outcome_does(
    category: str,
    option: str,
    destination: str,
    report: Callable[[], MetadataReport],
    left_to_owner: bool | str,
) -> None:
    """Automatic is offered for some changes to a recording's field, not all (#2231).

    A reason in place of `True` is the one the field is left to the owner with.
    """
    draft = _draft({category: option}, {category: "automatic"})
    row, stored = _preview_and_stored(report(), draft, destination)

    assert row.desired_value
    assert row.desired_value != row.current_value
    if left_to_owner:
        reason = (
            left_to_owner if type(left_to_owner) is str else "automatic_unqualified"
        )
        assert ("suggested", reason) == (row.outcome, row.reason)
        assert ("manual", reason) == (
            stored.disposition,
            stored.reason_code,
        )
    else:
        assert ("projected", "candidate") == (row.outcome, stored.disposition)


@pytest.mark.parametrize(
    ("case", "held", "sentence"),
    (
        (
            "source",
            "file_isbn_unqualified",
            "The file and a source agree on this ISBN, but this way of choosing is not checked yet, so it is left to you.",
        ),
        (
            "page",
            "file_page_isbn_unqualified",
            "The file gives this ISBN in its details and on its copyright page, but this way of choosing is not checked yet, so it is left to you.",
        ),
    ),
)
def test_the_preview_leaves_a_file_stated_isbn_to_the_owner_with_its_value(
    case: str, held: str, sentence: str
) -> None:
    """A held file-stated ISBN reads as the owner's, value and reason shown (#2253)."""
    from tests.support.proposal_evidence import (
        FILE_STATED_ISBN,
        file_stated_isbn_report,
    )

    report = file_stated_isbn_report(case)
    draft = _draft({"isbn_form": "preserve_exact"}, {"isbn_form": "automatic"})
    library = report.target.library
    preview = preview_policy(draft, (library,), {}, _Capture((report,)))
    (comparison,) = preview.libraries[0].comparisons
    row = next(field for field in comparison.fields if field.destination == "isbn")
    _, stored = _preview_and_stored(report, draft, "isbn")

    assert ("suggested", FILE_STATED_ISBN, held) == (
        row.draft.outcome,
        row.draft.desired_value,
        row.draft.reason,
    )
    assert ("ask", json.dumps(FILE_STATED_ISBN)) == policy_application._cell(
        row.draft, "automatic"
    )
    assert sentence == row.to_data()["draft"]["refusal"]
    assert ("abstention", held, None) == (
        stored.disposition,
        stored.reason_code,
        stored.candidate_id,
    )


def test_the_preview_leaves_replacing_an_invalid_isbn_to_the_owner_with_its_value() -> (
    None
):
    """A replacement for an invalid ISBN reads as the owner's, with its reason (#2429)."""
    from tests.support.proposal_evidence import (
        FILE_STATED_ISBN,
        file_stated_isbn_report,
    )

    report = file_stated_isbn_report("source", current="12345")
    draft = _draft({"isbn_form": "preserve_exact"}, {"isbn_form": "automatic"})
    library = report.target.library
    preview = preview_policy(draft, (library,), {}, _Capture((report,)))
    (comparison,) = preview.libraries[0].comparisons
    row = next(field for field in comparison.fields if field.destination == "isbn")
    _, stored = _preview_and_stored(report, draft, "isbn")

    assert ("12345", "suggested", FILE_STATED_ISBN, "malformed_isbn_unqualified") == (
        row.draft.current_value,
        row.draft.outcome,
        row.draft.desired_value,
        row.draft.reason,
    )
    assert (
        "The current ISBN is not a valid one, but replacing it for you is not checked yet, so it is left to you."
        == row.to_data()["draft"]["refusal"]
    )
    assert ("abstention", "malformed_isbn_unqualified", None) == (
        stored.disposition,
        stored.reason_code,
        stored.candidate_id,
    )
