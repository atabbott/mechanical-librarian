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
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    field_effect_activity,
    ledger_migrations,
    schema,
)
from mechanical_librarian.domain import field_effect, metadata_policy
from mechanical_librarian.domain.upgrade_notice import (
    RESET_WORD_CHARACTERS_MAX,
    RESET_WORDS_MAX,
)
from tests.support import ledger_documents
from tests.support.ledger_chain import chain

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
    8: ("8d7c26303547d80bebc146ad61aff86c5431c83db473b38fd169af32fb72d81f", 2367),
    9: ("a9820894656b389aa99f8cce387fb739ebac5299b95154cf971ae849e2db73bb", 2418),
    10: ("910df22756a91c14a34fc2d916ffb8b9a9ec71dc76861bfac48ea617ba116d73", 2373),
    11: ("eee82e449b455e03892a3930cd5155aeae5671821ed9bf409f8dc2104deaeb6a", 2773),
    12: ("49eb573d3c798d85a7d5b98cd17a6df55f9f22f5206a00d6d3ec43d94422903c", 2876),
    13: ("fba65da1a32f3d4b9725ba6815083f114591ca2e2b0fbb5c0ffc4512c03a0151", 2278),
    14: ("fabbe7277c77f4a3540df678fbbae833a80d7e70220a798aff639df2beb598af", 1347),
    15: ("0656c3743e5f71a7bc81da6f1e4f215b73bcc59af2cd87a73cd36fad53f4a3a6", 2278),
    16: ("9cc0b74f9ce87621ba46f31a777e1ba639fb021c297c079e9502e47a76e40874", 1347),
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
        (9, "Clean rebuild required", 2418),
        (10, "Clean rebuild required", 2373),
        (11, "Clean rebuild required", 2773),
        (12, "Clean rebuild required", 2876),
        (13, "Clean rebuild required", 2278),
        (14, "Clean rebuild required", 1347),
        (15, "Clean rebuild required", 2278),
        (16, "Clean rebuild required", 1347),
    ]


# --- What a reset may name (#2156) --------------------------------------------

# The run's own record: each run writes its audit row, its set-aside list
# and the owner's dismissal of its notice.
_RUN_RECORD = frozenset(
    {
        "derived_regenerations",
        "regeneration_set_aside",
        "regeneration_notice_dismissals",
    }
)


def _seeded() -> frozenset[str]:
    """The ledger tables a fresh database already holds rows in."""
    connection = sqlite3.connect(":memory:")
    try:
        schema._create_schema(connection)
        ledger = {
            name
            for kind, name, _, _ in schema.build_partition().ledger_objects
            if kind == "table"
        }
        return frozenset(
            name
            for name in ledger
            if connection.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone()
        )
    finally:
        connection.close()


def _parents(version: int, current: int) -> dict[str, set[str]]:
    """Each ledger table of format `version` and the tables it references,
    read from that format's own DDL."""
    objects = ledger_migrations.ledger_objects_at(
        version, current, schema.build_partition().ledger_objects
    )
    connection = sqlite3.connect(":memory:")
    try:
        for kind, _, _, sql in objects:
            if kind == "table" and sql is not None:
                connection.execute(sql)
        return {
            name: {
                row[2]
                for row in connection.execute(f'PRAGMA foreign_key_list("{name}")')
            }
            - {name}
            for kind, name, _, _ in objects
            if kind == "table"
        }
    finally:
        connection.close()


def _referencing(parents: dict[str, set[str]], roots: set[str]) -> set[str]:
    found = set(roots)
    while more := {name for name, refs in parents.items() if refs & found} - found:
        found |= more
    return found


