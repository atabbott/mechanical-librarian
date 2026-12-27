"""A library whose books are matched again at another level."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    request_matching_check,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.review_application import (
    prepare_cover_consideration,
)
from mechanical_librarian.domain.cover_evidence import CoverArtifact
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.cover_producers import _preview, _source
from tests.support.prepared_library import Library as _Library
from tests.support.prepared_library import prepared as _prepared

_PAYLOAD = _preview(2)


_LISTED_PAYLOAD = _preview(7)


_PREVIEWS = {
    hashlib.sha256(payload).hexdigest(): payload
    for payload in (_PAYLOAD, _LISTED_PAYLOAD)
}


_LISTED_ARTIFACT = CoverArtifact.create(
    b"listed-7", _LISTED_PAYLOAD, "image/png", 400, 600
)


def _read_preview(artifact_id: str, _variant: str) -> bytes:
    return _LISTED_PAYLOAD if artifact_id == _LISTED_ARTIFACT.artifact_id else _PAYLOAD


class _Level:
    """The saved Book matching level, as the runtime generation carries it."""

    def __init__(self) -> None:
        self.value = WorkIdentityLevel.IDENTIFIER
        self.now: list[int] = [0]


def _service(
    repository: SQLiteMetadataReportRepository, level: WorkIdentityLevel, now: int
) -> CoverConsiderationService:
    service = CoverConsiderationService(
        repository,
        read_preview=_read_preview,
        read_preview_digest=lambda digest: _PREVIEWS.get(digest, _PAYLOAD),
        require_artifact=lambda _artifact: None,
        clock=lambda: now,
        work_identity_level=level,
        bind_policy=repository.bind_current_cover_authority,
    )
    # As composition does: the live authority names the configured level.
    service.update_policy(CoverPolicy())
    repository.bind_owner_cover_validation(service.require_owner_cover)
    return service


def _cover_stage(level: _Level) -> Any:
    """The projection's cover stage, as `ReviewPipelineStages.prepare_cover`."""

    def prepare(repository: object, action: Any) -> None:
        concrete = cast(SQLiteMetadataReportRepository, repository)

        def snapshot() -> tuple[str, str, bool] | None:
            return concrete.read_staged_cover_preparation(action)

        if action.review_case_id is None or snapshot() is None:
            return
        prepare_cover_consideration(
            None,
            _service(concrete, level.value, level.now[0]),
            action.review_case_id,
            serialized=lambda call: call(),
            snapshot=snapshot,
            finalize=cast(Any, concrete.atomic_cover_preparation),
        )

    return prepare


@pytest.fixture
def level() -> _Level:
    return _Level()


@pytest.fixture
def library(tmp_path: Path, level: _Level) -> Iterator[_Library]:
    with _prepared(
        tmp_path,
        automatic=False,
        covers=(_source(2, _PAYLOAD, embedded=True),),
        before_projection=_cover_stage(level),
    ) as value:
        level.now = value.now
        yield value


def _save(library: _Library, level: str, *, at: int) -> None:
    connection = library.root._connection
    connection.execute("BEGIN IMMEDIATE")
    request_matching_check(connection, level, updated_at=at)
    connection.execute("COMMIT")


def _work(library: _Library) -> tuple[str, str]:
    return library.root._connection.execute(
        "SELECT stage,state FROM review_preparation_work WHERE item_id='item-1'"
    ).fetchone()
