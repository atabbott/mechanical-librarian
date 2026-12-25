"""The #2252 replay over a store main left before the offer rules (#2252).

Each store is a real one published under the built-in policy, then turned
back into main's shape by `undo_2252_field_facts` with its attention derived
again by main's own trigger, and its ledger naming the derived version before
#2252. The replay must count each rule's field leaving Attention, nothing
newly asking, and print nothing but counts and closed vocabulary.
"""

from __future__ import annotations

import io
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from scripts import offer_rule_replay

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.ledger_partition import rewrite
from tests.support.metadata_report_schemas import undo_2252_field_facts
from tests.unit.test_offer_without_asking import (
    _RULES,
    _SUBTITLE_RESTATES_SERIES,
    _asin_report,
    _date_report,
    _isbn_report,
    _publish,
    _stored,
    _subtitle_report,
)


def _main_store(
    tmp_path: Path, report: MetadataReport, *, derive_attention: bool = True
) -> Path:
    """A store as main left it before #2252, holding one published work."""
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        _publish(repository, report)
    connection = sqlite3.connect(database)
    try:
        schema._register_casefold(connection)
        undo_2252_field_facts(connection)
        if derive_attention:
            connection.execute(offer_rule_replay._REFRESH_EVERY_PACKAGE)
        connection.commit()
    finally:
        connection.close()
    assert (
        rewrite(
            database,
            "UPDATE ledger_meta SET derived_version=?",
            (offer_rule_replay.PREDECESSOR_DERIVED_VERSION,),
        )
        == 1
    )
    return database


def _replay(database: Path) -> dict[str, object]:
    before = database.read_bytes()
    output, errors = io.StringIO(), io.StringIO()
    code = offer_rule_replay.main(
        ["--database", str(database)], stdout=output, stderr=errors
    )
    assert (code, errors.getvalue()) == (0, "")
    # The file given is never written.
    assert database.read_bytes() == before
    document = json.loads(output.getvalue())
    _require_vocabulary(document)
    return document


def _require_vocabulary(value: object) -> None:
    """Every string printed is a key, code, medium or destination the script
    names; every other leaf is a count."""
    if isinstance(value, dict):
        for key, item in value.items():
            assert key in offer_rule_replay._VOCABULARY, key
            _require_vocabulary(item)
    elif isinstance(value, str):
        assert value in offer_rule_replay._VOCABULARY, value
    else:
        assert type(value) is int


# The replay is for one upgrade, the one #2252 made. Its end-to-end cases build
# a store of that upgrade's predecessor from this build, which only that build
# can do; a later build is refused, as the case below the pin shows.
_replays = pytest.mark.skipif(
    schema.DERIVED_VERSION != offer_rule_replay.REPLAYED_DERIVED_VERSION,
    reason="the replay runs only on the build #2252 landed in, and refuses this one",
)


def test_the_replay_is_pinned_to_the_upgrade_it_replays() -> None:
    assert (
        offer_rule_replay.PREDECESSOR_DERIVED_VERSION
        == offer_rule_replay.REPLAYED_DERIVED_VERSION - 1
    )
    assert schema.DERIVED_VERSION >= offer_rule_replay.REPLAYED_DERIVED_VERSION


def test_another_build_is_refused_before_the_store_is_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        schema, "DERIVED_VERSION", offer_rule_replay.REPLAYED_DERIVED_VERSION + 1
    )
    output, errors = io.StringIO(), io.StringIO()
    code = offer_rule_replay.main(
        ["--database", str(tmp_path / "absent.sqlite3")], stdout=output, stderr=errors
    )
    assert (code, output.getvalue()) == (2, "")
    assert errors.getvalue() == (
        "offer-rule-replay: this build is not derived version "
        f"{offer_rule_replay.REPLAYED_DERIVED_VERSION}; run the replay from the "
        "build #2252 landed in\n"
    )


@_replays
@pytest.mark.parametrize("rule", tuple(_RULES))
def test_each_rule_leaves_exactly_its_field(tmp_path: Path, rule: str) -> None:
    build, destination, _ask = _RULES[rule]
    document = _replay(_main_store(tmp_path, build()))
    stored = _stored(rule)
    leaving = document["leaving"]
    assert leaving["fields"] == 1
    assert leaving["works"] == 1
    assert leaving["without_rule"] == {"fields": 0, "by_destination": {}}
    (medium,) = leaving["by_rule"][stored]["by_medium"]
    assert leaving["by_rule"] == {
        stored: {
            "fields": 1,
            "works": 1,
            "by_medium": {medium: {"fields": 1, "works": 1}},
        }
    }
    assert document["newly_asking"] == {"fields": 0, "works": 0, "by_destination": {}}
    attention = document["attention"]
    assert attention["before"]["fields"] - attention["after"]["fields"] == 1
    assert (
        attention["before"]["works"] - attention["after"]["works"]
        == leaving["works_whose_last_asking_field_left"]
    )
    assert document["rule_fields"][stored]["fields"] >= 1
    # The single-source fixture's authors share the shape, but Automatic
    # abstains on them for a reason the rule does not answer, so they ask.
    assert document["rule_fields_still_asking"]["by_rule"].get(stored) == (
        {"fields": 1, "kept_by": {"abstention_voids_rule": 1}}
        if rule == "single_source"
        else None
    )
    assert document["store"] == {
        "ledger_format_version": schema.LEDGER_FORMAT_VERSION,
        "derived_version_before": offer_rule_replay.PREDECESSOR_DERIVED_VERSION,
        "derived_version_after": offer_rule_replay.REPLAYED_DERIVED_VERSION,
    }
    _ = destination


