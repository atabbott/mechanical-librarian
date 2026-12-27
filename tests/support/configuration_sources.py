"""Synthetic configuration files for library sources and book matching."""

from __future__ import annotations

from pathlib import Path

from mechanical_librarian.application.configuration import CONFIG_SCHEMA

# `ConfigurationInput.model_validate` and `load_configuration_file` never open a
# declared secret; the secrets named below are absolute paths that do not exist,
# exactly as the temporary-directory paths they replace were.
_SYNTHETIC_ROOT = Path("/synthetic")


def _source(root: Path) -> dict[str, object]:
    return {
        "schema_version": CONFIG_SCHEMA,
        "provider_recovery_generation": 1,
        "connections": [
            {
                "name": "secondary",
                "adapter": "audiobookshelf",
                "endpoint": "https://secondary.invalid",
                "secret_file": str(root / "secondary.secret"),
            },
            {
                "name": "primary",
                "adapter": "audiobookshelf",
                "endpoint": "https://primary.invalid",
                "secret_file": str(root / "primary.secret"),
            },
        ],
        "libraries": [
            {
                "name": "books",
                "connection": "primary",
                "library_id": "library-a",
                "mount": "books",
                "provider_connections": ["second", "first"],
            },
            {
                "name": "other",
                "connection": "secondary",
                "library_id": "library-b",
                "mount": "other",
                "provider_connections": ["first"],
            },
        ],
        "mounts": [
            {
                "name": "other",
                "container_path": "/media/other",
                "service_path": "/other",
                "read_only": True,
            },
            {
                "name": "books",
                "container_path": "/media/books",
                "service_path": "/books",
                "read_only": True,
            },
        ],
        "providers": [
            {
                "name": "second",
                "adapter": "hardcover",
                "enabled": False,
                "cover_enabled": False,
                "secret_file": None,
            },
            {
                "name": "first",
                "adapter": "hardcover",
                "enabled": False,
                "cover_enabled": False,
                "secret_file": None,
            },
        ],
    }


def _review(root: Path) -> dict[str, object]:
    return {
        "canonical_origin": "https://review.example.invalid",
        "owner_password_hash_file": str(root / "owner.hash"),
        "tls_certificate_file": str(root / "review.crt"),
        "tls_private_key_file": str(root / "review.key"),
    }


def _review_with_work_identity(**values: object) -> dict[str, object]:
    review = {
        "canonical_origin": "http://review.test",
        "owner_password_hash_file": "/synthetic/owner.hash",
        "trusted_proxy_ips": [],
        "tls_certificate_file": None,
        "tls_private_key_file": None,
        **values,
    }
    return {**_source(_SYNTHETIC_ROOT), "review": review}
