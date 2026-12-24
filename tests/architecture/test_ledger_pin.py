"""The ledger pin (ADR-0108, "Ledger format and migrations").

`PINNED` names, for each `LEDGER_FORMAT_VERSION`, the digest of that ledger
and the issue whose CHANGELOG entry declared it. The digest covers the ledger
DDL, every ledger document's schema versions (and the JSON schema of each
pydantic ledger document, which names its settings and their values) and the
closed vocabularies a ledger document may hold, all read from the product's
own definitions through `tests/support/ledger_documents.py`.

A ledger change (any change to a ledger table or document, or to one of those
vocabularies) moves the digest, so this test fails until the change takes a
new `LEDGER_FORMAT_VERSION`, a new `PINNED` entry and its CHANGELOG marker:
**Ledger migration** with its step from the previous format in
`ledger_migrations.LEDGER_MIGRATIONS`, or **Clean rebuild required** without
one. The frozen fixture of the old version stays as it is; the step migrates
from it.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import (
    field_effect_activity,
    ledger_migrations,
    schema,
)
from mechanical_librarian.domain import field_effect, metadata_policy
from tests.support import ledger_documents

ROOT = Path(__file__).parents[2]

# {ledger format version: (digest, issue whose CHANGELOG entry declares it)}
PINNED: dict[int, tuple[str, int]] = {
    1: ("62fde80aa634ac04e85f91c2518a759d47549f0f040b8a651afce1b22f02375b", 2040),
    2: ("1b61693f3d178dba38a2d363c08fc4596a5c7da6b2acc9abb3ebbb8ccfa392b5", 2097),
    3: ("848657fbaef3ee2d5fcf124463bd68cf306fe33d306e15256a232346b22c50c1", 2153),
    4: ("0570e3c66076d5f4e1c00b096da12967d3fb22f6e85fe284242293833519e797", 2154),
    5: ("deccc9f4b08a07e552e80adef29d283c1a15dbc09be684504bc64010fd8927d0", 2155),
    6: ("c7c40d244cafddf99c1822b9e95db1360e3cbd2f53824516cd621868acadcd36", 2188),
    7: ("d17f7a2417efcca195fe804d900f668cbe40829e9b416aca763029bfab93b369", 2184),
    8: ("3bfeb5cd770b4bc69bbc397f5257aa2b16cedeba9fce9ab5fdae201efb8b94ee", 2367),
}


def ledger_digest() -> str:
    """The digest of this build's ledger: DDL, documents and vocabularies."""
    payload = {
        "ddl": sorted(
            [kind, name, sql]
            for kind, name, _, sql in schema.build_partition().ledger_objects
        ),
        "documents": ledger_documents.versions(),
        "vocabularies": ledger_documents.VOCABULARIES,
    }
    encoded = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()


def changelog_entries() -> list[str]:
    """Each CHANGELOG entry as one line: a `- ` line and its continuation."""
    entries: list[str] = []
    for line in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("- "):
            entries.append(line)
        elif line.startswith("  ") and entries:
            entries[-1] += " " + line.strip()
    return entries


def declares(marker: str, issue: int) -> bool:
    """Whether a CHANGELOG entry opens with ``marker`` and names ``issue``."""
    return any(
        entry.startswith(f"- **{marker}.**") and re.search(rf"#{issue}\b", entry)
        for entry in changelog_entries()
    )


def test_the_pin_names_this_builds_ledger() -> None:
    assert max(PINNED) == schema.LEDGER_FORMAT_VERSION
    assert PINNED[schema.LEDGER_FORMAT_VERSION][0] == ledger_digest(), (
        "the ledger changed: give it a new LEDGER_FORMAT_VERSION, pin it here "
        "and declare it in the CHANGELOG (ADR-0108)"
    )


def test_every_ledger_document_column_is_registered() -> None:
    connection = sqlite3.connect(":memory:")
    try:
        schema._create_schema(connection)
        assert ledger_documents.missing_documents(connection) == []
    finally:
        connection.close()


def test_the_consent_envelope_probe_is_this_builds() -> None:
    assert (
        ledger_documents.VOCABULARIES["CONSENT_ENVELOPE"]
        == ledger_documents.consent_envelope_probe()
    )


@pytest.mark.parametrize(
    ("module", "name", "value"),
    [
        (
            field_effect,
            "SUPPORTED_DESTINATIONS",
            field_effect.SUPPORTED_DESTINATIONS - {"explicit"},
        ),
        (
            field_effect_activity,
            "FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA",
            "field-effect-consent-envelope-v0",
        ),
        (metadata_policy, "POLICY_SCHEMA_VERSION", "metadata-policy-profile-v0"),
    ],
    ids=["destination_set", "envelope_schema", "resolution_shape"],
)
def test_the_pin_moves_with_each_consent_envelope_input(
    monkeypatch: pytest.MonkeyPatch, module: object, name: str, value: object
) -> None:
    """Negative control: the destination set, the envelope schema and the
    first generation's resolution each move the probe, so a build that
    changes one takes a new format, whose run carries consent (#2184)."""
    before = ledger_digest()
    monkeypatch.setattr(module, name, value)
    monkeypatch.setitem(
        ledger_documents.VOCABULARIES,
        "CONSENT_ENVELOPE",
        ledger_documents.consent_envelope_probe(),
    )
    assert ledger_digest() != before


