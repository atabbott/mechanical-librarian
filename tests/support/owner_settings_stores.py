"""Owner settings saved in a store, as the app saves them (#1238, A9).

A store seeded with one settings document, its connection, provider and
owner secrets, shared by the settings, cold-start and settled-report tests.
Synthetic values only.
"""

from __future__ import annotations

from pathlib import Path

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.owner_settings import OwnerSettingsStore
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)


def owner_settings_document(revision: int = 1) -> OwnerSettingsDocument:
    return OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": revision,
            "connections": [
                {"name": "primary", "endpoint": "https://library.example.invalid"}
            ],
            "providers": [
                {"name": "books", "adapter": "google_books", "enabled": True},
                {
                    "name": "open",
                    "adapter": "open_library",
                    "enabled": True,
                    "contact_email": "owner@example.invalid",
                },
            ],
            "libraries": [
                {
                    "name": "ebooks",
                    "connection": "primary",
                    "library_id": "library-1",
                    "media_kind": "ebook",
                    "provider_connections": ["books", "open"],
                    "mount": "books",
                }
            ],
        }
    )


def settings_with_libraries(
    revision: int, names: tuple[str, ...]
) -> OwnerSettingsDocument:
    value = owner_settings_document(revision).model_dump()
    template = value["libraries"][0]
    value["libraries"] = [
        {**template, "name": name, "library_id": f"library-{index}"}
        for index, name in enumerate(names, 1)
    ]
    return OwnerSettingsDocument.model_validate(value)


def seed_full_store(
    path: Path, names: tuple[str, ...] = ("ebooks",)
) -> tuple[object, OwnerSettingsStore]:
    repository = open_repository(path, cross_thread=True)
    document = settings_with_libraries(1, names)
    repository._connection.execute(
        "INSERT INTO owner_settings VALUES(1,?,?)",
        (document.revision, _canonical_json(document.model_dump())),
    )
    repository._connection.executemany(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        (
            ("connection.primary.key", "target-secret-1234"),
            ("provider.books.key", "provider-secret-1234"),
            ("owner.password.verifier", "$argon2id$synthetic"),
        ),
    )
    repository._connection.commit()
    return repository, repository.owner_settings_store()
