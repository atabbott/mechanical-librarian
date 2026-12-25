"""Proposal result shape: the exact sixteen results, linked destination
dependencies, closed value scopes, canonical replay, and rejection
of forged payloads.
"""

import json
import re
from typing import cast

import pytest

from mechanical_librarian.domain.epub_inspection import DateEvent, DatePrecision
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
    canonical_json,
)
from mechanical_librarian.domain.proposal_set import (
    POLICY_VERSION,
    ProposalAlternative,
    ProposalAssessment,
    ProposalOutcome,
    ProposalResult,
    ProposalScope,
    ProposalSet,
    ProposalValue,
    ProposalValueError,
    ProposalValueKind,
    _ignored_policy_targets,
    evaluate_report,
)
from tests.support.proposal_evidence import (
    _claim,
    _fields,
    _provider,
    _report,
    _result,
    _target_work_candidate,
    _target_work_report,
)


@pytest.mark.parametrize(
    ("overrides", "ignored"),
    (
        pytest.param(
            {"title_layout": "ignore", "subtitle": "ask"},
            False,
            id="title_layout_ignores",
        ),
        pytest.param(
            {"title_layout": "ask", "subtitle": "ignore"}, False, id="subtitle_ignores"
        ),
        pytest.param(
            {"title_layout": "ignore", "subtitle": "ignore"}, True, id="both_ignore"
        ),
    ),
)
def test_shared_title_subtitle_destination_requires_every_owner_to_ignore(
    overrides: dict[str, str], ignored: bool
) -> None:
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile

    destinations = {**dict(MetadataPolicyProfile.builtin().destinations), **overrides}
    assert ignored == (
        TargetDestination.SUBTITLE in _ignored_policy_targets(destinations)
    )


def test_an_unknown_destination_option_is_refused() -> None:
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile

    destinations = {
        **dict(MetadataPolicyProfile.builtin().destinations),
        "subtitle": "never",
    }
    with pytest.raises(ProposalValueError):
        _ignored_policy_targets(destinations)


def test_exact_sixteen_results_are_deterministic_and_round_trip() -> None:
    proposal_set = evaluate_report(_report())
    assert tuple(TargetDestination) == tuple(
        value.destination for value in proposal_set.results
    )
    assert {"connection", "fields", "item", "library"} == set(
        cast(dict[str, object], _report().to_data()["target"])
    )
    assert {
        "media_kind",
        "policy_version",
        "resolved_policy_id",
        "relationships",
        "report",
        "results",
        "schema_version",
    } == set(proposal_set.to_data())
    assert (
        proposal_set.proposal_set_id
        == ProposalSet.from_json(proposal_set.to_json()).proposal_set_id
    )
    assert POLICY_VERSION == proposal_set.policy_version
    assert (
        re.search(r"^resolved_policy_[0-9a-f]{64}$", proposal_set.resolved_policy_id)
        is not None
    )


def test_prior_policy_document_is_rejected_and_current_replay_is_exact() -> None:
    current = evaluate_report(_report())
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v1"

    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v2"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v12"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v4"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v6"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v7"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v20"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v21"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v22"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["policy_version"] = "fixed-conservative-v31"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["schema_version"] = "proposal-set-v1"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))
    prior = json.loads(current.to_json())
    prior["schema_version"] = "proposal-set-v6"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))

    prior = json.loads(current.to_json())
    del prior["resolved_policy_id"]
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(prior))

    assert current == ProposalSet.from_json(current.to_json())
    assert current == evaluate_report(_report())


def test_ignored_linked_destinations_retain_their_dependencies() -> None:
    from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile

    destinations = {
        **dict(MetadataPolicyProfile.builtin().destinations),
        "title_layout": "ignore",
        "subtitle": "ignore",
        "series": "ignore",
    }
    linked = {
        result.destination: (result.reasons, result.dependencies)
        for result in evaluate_report(
            _report(), policy_destinations=destinations
        ).results
        if result.dependencies
    }
    ignored = ("policy_ignored",)
    assert linked == {
        TargetDestination.TITLE: (
            ignored,
            (TargetDestination.SUBTITLE, TargetDestination.SERIES),
        ),
        TargetDestination.SUBTITLE: (ignored, (TargetDestination.TITLE,)),
        TargetDestination.SERIES: (ignored, (TargetDestination.TITLE,)),
    }


