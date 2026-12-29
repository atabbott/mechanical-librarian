"""A signed-in app over a small genre store whose one unknown name is held
by one work and offered by two, for the genre list route tests (#1347)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from tests.support.genre_list_store import LIBRARY, genre_store
from tests.support.signed_in_app import NOW, _Live, _signed_in

SENTINEL = "Sentinelshelf Quillwood"


def _settings() -> OwnerSettingsOperations:
    return OwnerSettingsOperations(
        FileOwnerSettingsRepository(
            OwnerSettingsDocument.model_validate(
                {
                    "schema_version": OWNER_SETTINGS_SCHEMA,
                    "revision": 1,
                    "connections": [
                        {
                            "name": "primary",
                            "endpoint": "https://library.example.invalid",
                        }
                    ],
                    "libraries": [
                        {
                            "name": LIBRARY,
                            "connection": "primary",
                            "library_id": "lib-1",
                            "media_kind": "ebook",
                        }
                    ],
                }
            )
        )
    )


@contextmanager
def _live(
    tmp_path: Path, *, activity: bool = False, name: str = SENTINEL
) -> Iterator[_Live]:
    """With `activity`, Activity's ledger reads the same store; `name` is the
    unknown name."""
    repository, _ = genre_store(
        tmp_path / "store",
        (
            ((name, "Fantasy"), (name,)),
            ((name,), None),
        ),
        cross_thread=True,
    )
    try:
        composition: dict[str, Any] = {}
        if activity:
            composition["activity_projection"] = ContinuousGuardedApplication(
                repository,
                {},
                {},
                PersistedFieldEffectAuthority(repository),
                (("primary", LIBRARY),),
                lambda: NOW,
                lambda *_: None,
                activity_only=True,
            )
        with _signed_in(
            tmp_path, repository, settings=_settings(), **composition
        ) as live:
            yield live
    finally:
        repository.close()