def test_each_format_names_its_consent_envelope_and_this_one_is_this_builds() -> None:
    assert sorted(ledger_migrations.CONSENT_ENVELOPES) == list(
        range(1, schema.LEDGER_FORMAT_VERSION + 1)
    )
    assert ledger_migrations.CONSENT_ENVELOPES[schema.LEDGER_FORMAT_VERSION] == (
        field_effect_activity.FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
        tuple(sorted(field_effect.SUPPORTED_DESTINATIONS)),
    )


@pytest.mark.parametrize(
    "change",
    ["ddl", "document_version", "vocabulary_member"],
    ids=["ddl", "document_version", "vocabulary_member"],
)
def test_the_pin_moves_with_each_part_of_the_ledger(
    monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Negative control: each part the pin covers moves it."""
    before = ledger_digest()
    if change == "ddl":
        build = schema.build_partition()
        kind, name, table, sql = build.ledger_objects[0]
        assert sql is not None
        moved = (kind, name, table, sql.replace("(", "( ", 1))
        monkeypatch.setattr(
            schema,
            "build_partition",
            lambda: type(build)(
                (moved, *build.ledger_objects[1:]),
                build.derived_objects,
                build.derived_schema_digest,
                build.derived_seed_rows,
            ),
        )
    elif change == "document_version":
        key = ("human_decisions", "document")
        document = ledger_documents.DOCUMENTS[key]
        monkeypatch.setitem(
            ledger_documents.DOCUMENTS,
            key,
            type(document)(document.decode, document.encode, ("human-decision-v0",)),
        )
    else:
        destinations = ledger_documents.VOCABULARIES["DESTINATIONS"]
        assert type(destinations) is tuple
        monkeypatch.setitem(
            ledger_documents.VOCABULARIES,
            "DESTINATIONS",
            ("asked", *destinations[1:]),
        )
    assert ledger_digest() != before


def chain_faults(sources: list[int], current: int, pinned: set[int]) -> list[str]:
    """What keeps a chain from being exact-predecessor steps over pinned
    formats: each step's source once, in order, below this build's format,
    with both its formats pinned."""
    faults = []
    if sources != sorted(set(sources)):
        faults.append("sources are not unique and ascending")
    for source in sources:
        if not 1 <= source < current:
            faults.append(f"step {source} is not below the current format")
        if not {source, source + 1} <= pinned:
            faults.append(f"step {source} migrates between unpinned formats")
    return faults


def test_the_chain_is_exact_predecessor_steps() -> None:
    assert (
        chain_faults(
            [step.source for step in ledger_migrations.LEDGER_MIGRATIONS],
            schema.LEDGER_FORMAT_VERSION,
            set(PINNED),
        )
        == []
    )


@pytest.mark.parametrize(
    ("sources", "current", "pinned"),
    [
        ([1, 1], 3, {1, 2, 3}),
        ([2, 1], 3, {1, 2, 3}),
        ([1], 1, {1, 2}),
        ([0], 2, {0, 1, 2}),
        ([1], 2, {1}),
    ],
    ids=["duplicate", "descending", "at_current", "below_one", "unpinned"],
)
def test_a_chain_that_is_not_exact_predecessor_steps_is_found(
    sources: list[int], current: int, pinned: set[int]
) -> None:
    """Negative control: each fault the chain test names."""
    assert chain_faults(sources, current, pinned) != []


def undeclared() -> list[tuple[int, str, int]]:
    """Each pinned format whose CHANGELOG marker is missing: a format the
    chain migrates to declares **Ledger migration**; any other, the
    cutover's included, declares **Clean rebuild required**."""
    targets = {step.source + 1 for step in ledger_migrations.LEDGER_MIGRATIONS}
    missing = []
    for version, (_, issue) in PINNED.items():
        marker = "Ledger migration" if version in targets else "Clean rebuild required"
        if not declares(marker, issue):
            missing.append((version, marker, issue))
    return missing


def test_each_pinned_ledger_format_is_declared_in_the_changelog() -> None:
    assert undeclared() == []


def test_a_migrated_format_needs_the_ledger_migration_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Negative control: were the cutover's format reached by a step and the
    real step gone, neither format's CHANGELOG entry would declare it."""
    monkeypatch.setattr(
        ledger_migrations,
        "LEDGER_MIGRATIONS",
        (ledger_migrations.LedgerMigration(0, lambda _connection: None),),
    )
    assert undeclared() == [
        (1, "Ledger migration", 2040),
        (2, "Clean rebuild required", 2097),
        (3, "Clean rebuild required", 2153),
        (4, "Clean rebuild required", 2154),
        (5, "Clean rebuild required", 2155),
        (6, "Clean rebuild required", 2188),
        (7, "Clean rebuild required", 2184),
        (8, "Clean rebuild required", 2367),
    ]
