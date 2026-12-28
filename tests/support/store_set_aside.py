"""Stores of each schema for the start's set-aside (#2202, #2244, ADR-0108).

Shared by the set-aside, catalogue and container-start tests: each builder
makes a catalogue, provider-recovery, session, provider-response,
reviewer-answer, cover-download or mount-census database of this build's schema, an
earlier one or a later one, by the real opener or by the old producers the
opener tests use. A cache's earlier schema lacks one member of a vocabulary
its CHECK admits; its later one has one more index.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path

from mechanical_librarian.adapters.persistence import catalogue as catalogue_module
from mechanical_librarian.adapters.persistence import (
    cover_downloads,
    mount_census,
    provider_responses,
    reviewer_answers,
)
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)

# In the order the start checks them.
PATHS = {
    "catalogue": "catalogue.sqlite3",
    "provider_recovery": "private/provider-recovery.sqlite",
    "review_sessions": "private/review-sessions.sqlite",
    "provider_responses": "private/provider-responses.sqlite",
    "reviewer_answers": "private/reviewer-answers.sqlite",
    "cover_downloads": "private/cover-downloads.sqlite",
    "mount_census": "private/mount-census.sqlite",
}
# The stores checked on a private copy when a journal sits beside them; a
# cache with one is left for its opener.
COPIED = ("catalogue", "provider_recovery", "review_sessions")


def _catalogue_exact(path: Path) -> None:
    open_catalogue(path, create=True).close()


def _catalogue_with(version: str, columns: str, extra: str) -> Callable[[Path], None]:
    def build(path: Path) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                "".join(
                    sql.replace(catalogue_module.CATALOGUE_SCHEMA, version).replace(
                        columns, ""
                    )
                    for sql in catalogue_module._SQL
                )
                + extra
            )
            connection.execute("INSERT INTO catalogue_schema VALUES(?)", (version,))
            connection.commit()
        finally:
            connection.close()

    return build


# The catalogue-v4 shape of test_catalogue.py, and a later build's with one
# more table.
_catalogue_earlier = _catalogue_with(
    "catalogue-v4",
    " size INTEGER CHECK(size IS NULL OR size >= 0),"
    " added_at INTEGER CHECK(added_at IS NULL OR added_at >= 0),",
    "",
)
_catalogue_later = _catalogue_with(
    "catalogue-v9", "", "CREATE TABLE catalogue_future(value TEXT);"
)


def _recovery_exact(path: Path) -> None:
    SQLiteProviderRecoveryStore.open(path).close()


def _recovery_earlier(path: Path) -> None:
    """The actual predecessor capsule of test_provider_recovery.py."""
    capsule = json.loads(
        Path("tests/fixtures/provider-recovery-predecessor-25e2a3b6.json").read_text()
    )
    assert (
        hashlib.sha256(
            json.dumps(
                capsule["create"], ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
        == "d4dcb7582865390d7f2fc2af770aaef2f7cd2f0d2760ed4d95e9baca05e4439c"
    )
    with sqlite3.connect(path) as connection:
        for statement in capsule["create"]:
            connection.execute(statement)
    connection.close()


def _recovery_later(path: Path) -> None:
    """A later build that reorders the claim index."""
    _recovery_exact(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("DROP INDEX provider_recovery_jobs_claim_order")
    connection.execute(
        "CREATE INDEX provider_recovery_jobs_claim_order "
        "ON provider_recovery_jobs(connection,adapter,generation,state)"
    )
    connection.close()


def _sessions_exact(path: Path) -> None:
    SQLiteReviewSessionRepository.open(path).close()


def _sessions_earlier(path: Path) -> None:
    """The unkeyed throttle table of test_review_session_persistence.py."""
    _sessions_exact(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("DROP TABLE review_login_failures")
    connection.execute(
        "CREATE TABLE review_login_failures ("
        "failure_id TEXT PRIMARY KEY NOT NULL CHECK(length(failure_id)=64 AND failure_id NOT GLOB '*[^0-9a-f]*'), "
        "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0))"
    )
    connection.execute(
        "INSERT INTO review_login_failures VALUES(?,?)", ("a" * 64, 1_000)
    )
    connection.close()


def _sessions_later(path: Path) -> None:
    _sessions_exact(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE review_devices(value TEXT)")
    connection.close()


def _census(path: Path) -> mount_census.SQLiteMountCensusStore:
    store = mount_census.open_mount_census(path, create=True)
    assert store is not None
    return store


# Each cache's opener, and the statements it creates it with.
_CACHES = {
    "provider_responses": (
        provider_responses.SQLiteProviderResponseStore.open,
        (provider_responses._TABLE_SQL, provider_responses._INDEX_SQL),
        "'audiosilo',",
        "CREATE INDEX later_build ON provider_responses(adapter)",
    ),
    "reviewer_answers": (
        reviewer_answers.SQLiteReviewerAnswerStore.open,
        (reviewer_answers._TABLE_SQL, reviewer_answers._INDEX_SQL),
        ",'cover_taste_judge'",
        "CREATE INDEX later_build ON reviewer_answers(task)",
    ),
    "cover_downloads": (
        cover_downloads.SQLiteCoverDownloadStore.open,
        (
            cover_downloads._CONTENTS_SQL,
            cover_downloads._CONTENTS_INDEX_SQL,
            cover_downloads._DOWNLOADS_SQL,
            cover_downloads._AGE_INDEX_SQL,
            cover_downloads._CONTENT_INDEX_SQL,
        ),
        ",'image/webp'",
        "CREATE INDEX later_build ON cover_downloads(media_type)",
    ),
    "mount_census": (
        _census,
        mount_census._STATEMENTS,
        "'audiobooks_only',",
        "CREATE INDEX later_build ON census_gaps(reason)",
    ),
}


def _cache_builders(store: str) -> dict[str, Callable[[Path], None]]:
    open_store, statements, member, index = _CACHES[store]

    def exact(path: Path) -> None:
        open_store(path).close()

    def earlier(path: Path) -> None:
        assert sum(member in statement for statement in statements) == 1
        connection = sqlite3.connect(path, isolation_level=None)
        try:
            for statement in statements:
                connection.execute(statement.replace(member, ""))
        finally:
            connection.close()

    def later(path: Path) -> None:
        exact(path)
        connection = sqlite3.connect(path, isolation_level=None)
        try:
            connection.execute(index)
        finally:
            connection.close()

    return {"exact": exact, "earlier": earlier, "later": later}


BUILDERS: dict[str, dict[str, Callable[[Path], None]]] = {
    "catalogue": {
        "exact": _catalogue_exact,
        "earlier": _catalogue_earlier,
        "later": _catalogue_later,
    },
    "provider_recovery": {
        "exact": _recovery_exact,
        "earlier": _recovery_earlier,
        "later": _recovery_later,
    },
    "review_sessions": {
        "exact": _sessions_exact,
        "earlier": _sessions_earlier,
        "later": _sessions_later,
    },
    **{store: _cache_builders(store) for store in _CACHES},
}


def _hot(
    path: Path,
    statements: tuple[str, ...] = ("CREATE TABLE IF NOT EXISTS filler(value BLOB)",),
    padding: str = "INSERT INTO filler VALUES(randomblob(2000))",
) -> None:
    """Leave a hot rollback journal beside `path`, as a crash mid-write does:
    the file and journal are copied while a write is spilled but uncommitted.
    By default the write adds a table, so the file read without its journal
    is another schema than the file the journal restores."""
    work = path.with_name("work-" + path.name)
    shutil.copyfile(path, work)
    connection = sqlite3.connect(work, isolation_level=None)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA cache_size=1")
    connection.execute("BEGIN IMMEDIATE")
    for statement in statements:
        connection.execute(statement)
    for _ in range(200):
        connection.execute(padding)
    shutil.copyfile(work, path)
    shutil.copyfile(f"{work}-journal", f"{path}-journal")
    connection.execute("ROLLBACK")
    connection.close()
    work.unlink()
    Path(f"{path}-journal").chmod(0o600)


def _damaged(path: Path) -> None:
    """Spoil the header of a table's root page: the schema still reads, but
    the file fails its integrity check."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    (page_size,) = connection.execute("PRAGMA page_size").fetchone()
    (root,) = connection.execute(
        "SELECT max(rootpage) FROM sqlite_master WHERE type='table'"
    ).fetchone()
    connection.close()
    with path.open("r+b") as file:
        file.seek((root - 1) * page_size)
        file.write(b"\xff" * 8)
