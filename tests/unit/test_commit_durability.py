"""Each database that holds the owner's work writes a commit through a power cut.

A commit removes the rollback journal. Only ``synchronous=EXTRA`` also writes
the folder the journal was in before the commit returns, so a power cut cannot
bring the journal back and undo the commit (#2587).
"""

import sqlite3
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)

_EXTRA = (3,)


def _writes_the_folder(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "PRAGMA synchronous"
    ).fetchone() == _EXTRA and connection.execute("PRAGMA journal_mode").fetchone() == (
        "delete",
    )


def test_the_application_database_writes_the_folder_at_each_commit(
    tmp_path: Path,
) -> None:
    path = tmp_path / "application.sqlite3"
    for _opening in ("created", "opened again"):
        repository = open_repository(path)
        try:
            assert _writes_the_folder(repository._connection)  # noqa: SLF001
        finally:
            repository.close()


def test_the_session_database_writes_the_folder_at_each_commit(
    tmp_path: Path,
) -> None:
    for _opening in ("created", "opened again"):
        store = SQLiteReviewSessionRepository.open(tmp_path / "sessions.sqlite")
        try:
            assert _writes_the_folder(store._connection)  # noqa: SLF001
        finally:
            store.close()


def test_the_recovery_database_writes_the_folder_at_each_commit(
    tmp_path: Path,
) -> None:
    for _opening in ("created", "opened again"):
        store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
        try:
            assert _writes_the_folder(store._connection)  # noqa: SLF001
        finally:
            store.close()
