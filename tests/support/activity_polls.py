"""Poll Activity's facts as the service does, and read pages against them."""

from __future__ import annotations

import time
from functools import partial

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import (
    activity_facts,
    field_effect_activity,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    ReviewWebConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from tests.support.activity_fact_witness import _outcome


def _bound(monkeypatch: pytest.MonkeyPatch, candidates: int) -> None:
    # raising=False: the same test must fail, not error, before the bound exists.
    monkeypatch.setattr(
        activity_facts, "_PROJECT_CANDIDATES", candidates, raising=False
    )


def _page(repository: SQLiteMetadataReportRepository) -> object:
    return _outcome(
        lambda: repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )
    )


def _readiness(repository: SQLiteMetadataReportRepository) -> object:
    return _outcome(
        lambda: repository.field_effect_permission_readiness_snapshot(
            lambda ready: {
                "backup_ready": ready,
                "summary": repository.field_effect_activity_summary(),
            }
        )
    )


def _configuration() -> ApplicationConfiguration:
    return ApplicationConfiguration(
        (TargetConnectionConfiguration("primary", "http://127.0.0.1:1", None),),
        (LibraryConfiguration("books", "primary", "Books", "ebook", None, ()),),
        (),
        (),
        review=ReviewWebConfiguration("http://127.0.0.1:1", "/synthetic/owner.hash"),
    )


def _poll(monkeypatch: pytest.MonkeyPatch) -> None:
    # raising=False: the regression below must fail, not error, before #1231.
    monkeypatch.setattr(
        field_effect_activity, "_ACTIVITY_PROJECTOR_POLL_SECONDS", 0.01, raising=False
    )


def _settled(repository: SQLiteMetadataReportRepository, timeout: float = 30) -> bool:
    """Wait until the store holds this revision complete, or the reader fell back."""
    activity = repository._field_effect_activity
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with activity._activity_page_cache_lock:
            store = activity._activity_facts
            if store is None:
                return True
            head = store.status(activity._activity_fact_borrower)
            stamp = activity._activity_fact_stamp
            if (
                head is not None
                and head.checked
                and not head.pending
                and stamp is not None
                and stamp[2] == head.version
                and stamp[0] == activity._activity_projection_revision()
            ):
                return True
        time.sleep(0.005)
    return False


def _early_pages(repository: SQLiteMetadataReportRepository) -> list[object]:
    """Application pages of a ledger recorded at the start of time."""
    application = ContinuousGuardedApplication(
        repository,
        {},
        {},
        PersistedFieldEffectAuthority(repository),
        (("primary", "ebooks"),),
        lambda: 2000,
        lambda *_: None,
        activity_only=True,
    )
    pages = []
    for search, event_type in ((None, "all"), (None, "metadata"), ("title", "all")):
        pages.append(
            _outcome(
                partial(
                    application.activity,
                    search=search,
                    event_type=event_type,
                    range_days=90,
                    page=1,
                    page_size=100,
                )
            )
        )
    return pages
