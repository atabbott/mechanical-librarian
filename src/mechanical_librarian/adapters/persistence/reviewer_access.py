"""Exact-current SQLite authority for owner-managed reviewer access."""

from __future__ import annotations

import sqlite3
import time
from threading import RLock

from mechanical_librarian.adapters.persistence.description_advice import (
    request_description_preparation,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.regeneration_notice import (
    ReviewerRequestCounting,
)
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessRepositoryError,
)
from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    ReviewerAccessDocument,
    ReviewerEngine,
)
from mechanical_librarian.domain.validation import credential

# Each engine's one write-only key (ADR-0109 s5).
_SECRET_FIELDS: dict[ReviewerEngine, str] = {
    "anthropic": "anthropic.api_key",
    "openai": "openai.api_key",
    "openrouter": "openrouter.api_key",
}
_ENGINES_BY_FIELD = {field: engine for engine, field in _SECRET_FIELDS.items()}
_TASKS = (
    "cover_observation",
    "description_rewrite",
    "cover_taste_build",
    "cover_taste_judge",
)
ReviewerKeys = dict[ReviewerEngine, str]


class ReviewerAccessStoreError(ReviewerAccessRepositoryError):
    """Value-free reviewer-access persistence failure."""


class ReviewerAccessStore(ReviewerRequestCounting):
    """One current document plus one write-only key per engine, and the
    count of questions sent to the reviewer it selects."""

    def __init__(
        self, connection: sqlite3.Connection, lock: RLock | None = None
    ) -> None:
        super().__init__(connection, serialization_lock=lock)

    def read(self) -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]:
        """The document and which engines have a key, never a key itself."""

        def read() -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]:
            document, keys = self._snapshot()
            return document, frozenset(keys)

        return self._serialized(read)

    def snapshot(self) -> tuple[ReviewerAccessDocument, ReviewerKeys]:
        """Capture the document and every key in one SQLite read boundary."""

        return self._serialized(self._snapshot)

    def revision_is_current(self, revision: int) -> bool:
        def check() -> bool:
            try:
                return self._connection.execute(
                    "SELECT 1 FROM reviewer_access WHERE singleton=1 AND revision=?",
                    (revision,),
                ).fetchone() is not None or (
                    revision == 1
                    and self._connection.execute(
                        "SELECT 1 FROM reviewer_access"
                    ).fetchone()
                    is None
                )
            except sqlite3.Error as error:
                raise ReviewerAccessStoreError(
                    "reviewer access is unavailable"
                ) from error

        return self._serialized(check)

    def replace(
        self,
        document: ReviewerAccessDocument,
        expected_revision: int,
        secret: tuple[ReviewerEngine, str] | None = None,
        clear: ReviewerEngine | None = None,
    ) -> tuple[ReviewerAccessDocument, frozenset[ReviewerEngine]]:
        """Write the next document, at most one engine's key saved or
        cleared with it; a cleared engine runs no task afterwards."""
        if (
            type(expected_revision) is not int
            or document.revision != expected_revision + 1
            or (
                secret is not None
                and (
                    type(secret) is not tuple
                    or len(secret) != 2
                    or secret[0] not in _SECRET_FIELDS
                    or type(secret[1]) is not str
                    or not credential(secret[1])
                )
            )
            or (clear is not None and clear not in _SECRET_FIELDS)
            or (secret is not None and clear is not None)
            or (
                clear is not None
                and any(
                    getattr(getattr(document, task), "engine", None) == clear
                    for task in _TASKS
                )
            )
        ):
            raise ReviewerAccessStoreError("reviewer access is invalid")

        transaction = self._transaction("replace_reviewer_access")
        try:
            transaction.begin()
            current, _ = self._snapshot()
            if current.revision != expected_revision:
                raise ReviewerAccessStoreError("reviewer access is stale")
            cursor = self._connection.execute(
                "UPDATE reviewer_access SET revision=?,document=? WHERE singleton=1 AND revision=?",
                (
                    document.revision,
                    _canonical_json(document.model_dump()),
                    expected_revision,
                ),
            )
            if cursor.rowcount == 0:
                if (
                    expected_revision != 1
                    or self._connection.execute(
                        "SELECT 1 FROM reviewer_access WHERE singleton=1"
                    ).fetchone()
                    is not None
                ):
                    raise ReviewerAccessStoreError("reviewer access is stale")
                self._connection.execute(
                    "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,?,?)",
                    (document.revision, _canonical_json(document.model_dump())),
                )
            if clear is not None:
                self._connection.execute(
                    "DELETE FROM reviewer_access_secrets WHERE field_id=?",
                    (_SECRET_FIELDS[clear],),
                )
            elif secret is not None:
                self._connection.execute(
                    "INSERT INTO reviewer_access_secrets(field_id,value) VALUES(?,?) "
                    "ON CONFLICT(field_id) DO UPDATE SET value=excluded.value",
                    (_SECRET_FIELDS[secret[0]], secret[1]),
                )
            # A description selection, before or after, asks for preparation.
            if (
                current.description_rewrite is not None
                or document.description_rewrite is not None
            ):
                request_description_preparation(self._connection, int(time.time()))
            _, keys = self._snapshot()
            transaction.commit()
            return document, frozenset(keys)
        except ReviewerAccessStoreError:
            transaction.rollback()
            raise
        except sqlite3.Error as error:
            transaction.rollback()
            raise ReviewerAccessStoreError("reviewer access is unavailable") from error
        except BaseException as error:
            transaction.rollback()
            raise error from None

    def _snapshot(self) -> tuple[ReviewerAccessDocument, ReviewerKeys]:
        """Read the document and every key row from one SQLite statement."""
        try:
            rows = self._connection.execute(
                "SELECT r.revision,r.document,s.field_id,s.value,"
                "(SELECT COUNT(*) FROM reviewer_access) "
                "FROM (SELECT 1) AS anchor "
                "LEFT JOIN reviewer_access AS r ON r.singleton=1 "
                "LEFT JOIN reviewer_access_secrets AS s ON 1=1 "
                "ORDER BY s.field_id"
            ).fetchall()
            if not rows:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            revision, payload = rows[0][0], rows[0][1]
            reviewer_rows = rows[0][4]
            secret_rows = [(row[2], row[3]) for row in rows if row[2] is not None]
            if type(reviewer_rows) is not int or reviewer_rows not in {0, 1}:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            keys: ReviewerKeys = {}
            for field_id, key in secret_rows:
                engine = (
                    _ENGINES_BY_FIELD.get(field_id) if type(field_id) is str else None
                )
                if (
                    engine is None
                    or engine in keys
                    or type(key) is not str
                    or not credential(key)
                ):
                    raise ReviewerAccessStoreError("reviewer access is unavailable")
                keys[engine] = key
            if revision is None and payload is None:
                if reviewer_rows != 0 or keys:
                    raise ReviewerAccessStoreError("reviewer access is unavailable")
                return (
                    ReviewerAccessDocument(
                        schema_version=REVIEWER_ACCESS_SCHEMA, revision=1
                    ),
                    keys,
                )
            if type(revision) is not int or type(payload) is not str:
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            document = ReviewerAccessDocument.model_validate_json(payload)
            if (
                document.revision != revision
                or _canonical_json(document.model_dump()) != payload
            ):
                raise ReviewerAccessStoreError("reviewer access is unavailable")
            return document, keys
        except (sqlite3.Error, ValueError) as error:
            if isinstance(error, ReviewerAccessStoreError):
                raise
            raise ReviewerAccessStoreError("reviewer access is unavailable") from error


__all__ = ["ReviewerAccessStore", "ReviewerAccessStoreError", "ReviewerKeys"]
