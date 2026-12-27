"""The cover title check reads the shared written-form comparison (#2250, rule 7)."""

import pytest

from mechanical_librarian.application.cover_policy import _title_differs
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    ProviderStatus,
    TargetFacts,
    default_target_fields,
)
from tests.support.cover_producers import _preview, _source


def _differs(current: str, record_title: str) -> bool:
    # Source 3 is a Hardcover exact-edition cover of edition-3 in work-3.
    source = _source(3, _preview(3))
    claim = ProviderClaim.create(
        provider="hardcover",
        candidate="edition-3",
        kind=ClaimKind.TITLE,
        value=record_title,
        state=FieldState.VALID,
        scope=ClaimScope.WORK,
        applicability="not_applicable",
    )
    report = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-1", default_target_fields(current)
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("no_local_evidence",),
        providers=(
            ProviderObservation(
                "hardcover",
                ProviderStatus.CANDIDATES,
                candidates=(ProviderCandidate("edition-3", "work-3", (claim,)),),
            ),
        ),
        cover_sources=(source,),
    )
    return _title_differs(report, [source], current)


@pytest.mark.parametrize(
    ("current", "record_title"),
    (
        ("Example Title (Saga Book 5)", "Example Title"),
        ("Example Title", "Example Title (Saga Book 5)"),
        ("Saga 05 - Example Title", "Example Title"),
        ("Example & Title", "EXAMPLE AND TITLE"),
        ("Example Caf\u00e9", "Example Cafe"),
    ),
)
def test_a_record_title_written_alike_names_the_same_work(current, record_title):
    assert not _differs(current, record_title)


@pytest.mark.parametrize(
    ("current", "record_title"),
    (
        ("Example Title", "Other Title"),
        ("Example Title (Saga Book 5)", "Other Title"),
        ("Example Title", "Example Title (Illustrated Edition)"),
        ("Example Title", "Example Title: A History of Examples"),
        ("Example Title (Unabridged)", "Example Title"),
        ("Example Title", "Example Title (Penguin Classics)"),
    ),
)
def test_a_genuinely_different_record_title_still_names_another_work(
    current, record_title
):
    assert _differs(current, record_title)
