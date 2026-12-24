"""Properties of the ledger chain over every shipped format (ADR-0108,
"Ledger format and migrations").

The frozen fixtures hold one ledger per format, and one reviewer access
document. These tests state what the chain promises for the rest: every
`reviewer-access-v6` document the format-1 builds admitted goes through the
real first step and reads back in this build, and each format's ledger
objects, worked backwards from this build's, are exactly what that format's
frozen fixture stores.

The format-1 rules are written out here and never imported, so a later
change to this build's reviewer access model cannot move what is generated.
"""

from __future__ import annotations

import json
import sqlite3

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mechanical_librarian.adapters.persistence import ledger_migrations, schema
from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
)
from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    ReviewerAccessDocument,
)
from tests.support.ledger_fixture import FIXTURE

# --- Format 1: what its builds admitted as `reviewer-access-v6` ---------------
# An OpenRouter model ID, as format 1 matched it.
_V6_MODEL = (
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}/"
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,190}"
    r"(?::[A-Za-z0-9][A-Za-z0-9._-]{0,31})?"
)
_TASKS = (
    "cover_observation",
    "description_rewrite",
    "cover_taste_build",
    "cover_taste_judge",
)
# Each cover task's observed prices, bound to that task's OpenRouter model.
_COVER_METADATA = {
    "cover_observation": "cover_metadata",
    "cover_taste_build": "taste_metadata",
    "cover_taste_judge": "judge_metadata",
}
_METADATA = ("description_metadata", *_COVER_METADATA.values())
_KEY = "synthetic-openrouter-key-0000"

# At most 256 characters, so the longest is a 64-character provider and a
# 191-character model.
_models = st.one_of(
    st.from_regex(_V6_MODEL, fullmatch=True).filter(lambda model: len(model) <= 256),
    st.sampled_from(["a/b", "A" * 64 + "/" + "b" * 191, "a/b:" + "c" * 32]),
)
# A price was 1 to 40 characters that read as a finite decimal from 0 to
# 1,000,000, in any spelling `Decimal` takes.
_prices = st.one_of(
    st.decimals(
        min_value=0,
        max_value=1_000_000,
        allow_nan=False,
        allow_infinity=False,
        places=6,
    ).map(str),
    st.sampled_from(
        ["0", "1E+3", "1e-9", "1000000", " 1 ", "1_0", "+0", "-0", "00.10"]
    ),
)
_times = st.integers(min_value=0, max_value=2**62)
_selections = st.one_of(
    st.none(),
    st.just({"engine": "codex"}),
    _models.map(lambda model: {"engine": "openrouter", "model": model}),
)


@st.composite
def _v6_documents(draw: st.DrawFn) -> dict[str, object]:
    """One document the format-1 model admitted: any task off, on Codex or
    on an OpenRouter model, cover prices only beside that task's OpenRouter
    model, description prices for any model."""
    value: dict[str, object] = {
        "schema_version": "reviewer-access-v6",
        "revision": draw(st.integers(min_value=1, max_value=2**40)),
        "description_rewrite": draw(_selections),
        "description_metadata": draw(
            st.none()
            | st.fixed_dictionaries(
                {
                    "model": _models,
                    "observed_at": _times,
                    "prompt_price": _prices,
                    "completion_price": _prices,
                    "request_price": st.none() | _prices,
                    "text_input": st.just(True),
                    "text_output": st.just(True),
                    "structured_outputs": st.just(True),
                }
            )
        ),
    }
    for task, metadata in _COVER_METADATA.items():
        selection = draw(_selections)
        value[task] = selection
        value[metadata] = None
        if selection is not None and "model" in selection and draw(st.booleans()):
            value[metadata] = {
                "model": selection["model"],
                "observed_at": draw(_times),
                "prompt_price": draw(st.none() | _prices),
                "completion_price": draw(st.none() | _prices),
                "image_price": draw(st.none() | _prices),
                "request_price": draw(st.none() | _prices),
            }
    return value


def _stored(value: dict[str, object]) -> str:
    """The bytes format 1 stored: its canonical JSON."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@settings(max_examples=150, deadline=None, derandomize=True)
@given(_v6_documents(), st.booleans())
def test_every_v6_reviewer_access_document_reads_back_after_the_first_step(
    value: dict[str, object], has_key: bool
) -> None:
    """The step's promise for any stored v6 row: "each Codex task off, every
    OpenRouter selection and all metadata kept, the next revision", "every
    key kept as it was", and this build's own reader admits the result."""
    revision = value["revision"]
    assert type(revision) is int
    keys = [("openrouter.api_key", _KEY)] if has_key else []
    connection = sqlite3.connect(":memory:", isolation_level=None)
    try:
        connection.execute(ledger_migrations._V1_REVIEWER_ACCESS_SQL)
        connection.execute(ledger_migrations._V1_REVIEWER_ACCESS_SECRETS_SQL)
        connection.execute(
            "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,?,?)",
            (revision, _stored(value)),
        )
        connection.executemany(
            "INSERT INTO reviewer_access_secrets(field_id,value) VALUES(?,?)", keys
        )

        ledger_migrations.LEDGER_MIGRATIONS[0].migrate(connection)

        ((stored_revision, stored),) = connection.execute(
            "SELECT revision,document FROM reviewer_access"
        ).fetchall()
        upgraded = json.loads(stored)
        assert stored_revision == upgraded["revision"] == revision + 1
        for task in _TASKS:
            kept = None if value[task] == {"engine": "codex"} else value[task]
            assert upgraded[task] == kept
        assert {name: upgraded[name] for name in _METADATA} == {
            name: value[name] for name in _METADATA
        }
        assert (
            connection.execute(
                "SELECT field_id,value FROM reviewer_access_secrets"
            ).fetchall()
            == keys
        )
        document, held = ReviewerAccessStore(connection).snapshot()
        assert document == ReviewerAccessDocument.model_validate_json(stored)
        assert held == ({"openrouter": _KEY} if has_key else {})
    finally:
        connection.close()


