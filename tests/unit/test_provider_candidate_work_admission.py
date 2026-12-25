"""Work-identity admission of one provider candidate, or of a candidate set.

`provider_candidate_work_identity_admission` and its exact and set forms read
a candidate's own claims and evidence. These cases build real candidates whose
edition, recording or series says something its work title does not. Every
title, name and identifier here is synthetic.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderIdentityBinding,
    ProviderWorkIdentitySetAdmission,
    provider_candidate_exact_work_identity_admission,
    provider_candidate_set_exact_work_identity_admission,
    provider_candidate_work_identity_admission,
)
from mechanical_librarian.domain.work_identity import (
    WorkDispatchLineage,
    WorkTitleTransformationFamily,
    work_query_ladder,
)

_TITLE = "Synthetic Journey"
_AUTHOR = "Ada Example"
_WORK = "synthetic-work-1"

_Row = tuple[ClaimKind, str, ClaimScope, str | None]


def _candidate(
    *rows: _Row,
    title: str = _TITLE,
    authors: tuple[str, ...] = (_AUTHOR,),
    identity: str = "synthetic-edition-1",
    work: str = _WORK,
    evidence: tuple[ProviderEvidence, ...] = (),
    bound: bool = False,
) -> ProviderCandidate:
    """One candidate stating a work title and authors, then `rows` in order."""
    stated: tuple[_Row, ...] = (
        (ClaimKind.TITLE, title, ClaimScope.WORK, None),
        *((ClaimKind.CREATOR, name, ClaimScope.WORK, "author") for name in authors),
        *rows,
    )
    claims = tuple(
        ProviderClaim.create(
            provider="catalogue",
            candidate=identity,
            kind=kind,
            value=value,
            state=FieldState.VALID,
            scope=scope,
            applicability="not_applicable",
            role=role,
            raw_order=order,
        )
        for order, (kind, value, scope, role) in enumerate(stated)
    )
    return ProviderCandidate(
        identity,
        work,
        claims,
        evidence,
        tuple(
            ProviderIdentityBinding(
                claim.reference, f"author-{index}", ClaimScope.WORK, "author", index
            )
            for index, claim in enumerate(claims[1 : len(authors) + 1])
        )
        if bound
        else (),
    )


# -- an abridged recording asserted as one -----------------------------------

_ABRIDGED = f"{_TITLE} (Abridged)"


def test_an_abridged_recording_admits_the_product_titled_as_it_is() -> None:
    narrated = (ClaimKind.CONTRIBUTOR, "Nell Reader", ClaimScope.WORK, "narrator")
    authors = (_AUTHOR, "Bea Example")
    product = _candidate(narrated, title=_ABRIDGED, authors=authors)

    assert provider_candidate_exact_work_identity_admission(
        product, _ABRIDGED, authors[::-1], audiobook=True
    ).admitted
    # Only the asserted recording's own marker admits it, and never an ebook.
    assert not provider_candidate_exact_work_identity_admission(
        product, _TITLE, authors, audiobook=True
    ).admitted
    assert not provider_candidate_exact_work_identity_admission(
        product, _ABRIDGED, authors
    ).admitted


@pytest.mark.parametrize("role", ("abridger", "adapter", "translator"))
def test_an_abridged_recording_refuses_a_product_crediting_another_text(
    role: str,
) -> None:
    product = _candidate(
        (ClaimKind.CONTRIBUTOR, "Tess Other", ClaimScope.WORK, role), title=_ABRIDGED
    )

    assert not provider_candidate_exact_work_identity_admission(
        product, _ABRIDGED, (_AUTHOR,), audiobook=True
    ).admitted


# -- an edition titled as the file, under a work titled otherwise --------------

_WORK_TITLE = "Viaje Imaginario"
_EDITION_TITLE: _Row = (ClaimKind.TITLE, _TITLE, ClaimScope.EDITION, None)
_AUTHOR_IDENTITY = ProviderEvidence(
    ProviderEvidenceKind.CONTRIBUTOR_IDENTITY,
    "author-0",
    ClaimScope.WORK,
    role="author",
)
_RELATION = ProviderEvidence(
    ProviderEvidenceKind.EDITION_WORK_RELATION, _WORK, ClaimScope.EDITION
)


def _edition(
    *rows: _Row,
    title: str = _WORK_TITLE,
    evidence: tuple[ProviderEvidence, ...] = (_RELATION, _AUTHOR_IDENTITY),
) -> ProviderCandidate:
    return _candidate(*rows, title=title, evidence=evidence, bound=True)


def _asserted(candidate: ProviderCandidate) -> bool:
    lineage = WorkDispatchLineage.from_query(
        work_query_ladder(_TITLE, (_AUTHOR,), audiobook=True)[0]
    )
    return provider_candidate_work_identity_admission(
        candidate, _TITLE, (_AUTHOR,), lineage, audiobook=True
    ).admitted


@pytest.mark.parametrize(
    ("candidate", "admitted"),
    (
        (_edition(_EDITION_TITLE), True),
        (
            _edition(
                _EDITION_TITLE,
                (ClaimKind.CREATOR, _AUTHOR, ClaimScope.EDITION, "author"),
            ),
            True,
        ),
        # The edition credits someone the work does not.
        (
            _edition(
                _EDITION_TITLE,
                (ClaimKind.CREATOR, "Zed Other", ClaimScope.EDITION, "author"),
            ),
            False,
        ),
        # Two edition titles name no one edition.
        (
            _edition(
                _EDITION_TITLE,
                (ClaimKind.TITLE, "Other Journey", ClaimScope.EDITION, None),
            ),
            False,
        ),
        # Nothing links the edition to its work.
        (_edition(_EDITION_TITLE, evidence=(_AUTHOR_IDENTITY,)), False),
        # The work's own title still admits beside another edition title.
        (
            _edition(
                (ClaimKind.TITLE, "Other Journey", ClaimScope.EDITION, None),
                title=_TITLE,
            ),
            True,
        ),
        (
            _edition((ClaimKind.TITLE, "Other Journey", ClaimScope.EDITION, None)),
            False,
        ),
    ),
    ids=(
        "linked",
        "same_creator",
        "other_creator",
        "two_titles",
        "unlinked",
        "work_title",
        "neither_title",
    ),
)
def test_an_audiobook_reads_an_edition_title_only_through_its_work_link(
    candidate: ProviderCandidate, admitted: bool
) -> None:
    assert admitted is _asserted(candidate)


# -- a series the product states ----------------------------------------------


@pytest.mark.parametrize(
    ("subtitle", "admitted"),
    (
        (None, True),
        ("Example Saga, Book 2", True),
        ("Into the Fold", False),
    ),
    ids=("no_subtitle", "series_subtitle", "other_subtitle"),
)
def test_a_series_suffix_is_dropped_unless_a_subtitle_says_otherwise(
    subtitle: str | None, admitted: bool
) -> None:
    lineage = WorkDispatchLineage.from_query(work_query_ladder(_TITLE, (_AUTHOR,))[0])
    subtitles: tuple[_Row, ...] = (
        ()
        if subtitle is None
        else ((ClaimKind.SUBTITLE, subtitle, ClaimScope.WORK, None),)
    )
    product = _candidate(
        *subtitles,
        (ClaimKind.SERIES, "Example Saga", ClaimScope.WORK, None),
        (ClaimKind.SERIES_SEQUENCE, "2", ClaimScope.WORK, None),
        title=f"{_TITLE}: Example Saga, Book 2",
    )

    assert (
        admitted
        is provider_candidate_work_identity_admission(
            product, _TITLE, (_AUTHOR,), lineage
        ).admitted
    )


@pytest.mark.parametrize(
    ("sequence", "admitted"), (("2", True), ("3", False)), ids=("same", "other")
)
def test_an_ebook_naming_its_volume_refuses_the_series_other_volumes(
    sequence: str, admitted: bool
) -> None:
    title = f"{_TITLE} (Example Saga, #2)"
    (lineage,) = (
        WorkDispatchLineage.from_query(query)
        for query in work_query_ladder(title, (_AUTHOR,))
        if query.transformations
        == (WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,)
    )
    product = _candidate(
        (ClaimKind.SERIES, "Example Saga", ClaimScope.WORK, None),
        (ClaimKind.SERIES_SEQUENCE, sequence, ClaimScope.WORK, None),
    )

    assert (
        admitted
        is provider_candidate_work_identity_admission(
            product, title, (_AUTHOR,), lineage
        ).admitted
    )


# -- a set of works ------------------------------------------------------------


def _works(prefix: str, *titles: str) -> tuple[ProviderCandidate, ...]:
    return tuple(
        _candidate(
            title=title,
            identity=f"{prefix}-{index:010d}",
            work=f"{prefix}-{index:010d}",
        )
        for index, title in enumerate(titles, 1)
    )


def _audiobook_set(
    works: tuple[ProviderCandidate, ...],
) -> ProviderWorkIdentitySetAdmission:
    return provider_candidate_set_exact_work_identity_admission(
        works, _TITLE, (_AUTHOR,), audiobook=True
    )


def test_an_audiobook_keeps_duplicate_works_from_hardcover_alone() -> None:
    refused = ProviderWorkIdentitySetAdmission(False)
    duplicates = _works("hardcover-work", _TITLE, _TITLE)

    assert duplicates == _audiobook_set(duplicates).candidates
    # One work that is not this one refuses them all.
    assert refused == _audiobook_set(
        _works("hardcover-work", _TITLE, "Distant Harbour")
    )
    # Two works of any other provider name no one work.
    assert refused == _audiobook_set(_works("other-work", _TITLE, _TITLE))
