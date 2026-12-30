"""Books whose two sources state a title and a series, and the store that
publishes them with every field on Ask me."""

from __future__ import annotations

from pathlib import Path

from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
)
from tests.support.automatic_title import activate_policy, title_profile
from tests.support.owner_values import OwnerStore
from tests.support.proposal_evidence import _claim
from tests.support.provider_recovery_rail import (
    _automatic_series_report,
    _series_provider,
)

ASKED = title_profile("Ask", "ask")


def title_group_book(
    *,
    titles: tuple[str, str] = ("Plain Work", "Other Work"),
    series: tuple[str, str] | None = ("Tawny Order", "Elder Realm"),
    held: str = "Current title",
) -> MetadataReport:
    """One book held as `held` whose two sources each state a title and, where
    `series` is given, a series."""
    names = ("hardcover", "open_library")
    return _automatic_series_report(
        *(
            _series_provider(
                name,
                f"{name}-1",
                name,
                ()
                if membership is None
                else (
                    _claim(
                        name,
                        f"{name}-1",
                        ClaimKind.SERIES,
                        membership,
                        scope=ClaimScope.WORK,
                        order=0,
                    ),
                    _claim(
                        name,
                        f"{name}-1",
                        ClaimKind.SERIES_SEQUENCE,
                        "3",
                        scope=ClaimScope.WORK,
                        order=1,
                    ),
                ),
                current_title=title,
            )
            for name, title, membership in zip(
                names, titles, series or (None, None), strict=True
            )
        ),
        current_title=held,
    )


def asking_store(tmp_path: Path) -> OwnerStore:
    store = OwnerStore(tmp_path, None)
    store.repository.enter_shadow_preview(1, ())
    activate_policy(store, ASKED, MetadataPolicyProfile.builtin(), "ebooks")
    return store


def checked_answers(store: OwnerStore) -> dict[str, str]:
    """What the check did with each field's answer on the current case."""
    return dict(
        store.repository._connection.execute(
            "SELECT record.destination,outcome.outcome FROM carry_outcomes outcome "
            "JOIN human_decisions record ON record.decision_id=outcome.answer_id "
            "WHERE outcome.review_case_id=? ORDER BY outcome.episode",
            (store.case.review_case_id,),
        ).fetchall()
    )
