from __future__ import annotations

import pytest

from mechanical_librarian.application.metadata_policy import (
    MetadataPolicyApplicationError,
    PolicyPreviewCapture,
    PolicyPreviewLibraryCapture,
    bind_proposal_policy,
    preview_policy,
)
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyError,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel


class _PreviewRepository:
    def capture_policy_preview(self, libraries, limit, drafts=()):
        import json

        if hasattr(self, "metadata_policy_preview_baseline"):
            document, resolutions = self.metadata_policy_preview_baseline(libraries)
        else:
            document = (
                self.active_metadata_policy()
                if hasattr(self, "active_metadata_policy")
                else MetadataPolicyProfile.builtin().canonical_json
            )
            resolutions = tuple((library, None) for library in libraries)
        captured = []
        for library, resolution in resolutions:
            total, pairs = (
                self.current_policy_impact_pairs(library, limit)
                if hasattr(self, "current_policy_impact_pairs") and limit
                else (self.current_unapplied_count(library), ())
            )
            captured.append(
                PolicyPreviewLibraryCapture(
                    library, resolution, total, pairs, WorkIdentityLevel.IDENTIFIER
                )
            )
            limit -= len(pairs)
        return PolicyPreviewCapture(
            MetadataPolicyProfile.from_data(json.loads(document)), 1, tuple(captured)
        )


def test_builtin_is_canonical_and_replayable() -> None:
    profile = MetadataPolicyProfile.builtin()
    assert profile == MetadataPolicyProfile.from_data(profile.to_data())
    assert (
        profile.policy_id
        == MetadataPolicyProfile.from_data(profile.to_data()).policy_id
    )


def test_every_closed_option_and_manual_interaction_resolves() -> None:
    destinations = {
        field: "ask" if field != "explicit" else "unsupported"
        for field in OPTION_CATALOGUE
    }
    for field, choices in OPTION_CATALOGUE.items():
        for choice in choices:
            options = dict(DEFAULT_OPTIONS)
            options[field] = choice
            profile = MetadataPolicyProfile.create("Draft", options, destinations)
            resolved = resolve_policy(profile, "library")
            assert dict(resolved.options)[field] == choice
            assert (
                "unsupported" if field == "explicit" else "manual_only"
            ) == resolved.qualification(field)


def test_sparse_override_is_read_only_and_identity_bound() -> None:
    profile = MetadataPolicyProfile.builtin()
    first = resolve_policy(
        profile,
        "first",
        {
            "options": {"date_precision": "full_date"},
            "destinations": {"tags": "ignore"},
        },
    )
    second = resolve_policy(profile, "second")
    assert "full_date" == dict(first.options)["date_precision"]
    assert "ignore" == dict(first.destinations)["tags"]
    assert DEFAULT_OPTIONS["date_precision"] == dict(second.options)["date_precision"]
    assert first.resolved_id != second.resolved_id


def test_unknown_removed_and_automatic_options_fail_or_remain_unqualified() -> None:
    options = dict(DEFAULT_OPTIONS)
    options["date_precision"] = "full_date"
    profile = MetadataPolicyProfile.create(
        "Draft",
        options,
        {
            field: "ask" if field != "explicit" else "unsupported"
            for field in OPTION_CATALOGUE
        },
    )
    with pytest.raises(MetadataPolicyError):
        resolve_policy(
            profile, "library", {"options": {"removed": "anything"}, "destinations": {}}
        )
    with pytest.raises(MetadataPolicyError):
        resolve_policy(
            profile, "library", {"options": {}, "destinations": {"explicit": "ask"}}
        )
    assert "available" == resolve_policy(
        profile,
        "library",
        {"options": {}, "destinations": {"title_layout": "automatic"}},
    ).qualification("title_layout")
    unavailable = {"tags", "asin"}
    automatic = resolve_policy(
        profile,
        "library",
        {
            "options": {},
            "destinations": {field: "automatic" for field in unavailable}
            | {"description_fill": "automatic"},
        },
    )
    assert {field: "unavailable" for field in unavailable} == {
        field: automatic.qualification(field) for field in unavailable
    }
    assert "available" == automatic.qualification("description_fill")
    genres = resolve_policy(
        profile,
        "library",
        {"options": {}, "destinations": {"genres": "automatic"}},
    )
    assert "available" == genres.qualification("genres")
    isbn = resolve_policy(
        profile,
        "library",
        {"options": {}, "destinations": {"isbn_form": "automatic"}},
    )
    assert "available" == isbn.qualification("isbn_form")