def reset_faults(
    steps: tuple[ledger_migrations.LedgerMigration, ...], current: int
) -> list[str]:
    """What keeps each reset step from emptying only what it may: tables of
    its source format, at least one and each once, with words, none blank
    or over its length, and at most `RESET_WORDS_MAX` in the chain; never
    the ledger's record, a seeded table, the run's own record, what every
    reset keeps, consent or the resolutions its carry reads, the write
    holds and their steps, or write history; every table that references a
    named one named before it; and no kept table replaced or created."""
    faults = []
    if sum(len(step.reset_words) for step in steps) > RESET_WORDS_MAX:
        faults.append(f"the chain names more than {RESET_WORDS_MAX} reset words")
    seeded = _seeded()
    for step in steps:
        if not step.resets and not step.reset_words:
            continue
        source = step.source
        parents = _parents(source, current)
        named = list(step.resets)
        if not named or not step.reset_words:
            faults.append(f"step {source} resets without both tables and words")
        if not all(
            type(word) is str
            and word.strip()
            and len(word) <= RESET_WORD_CHARACTERS_MAX
            for word in step.reset_words
        ):
            faults.append(f"step {source} has a blank or overlong reset word")
        if len(set(named)) != len(named):
            faults.append(f"step {source} names a table twice")
        if unknown := sorted(set(named) - set(parents)):
            faults.append(f"step {source} names {unknown}, not its format's tables")
        never = (
            {"ledger_meta", *seeded, *_RUN_RECORD, *ledger_migrations.RESET_KEPT}
            | {"field_effect_consents", "metadata_policy_resolutions"}
            | {"field_effect_suspensions", "field_effect_hold_steps"}
            | {"field_effect_authorities", "field_effect_no_changes"}
            | _referencing(parents, {"field_effects"})
        )
        if forbidden := sorted(set(named) & never):
            faults.append(f"step {source} resets {forbidden}, which no reset may")
        for position, name in enumerate(named):
            children = {child for child, refs in parents.items() if name in refs}
            if unnamed := sorted(children - set(named[:position])):
                faults.append(f"step {source} empties {name} before {unnamed}")
        touched = {key[1] for key in step.created} | {
            value[1] for value in step.replaced
        }
        if kept := sorted(touched & set(ledger_migrations.RESET_KEPT)):
            faults.append(f"step {source} resets and changes {kept}")
    return faults


def test_this_builds_chain_resets_nothing_it_may_not() -> None:
    assert (
        reset_faults(ledger_migrations.LEDGER_MIGRATIONS, schema.LEDGER_FORMAT_VERSION)
        == []
    )
    # This build's chain resets nothing: the mechanism has no production step.
    assert all(
        not step.resets and not step.reset_words
        for step in ledger_migrations.LEDGER_MIGRATIONS
    )


# Reset steps go from this build's ledger format to the next.
_SOURCE = schema.LEDGER_FORMAT_VERSION


def _reset(
    *tables: str, words: tuple[str, ...] = ("Links to sources",), **step: Any
) -> ledger_migrations.LedgerMigration:
    """A step from this build's format that resets `tables`; `step` adds its
    objects."""
    return ledger_migrations.LedgerMigration(
        _SOURCE,
        lambda _connection: None,
        resets=tables,
        reset_words=words,
        **step,
    )


@pytest.mark.parametrize(
    "step",
    [
        _reset("reviewer_task_requests"),
        _reset("cover_taste_profile_versions", "cover_taste_builds"),
        _reset("carry_outcomes"),
        _reset("owner_links", "identifier_import_events", "identifier_imports"),
        _reset("carry_outcomes", words=("x" * RESET_WORD_CHARACTERS_MAX,)),
        _reset(
            "carry_outcomes",
            words=tuple(f"word {n}" for n in range(RESET_WORDS_MAX)),
        ),
    ],
    ids=[
        "reviewer_tasks",
        "cover_taste",
        "carry_outcomes",
        "identifier_links",
        "longest_word",
        "most_words",
    ],
)
def test_an_injected_reset_of_what_may_be_reset_has_no_fault(
    monkeypatch: pytest.MonkeyPatch, step: ledger_migrations.LedgerMigration
) -> None:
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        step,
        current=_SOURCE + 1,
    )
    assert reset_faults(ledger_migrations.LEDGER_MIGRATIONS, _SOURCE + 1) == []