def test_linked_destinations_retain_fixed_dependencies() -> None:
    proposal_set = evaluate_report(_report())
    dependencies = {
        result.destination: result.dependencies for result in proposal_set.results
    }
    assert (TargetDestination.SUBTITLE, TargetDestination.SERIES) == dependencies[
        TargetDestination.TITLE
    ]
    assert (TargetDestination.TITLE,) == dependencies[TargetDestination.SUBTITLE]
    assert (TargetDestination.TITLE,) == dependencies[TargetDestination.SERIES]
    assert () == dependencies[TargetDestination.PUBLISHED_DATE]
    assert () == dependencies[TargetDestination.PUBLISHED_YEAR]
    assert proposal_set == ProposalSet.from_json(proposal_set.to_json())
    assert proposal_set == evaluate_report(_report())
    assert "excerpt" not in proposal_set.to_json()
    assert "/Users/private" not in proposal_set.to_json()
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(proposal_set.to_json() + " ")


def test_result_variants_reject_contradictory_choices() -> None:
    proposed = _result(
        evaluate_report(
            _report(
                title=None,
                fields=_fields(
                    None,
                    title=TargetField(
                        TargetDestination.TITLE,
                        TargetFieldState.MISSING,
                    ),
                ),
                providers=(
                    _provider(
                        "catalogue",
                        "edition-1",
                        (
                            _claim(
                                "catalogue",
                                "edition-1",
                                ClaimKind.TITLE,
                                "A title",
                                scope=ClaimScope.WORK,
                            ),
                        ),
                    ),
                ),
            )
        ),
        TargetDestination.TITLE,
    )
    alternative = proposed.alternatives[0]
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.PROPOSE_CHANGE,
            (),
            None,
            ("unique_typed_candidate",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.ACCEPTABLE_CHOICE,
            (alternative,),
            None,
            ("field_policy_acceptable_choice",),
        )
    incompatible_language = tuple(
        ProposalAlternative.create(
            ProposalValue(ProposalValueKind.TEXT, value),
            ProposalAssessment.FILLS_EMPTY,
            ("provider_" + character * 64,),
            ("correlation_" + character * 64,),
            ProposalScope.EDITION,
        )
        for value, character in (("en", "a"), ("fr", "b"))
    )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.ACCEPTABLE_CHOICE,
            tuple(
                sorted(
                    incompatible_language,
                    key=lambda value: value.alternative_id,
                )
            ),
            None,
            ("field_policy_acceptable_choice",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.UNRESOLVED_CHOICE,
            (alternative,),
            alternative.alternative_id,
            ("competing_evidence",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.DEFER,
            (alternative,),
            None,
            ("provider_unavailable",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.KEEP,
            (alternative,),
            None,
            ("positive_preservation_evidence",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.REJECT,
            (alternative,),
            None,
            ("policy_reject",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.INELIGIBLE,
            (alternative,),
            None,
            ("target_state_unusable",),
        )
    assert (
        ProposalOutcome.REJECT
        == ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.REJECT,
            (),
            None,
            ("policy_reject",),
        ).outcome
    )


def test_language_result_validation_encodes_target_compatibility() -> None:
    def language_alternative(
        value: str,
        assessment: ProposalAssessment,
        character: str,
    ) -> ProposalAlternative:
        return ProposalAlternative.create(
            ProposalValue(ProposalValueKind.TEXT, value),
            assessment,
            ("provider_" + character * 64,),
            ("correlation_" + character * 64,),
            ProposalScope.EDITION,
        )

    preserves = language_alternative(
        "en",
        ProposalAssessment.PRESERVES_TARGET,
        "a",
    )
    replaces_region = language_alternative(
        "en-GB",
        ProposalAssessment.REPLACES_TARGET,
        "b",
    )
    replaces_region_alias = language_alternative(
        "eng-GB",
        ProposalAssessment.REPLACES_TARGET,
        "c",
    )
    compatible_preserves = language_alternative(
        "eng",
        ProposalAssessment.PRESERVES_TARGET,
        "d",
    )
    cross_base = language_alternative(
        "fr",
        ProposalAssessment.FILLS_EMPTY,
        "e",
    )
    mixed = tuple(
        sorted(
            (preserves, replaces_region),
            key=lambda value: value.alternative_id,
        )
    )
    replacements = tuple(
        sorted(
            (replaces_region, replaces_region_alias),
            key=lambda value: value.alternative_id,
        )
    )
    all_preserve = tuple(
        sorted(
            (preserves, compatible_preserves),
            key=lambda value: value.alternative_id,
        )
    )
    cross_class = tuple(
        sorted(
            (preserves, cross_base),
            key=lambda value: value.alternative_id,
        )
    )

    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.KEEP,
            mixed,
            None,
            ("field_policy_preservation",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.KEEP,
            (preserves,),
            None,
            ("positive_preservation_evidence",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.ACCEPTABLE_CHOICE,
            replacements,
            None,
            ("field_policy_acceptable_choice",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.PROPOSE_CHANGE,
            (replaces_region,),
            replaces_region.alternative_id,
            ("unique_typed_candidate",),
        )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.UNRESOLVED_CHOICE,
            mixed,
            None,
            ("field_policy_conflict",),
        )
    assert (
        ProposalOutcome.UNRESOLVED_CHOICE
        == ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.UNRESOLVED_CHOICE,
            (replaces_region,),
            None,
            ("field_policy_conflict",),
        ).outcome
    )
    assert (
        ProposalOutcome.UNRESOLVED_CHOICE
        == ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.UNRESOLVED_CHOICE,
            cross_class,
            None,
            ("field_policy_conflict",),
        ).outcome
    )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            TargetDestination.LANGUAGE,
            ProposalOutcome.UNRESOLVED_CHOICE,
            all_preserve,
            None,
            ("field_policy_conflict",),
        )


@pytest.mark.parametrize(
    "destination", tuple(TargetDestination), ids=lambda value: value.value
)
def test_destination_value_scope_contract_is_exhaustive(
    destination: TargetDestination,
) -> None:
    values = {
        ProposalValueKind.TEXT: ProposalValue(ProposalValueKind.TEXT, "Value"),
        ProposalValueKind.BOOLEAN: ProposalValue(ProposalValueKind.BOOLEAN, True),
        ProposalValueKind.LIST: ProposalValue(ProposalValueKind.LIST, ("Value",)),
        ProposalValueKind.SERIES: ProposalValue(
            ProposalValueKind.SERIES, (TargetSeries("Series"),)
        ),
        ProposalValueKind.COVER: ProposalValue(
            ProposalValueKind.COVER, "cover_" + "a" * 64
        ),
    }
    expected = {
        TargetDestination.TITLE: {(ProposalValueKind.TEXT, ProposalScope.WORK)},
        TargetDestination.SUBTITLE: {
            (ProposalValueKind.TEXT, ProposalScope.WORK),
            (ProposalValueKind.TEXT, ProposalScope.EDITION),
        },
        TargetDestination.AUTHORS: {(ProposalValueKind.LIST, ProposalScope.WORK)},
        TargetDestination.NARRATORS: {(ProposalValueKind.LIST, ProposalScope.EDITION)},
        TargetDestination.SERIES: {(ProposalValueKind.SERIES, ProposalScope.WORK)},
        TargetDestination.GENRES: {(ProposalValueKind.LIST, ProposalScope.WORK)},
        TargetDestination.PUBLISHED_YEAR: set(),
        TargetDestination.PUBLISHED_DATE: {
            (ProposalValueKind.TEXT, ProposalScope.WORK),
            (ProposalValueKind.TEXT, ProposalScope.EDITION),
        },
        TargetDestination.PUBLISHER: {(ProposalValueKind.TEXT, ProposalScope.EDITION)},
        TargetDestination.DESCRIPTION: {(ProposalValueKind.TEXT, ProposalScope.WORK)},
        TargetDestination.ISBN: {(ProposalValueKind.TEXT, ProposalScope.EDITION)},
        TargetDestination.ASIN: {(ProposalValueKind.TEXT, ProposalScope.EDITION)},
        TargetDestination.LANGUAGE: {(ProposalValueKind.TEXT, ProposalScope.EDITION)},
        TargetDestination.EXPLICIT: {
            (ProposalValueKind.BOOLEAN, ProposalScope.EDITION)
        },
        TargetDestination.TAGS: {(ProposalValueKind.LIST, ProposalScope.WORK)},
        TargetDestination.COVER: {(ProposalValueKind.COVER, ProposalScope.COVER)},
    }
    assert set(TargetDestination) == set(expected)
    allowed = expected[destination]
    for kind, value in values.items():
        for scope in ProposalScope:
            candidate_value = (
                ProposalValue(ProposalValueKind.TEXT, "2001")
                if (
                    kind is ProposalValueKind.TEXT
                    and destination is TargetDestination.PUBLISHED_YEAR
                )
                else ProposalValue(ProposalValueKind.TEXT, "2001-02-03")
                if (
                    kind is ProposalValueKind.TEXT
                    and destination is TargetDestination.PUBLISHED_DATE
                )
                else value
            )
            alternative = ProposalAlternative.create(
                candidate_value,
                ProposalAssessment.FILLS_EMPTY,
                ("local_" + "a" * 64,),
                ("correlation_" + "a" * 64,),
                scope,
                date_event=(
                    DateEvent.WORK_FIRST_PUBLICATION
                    if destination is TargetDestination.PUBLISHED_DATE
                    and scope is ProposalScope.WORK
                    else DateEvent.MANIFESTATION_PUBLICATION
                    if destination
                    in {
                        TargetDestination.PUBLISHED_YEAR,
                        TargetDestination.PUBLISHED_DATE,
                    }
                    else None
                ),
                date_precision=(
                    DatePrecision.YEAR
                    if destination is TargetDestination.PUBLISHED_YEAR
                    else DatePrecision.DAY
                    if destination is TargetDestination.PUBLISHED_DATE
                    else None
                ),
            )
            arguments = (
                destination,
                ProposalOutcome.PROPOSE_CHANGE,
                (alternative,),
                alternative.alternative_id,
                ("unique_safe_cover",)
                if destination is TargetDestination.COVER
                else ("unique_typed_candidate",),
            )
            if (kind, scope) in allowed:
                ProposalResult(*arguments)
            else:
                with pytest.raises(ProposalValueError):
                    ProposalResult(*arguments)


def test_canonical_parse_rejects_forged_destination_payload_and_reasons() -> None:
    proposal_set = evaluate_report(
        _report(
            title=None,
            fields=_fields(
                None,
                title=TargetField(TargetDestination.TITLE, TargetFieldState.MISSING),
            ),
            providers=(
                _provider(
                    "catalogue",
                    "edition-1",
                    (
                        _claim(
                            "catalogue",
                            "edition-1",
                            ClaimKind.TITLE,
                            "A title",
                            scope=ClaimScope.WORK,
                        ),
                    ),
                ),
            ),
        )
    )
    document = json.loads(proposal_set.to_json())
    result = next(
        value for value in document["results"] if value["destination"] == "title"
    )
    original = _result(proposal_set, TargetDestination.TITLE).alternatives[0]
    for value, scope in (
        (ProposalValue(ProposalValueKind.BOOLEAN, True), ProposalScope.WORK),
        (ProposalValue(ProposalValueKind.TEXT, "A title"), ProposalScope.COVER),
    ):
        forged = ProposalAlternative.create(
            value,
            original.assessment,
            original.evidence_references,
            original.correlations,
            scope,
        )
        result["alternatives"] = [forged.to_data()]
        result["selected_alternative_id"] = forged.alternative_id
        with pytest.raises(ProposalValueError):
            ProposalSet.from_json(canonical_json(document))
    result["alternatives"] = []
    result["selected_alternative_id"] = None
    for outcome, reasons in (
        ("defer", ["unique_typed_candidate"]),
        ("reject", ["no_supported_evidence"]),
    ):
        result["outcome"] = outcome
        result["reasons"] = reasons
        with pytest.raises(ProposalValueError):
            ProposalSet.from_json(canonical_json(document))


@pytest.mark.parametrize(
    ("destination", "event", "precision"),
    (
        pytest.param(
            TargetDestination.TITLE,
            DateEvent.MANIFESTATION_PUBLICATION,
            DatePrecision.DAY,
            id="title_carries_a_date",
        ),
        pytest.param(
            TargetDestination.PUBLISHED_YEAR,
            DateEvent.WORK_FIRST_PUBLICATION,
            DatePrecision.YEAR,
            id="published_year_wrong_event",
        ),
        pytest.param(
            TargetDestination.PUBLISHED_DATE,
            DateEvent.MANIFESTATION_PUBLICATION,
            DatePrecision.MONTH,
            id="published_date_month_precision",
        ),
    ),
)
def test_destination_date_semantics_reject_constructed_and_replayed_mismatch(
    destination: TargetDestination, event: DateEvent, precision: DatePrecision
) -> None:
    reference = "provider_" + "a" * 64
    correlation = "correlation_" + "b" * 64
    alternative = ProposalAlternative.create(
        ProposalValue(ProposalValueKind.TEXT, "2001"),
        ProposalAssessment.FILLS_EMPTY,
        (reference,),
        (correlation,),
        ProposalScope.WORK,
        date_event=event,
        date_precision=precision,
    )
    with pytest.raises(ProposalValueError):
        ProposalResult(
            destination,
            ProposalOutcome.PROPOSE_CHANGE,
            (alternative,),
            alternative.alternative_id,
            ("unique_typed_candidate",),
        )

    proposal_set = evaluate_report(
        _report(
            title=None,
            fields=_fields(
                None,
                title=TargetField(TargetDestination.TITLE, TargetFieldState.MISSING),
            ),
            providers=(
                _provider(
                    "catalogue",
                    "edition-1",
                    (
                        _claim(
                            "catalogue",
                            "edition-1",
                            ClaimKind.TITLE,
                            "A title",
                            scope=ClaimScope.WORK,
                        ),
                    ),
                ),
            ),
        )
    )
    document = json.loads(proposal_set.to_json())
    result = next(
        value for value in document["results"] if value["destination"] == "title"
    )
    original = _result(proposal_set, TargetDestination.TITLE).alternatives[0]
    forged = ProposalAlternative.create(
        original.value,
        original.assessment,
        original.evidence_references,
        original.correlations,
        original.scope,
        date_event=DateEvent.MANIFESTATION_PUBLICATION,
        date_precision=DatePrecision.DAY,
    )
    result["alternatives"] = [forged.to_data()]
    result["selected_alternative_id"] = forged.alternative_id
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(canonical_json(document))


def test_unique_empty_fill_and_positive_preservation_are_explainable() -> None:
    title_claim = _claim(
        "catalogue",
        "edition-1",
        ClaimKind.TITLE,
        "A Better Title",
        scope=ClaimScope.WORK,
    )
    provider = _provider("catalogue", "edition-1", (title_claim,))
    empty = evaluate_report(
        _report(
            title=None,
            fields=_fields(
                None,
                title=TargetField(
                    TargetDestination.TITLE,
                    TargetFieldState.MISSING,
                ),
            ),
            providers=(provider,),
        )
    )
    result = _result(empty, TargetDestination.TITLE)
    assert ProposalOutcome.PROPOSE_CHANGE == result.outcome
    assert result.selected_alternative_id is not None
    matching_claim = _claim(
        "catalogue",
        "edition-1",
        ClaimKind.TITLE,
        "Current title",
        scope=ClaimScope.WORK,
    )
    preserved = evaluate_report(
        _report(providers=(_provider("catalogue", "edition-1", (matching_claim,)),))
    )
    assert ProposalOutcome.KEEP == _result(preserved, TargetDestination.TITLE).outcome


def test_non_review_result_cannot_carry_any_selection() -> None:
    result = _result(evaluate_report(_report()), TargetDestination.TITLE)
    with pytest.raises(ProposalValueError):
        type(result)(
            result.destination,
            result.outcome,
            result.alternatives,
            "alternative_" + "f" * 64,
            result.reasons,
            result.dependencies,
        )


def test_invalid_unicode_is_a_closed_value_error() -> None:
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json("\ud800")


def test_actual_v25_work_subtitle_producer_is_rejected() -> None:
    from pathlib import Path

    predecessor = (
        Path(__file__).parents[1]
        / "support/proposal_predecessors/work-subtitle-v25.json"
    ).read_text()
    assert json.loads(predecessor)["policy_version"] == "fixed-conservative-v25"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(predecessor)
    current = evaluate_report(_report())
    assert ProposalSet.from_json(current.to_json()) == current


@pytest.mark.parametrize(
    "current", ("First\n\nparagraph.", " \tFirst\r\nparagraph.\t ")
)
@pytest.mark.parametrize(
    "candidate,assessment",
    (
        ("FIRST paragraph.", "preserves_target"),
        ("Changed description.", "replaces_target"),
    ),
)
def test_multiline_populated_description_never_becomes_fill_empty(
    current, candidate, assessment
):
    from tests.support.proposal_evidence import _local_description

    report = _report(
        fields=_fields(
            description=TargetField(
                TargetDestination.DESCRIPTION, TargetFieldState.VALUE, current
            )
        ),
        local_claims=(_local_description(candidate),),
    )
    result = _result(evaluate_report(report), TargetDestination.DESCRIPTION)
    assert result.alternatives[0].assessment.value == assessment
    assert all(value.assessment.value != "fills_empty" for value in result.alternatives)


@pytest.mark.parametrize(
    "version,source_sha",
    (
        ("v32", "85cd6578323f6868612697493a0240f603e80008"),
        ("v33", "cd82592055ecaf9fdf727cc2f9c5b607e7f1f92c"),
        ("v34", "b34ece634b208397c821f2e0fe99492453334e41"),
    ),
)
def test_actual_predecessor_producer_is_rejected(version, source_sha):
    import hashlib
    from pathlib import Path

    capsule = json.loads(
        (
            Path(__file__).parents[1]
            / f"support/proposal_predecessors/fixed-conservative-{version}.json"
        ).read_text()
    )
    assert capsule["source_sha"] == source_sha
    document = capsule["proposal_document"]
    assert hashlib.sha256(document.encode()).hexdigest() == capsule["proposal_sha256"]
    assert json.loads(document)["policy_version"] == f"fixed-conservative-{version}"
    with pytest.raises(ProposalValueError):
        ProposalSet.from_json(document)
    current = evaluate_report(_report())
    assert ProposalSet.from_json(current.to_json()) == current


@pytest.mark.parametrize(
    "current",
    (
        "\U0001f469\u200d\U0001f4bb",
        "soft\u00adhyphen",
        "a\u2060b",
        "a\ufeffb",
        "C\u200b:\\x",
    ),
    ids=(
        "zero_width_joiner",
        "soft_hyphen",
        "word_joiner",
        "byte_order_mark",
        "broken_pattern",
    ),
)
def test_a_current_tag_or_genre_with_format_characters_gets_a_proposal(
    current: str,
) -> None:
    """The item's report is still evaluated, and the source's values are
    offered against the current ones (#2359)."""
    report = _target_work_report(
        (
            (
                "catalogue",
                "hardcover",
                (_target_work_candidate("catalogue", "edition-1", "work-1"),),
                True,
            ),
        ),
        target_tags=(current,),
        target_genres=(current,),
    )
    proposal = evaluate_report(report)
    offered = {
        destination: [
            alternative.value.value
            for alternative in _result(proposal, destination).alternatives
        ]
        for destination in (TargetDestination.TAGS, TargetDestination.GENRES)
    }
    assert offered == {
        TargetDestination.TAGS: [("Espionage",)],
        TargetDestination.GENRES: [("Mystery",)],
    }