def test_preview_names_each_library_categories_and_unapplied_count_without_mutation() -> (
    None
):
    class Repository(_PreviewRepository):
        def __init__(self) -> None:
            self.calls: list[str] = []

        def current_unapplied_count(self, library: str) -> int:
            self.calls.append(library)
            return {"first": 2, "second": 0}[library]

    repository = Repository()
    options = dict(DEFAULT_OPTIONS)
    options["date_precision"] = "full_date"
    profile = MetadataPolicyProfile.create(
        "Draft",
        options,
        {
            field: "ask" if field != "explicit" else "unsupported"
            for field in OPTION_CATALOGUE
        },
    )
    preview = preview_policy(
        profile,
        ("first", "second"),
        {"first": {"options": {}, "destinations": {}}},
        repository,
    )
    assert ["first", "second"] == repository.calls
    assert ("first", "second") == tuple(item.library for item in preview.libraries)
    assert (2, 0) == tuple(item.current_unapplied_count for item in preview.libraries)
    assert "date_precision" in preview.libraries[0].affected_categories


def test_preview_categories_are_the_exact_resolved_delta_from_active_policy() -> None:
    class Repository(_PreviewRepository):
        def current_unapplied_count(self, library: str) -> int:
            return 0

    options = dict(DEFAULT_OPTIONS)
    destinations = {
        field: "ask" if field != "explicit" else "unsupported"
        for field in OPTION_CATALOGUE
    }
    options["date_precision"] = "full_date"
    destinations["tags"] = "ignore"
    draft = MetadataPolicyProfile.create("Draft", options, destinations)
    preview = preview_policy(
        draft,
        ("inherited", "overridden"),
        {
            "overridden": {
                "options": {"date_precision": "year"},
                "destinations": {"tags": "ask"},
            }
        },
        Repository(),
    )
    assert (
        "title_layout",
        "date_precision",
        "language_rendering",
        "contributor_names",
        "publisher_preference",
        "subtitle",
        "series",
        "genres",
        "tags",
        "description_fill",
        "isbn_form",
        "cover_order",
        "asin",
    ) == preview.libraries[0].affected_categories
    assert (
        "title_layout",
        "date_precision",
        "language_rendering",
        "contributor_names",
        "publisher_preference",
        "subtitle",
        "series",
        "genres",
        "description_fill",
        "isbn_form",
        "cover_order",
        "asin",
    ) == preview.libraries[1].affected_categories


def test_preview_compares_with_generation_bound_resolution_after_override_change() -> (
    None
):
    active = MetadataPolicyProfile.builtin()
    persisted = resolve_policy(
        active,
        "library",
        {"options": {"date_precision": "year"}, "destinations": {}},
    )
    draft = MetadataPolicyProfile.create(
        "Draft",
        {**dict(DEFAULT_OPTIONS), "date_precision": "full_date"},
        dict(active.destinations),
    )

    class Repository(_PreviewRepository):
        def metadata_policy_preview_baseline(self, libraries):
            return active.canonical_json, (("library", persisted),)

        def current_unapplied_count(self, library: str) -> int:
            return 0

    preview = preview_policy(
        draft,
        ("library",),
        {"library": {"options": {"date_precision": "full_date"}, "destinations": {}}},
        Repository(),
    )

    assert "date_precision" in preview.libraries[0].affected_categories


