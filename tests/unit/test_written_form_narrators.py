"""Narrator lists a recording's tag writes as one string (#2901)."""

import hashlib

import pytest

from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.metadata_report import (
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAlternative,
    ProposalAssessment,
    ProposalOutcome,
    ProposalResult,
    ProposalScope,
    ProposalValue,
    ProposalValueKind,
)

CURRENT = ("Ilsa Brandt", "Corin Hale")


def _alternative(
    value: tuple[str, ...], assessment: ProposalAssessment, source: str
) -> ProposalAlternative:
    digest = hashlib.sha256(source.encode()).hexdigest()
    return ProposalAlternative.create(
        ProposalValue(ProposalValueKind.LIST, value),
        assessment,
        (f"local_{digest}",),
        (f"correlation_{digest}",),
        ProposalScope.EDITION,
    )


def _asking(*others: tuple[str, ...]) -> ProposalResult:
    return ProposalResult(
        TargetDestination.NARRATORS,
        ProposalOutcome.UNRESOLVED_CHOICE,
        tuple(
            sorted(
                (
                    _alternative(
                        CURRENT, ProposalAssessment.PRESERVES_TARGET, "audible"
                    ),
                    *(
                        _alternative(
                            value, ProposalAssessment.REPLACES_TARGET, f"tag-{i}"
                        )
                        for i, value in enumerate(others)
                    ),
                ),
                key=lambda alternative: alternative.alternative_id,
            )
        ),
        None,
        ("competing_evidence",),
        (),
    )


def _kept(result: ProposalResult) -> ProposalResult:
    target = TargetField(TargetDestination.NARRATORS, TargetFieldState.VALUE, CURRENT)
    return proposal_set._joined_narrators_kept(target, result)


@pytest.mark.parametrize(
    "joined",
    ("Ilsa Brandt, Corin Hale", "Ilsa Brandt; Corin Hale", "ILSA BRANDT, CORIN HALE"),
    ids=("comma", "semicolon", "written_alike"),
)
def test_the_list_joined_into_one_string_keeps_the_current_list(joined) -> None:
    result = _kept(_asking((joined,)))

    assert (result.outcome, result.reasons) == (
        ProposalOutcome.KEEP,
        ("contributor_names_written_alike",),
    )
    assert [a.value.value for a in result.alternatives] == [CURRENT]
    assert result.selected_alternative_id is None


@pytest.mark.parametrize(
    "others",
    (
        (("Corin Hale, Ilsa Brandt",),),
        (("Ilsa Brandt, Corin Hale, Mara Venn",),),
        (("Ilsa Brandt, Corin Hale",), ("Mara Venn",)),
        (("Read by: Ilsa Brandt, Corin Hale",),),
    ),
    ids=("other_order", "another_name", "another_offer", "prefixed"),
)
def test_anything_else_still_asks(others) -> None:
    asking = _asking(*others)

    assert _kept(asking) is asking


def test_the_contributor_election_keeps_joined_narrators() -> None:
    """Wired through rule 5's seam, which the replay switches off."""
    target = TargetField(TargetDestination.NARRATORS, TargetFieldState.VALUE, CURRENT)
    result = proposal_set._written_form_contributor_election(
        None,  # type: ignore[arg-type]  # the narrator path reads no report
        {TargetDestination.NARRATORS: target},
        TargetDestination.NARRATORS,
        _asking(("Ilsa Brandt, Corin Hale",)),
    )

    assert result.outcome is ProposalOutcome.KEEP
