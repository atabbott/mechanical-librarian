"""A store an earlier build left with write consent, and this build as the
ledger format after it, for the upgrade carry's tests (#2184)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    field_effect_activity,
    ledger_migrations,
    schema,
)
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain.field_effect import SUPPORTED_DESTINATIONS
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from tests.support.ledger_chain import chain, identity

# A destination set one field short: the earlier format the carry tests
# upgrade from, whose build did not write `explicit`. A test that needs an
# earlier set still shorter patches this name before building its store.
EARLIER = SUPPORTED_DESTINATIONS - {"explicit"}


def activate(
    repository: Any, libraries: tuple[str, ...], name: str, generation: int, at: int
) -> None:
    """Activate a policy resolving `libraries`, as the owner does."""
    builtin = MetadataPolicyProfile.builtin()
    profile = MetadataPolicyProfile.create(
        name, dict(builtin.options), dict(builtin.destinations)
    )
    (active,) = repository._connection.execute(
        "SELECT active_policy_id FROM metadata_policy_state"
    ).fetchone()
    repository.create_metadata_policy_draft(profile.canonical_json)
    assert repository.activate_metadata_policy(
        profile.policy_id,
        active,
        tuple(
            (library, resolved.resolved_id, resolved.canonical_json)
            for library in sorted(libraries)
            for resolved in (resolve_policy(profile, library),)
        ),
        at,
        expected_active_generation=generation,
    )


def earlier_consents(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Consents an earlier build writing `EARLIER` left: `audiobooks` holds
    two through two activations; `quiet` none; `revoked` withdrew its own;
    `gone` lapsed when the active policy stopped resolving it; `again`
    lapsed as resolved again under another policy; and `fullset` holds one
    bound to a set the earlier format never had, so it is lapsed for it."""
    repository = open_repository(path, create=False)
    try:
        repository.grant_field_effect_consents("primary", ("fullset",), ("title",), 1)
        with monkeypatch.context() as earlier:
            earlier.setattr(field_effect_activity, "SUPPORTED_DESTINATIONS", EARLIER)
            repository.grant_field_effect_consents(
                "primary",
                ("audiobooks", "revoked", "gone", "again"),
                ("narrators", "title"),
                2,
            )
            repository.revoke_library_field_effect_consents("primary", "revoked", 3)
            activate(
                repository, ("audiobooks", "quiet", "revoked", "fullset"), "One", 1, 4
            )
            activate(
                repository,
                ("audiobooks", "quiet", "revoked", "fullset", "again"),
                "Two",
                2,
                5,
            )
    finally:
        repository.close()


def from_the_earlier_format(monkeypatch: pytest.MonkeyPatch) -> None:
    """This build as the next format after the earlier one, which froze
    `EARLIER`."""
    earlier = schema.LEDGER_FORMAT_VERSION
    chain(monkeypatch, identity(earlier), current=earlier + 1)
    monkeypatch.setitem(
        ledger_migrations.CONSENT_ENVELOPES,
        earlier,
        (FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA, tuple(sorted(EARLIER))),
    )


def consent_counts(path: Path) -> list[tuple[int, int]]:
    """Each run's consents carried and added, in order."""
    connection = sqlite3.connect(path)
    try:
        documents = connection.execute(
            "SELECT counts_document FROM derived_regenerations ORDER BY regeneration_id"
        ).fetchall()
    finally:
        connection.close()
    return [
        (counts["consents_carried"], counts["consents_added"])
        for (document,) in documents
        for counts in (json.loads(document),)
        if "consents_carried" in counts
    ]