def test_preview_uses_bounded_exact_current_pairs_without_effects() -> None:
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.proposal_evidence import _report

    report = _report()
    proposal = evaluate_report(report)
    options = dict(MetadataPolicyProfile.builtin().options)
    options["tags"] = "fill_empty"
    draft = MetadataPolicyProfile.create(
        "Changed draft",
        options,
        dict(MetadataPolicyProfile.builtin().destinations),
    )

    class Repository(_PreviewRepository):
        def active_metadata_policy(self) -> str:
            self.active_reads = getattr(self, "active_reads", 0) + 1
            return MetadataPolicyProfile.builtin().canonical_json

        def current_unapplied_count(self, library: str) -> int:
            return 1

        def current_policy_impact_pairs(self, library: str, limit: int):
            self.limit = limit
            return (1, ((report, proposal),))

    repository = Repository()
    preview = preview_policy(draft, (report.target.library,), {}, repository)
    assert 20 == repository.limit
    assert 1 == repository.active_reads
    assert MetadataPolicyProfile.builtin().policy_id == preview.active_policy_id
    assert 1 == preview.libraries[0].cases_total
    assert (report.target.current_title or "Untitled",) == preview.libraries[
        0
    ].work_labels
    assert 8 == len(preview.libraries[0].cases[0].fields)
    assert (
        proposal.resolved_policy_id != preview.libraries[0].cases[0].resolved_policy_id
    )


@pytest.mark.parametrize(
    ("current", "draft_reads", "changed"),
    [
        # Every source gives the current series: nothing differs, nothing is
        # left to the owner, and the review page says nothing about
        # disagreement (#2012), so neither does the preview.
        (("Reading Order", "2"), ("no_op", "target_preserved"), False),
        # A source offers another series: the draft still leaves it to the
        # owner as a disagreement.
        (("Other Order", "1"), ("abstain", "ambiguous_evidence"), True),
    ],
    ids=["only-the-current-value", "another-value-offered"],
)
def test_preview_reads_a_field_whose_sources_only_repeat_it_as_kept(
    current: tuple[str, str], draft_reads: tuple[str, str], changed: bool
) -> None:
    from mechanical_librarian.domain.proposal_set import (
        ProposalOutcome,
        evaluate_report,
    )
    from tests.support.proposal_evidence import _recording_with_series

    # The title restates the series and still asks, as the sources disagree on
    # the language. No title/series combination is safe, so Series is an
    # unresolved choice for the title's sake.
    report = _recording_with_series(
        "Ember Tide Protocol: Reading Order, Book 2", current
    )
    builtin = MetadataPolicyProfile.builtin()
    active = resolve_policy(builtin, report.target.library)
    proposal = evaluate_report(report, active.resolved_id, dict(active.destinations))
    series = next(
        result for result in proposal.results if result.destination.value == "series"
    )
    assert ProposalOutcome.UNRESOLVED_CHOICE is series.outcome
    assert ("no_safe_bibliographic_combination",) == series.reasons
    destinations = dict(builtin.destinations)
    destinations["series"] = "ask"
    draft = MetadataPolicyProfile.create(
        "Series asked", dict(builtin.options), destinations
    )

    class Repository(_PreviewRepository):
        def current_unapplied_count(self, library: str) -> int:
            return 1

        def current_policy_impact_pairs(self, library: str, limit: int):
            return (1, ((report, proposal),))

    library = preview_policy(
        draft, (report.target.library,), {}, Repository()
    ).libraries[0]
    row = next(
        field
        for field in library.comparisons[0].fields
        if field.destination == "series"
    )
    assert draft_reads == (row.draft.outcome, row.draft.reason)
    assert changed is row.changed
    # The rich preview the page lists reads the same as the comparison.
    case = next(field for field in library.cases[0].fields if field.field == "series")
    assert case == row.draft
    if not changed:
        assert row.draft.current_value == row.draft.desired_value
        assert ("no_op", "target_preserved") == (row.active.outcome, row.active.reason)


def test_preview_never_says_automatic_writes_an_ebooks_asin() -> None:
    """Automatic on ASIN fills recordings alone, so an ebook's asks either way."""
    from mechanical_librarian.domain.metadata_report import ClaimKind, ClaimScope
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.proposal_evidence import _claim, _provider, _report

    asin = _claim(
        "catalogue",
        "edition-1",
        ClaimKind.ASIN,
        "B012345678",
        scope=ClaimScope.EDITION,
        applicability="ebook",
    )
    report = _report(providers=(_provider("catalogue", "edition-1", (asin,)),))
    proposal = evaluate_report(report)

    class Repository(_PreviewRepository):
        def current_unapplied_count(self, library: str) -> int:
            return 1

        def current_policy_impact_pairs(self, library: str, limit: int):
            return (1, ((report, proposal),))

    library = preview_policy(
        MetadataPolicyProfile.asked_asin_builtin(),
        (report.target.library,),
        {},
        Repository(),
    ).libraries[0]
    row = next(f for f in library.comparisons[0].fields if f.destination == "asin")
    assert ("asin",) == library.affected_categories
    assert ("projected", "B012345678") == (row.active.outcome, row.active.desired_value)
    assert ("ask", "ask", False) == (
        row.active_destination,
        row.draft_destination,
        row.changed,
    )


