"""Doubles for a library whose books the owner searches for by hand."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import Any

from mechanical_librarian.application.configuration import (
    ConfigurationError,
    LibraryConfiguration,
    ProviderConnectionConfiguration,
)
from tests.support.review_web_doubles import FakePreparation

CONNECTION, LIBRARY, ITEM = "abs", "books", "item-1"


_PROVIDERS = (
    ProviderConnectionConfiguration(
        "ol", True, True, None, adapter="open_library", contact_email="o@example.org"
    ),
)


@dataclass
class _Configuration:
    library_id: str = "library-1"
    limits: Any = field(default_factory=lambda: SimpleNamespace(timeout_seconds=30))
    providers: tuple[ProviderConnectionConfiguration, ...] = _PROVIDERS

    def select(self, connection: str, library: str) -> tuple[Any, ...]:
        if (connection, library) != (CONNECTION, LIBRARY):
            raise ConfigurationError("requested connection or library is unavailable")
        selected = LibraryConfiguration(
            LIBRARY, CONNECTION, self.library_id, "book", None, ("ol",)
        )
        return None, selected, None, self.providers


class _Preparation(FakePreparation):
    """The supervisor double, serving this test's library."""

    libraries = ((CONNECTION, LIBRARY, "library-1"),)

    def __init__(self) -> None:
        super().__init__()
        self.refuse = False

    def begin_drain(self) -> None:
        return None

    def stop(self, deadline: float | None = None) -> None:
        return None

    def progress(self, connection: str, library: str):
        progress = super().progress("primary", "fiction")
        return replace(progress, connection=connection, library=library)

    def request(self, connection, library, *, trigger=None):
        self.requests.append((connection, library, trigger))
        if self.refuse:
            raise RuntimeError("scan refused")
        return self.progress(connection, library)