@pytest.mark.parametrize(
    ("step", "fault"),
    [
        (_reset("planted_table"), "not its format's tables"),
        (_reset("owner_cover_pointers", "planted"), "not its format's tables"),
        (_reset(), "without both tables and words"),
        (_reset("reviewer_task_requests", words=()), "without both tables and words"),
        (_reset("carry_outcomes", words=("",)), "a blank or overlong reset word"),
        (_reset("carry_outcomes", words=(" \t\n",)), "a blank or overlong reset word"),
        (
            _reset("carry_outcomes", words=("Links to sources", " ")),
            "a blank or overlong reset word",
        ),
        (
            _reset("carry_outcomes", words=(1,)),  # type: ignore[arg-type]  # reason: a word that is not text
            "a blank or overlong reset word",
        ),
        (
            _reset("carry_outcomes", words=("x" * (RESET_WORD_CHARACTERS_MAX + 1),)),
            "a blank or overlong reset word",
        ),
        (
            _reset(
                "carry_outcomes",
                words=tuple(f"word {n}" for n in range(RESET_WORDS_MAX + 1)),
            ),
            f"more than {RESET_WORDS_MAX} reset words",
        ),
        (_reset("carry_outcomes", "carry_outcomes"), "names a table twice"),
        (_reset("ledger_meta"), "which no reset may"),
        (_reset("automatic_safety_state"), "which no reset may"),
        (_reset("regeneration_set_aside"), "which no reset may"),
        (_reset("owner_setting_secrets"), "which no reset may"),
        (_reset("field_effect_consents"), "which no reset may"),
        (_reset("metadata_policy_resolutions"), "which no reset may"),
        (_reset("field_effect_suspensions"), "which no reset may"),
        (_reset("field_effect_hold_steps"), "which no reset may"),
        (_reset("field_effect_authorities"), "which no reset may"),
        (_reset("field_effect_no_changes"), "which no reset may"),
        (_reset("retained_cover_listings"), "which no reset may"),
        (_reset("identifier_imports"), "empties identifier_imports before"),
        (
            _reset("identifier_imports", "identifier_import_events", "owner_links"),
            "empties identifier_imports before",
        ),
        (
            _reset(
                "carry_outcomes",
                created=frozenset({("table", "reviewer_access")}),
            ),
            "resets and changes ['reviewer_access']",
        ),
    ],
    ids=[
        "not_a_ledger_table",
        "one_not_a_ledger_table",
        "no_table",
        "no_words",
        "empty_word",
        "blank_word",
        "one_blank_word",
        "not_text",
        "overlong_word",
        "too_many_words",
        "twice",
        "ledger_meta",
        "seeded",
        "run_record",
        "kept",
        "consent",
        "policy_resolutions",
        "safety_holds",
        "hold_steps",
        "authority",
        "no_change",
        "write_history",
        "child_not_named",
        "parent_first",
        "changes_a_kept_table",
    ],
)
def test_a_reset_that_names_what_it_may_not_is_found(
    monkeypatch: pytest.MonkeyPatch, step: ledger_migrations.LedgerMigration, fault: str
) -> None:
    """Negative control: each rule `reset_faults` checks, on an injected
    chain."""
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        step,
        current=_SOURCE + 1,
    )
    faults = reset_faults(ledger_migrations.LEDGER_MIGRATIONS, _SOURCE + 1)
    assert any(fault in found for found in faults), faults


def test_the_seeded_and_write_history_tables_are_the_ones_named() -> None:
    """The fault list reads both from the code; these are what it found at
    this build's format, so a move shows here."""
    assert _seeded() == {
        "automatic_safety_state",
        "field_effect_control",
        "ledger_meta",
        "metadata_policy_drafts",
        "metadata_policy_state",
        "metadata_policy_transitions",
        "owner_answer_ordinal",
        "review_preparation_owner_control",
    }
    parents = _parents(schema.LEDGER_FORMAT_VERSION, schema.LEDGER_FORMAT_VERSION)
    assert _referencing(parents, {"field_effects"}) == {
        "field_effects",
        "field_effect_events",
        "field_effect_actions",
        "field_effect_cleanups",
        "retained_cover_bindings",
        "retained_cover_removals",
        "retained_cover_listings",
    }


def test_the_owner_password_lives_in_the_same_table_at_every_format() -> None:
    """Every reset keeps `owner_setting_secrets`, the owner password's
    table; it is the same object at every pinned format."""
    build = schema.build_partition().ledger_objects
    (current,) = (
        value for value in build if value[:2] == ("table", "owner_setting_secrets")
    )
    for version in PINNED:
        objects = ledger_migrations.ledger_objects_at(
            version, schema.LEDGER_FORMAT_VERSION, build
        )
        assert [
            value
            for value in objects
            if value[:2] == ("table", "owner_setting_secrets")
        ] == [current], version