# --- Every format: its ledger objects, worked backwards -----------------------


def _fixture_ledger_objects(version: int) -> set[tuple[object, ...]]:
    """The ledger objects the frozen fixture of ``version`` stores."""
    path = FIXTURE.parent / f"v{version}.sqlite3"
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        ledger, _ = schema._partition(schema._creation_order(connection))
    finally:
        connection.close()
    return set(ledger)


_FORMATS = tuple(range(1, schema.LEDGER_FORMAT_VERSION + 1))


@pytest.mark.parametrize("version", _FORMATS, ids=[f"v{n}" for n in _FORMATS])
def test_each_formats_ledger_objects_are_its_frozen_fixtures(version: int) -> None:
    """Admission checks an earlier ledger "against its own format's objects",
    which it works backwards from this build's: "each step from the newest
    down takes away what it created and puts back what it replaced". For
    every shipped format that is exactly what the format's fixture stores,
    with no object over and none missing, so a step that leaves one out of
    `created` or `replaced` fails here and not on an owner's database."""
    derived = ledger_migrations.ledger_objects_at(
        version, schema.LEDGER_FORMAT_VERSION, schema.build_partition().ledger_objects
    )

    assert len(set(derived)) == len(derived)
    assert set(derived) == _fixture_ledger_objects(version)


# --- Every source format: the whole chain over generated reviewer access ------

_SOURCES = tuple(range(1, schema.LEDGER_FORMAT_VERSION))
# The keys a format-2 build and later may hold, each by its own field.
_V7_KEYS = {
    "anthropic.api_key": "anthropic",
    "openai.api_key": "openai",
    "openrouter.api_key": "openrouter",
}


def _fixture_copy(version: int) -> sqlite3.Connection:
    """An in-memory copy of the frozen fixture of ``version``."""
    path = FIXTURE.parent / f"v{version}.sqlite3"
    source = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    copy = sqlite3.connect(":memory:", isolation_level=None)
    try:
        source.backup(copy)
    finally:
        source.close()
    return copy


@pytest.mark.parametrize("version", _SOURCES, ids=[f"v{n}" for n in _SOURCES])
@settings(max_examples=25, deadline=None, derandomize=True)
@given(
    value=_v6_documents(),
    keys=st.sets(st.sampled_from(sorted(_V7_KEYS))),
)
def test_generated_reviewer_access_reads_back_after_the_whole_chain(
    version: int, value: dict[str, object], keys: set[str]
) -> None:
    """A reviewer access row a build of ``version`` could store goes through
    every step from that format to this build's, in that format's own frozen
    ledger, and this build's reader returns it as the chain promises: the
    first step's upgrade for a format-1 row, and every later row unchanged.
    A format-1 build held only an OpenRouter key."""
    revision = value["revision"]
    assert type(revision) is int
    if version == 1:
        keys &= {"openrouter.api_key"}
        stored_revision, stored = revision, _stored(value)
        expected_revision, expected = ledger_migrations._reviewer_access_v7(
            revision, stored
        )
    else:
        # What a format-2 build stored when it upgraded this row, which is
        # what every later build keeps.
        stored_revision, stored = ledger_migrations._reviewer_access_v7(
            revision, _stored(value)
        )
        expected_revision, expected = stored_revision, stored
    held = sorted((field, f"synthetic-{field}-0000") for field in keys)
    connection = _fixture_copy(version)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM reviewer_access_secrets")
        connection.execute("DELETE FROM reviewer_access")
        connection.execute(
            "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,?,?)",
            (stored_revision, stored),
        )
        connection.executemany(
            "INSERT INTO reviewer_access_secrets(field_id,value) VALUES(?,?)", held
        )

        ledger_migrations.migrate_ledger(
            connection, version, schema.LEDGER_FORMAT_VERSION
        )
        connection.execute("COMMIT")

        assert connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchall() == [(schema.LEDGER_FORMAT_VERSION,)]
        assert connection.execute(
            "SELECT revision,document FROM reviewer_access"
        ).fetchall() == [(expected_revision, expected)]
        assert (
            connection.execute(
                "SELECT field_id,value FROM reviewer_access_secrets ORDER BY field_id"
            ).fetchall()
            == held
        )
        upgraded = json.loads(expected)
        assert upgraded["schema_version"] == REVIEWER_ACCESS_SCHEMA
        assert upgraded["revision"] == revision + 1
        for task in _TASKS:
            kept = None if value[task] == {"engine": "codex"} else value[task]
            assert upgraded[task] == kept
        assert {name: upgraded[name] for name in _METADATA} == {
            name: value[name] for name in _METADATA
        }
        document, secrets = ReviewerAccessStore(connection).snapshot()
        assert document == ReviewerAccessDocument.model_validate_json(expected)
        assert secrets == {_V7_KEYS[field]: secret for field, secret in held}
    finally:
        connection.close()
