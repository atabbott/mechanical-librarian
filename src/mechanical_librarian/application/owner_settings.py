"""Serialized owner-settings application boundary."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    MatchingCheck,
    OwnerSettingsDocument,
    OwnerSettingsError,
    SecretPresence,
    SecretWrite,
    SettingsView,
    file_field_metadata,
    provider_capabilities,
    secret_presence,
)


class OwnerSettingsRepository(Protocol):
    def read(self) -> SettingsView: ...

    def read_document(self) -> OwnerSettingsDocument:
        """``read().document`` without the view's Book matching counts (#2116)."""
        ...

    def write(
        self,
        document: OwnerSettingsDocument,
        expected_revision: int,
        secrets: tuple[SecretWrite, ...],
        live_update: AbstractContextManager[None] | None = None,
        *,
        accepted_at: int = 0,
    ) -> SettingsView: ...


class OwnerSettingsOperations:
    def __init__(self, repository: OwnerSettingsRepository) -> None:
        self._repository = repository

    @property
    def stored(self) -> bool:
        """Whether the application store holds the settings in use, not a file."""
        return not isinstance(self._repository, FileOwnerSettingsRepository)

    def read(self) -> SettingsView:
        return self._repository.read()

    def read_document(self) -> OwnerSettingsDocument:
        return self._repository.read_document()

    def write(
        self,
        document: OwnerSettingsDocument,
        expected_revision: int,
        secrets: tuple[SecretWrite, ...],
        live_update: AbstractContextManager[None] | None = None,
        *,
        accepted_at: int = 0,
    ) -> SettingsView:
        return self._repository.write(
            document,
            expected_revision,
            secrets,
            live_update,
            accepted_at=accepted_at,
        )


class FileOwnerSettingsRepository:
    """File authority is observable but never writable through this boundary."""

    def __init__(
        self,
        document: OwnerSettingsDocument,
        secrets: tuple[SecretPresence, ...] = (),
        matching_check: Callable[[str, tuple[tuple[str, str], ...]], MatchingCheck]
        | None = None,
    ) -> None:
        self._document = document
        self._secrets = secrets
        self._matching_check = matching_check

    @classmethod
    def of(
        cls,
        projection: SettingsView,
        matching_check: Callable[[str, tuple[tuple[str, str], ...]], MatchingCheck]
        | None = None,
    ) -> FileOwnerSettingsRepository:
        """The repository serving ``file_settings_projection``'s view."""
        return cls(projection.document, projection.secrets, matching_check)

    def read(self) -> SettingsView:
        # The file's Book matching level is checked at startup, so Policy reads
        # how far that check has come in file mode too (#1355, amendment 5).
        return SettingsView(
            document=self._document,
            fields=file_field_metadata(self._document),
            secrets=self._secrets,
            provider_capabilities=provider_capabilities(self._document),
            authority="file",
            managed_path="/data/config.json",
            matching_check=None
            if self._matching_check is None
            # Only configured libraries' works are checked (#2647).
            else self._matching_check(
                self._document.matching.work_identity,
                tuple(
                    (library.connection, library.name)
                    for library in self._document.libraries
                ),
            ),
        )

    def read_document(self) -> OwnerSettingsDocument:
        return self._document

    def write(
        self,
        document: OwnerSettingsDocument,
        expected_revision: int,
        secrets: tuple[SecretWrite, ...],
        live_update: AbstractContextManager[None] | None = None,
        *,
        accepted_at: int = 0,
    ) -> SettingsView:
        raise OwnerSettingsError("settings locked")


def file_settings_projection(
    configuration: ApplicationConfiguration,
    credentials: dict[str, str] | None = None,
) -> SettingsView:
    if configuration.review is None:
        raise OwnerSettingsError("owner settings are unavailable")
    review = configuration.review
    document = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [
                {
                    "name": value.name,
                    "endpoint": value.endpoint,
                    "browser_address": value.browser_address,
                }
                for value in configuration.connections
            ],
            "providers": [
                {
                    key: item
                    for key, item in {
                        "name": value.name,
                        "adapter": value.adapter,
                        "enabled": value.enabled,
                        "cover_enabled": value.cover_enabled,
                        "contact_email": value.contact_email,
                        # Stated only where the file states one; every other
                        # entry takes the settings contract's default order.
                        "marketplaces": list(value.marketplaces) or None,
                    }.items()
                    if item is not None
                }
                for value in configuration.providers
            ],
            "libraries": [
                {
                    "name": value.name,
                    "connection": value.connection,
                    "library_id": value.library_id,
                    "media_kind": value.media_kind,
                    "provider_connections": list(value.provider_connections),
                    "mount": value.mount,
                    "policy_override": value.policy_override,
                    "languages": list(value.languages),
                }
                for value in configuration.libraries
            ],
            "limits": {
                "target_response_bytes": configuration.limits.target_response_bytes,
                "provider_response_bytes": configuration.limits.provider_response_bytes,
                "source_archive_bytes": configuration.limits.source_archive_bytes,
                "audio_source_bytes": configuration.limits.audio_source_bytes,
                "timeout_seconds": configuration.limits.timeout_seconds,
            },
            "provider_recovery_generation": configuration.provider_recovery_generation,
            "server": {
                "session_lifetime_seconds": review.session_lifetime_seconds,
                "library_polling_interval_seconds": review.library_polling_interval_seconds,
                "graceful_shutdown_seconds": review.graceful_shutdown_seconds,
                "diagnostic_timings_enabled": review.diagnostic_timings_enabled,
            },
            "description_advice": {
                "remove_marketing": review.description_remove_marketing,
                "remove_sales_boasts": review.description_remove_sales_boasts,
                "remove_praise": review.description_remove_praise,
                "automatic_application": review.description_automatic_application,
            },
            "cover_preferences": {
                "avoid_promotional_text": review.cover_avoid_promotional_text,
                "avoid_tie_in_branding": review.cover_avoid_tie_in_branding,
                "prefer_minimal_composition": review.cover_prefer_minimal_composition,
                "current_protection": review.cover_current_protection,
                "prefer_edition": review.cover_prefer_edition,
                "taste_switching": review.cover_taste_switching,
            },
            "matching": {"work_identity": review.work_identity.value},
        }
    )
    return SettingsView(
        document=document,
        fields=file_field_metadata(document),
        secrets=tuple(
            secret_presence(
                name,
                None
                if credentials is None
                else credentials.get(
                    name.replace("connection.", "target:")
                    .replace("provider.", "provider:")
                    .removesuffix(".key")
                ),
            )
            for name in sorted(document.secret_fields())
        ),
        provider_capabilities=provider_capabilities(document),
        authority="file",
        managed_path="/data/config.json",
    )


__all__ = [
    "FileOwnerSettingsRepository",
    "OwnerSettingsOperations",
    "OwnerSettingsRepository",
    "file_settings_projection",
]
