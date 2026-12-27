"""Shared Audiobookshelf target snapshots.

Reads one synthetic item through the real reader so a target
projection assertion sees the same snapshot the adapter builds.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from mechanical_librarian.adapters.library_services.audiobookshelf_field_effect import (
    AudiobookshelfFieldEffectTarget,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_item import (
    AudiobookshelfItemReader,
)
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.application.metadata_report import (
    TargetSnapshot,
)
from mechanical_librarian.domain.cover_evidence import CoverArtifact
from mechanical_librarian.domain.field_effect import (
    EffectAuthority,
    EffectConsent,
    FieldEffectPlan,
    field_value_version,
)


def audiobook_snapshot(
    media: dict[str, object], root: dict[str, object] | None = None
) -> TargetSnapshot:
    """Read one audiobook item whose `media` (and root keys) the test states."""
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {"metadata": {"title": "Recorded title"}, **media},
        **(root or {}),
    }
    return AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda _request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=262_144,
    ).read("item-1")


def target_snapshot(metadata: dict[str, object]) -> TargetSnapshot:
    payload = {
        "id": "item-1",
        "libraryId": "library-id",
        "isInvalid": False,
        "isMissing": False,
        "mediaType": "book",
        "media": {
            "metadata": metadata,
            "ebookFile": {
                "ebookFormat": "epub",
                "ino": "inode-1",
                "metadata": {
                    "relPath": "book.epub",
                    "path": "/library/book.epub",
                    "size": 1,
                },
            },
        },
    }
    return AudiobookshelfItemReader(
        client_factory=lambda: httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    json=payload,
                )
            )
        ),
        endpoint="https://example.invalid",
        library_id="library-id",
        service_path="/library",
        maximum_bytes=65_536,
    ).read("item-1")


SYNTHETIC_COVER_PNG = b"\x89PNG\r\n\x1a\nsynthetic-cover"


class FieldEffectTargetCase:
    """The staged artifacts, mock transport and target a `setUp` carried."""

    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.artifacts = CoverArtifactStore(Path(self.directory.name) / "artifacts")
        artifact = CoverArtifact.create(
            SYNTHETIC_COVER_PNG, b"preview", "image/png", 1, 1
        )
        self.artifacts.stage(artifact, SYNTHETIC_COVER_PNG, b"preview")
        self.cover = artifact.artifact_id
        self.requests: list[httpx.Request] = []
        self.events: list[str] = []
        self.detail = {
            "id": "item-1",
            "libraryId": "library-1",
            "mediaType": "book",
            "updatedAt": 7,
            "media": {
                "metadata": {"title": "Before", "genres": ["old"]},
                "tags": ["old"],
            },
        }
        # Other works the service holds, by item id: read and written plainly.
        self.others: dict[str, dict[str, Any]] = {}
        self.cover_bytes: bytes | None = None
        self.write_status = 200
        self.paired_mode = "normal"
        self.fail_read_once = False
        # How the service stores a description it accepts; identity unless a
        # test supplies the form a real service was observed to keep (#1424).
        self.stored_description: Callable[[str], str] = lambda value: value

        def handle(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            self.events.append(request.method)
            other = next(
                (
                    detail
                    for item, detail in self.others.items()
                    if request.url.path
                    in (f"/api/items/{item}", f"/api/items/{item}/media")
                ),
                None,
            )
            if other is not None and request.method in {"GET", "PATCH"}:
                if request.method == "PATCH":
                    other["media"]["metadata"].update(
                        json.loads(request.content)["metadata"]
                    )
                    other["updatedAt"] += 1
                    return httpx.Response(200, json={"updated": True})
                return httpx.Response(
                    200, headers={"content-type": "application/json"}, json=other
                )
            if request.method == "GET" and request.url.path == "/api/items/item-1":
                if self.fail_read_once:
                    self.fail_read_once = False
                    raise httpx.ReadTimeout("synthetic readback unavailable")
                return httpx.Response(
                    200, headers={"content-type": "application/json"}, json=self.detail
                )
            if (
                request.method == "GET"
                and request.url.path == "/api/items/item-1/cover"
            ):
                if self.cover_bytes is None:
                    return httpx.Response(404)
                return httpx.Response(
                    200, headers={"content-type": "image/png"}, content=self.cover_bytes
                )
            if request.method == "PATCH":
                payload = json.loads(request.content)
                if "tags" in payload:
                    assert set(payload) == {"tags"}
                    self.detail["media"]["tags"] = payload["tags"]
                else:
                    assert set(payload) == {"metadata"}
                    metadata = payload["metadata"]
                    assert isinstance(metadata, dict)
                    assert len(metadata) == 1 or set(metadata) == {"title", "subtitle"}
                    if set(metadata) == {"title", "subtitle"}:
                        selected = (
                            {"title": metadata["title"]}
                            if self.paired_mode.startswith("partial")
                            else metadata
                        )
                        self.detail["media"]["metadata"].update(selected)
                        if self.paired_mode in {"timeout", "partial_timeout"}:
                            raise httpx.ReadTimeout("synthetic timeout after PATCH")
                        if self.paired_mode == "crash":
                            raise KeyboardInterrupt("synthetic crash after PATCH")
                        if self.paired_mode == "read_failure":
                            self.fail_read_once = True
                    else:
                        if "description" in metadata:
                            metadata = {
                                "description": self.stored_description(
                                    metadata["description"]
                                )
                            }
                        metadata = _service_stored(metadata)
                        if not metadata:
                            # A wrong empty form is ignored, answered 200
                            # without `updated` (#1523, probe D2).
                            return httpx.Response(self.write_status, json={})
                        self.detail["media"]["metadata"].update(metadata)
                self.detail["updatedAt"] = 8
                return httpx.Response(self.write_status, json={"updated": True})
            if request.method == "POST":
                assert b'name="cover"' in request.content
                assert b'filename="cover.png"' in request.content
                assert SYNTHETIC_COVER_PNG in request.content
                self.cover_bytes = SYNTHETIC_COVER_PNG
                self.detail["updatedAt"] = 9
                return httpx.Response(self.write_status, json={"success": True})
            return httpx.Response(500)

        self.target = AudiobookshelfFieldEffectTarget(
            client_factory=lambda: httpx.Client(
                transport=httpx.MockTransport(handle),
                headers={"Authorization": "Bearer test-key"},
            ),
            endpoint="https://abs.example.invalid",
            library_id="library-1",
            artifacts=self.artifacts,
        )

    def close(self) -> None:
        self.directory.cleanup()


_LIST_FIELDS = frozenset({"authors", "genres", "narrators", "series", "tags"})


def _service_stored(metadata: dict[str, object]) -> dict[str, object]:
    """What Audiobookshelf keeps of one metadata PATCH (#1523, probe D2).

    A list field takes only a list, so `[]` empties it and `null` or `""` is
    ignored; a scalar ignores a list and stores an empty string as `null`.
    """
    stored: dict[str, object] = {}
    for key, value in metadata.items():
        if (key in _LIST_FIELDS) != (type(value) is list):
            continue
        stored[key] = None if value == "" else value
    return stored


def synthetic_audio_file(
    name: str, extension: str = ".m4b", inode: str = "inode-1"
) -> dict[str, object]:
    return {
        "ino": inode,
        "metadata": {
            "filename": name.rsplit("/", 1)[-1],
            "relPath": name,
            "path": f"/library/{name}",
            "size": 1,
            "ext": extension,
        },
    }


def _plan(
    destination: str,
    pre_value: object,
    desired_value: object,
    target_version: str | None = None,
    envelope_identity: str = "a" * 64,
    desired_form: str | None = None,
    work_id: str = "item-1",
) -> FieldEffectPlan:
    authority = EffectAuthority(
        "human_decision_" + "a" * 64,
        "review_case_" + "b" * 64,
        "c" * 64,
        "fake_service",
        "human",
        "candidate",
        None,
        None,
    )
    consent = EffectConsent.create(
        connection="primary",
        library="books",
        destination=destination,
        envelope_identity=envelope_identity,
        granted_at=1,
    )
    return FieldEffectPlan.create(
        connection="primary",
        library="books",
        work_id=work_id,
        destination=destination,
        pre_value=pre_value,
        desired_value=desired_value,
        target_fingerprint="c" * 64,
        target_version=(
            target_version
            if target_version is not None
            else field_value_version(destination, pre_value)
        ),
        dependency_digests=("d" * 64,),
        authority=authority,
        consent=consent,
        capability_digest="e" * 64,
        created_at=1,
        desired_form=desired_form,
    )
