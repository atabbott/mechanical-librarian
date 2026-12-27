"""A signed-in client over a catalogue that identifiers are imported into."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.owner_search import OwnerSearchService
from tests.support.book_search_doubles import (
    CONNECTION,
    LIBRARY,
    _Configuration,
    _Preparation,
)
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

ORIGIN = "https://review.test"


NOW = 1_000


FINGERPRINT = "f" * 64


PREVIEWS = f"/api/v1/libraries/{CONNECTION}/{LIBRARY}/identifier-previews"


ISBN13 = "9780306406157"


SENTINELS = ("sentinel-missing-item", "Sentinel Shelf/Sentinel Missing", "B0SENTINEL")


def _entry(index: int, *, audio: bool = False) -> CatalogueEntry:
    return CatalogueEntry(
        CONNECTION,
        LIBRARY,
        "library-1",
        f"item-{index}",
        1,
        f"Title {index}",
        (f"Author {index}",),
        not audio,
        audio,
        "singular-supported",
        f"{index + 1:064x}",
        "book.m4b" if audio else "book.epub",
        "m4b" if audio else "epub",
        "media",
        item_path=f"Shelf/Book {index}",
    )


ENTRIES = (_entry(1), _entry(2), _entry(3, audio=True))


FILE = (
    "path\tidentifier\n"
    f"Shelf/Book 1\t{ISBN13}\n"
    "/library/Shelf/Book 2\t978-0-8044-2957-3\n"
    "Shelf/Book 3\tb00test001\n"
    f"{SENTINELS[1]}\t{ISBN13}\n"
    f"Shelf/Book 1\t{SENTINELS[2]}\n"
).encode()


@dataclass
class _Live:
    client: TestClient
    headers: dict[str, str]
    repository: SQLiteMetadataReportRepository
    preparation: _Preparation
    published: list[tuple[str, str | None]]
    root: Path

    def preview(
        self,
        data: bytes = FILE,
        *,
        path: str = PREVIEWS,
        content_type: str = "text/plain; charset=utf-8",
        headers: dict[str, str] | None = None,
    ):
        return self.client.post(
            path,
            content=data,
            headers={**(headers or self.headers), "Content-Type": content_type},
        )

    def confirm(self, preview_id: str, key: str = "import-request-0001"):
        return self.client.post(
            f"/api/v1/identifier-previews/{preview_id}/import",
            headers={**self.headers, "Idempotency-Key": key},
        )

    def withdraw(self, import_id: str, key: str = "withdraw-request-0001"):
        return self.client.post(
            f"/api/v1/identifier-imports/{import_id}/withdraw",
            headers={**self.headers, "Idempotency-Key": key},
        )

    def links(self) -> list[tuple[str, str, str | None]]:
        return self.repository._connection.execute(
            "SELECT item_id,action,import_id FROM owner_links ORDER BY rowid"
        ).fetchall()

    def activity(self, search: str | None = None) -> list[dict[str, Any]]:
        query = "/api/v1/activity?event_type=all&range_days=90"
        if search is not None:
            query += f"&q={search}"
        answer = self.client.get(query)
        assert answer.status_code == 200, answer.text
        # The app's seeded policy has its own row; only link rows are read.
        return [
            event
            for event in answer.json()["events"]
            if event["field_label"] in {"Links", "Book link"}
        ]

    def republish(self, entries: tuple[CatalogueEntry, ...]) -> None:
        catalogue = open_catalogue(self.root / "catalogue.sqlite")
        catalogue.acquire_refresh()
        catalogue.publish(FINGERPRINT, entries)
        catalogue.close()


def _login(client: TestClient) -> dict[str, str]:
    answer = client.post(
        "/api/v1/session/login",
        json={"password": "correct horse"},
        headers={"Origin": ORIGIN},
    )
    assert answer.status_code == 200, answer.text
    return {
        "Origin": ORIGIN,
        "X-CSRF-Token": answer.json()["csrf_token"],
        "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
    }


@contextmanager
def identifier_web(tmp_path: Path) -> Iterator[_Live]:
    """A signed-in client over the real store with a three-work catalogue."""
    catalogue = open_catalogue(tmp_path / "catalogue.sqlite", create=True)
    catalogue.acquire_refresh()
    catalogue.publish(FINGERPRINT, ENTRIES)
    catalogue.close()
    repository = open_repository(tmp_path / "state.sqlite3", cross_thread=True)
    repository.bind_library_catalogue(tmp_path / "catalogue.sqlite", FINGERPRINT)
    configuration = _Configuration()
    search = OwnerSearchService(
        configuration=cast(Any, configuration),
        works=repository,
        adapter=lambda provider, *, marketplaces: None,
        pacers={},
        throttling=lambda: {"entries": []},
        fetch_preview=lambda cover, deadline: b"",
        clock=lambda: 1_800_000_000.0,
        monotonic=lambda: 100.0,
    )
    preparation = _Preparation()
    password = tmp_path / "owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=ORIGIN,
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=lambda: NOW,
        review_preparation=cast(Any, preparation),
        owner_search=search,
        activity_projection=ContinuousGuardedApplication(
            repository,
            {},
            {},
            PersistedFieldEffectAuthority(repository),
            ((CONNECTION, LIBRARY),),
            lambda: NOW,
            lambda *_: None,
            activity_only=True,
        ),
    )
    published: list[tuple[str, str | None]] = []
    channel = app.state.review_application.updates
    publish = channel.publish

    def recorded(topic: str, subject: str | None = None) -> int | None:
        published.append((topic, subject))
        return publish(topic, subject)

    channel.publish = recorded
    with TestClient(app, base_url=ORIGIN) as client:
        yield _Live(
            client, _login(client), repository, preparation, published, tmp_path
        )
    repository.close()