# Each shape one fact away from its rule: the file states exactly one ISBN
# family, nothing confirms the ASIN, the recording's year is empty, and the
# file attests the subtitle.
_NEAR_MISSES: dict[str, Callable[[], MetadataReport]] = {
    "isbn_one_family_stated": lambda: _isbn_report(1),
    "asin_unconfirmed": lambda: _asin_report(confirmed=False),
    "date_empty": lambda: _date_report(None),
    "subtitle_attested": lambda: _subtitle_report(
        *_SUBTITLE_RESTATES_SERIES, series="Mistborn", local=True
    ),
}


@_replays
@pytest.mark.parametrize("name", tuple(_NEAR_MISSES))
def test_a_near_miss_leaves_nothing(tmp_path: Path, name: str) -> None:
    document = _replay(_main_store(tmp_path, _NEAR_MISSES[name]()))
    assert document["leaving"]["fields"] == 0
    assert document["leaving"]["by_rule"] == {}
    assert document["newly_asking"]["fields"] == 0
    assert document["attention"]["before"] == document["attention"]["after"]


@_replays
def test_a_rule_field_kept_by_a_safety_pause_is_counted_as_still_asking(
    tmp_path: Path,
) -> None:
    database = _main_store(tmp_path, _isbn_report(2))
    assert rewrite(database, "UPDATE automatic_safety_state SET paused=1") == 1
    connection = sqlite3.connect(database)
    try:
        schema._register_casefold(connection)
        connection.execute(offer_rule_replay._REFRESH_EVERY_PACKAGE)
        connection.commit()
    finally:
        connection.close()
    document = _replay(database)
    assert document["leaving"]["fields"] == 0
    still = document["rule_fields_still_asking"]
    assert still["by_rule"]["isbn_editions"]["fields"] == 1
    assert still["by_rule"]["isbn_editions"]["kept_by"]["safety_pause"] == 1


def _refusal(database: Path) -> str:
    before = database.read_bytes()
    output, errors = io.StringIO(), io.StringIO()
    code = offer_rule_replay.main(
        ["--database", str(database)], stdout=output, stderr=errors
    )
    assert (code, output.getvalue()) == (2, "")
    assert database.read_bytes() == before
    return errors.getvalue()


@_replays
def test_a_store_of_this_build_is_refused(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    with closing(open_repository(database)) as repository:
        _publish(repository, _isbn_report(2))
    assert _refusal(database) == (
        "offer-rule-replay: derived version is not "
        f"{offer_rule_replay.PREDECESSOR_DERIVED_VERSION}\n"
    )


@_replays
@pytest.mark.parametrize("column", ["ledger_format_version", "derived_version"])
def test_a_malformed_version_is_refused_without_its_value(
    tmp_path: Path, column: str
) -> None:
    """A version column holding text past its CHECK is refused, and the
    refusal never repeats what the store holds."""
    database = _main_store(tmp_path, _isbn_report(2))
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(f"UPDATE ledger_meta SET {column}='Private Title'")
        connection.commit()
    message = _refusal(database)
    assert "Private Title" not in message
    assert message in {
        f"offer-rule-replay: ledger format is not {schema.LEDGER_FORMAT_VERSION}\n",
        "offer-rule-replay: derived version is not "
        f"{offer_rule_replay.PREDECESSOR_DERIVED_VERSION}\n",
    }


@_replays
def test_a_store_whose_changed_trigger_is_not_mains_is_refused(
    tmp_path: Path,
) -> None:
    """The before is read through the store's own attention trigger, so a
    trigger that is not main's SQL is refused before anything is counted."""
    database = _main_store(tmp_path, _isbn_report(2))
    with closing(sqlite3.connect(database)) as connection:
        (sql,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' "
            "AND name='review_attention_refresh_apply'"
        ).fetchone()
        connection.execute("DROP TRIGGER review_attention_refresh_apply")
        connection.execute(sql.replace(" BEGIN ", " BEGIN SELECT 1; ", 1))
        connection.commit()
    assert _refusal(database) == (
        "offer-rule-replay: the store's objects are not main's before #2252\n"
    )


@_replays
def test_attention_main_did_not_derive_is_refused(tmp_path: Path) -> None:
    """Facts left as this build derived them under main's triggers are not
    main's Attention, so the replay will not call them its before."""
    database = _main_store(tmp_path, _isbn_report(2), derive_attention=False)
    assert _refusal(database) == (
        "offer-rule-replay: the stored attention facts are not the store's own "
        "derivation\n"
    )


@_replays
def test_a_store_without_a_ledger_record_is_refused(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE review_cases(review_case_id TEXT)")
    assert _refusal(database) == (
        "offer-rule-replay: no ledger record: the store predates ledger_meta\n"
    )


def test_a_string_outside_the_vocabulary_raises_before_output() -> None:
    with pytest.raises(offer_rule_replay.Refusal):
        offer_rule_replay.require_aggregate({"leaving": {"by_rule": {"A Title": 1}}})
    with pytest.raises(offer_rule_replay.Refusal):
        offer_rule_replay.require_aggregate({"fields": "item-1"})
    with pytest.raises(offer_rule_replay.Refusal):
        offer_rule_replay.require_aggregate({"fields": True})
