"""A start that waits on its reset, and the start the owner confirms."""

from __future__ import annotations

from pathlib import Path

from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.regenerate_derived import (
    ResetPending,
    upgrade_on_start,
)


def _store_mode() -> ApplicationConfiguration:
    """No configuration file: the command reads the store alone."""
    raise FileNotFoundError


def _confirmed_start(path: Path, finished_at: int) -> None:
    """A start that waits on its reset, and the start the owner's
    confirmation gives it, through one store as the container's does."""
    store = SQLiteRegenerationStore(path, lambda: finished_at)
    pending = upgrade_on_start(store, configuration=_store_mode, grace_seconds=0)
    assert type(pending) is ResetPending, pending
    assert (
        upgrade_on_start(
            store,
            configuration=_store_mode,
            grace_seconds=0,
            confirmation=pending.digest,
        )
        is None
    )
