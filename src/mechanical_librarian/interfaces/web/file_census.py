"""The files on each media mount beside those Audiobookshelf has added (#1344).

The one route takes a page number and no path. Its answer is the only place a
file's name leaves the census store.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Security
from fastapi.security import APIKeyCookie
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mechanical_librarian.application.file_census import (
    FILE_CENSUS_PAGE_SIZE,
    ReviewFileCensusSchemaVersion,
)
from mechanical_librarian.application.review_application import (
    ReviewApplication,
    ReviewApplicationError,
)
from mechanical_librarian.application.review_web import ReviewWebError

_Count = Annotated[int, Field(ge=0)]
_Key = Annotated[str, Field(max_length=32)]
_Path = Annotated[str, Field(max_length=4_096)]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _FileCensusMount(_Closed):
    """One mount's figures, or one library's with no mount. `files` and
    `added` are null until the mount is counted."""

    added: _Count | None
    checked_at: _Count | None
    files: _Count | None
    hidden_folders: _Count
    key: _Key
    libraries: list[Annotated[str, Field(max_length=512)]] = Field(max_length=256)
    links: _Count
    # Files that must be on the mount longer before their absence counts.
    recent: _Count
    service_path: _Path | None
    state: Literal[
        "waiting",
        "counting",
        "ready",
        "partial",
        "unavailable",
        "folder_mismatch",
        "no_mount",
    ]
    # Files under a work whose own list Audiobookshelf did not give.
    unknown: _Count
    unreadable_folders: _Count
    works: _Count


class _FileCensusFile(_Closed):
    """One file to check. A character that cannot be shown is U+FFFD."""

    # Empty for the mount's own folder.
    folder: _Path
    # The title of the work Audiobookshelf holds the file under.
    item_title: str | None = Field(max_length=512)
    key: _Key
    mount: _Key
    name: _Path
    reason: Literal[
        "several_in_item",
        "name_unreadable",
        "format_not_read",
        "audiobooks_only",
        "not_added",
    ]
    size: _Count | None


class _FileCensusResponse(_Closed):
    files: list[_FileCensusFile] = Field(max_length=FILE_CENSUS_PAGE_SIZE)
    # The files the pages hold: fewer than `total` past the store's limit.
    listed: _Count
    mounts: list[_FileCensusMount] = Field(max_length=256)
    page: int = Field(ge=1)
    schema_version: ReviewFileCensusSchemaVersion
    total: _Count


def register_routes(
    app: FastAPI,
    application: ReviewApplication,
    session_cookie: APIKeyCookie,
    require_session: Callable[..., str],
    error_response: type[BaseModel],
) -> None:
    @app.get(
        "/api/v1/library/file-census",
        response_model=_FileCensusResponse,
        responses={status: {"model": error_response} for status in (401, 422, 503)},
    )
    def library_file_census(
        page: int = Query(default=1, ge=1, le=1_000),
        ml_session: str | None = Security(session_cookie),
    ) -> _FileCensusResponse:
        """Read-only: the book files on disk Audiobookshelf has not added."""
        require_session(application, ml_session)
        try:
            return _FileCensusResponse.model_validate(application.file_census(page))
        except (ReviewWebError, ReviewApplicationError, ValidationError):
            # A validation error quotes the value, which can be a file's name.
            raise HTTPException(503, detail={"code": "unavailable"}) from None


__all__ = ["register_routes"]