def test_preview_caps_cases_across_libraries_and_uses_pair_snapshot_counts() -> None:
    from mechanical_librarian.domain.metadata_report import (
        MetadataReport,
        TargetFacts,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.proposal_evidence import _report

    source = _report()

    def pair_for(library: str):
        report = MetadataReport.create(
            target=TargetFacts(
                source.target.connection,
                library,
                source.target.item,
                source.target.fields,
            ),
            file=source.file,
            local_claims=source.local_claims,
            local_reasons=source.local_reasons,
            providers=source.providers,
            cover_sources=source.cover_sources,
        )
        return report, evaluate_report(report)

    first = pair_for("first")
    second = pair_for("second")

    class Repository(_PreviewRepository):
        def active_metadata_policy(self) -> str:
            self.active_reads = getattr(self, "active_reads", 0) + 1
            return MetadataPolicyProfile.builtin().canonical_json

        def current_unapplied_count(self, library: str) -> int:
            return 999

        def current_policy_impact_pairs(self, library: str, limit: int):
            total, pair = {"first": (15, first), "second": (15, second)}[library]
            return total, (pair,) * min(limit, total)

    options = dict(MetadataPolicyProfile.builtin().options)
    options["tags"] = "fill_empty"
    draft = MetadataPolicyProfile.create(
        "Global bounded preview",
        options,
        dict(MetadataPolicyProfile.builtin().destinations),
    )
    repository = Repository()
    preview = preview_policy(draft, ("first", "second"), {}, repository)
    assert 1 == repository.active_reads
    first_impact, second_impact = preview.libraries
    assert 20 == sum(len(impact.cases) for impact in preview.libraries)
    assert (15, False, 15) == (
        first_impact.cases_total,
        first_impact.cases_truncated,
        first_impact.current_unapplied_count,
    )
    assert (15, True, 15) == (
        second_impact.cases_total,
        second_impact.cases_truncated,
        second_impact.current_unapplied_count,
    )
    assert (15, 5) == (len(first_impact.cases), len(second_impact.cases))


def test_proposal_binding_is_exact_and_does_not_change_the_profile() -> None:
    profile = MetadataPolicyProfile.builtin()
    resolved = resolve_policy(profile, "library")
    assert resolved == ResolvedMetadataPolicy.from_data(resolved.to_data())
    binding = bind_proposal_policy("proposal_set_" + "a" * 64, resolved)
    assert "proposal_set_" + "a" * 64 == binding.proposal_set_id
    assert resolved.resolved_id == binding.resolved_policy_id
    assert profile == MetadataPolicyProfile.from_data(profile.to_data())
    with pytest.raises(MetadataPolicyApplicationError, match="binding is invalid"):
        bind_proposal_policy("proposal_out_" + "a" * 64, resolved)


@pytest.mark.parametrize("length", (1, 64))
def test_a_policy_resolves_for_every_library_name_length(length: int) -> None:
    name = "b" * length
    assert name == resolve_policy(MetadataPolicyProfile.builtin(), name).library


@pytest.mark.parametrize(
    "library", ("", "b" * 65, None), ids=("empty", "too_long", "not_text")
)
def test_a_policy_never_resolves_without_a_library_name(library: object) -> None:
    with pytest.raises(MetadataPolicyError, match="resolved policy is invalid"):
        resolve_policy(MetadataPolicyProfile.builtin(), library)


def test_automatic_intent_reads_as_ask_in_the_human_queue() -> None:
    resolved = resolve_policy(
        MetadataPolicyProfile.builtin(),
        "library",
        {"options": {}, "destinations": {"tags": "ignore"}},
    )
    configured = dict(resolved.destinations)
    assert "automatic" == configured["title_layout"]

    review = human_review_destinations(resolved)

    assert "ask" == review["title_layout"]
    assert "automatic" not in review.values()
    assert {
        field: destination
        for field, destination in configured.items()
        if destination != "automatic"
    }.items() <= review.items()
