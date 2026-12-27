import sqlite3
import threading
from _thread import RLock
from collections.abc import Callable
from pathlib import Path
from typing import Any, Never, cast

import pytest
from argon2 import PasswordHasher
from pydantic import ValidationError

import mechanical_librarian.adapters.persistence.owner_settings as owner_settings_adapter
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.owner_settings import OwnerSettingsStore
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    refresh_preparation_presentation,
    refresh_preparation_work,
    validate_preparation_presentation,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
    CoverConsiderationStore,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.owner_settings import FileOwnerSettingsRepository
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
    OwnerSettingsError,
    SecretWrite,
    file_field_metadata,
)
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    OpenRouterTaskSelection,
    ReviewerAccessDocument,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.owner_settings_stores import (
    owner_settings_document as _document,
)
from tests.support.owner_settings_stores import seed_full_store as _seed_full_store
from tests.support.owner_settings_stores import (
    settings_with_libraries as _settings_with_libraries,
)
from tests.support.review_cases import record_terminal_work


def test_owner_settings_predecessors_are_rejected_and_clean_v4_restarts(
    tmp_path: Path,
) -> None:
    previous = _document().model_dump()
    previous["schema_version"] = "owner-settings-v2"
    with pytest.raises(ValidationError):
        OwnerSettingsDocument.model_validate(previous)

    previous_v3 = _document().model_dump(exclude={"description_advice"})
    previous_v3["schema_version"] = "owner-settings-v3"
    with pytest.raises(ValidationError):
        OwnerSettingsDocument.model_validate(previous_v3)

    # v6 had no Switching (#1372 PR 5); a v6 document is refused whole.
    previous_v6 = _document().model_dump()
    del previous_v6["cover_preferences"]["taste_switching"]
    previous_v6["schema_version"] = "owner-settings-v6"
    with pytest.raises(ValidationError):
        OwnerSettingsDocument.model_validate(previous_v6)

    path = tmp_path / "owner-settings.sqlite3"
    connection = sqlite3.connect(path)
    store = _store(connection)
    assert store.read().document.schema_version == OWNER_SETTINGS_SCHEMA
    connection.close()

    reopened = sqlite3.connect(path)
    try:
        assert OwnerSettingsStore(reopened).read().document.schema_version == (
            OWNER_SETTINGS_SCHEMA
        )
    finally:
        reopened.close()


class _FailingCommitConnection(sqlite3.Connection):
    fail_commit = False

    def commit(self) -> None:
        if self.fail_commit:
            raise sqlite3.OperationalError("synthetic commit fault")
        super().commit()


class _ReleaseInterruptionLock:
    def __init__(self, fault: BaseException, *, before_effect: bool) -> None:
        self.lock = RLock()
        self.fault = fault
        self.before_effect = before_effect
        self.armed = False

    def acquire(self) -> None:
        self.lock.acquire()

    def release(self) -> None:
        if self.armed and self.before_effect:
            self.armed = False
            raise self.fault
        self.lock.release()
        if self.armed:
            self.armed = False
            raise self.fault

    def _recursion_count(self) -> int:
        return self.lock._recursion_count()


def _assert_lock_available(lock: _ReleaseInterruptionLock) -> None:
    acquired = threading.Event()

    def contend() -> None:
        with lock.lock:
            acquired.set()

    contender = threading.Thread(target=contend)
    contender.start()
    assert acquired.wait(1)
    contender.join(timeout=1)
    assert not contender.is_alive()


def _interrupt(fault: BaseException) -> Never:
    raise fault


def _store(
    connection: sqlite3.Connection | None = None, lock: RLock | None = None
) -> OwnerSettingsStore:
    connection = connection or sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE owner_settings (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),revision INTEGER NOT NULL CHECK(revision>=1),document TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE owner_setting_secrets (field_id TEXT PRIMARY KEY NOT NULL,value TEXT NOT NULL)"
    )
    value = _document()
    connection.execute(
        "INSERT INTO owner_settings VALUES(1,?,?)",
        (value.revision, _canonical_json(value.model_dump())),
    )
    connection.execute(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        ("connection.primary.key", "target-secret-1234"),
    )
    connection.commit()
    return OwnerSettingsStore(connection, lock)


def _cover_document(revision: int) -> OwnerSettingsDocument:
    value = _document(revision).model_dump()
    value["cover_preferences"] = {
        "avoid_promotional_text": True,
        "avoid_tie_in_branding": True,
        "prefer_minimal_composition": True,
        # Current covers round-trip with the rest (#1363).
        "current_protection": "proposals_only",
        "prefer_edition": True,
    }
    return OwnerSettingsDocument.model_validate(value)


def _reviewer_document() -> ReviewerAccessDocument:
    return ReviewerAccessDocument(
        schema_version=REVIEWER_ACCESS_SCHEMA,
        revision=2,
        cover_observation=OpenRouterTaskSelection(
            engine="openrouter", model="provider/model"
        ),
    )


@pytest.mark.parametrize("reviewer_first", (False, True))
def test_composed_settings_and_reviewer_aliases_serialize_transactions(
    tmp_path: Path, reviewer_first: bool
) -> None:
    database = tmp_path / "control.sqlite3"
    repository, settings = _seed_full_store(database)
    reviewer = repository.reviewer_access_store()
    connection = repository._connection
    entered = threading.Event()
    release = threading.Event()
    second_done = threading.Event()
    errors: list[BaseException] = []
    settings_results: list[object] = []
    reviewer_results: list[object] = []

    def hold_alias_transaction() -> int:
        entered.set()
        assert release.wait(2)
        return 1

    connection.create_function("hold_alias_transaction", 0, hold_alias_transaction)
    if reviewer_first:
        connection.execute(
            "CREATE TRIGGER hold_reviewer_alias AFTER INSERT ON reviewer_access "
            "BEGIN SELECT hold_alias_transaction(); END"
        )
    else:
        connection.execute(
            "CREATE TRIGGER hold_settings_alias AFTER UPDATE ON owner_settings "
            "BEGIN SELECT hold_alias_transaction(); END"
        )
    candidate = _settings_with_libraries(2, ("ebooks",))

    def replace_reviewer() -> None:
        try:
            reviewer_results.append(
                reviewer.replace(
                    _reviewer_document(), 1, secret=("openrouter", "reviewer-secret")
                )
            )
        except BaseException as error:
            errors.append(error)
        finally:
            if not reviewer_first:
                second_done.set()

    def use_settings() -> None:
        try:
            if reviewer_first:
                settings_results.append(settings.activation_snapshot(candidate, 1, ()))
            else:
                settings_results.append(settings.write(candidate, 1, ()))
        except BaseException as error:
            errors.append(error)
        finally:
            if reviewer_first:
                second_done.set()

    first_operation = replace_reviewer if reviewer_first else use_settings
    second_operation = use_settings if reviewer_first else replace_reviewer
    first = threading.Thread(target=first_operation)
    second = threading.Thread(target=second_operation)
    first.start()
    assert entered.wait(2)
    second.start()
    assert not second_done.wait(0.05)
    release.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive() and not second.is_alive()
    assert errors == []
    assert len(settings_results) == len(reviewer_results) == 1
    assert reviewer.read() == (_reviewer_document(), frozenset({"openrouter"}))
    independent = sqlite3.connect(database, isolation_level=None)
    assert independent.execute(
        "SELECT revision FROM reviewer_access WHERE singleton=1"
    ).fetchone() == (2,)
    assert independent.execute(
        "SELECT revision FROM owner_settings WHERE singleton=1"
    ).fetchone() == ((1,) if reviewer_first else (2,))
    independent.close()
    repository.close()


@pytest.mark.parametrize("fault_type", (KeyboardInterrupt, SystemExit))
@pytest.mark.parametrize(
    "owner",
    (
        "read",
        "read_document",
        "activate_runtime",
        "acknowledge_runtime",
        "write",
        "snapshot",
        "replace_verifier",
    ),
)
def test_owner_settings_transaction_owners_rollback_process_control(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    owner: str,
    fault_type: type[BaseException],
) -> None:
    database = tmp_path / f"settings-{owner}.sqlite3"
    connection = sqlite3.connect(database, isolation_level=None)
    lock = _ReleaseInterruptionLock(SystemExit("unused"), before_effect=False)
    store = _store(connection, cast(RLock, lock))
    fault = fault_type(f"private owner settings {owner}")
    before = list(connection.iterdump())
    monkeypatch.setattr(
        owner_settings_adapter,
        "_load_owner_settings_authority",
        lambda _connection: _interrupt(fault),
    )

    def operation() -> object:
        if owner == "read":
            return store.read()
        if owner == "read_document":
            return store.read_document()
        if owner == "activate_runtime":
            return store.activate_runtime()
        if owner == "acknowledge_runtime":
            store.acknowledge_runtime(1)
            return None
        if owner == "write":
            return store.write(_document(2), 1, ())
        if owner == "replace_verifier":
            return store.replace_owner_verifier("$argon2id$old", "$argon2id$new")
        return store.activation_snapshot(_document(2), 1, ())

    with pytest.raises(fault_type) as raised:
        operation()

    assert raised.value is fault
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert not connection.in_transaction
    assert list(connection.iterdump()) == before
    assert lock._recursion_count() == 0
    _assert_lock_available(lock)
    independent = sqlite3.connect(database, isolation_level=None, timeout=0)
    independent.execute("BEGIN IMMEDIATE")
    independent.rollback()
    independent.close()
    connection.close()


@pytest.mark.parametrize("fault_type", (KeyboardInterrupt, SystemExit))
@pytest.mark.parametrize("before_effect", (False, True))
@pytest.mark.parametrize("owner", ("read", "write"))
def test_owner_settings_release_process_control_is_balanced_and_propagated(
    fault_type: type[BaseException], before_effect: bool, owner: str
) -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    fault = fault_type(f"private owner settings {owner} release")
    lock = _ReleaseInterruptionLock(fault, before_effect=before_effect)
    store = _store(connection, cast(RLock, lock))
    lock.armed = True

    with pytest.raises(fault_type) as raised:
        if owner == "read":
            store.read()
        else:
            store.write(_document(2), 1, ())

    assert raised.value is fault
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert not connection.in_transaction
    assert connection.execute(
        "SELECT revision FROM owner_settings WHERE singleton=1"
    ).fetchone() == ((1,) if owner == "read" else (2,))
    assert lock._recursion_count() == 0
    _assert_lock_available(lock)
    connection.close()


def test_document_rejects_noncanonical_references_and_bounds() -> None:
    value = _document().model_dump()
    value["libraries"][0]["provider_connections"] = ["open", "books"]
    with pytest.raises(ValidationError, match="duplicated"):
        OwnerSettingsDocument.model_validate(value)
    value = _document().model_dump()
    value["connections"][0]["endpoint"] = "x" * 2049
    with pytest.raises(ValidationError):
        OwnerSettingsDocument.model_validate(value)


def test_library_display_name_is_optional_canonical_and_preserves_exact_punctuation() -> (
    None
):
    legacy = _document()
    assert "display_name" not in legacy.model_dump()["libraries"][0]

    value = legacy.model_dump()
    value["libraries"][0]["display_name"] = "Ebooks & Audiobooks: Collected Editions"
    document = OwnerSettingsDocument.model_validate(value)

    assert (
        document.libraries[0].display_name == "Ebooks & Audiobooks: Collected Editions"
    )
    assert "display_name" in document.model_dump()["libraries"][0]


@pytest.mark.parametrize("display_name", (" leading", "trailing ", "nul\x00name"))
def test_library_display_name_rejects_noncanonical_text(display_name: str) -> None:
    value = _document().model_dump()
    value["libraries"][0]["display_name"] = display_name

    with pytest.raises((OwnerSettingsError, ValidationError)):
        OwnerSettingsDocument.model_validate(value)


# The stored document a producer before #1466 wrote for `_document()`, byte for
# byte but for #1363's schema and cover keys: no library carries a `languages`
# key.
_PRE_LANGUAGES_STORED_DOCUMENT = (
    '{"connections":[{"adapter":"audiobookshelf","endpoint":"https://library.example.invalid","name":"primary"}],'
    '"cover_preferences":{"avoid_promotional_text":false,"avoid_tie_in_branding":false,"current_protection":"protected","prefer_edition":false,"prefer_minimal_composition":false,"taste_switching":"suggest_only"},'
    '"description_advice":{"automatic_application":false,"remove_marketing":true,"remove_praise":true,"remove_sales_boasts":true},'
    '"libraries":[{"connection":"primary","library_id":"library-1","media_kind":"ebook","mount":"books","name":"ebooks","policy_override":null,"provider_connections":["books","open"]}],'
    '"limits":{"audio_source_bytes":8589934592,"provider_response_bytes":65536,"source_archive_bytes":268435456,"target_response_bytes":1048576,"timeout_seconds":30},'
    '"matching":{"work_identity":"identifier"},'
    '"pending_restart":[],"provider_recovery_generation":1,'
    '"providers":[{"adapter":"google_books","cover_enabled":false,"enabled":true,"name":"books"},{"adapter":"open_library","contact_email":"owner@example.invalid","cover_enabled":false,"enabled":true,"name":"open"}],'
    f'"reduced_motion":"follow_system","revision":1,"schema_version":"{OWNER_SETTINGS_SCHEMA}",'
    '"server":{"diagnostic_timings_enabled":false,"graceful_shutdown_seconds":30,"library_polling_interval_seconds":900,"session_lifetime_seconds":2592000}}'
)


def test_a_stored_document_without_languages_reads_back_canonical() -> None:
    store = _store()
    store._connection.execute(
        "UPDATE owner_settings SET document=?", (_PRE_LANGUAGES_STORED_DOCUMENT,)
    )
    store._connection.commit()

    document = store.read().document

    assert document.libraries[0].languages == []
    assert _canonical_json(document.model_dump()) == _PRE_LANGUAGES_STORED_DOCUMENT


def test_library_languages_are_stored_in_order_and_read_back() -> None:
    store = _store()
    value = _document(2).model_dump()
    value["libraries"][0]["languages"] = ["de", "en", "zh-Hant"]

    store.write(OwnerSettingsDocument.model_validate(value), 1, ())

    document = store.read().document
    assert document.libraries[0].languages == ["de", "en", "zh-Hant"]
    assert document.model_dump()["libraries"][0]["languages"] == ["de", "en", "zh-Hant"]
    cleared = document.model_dump() | {"revision": 3}
    cleared["libraries"][0]["languages"] = []
    store.write(OwnerSettingsDocument.model_validate(cleared), 2, ())
    assert "languages" not in store.read().document.model_dump()["libraries"][0]


def test_a_browser_address_is_stored_only_while_set() -> None:
    """The endpoint is one thing and where the owner opens it another (#2876);
    unset, it leaves the stored text exactly as an earlier version wrote it."""
    store = _store()
    unset = _canonical_json(_document(3).model_dump())
    assert "browser_address" not in unset
    value = _document(2).model_dump()
    value["connections"][0]["browser_address"] = "https://books.example.net"

    store.write(OwnerSettingsDocument.model_validate(value), 1, ())

    document = store.read().document
    assert document.connections[0].browser_address == "https://books.example.net"
    assert document.connections[0].endpoint == _document().connections[0].endpoint
    assert document.pending_restart == []
    cleared = document.model_dump() | {"revision": 3}
    cleared["connections"][0]["browser_address"] = None
    store.write(OwnerSettingsDocument.model_validate(cleared), 2, ())
    assert _canonical_json(store.read().document.model_dump()) == unset


@pytest.mark.parametrize(
    "languages",
    (
        ["de", "deu"],
        ["und"],
        ["mul"],
        ["mis"],
        ["zxx"],
        ["qqq"],
        ["DE"],
        ["en-us"],
        ["de", "en", "fr", "es", "it", "nl", "pt", "sv", "da"],
        [1],
        "de",
    ),
)
def test_library_languages_are_refused_as_the_configuration_file_refuses_them(
    languages: object,
) -> None:
    value = _document().model_dump()
    value["libraries"][0]["languages"] = languages

    with pytest.raises((OwnerSettingsError, ValidationError)):
        OwnerSettingsDocument.model_validate(value)


def test_maximum_bounded_document_fits_the_persistence_and_response_contract() -> None:
    value = _document().model_dump()
    value["connections"] = [
        {
            "name": f"connection-{index:02d}",
            "endpoint": "https://" + "x" * 2032 + ".invalid",
            "adapter": "audiobookshelf",
        }
        for index in range(32)
    ]
    value["providers"] = [
        {
            "name": f"provider-{index:02d}",
            "adapter": "google_books",
            "enabled": True,
            "cover_enabled": False,
        }
        for index in range(32)
    ]
    value["libraries"] = [
        {
            "name": f"library-{index:03d}",
            "connection": f"connection-{index % 32:02d}",
            "library_id": "x" * 128,
            "media_kind": "ebook",
            "provider_connections": [
                f"provider-{provider:02d}" for provider in range(32)
            ],
            "mount": None,
            "policy_override": None,
        }
        for index in range(128)
    ]
    document = OwnerSettingsDocument.model_validate(value)
    encoded = document.model_dump_json().encode()
    assert 65_536 < len(encoded) <= 262_144


@pytest.mark.parametrize(
    "value",
    [" token", "token ", "Bearer token", "line\nbreak", "é", "x" * 2049],
)
def test_secret_write_uses_the_adapter_credential_contract(value: str) -> None:
    with pytest.raises(ValidationError):
        SecretWrite(field_id="connection.primary.key", operation="set", value=value)


def test_secret_write_hides_its_value_and_marks_it_write_only() -> None:
    canary = "settings-secret-repr-canary"
    value = SecretWrite(
        field_id="connection.primary.key", operation="replace", value=canary
    )

    assert canary not in repr(value)
    assert SecretWrite.model_json_schema()["properties"]["value"]["writeOnly"] is True


def test_store_returns_redacted_secret_presence_and_metadata() -> None:
    view = _store().read()
    assert view.authority == "store"
    assert view.secrets[0].model_dump() == {
        "field_id": "connection.primary.key",
        "configured": True,
        "indicator": "Configured · ····1234",
    }
    assert all(
        "target-secret" not in str(value)
        for value in (view.model_dump(), view.model_dump_json())
    )
    assert (
        next(
            value for value in view.fields if value.field_id == "reduced_motion"
        ).apply_effect
        == "applied_live"
    )
    assert (
        next(
            value for value in view.fields if value.field_id == "connections"
        ).apply_effect
        == "applied_live"
    )
    assert next(
        value for value in view.fields if value.field_id == "mounts"
    ).managed_by_file
    assert all(
        item.managed_by_file and item.managed_path == "/data/config.json"
        for item in file_field_metadata(view.document)
    )


def test_store_and_live_cover_authority_advance_or_roll_back_together() -> None:
    connection = sqlite3.connect(":memory:", factory=_FailingCommitConnection)
    store = _store(connection)
    changed = CoverPolicy(True, True, True)
    bound: dict[str, str] = {}
    fail_binding = True

    def bind(policy_reference: str, replay_reference: str, _level: str) -> None:
        if fail_binding and policy_reference == changed.reference:
            raise RuntimeError("synthetic binding fault")
        bound.update(policy=policy_reference, replay=replay_reference)

    service = CoverConsiderationService(
        cast("CoverConsiderationStore", object()),
        read_preview=lambda _artifact, _variant: b"",
        read_preview_digest=lambda _digest: b"",
        clock=lambda: 0,
        bind_policy=bind,
    )
    previous = CoverPolicy()
    service.update_policy(previous)
    previous_replay = service.replay_reference

    with pytest.raises(RuntimeError, match="binding fault"):
        store.write(
            _cover_document(2),
            1,
            (),
            service.policy_update(changed, WorkIdentityLevel.IDENTIFIER),
        )

    assert store.read().document.revision == 1
    assert store.read().document.cover_preferences == _document().cover_preferences
    assert service._policy.reference == previous.reference
    assert service.replay_reference == previous_replay
    assert bound == {"policy": previous.reference, "replay": previous_replay}

    fail_binding = False
    connection.fail_commit = True
    with pytest.raises(OwnerSettingsError, match="unavailable"):
        store.write(
            _cover_document(2),
            1,
            (),
            service.policy_update(changed, WorkIdentityLevel.IDENTIFIER),
        )

    assert store.read().document.revision == 1
    assert service._policy.reference == previous.reference
    assert service.replay_reference == previous_replay
    assert bound == {"policy": previous.reference, "replay": previous_replay}

    connection.fail_commit = False
    committed = store.write(
        _cover_document(2),
        1,
        (),
        service.policy_update(changed, WorkIdentityLevel.IDENTIFIER),
    )

    assert committed.document == store.read().document
    assert committed.document.revision == 2
    assert committed.document.cover_preferences == _cover_document(2).cover_preferences
    assert service._policy.reference == changed.reference
    assert bound == {"policy": changed.reference, "replay": service.replay_reference}


@pytest.mark.parametrize(
    "statement",
    (
        "UPDATE owner_settings SET revision=revision+1",
        "UPDATE owner_settings SET document=' '||document",
        "INSERT INTO owner_setting_secrets VALUES('provider.unknown.key','secret-1234')",
        "INSERT INTO owner_setting_secrets VALUES('INVALID','secret-1234')",
        "INSERT INTO owner_setting_secrets VALUES('provider.books.key','bad secret')",
        "DELETE FROM owner_settings",
    ),
)
def test_store_read_refuses_corrupt_canonical_authority(statement: str) -> None:
    store = _store()
    store._connection.execute(statement)
    store._connection.commit()

    with pytest.raises(OwnerSettingsError, match="owner settings are unavailable"):
        store.read()
    with pytest.raises(OwnerSettingsError, match="owner settings are unavailable"):
        store.read_document()


def _verifier_store() -> tuple[OwnerSettingsStore, str]:
    store = _store()
    current = PasswordHasher().hash("the current owner password")
    store._connection.execute(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        ("owner.password.verifier", current),
    )
    store._connection.commit()
    return store, current


def _authority_rows(store: OwnerSettingsStore) -> tuple[object, ...]:
    connection = store._connection
    return (
        connection.execute("SELECT * FROM owner_settings").fetchall(),
        connection.execute(
            "SELECT * FROM owner_setting_secrets "
            "WHERE field_id<>'owner.password.verifier' ORDER BY field_id"
        ).fetchall(),
        connection.execute(
            "SELECT value FROM owner_setting_secrets "
            "WHERE field_id='owner.password.verifier'"
        ).fetchone()[0],
    )


def test_owner_verifier_replacement_commits_only_the_verifier() -> None:
    store, current = _verifier_store()
    document, secrets, _ = _authority_rows(store)
    replacement = PasswordHasher().hash("the replacement owner password")

    assert store.replace_owner_verifier(current, replacement) is True

    assert _authority_rows(store) == (document, secrets, replacement)
    assert not store._connection.in_transaction
    _view, _credentials, verifier = store.activate_runtime()
    assert verifier == replacement


def test_owner_verifier_replacement_lost_to_another_change_writes_nothing() -> None:
    store, current = _verifier_store()
    before = _authority_rows(store)

    assert (
        store.replace_owner_verifier(
            PasswordHasher().hash("not the stored one"), PasswordHasher().hash("x" * 12)
        )
        is False
    )

    assert _authority_rows(store) == before
    assert not store._connection.in_transaction
    assert before[2] == current


@pytest.mark.parametrize(
    "replacement",
    ("$2b$12$notargon", "$argon2id$ with spaces", "", "$argon2id$" + "x" * 2048),
)
def test_owner_verifier_replacement_refuses_what_activation_would_refuse(
    replacement: str,
) -> None:
    store, current = _verifier_store()
    before = _authority_rows(store)

    with pytest.raises(OwnerSettingsError, match="verifier is invalid"):
        store.replace_owner_verifier(current, replacement)

    assert _authority_rows(store) == before


@pytest.mark.parametrize(
    "statement",
    (
        "UPDATE owner_settings SET document=' '||document",
        "DELETE FROM owner_settings",
    ),
)
def test_owner_verifier_replacement_refuses_unavailable_authority(
    statement: str,
) -> None:
    store, current = _verifier_store()
    store._connection.execute(statement)
    store._connection.commit()

    with pytest.raises(OwnerSettingsError, match="owner settings are unavailable"):
        store.replace_owner_verifier(current, PasswordHasher().hash("x" * 12))

    assert not store._connection.in_transaction
    assert (
        store._connection.execute(
            "SELECT value FROM owner_setting_secrets "
            "WHERE field_id='owner.password.verifier'"
        ).fetchone()[0]
        == current
    )


def test_store_is_atomic_and_enforces_cas_and_secret_operations() -> None:
    store = _store()
    updated = _document(2)
    result = store.write(
        updated,
        1,
        (
            SecretWrite(
                field_id="provider.books.key",
                operation="set",
                value="provider-secret-5678",
            ),
        ),
    )
    assert result.document.revision == 2
    assert [value.field_id for value in result.secrets if value.configured] == [
        "connection.primary.key",
        "provider.books.key",
    ]
    with pytest.raises(OwnerSettingsError, match="stale"):
        store.write(_document(2), 1, ())
    next_document = result.document.model_copy(update={"revision": 3})
    with pytest.raises(OwnerSettingsError, match="operation"):
        store.write(
            next_document,
            2,
            (
                SecretWrite(
                    field_id="provider.books.key", operation="set", value="second"
                ),
            ),
        )
    with pytest.raises(OwnerSettingsError, match="required secret"):
        store.write(
            next_document,
            2,
            (SecretWrite(field_id="connection.primary.key", operation="clear"),),
        )
    assert store.read().document.revision == 2


@pytest.mark.parametrize("failed_ordinal", (0, 1))
def test_settings_addition_intents_share_the_settings_transaction(
    tmp_path: Path, failed_ordinal: int
) -> None:
    repository, store = _seed_full_store(tmp_path / "settings-intents.sqlite3")
    candidate = _settings_with_libraries(2, ("ebooks", "history", "poetry"))
    failed_name = ("history", "poetry")[failed_ordinal]
    repository._connection.execute(
        "CREATE TEMP TRIGGER fail_settings_intent BEFORE INSERT ON review_preparation_presentation "
        f"WHEN NEW.row_kind='deferred_enrollment' AND NEW.library_name='{failed_name}' "
        "BEGIN SELECT RAISE(ABORT,'synthetic intent failure'); END"
    )

    with pytest.raises(OwnerSettingsError, match="unavailable"):
        store.write(candidate, 1, (), accepted_at=100)

    assert repository._connection.in_transaction is False
    assert store.read().document.revision == 1
    assert repository._connection.execute(
        "SELECT COUNT(*) FROM review_preparation_presentation"
    ).fetchone() == (0,)
    repository._connection.execute("DROP TRIGGER fail_settings_intent")
    committed = store.write(candidate, 1, (), accepted_at=100)
    rows = repository._connection.execute(
        "SELECT library_name,ordinal,accepted_at,settings_revision "
        "FROM review_preparation_presentation WHERE row_kind='deferred_enrollment' "
        "ORDER BY ordinal,row_id"
    ).fetchall()
    trigger = repository._connection.execute(
        "SELECT accepted_count,first_accepted_at,last_accepted_at "
        "FROM review_preparation_presentation WHERE row_id='trigger:library_added'"
    ).fetchone()
    repository._connection.execute(
        "CREATE TEMP TRIGGER fail_settings_drain BEFORE INSERT ON review_preparation_scans "
        f"WHEN NEW.library_name='{failed_name}' "
        "BEGIN SELECT RAISE(ABORT,'synthetic drain failure'); END"
    )
    scope = (
        ("primary", "ebooks", "library-1", "f" * 64),
        ("primary", "history", "library-2", "f" * 64),
        ("primary", "poetry", "library-3", "f" * 64),
    )
    with pytest.raises(Exception, match="persistence failed"):
        repository.drain_library_additions(scope, 101)
    assert repository._connection.in_transaction is False
    assert repository._connection.execute(
        "SELECT COUNT(*) FROM review_preparation_scans"
    ).fetchone() == (0,)
    assert repository._connection.execute(
        "SELECT COUNT(*) FROM review_preparation_presentation "
        "WHERE row_kind='deferred_enrollment'"
    ).fetchone() == (2,)
    repository._connection.execute("DROP TRIGGER fail_settings_drain")
    repository.drain_library_additions(scope, 102)
    repository.drain_library_additions(scope, 103)
    promoted = repository._connection.execute(
        "SELECT COUNT(*) FROM review_preparation_scans"
    ).fetchone()
    requested = repository._connection.execute(
        "SELECT DISTINCT requested_at FROM review_preparation_scans"
    ).fetchall()
    deferred = repository._connection.execute(
        "SELECT COUNT(*) FROM review_preparation_presentation "
        "WHERE row_kind='deferred_enrollment'"
    ).fetchone()
    accepted = repository._connection.execute(
        "SELECT accepted_count FROM review_preparation_presentation "
        "WHERE row_id='trigger:library_added'"
    ).fetchone()
    repository.close()

    assert committed.document.revision == 2
    assert rows == [("history", 0, 100, 2), ("poetry", 1, 100, 2)]
    assert trigger == (2, 100, 100)
    assert promoted == (2,)
    assert requested == [(102,)]
    assert deferred == (0,)
    assert accepted == (2,)


@pytest.mark.parametrize("mixed", (False, True))
def test_settings_removal_cancels_undrained_intent_without_rewriting_survivor(
    tmp_path: Path, mixed: bool
) -> None:
    path = tmp_path / f"settings-removal-{mixed}.sqlite3"
    repository, store = _seed_full_store(path)
    added = ("ebooks", "history", "poetry") if mixed else ("ebooks", "history")
    store.write(_settings_with_libraries(2, added), 1, (), accepted_at=100)
    retained = ("ebooks", "poetry") if mixed else ("ebooks",)
    store.write(_settings_with_libraries(3, retained), 2, (), accepted_at=110)
    rows = repository._connection.execute(
        "SELECT library_name,ordinal,accepted_at,settings_revision "
        "FROM review_preparation_presentation WHERE row_kind='deferred_enrollment'"
    ).fetchall()
    trigger = repository._connection.execute(
        "SELECT accepted_count FROM review_preparation_presentation "
        "WHERE row_id='trigger:library_added'"
    ).fetchone()
    repository.close()

    reopened = open_repository(path, create=False)
    assert rows == ([("poetry", 0, 100, 2)] if mixed else [])
    assert trigger == ((2,) if mixed else None)
    presentation = reopened.preparation_presentation(111)
    assert (presentation is not None) is mixed
    reopened.close()


def test_paused_settings_addition_stays_visible_until_atomic_resume(
    tmp_path: Path,
) -> None:
    repository, store = _seed_full_store(tmp_path / "paused-settings-addition.sqlite3")
    repository.set_review_pipeline_paused(True, 90)
    store.write(
        _settings_with_libraries(2, ("ebooks", "history")),
        1,
        (),
        accepted_at=100,
    )
    scope = (
        ("primary", "ebooks", "library-1", "f" * 64),
        ("primary", "history", "library-2", "f" * 64),
    )
    blocked = repository.preparation_presentation(100)
    repository.drain_library_additions(scope, 101)
    assert repository._connection.execute(
        "SELECT COUNT(*) FROM review_preparation_scans"
    ).fetchone() == (0,)
    repository.resume_review_pipeline(scope, 102)
    promoted = repository.preparation_presentation(102)
    rows = repository._connection.execute(
        "SELECT row_kind,library_name FROM review_preparation_presentation "
        "WHERE row_kind IN ('enrollment','deferred_enrollment')"
    ).fetchall()
    accepted = repository._connection.execute(
        "SELECT accepted_count FROM review_preparation_presentation "
        "WHERE row_id='trigger:library_added'"
    ).fetchone()
    repository.close()

    assert blocked is not None and blocked.state.value == "blocked"
    assert not blocked.dismissible
    assert promoted is not None and promoted.state.value == "starting"
    assert rows == [("enrollment", "history")]
    assert accepted == (1,)


@pytest.mark.parametrize("dismissed", (False, True))
def test_settings_remove_and_readd_uses_intent_despite_terminal_scan_history(
    tmp_path: Path, dismissed: bool
) -> None:
    repository, store = _seed_full_store(
        tmp_path / f"settings-readd-{dismissed}.sqlite3", ("ebooks", "history")
    )
    scan = repository.request_review_scan(
        "primary",
        "ebooks",
        "library-1",
        "f" * 64,
        80,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    repository._connection.execute(
        "UPDATE review_preparation_scans SET state='completed',updated_at=81 WHERE scan_id=?",
        (scan.scan_id,),
    )
    refresh_preparation_presentation(repository._connection, 81)
    if dismissed:
        terminal = repository.preparation_presentation(81)
        assert terminal is not None
        repository.dismiss_preparation_presentation(terminal.run_id, 82)
    store.write(_settings_with_libraries(2, ("history",)), 1, (), accepted_at=90)
    store.write(
        _settings_with_libraries(3, ("ebooks", "history")),
        2,
        (),
        accepted_at=100,
    )
    intent = repository.preparation_presentation(100)
    repository.drain_library_additions(
        (
            ("primary", "ebooks", "library-1", "f" * 64),
            ("primary", "history", "library-2", "f" * 64),
        ),
        101,
    )
    progress = repository.review_pipeline_progress("primary", "ebooks")
    presentation = repository.preparation_presentation(101)
    accepted = repository._connection.execute(
        "SELECT accepted_count FROM review_preparation_presentation "
        "WHERE row_id='trigger:library_added'"
    ).fetchone()
    repository.close()

    assert intent is not None and intent.state.value == "blocked"
    assert progress is not None and progress.state == "queued"
    assert presentation is not None and presentation.run_id == intent.run_id
    assert accepted == (1,)


def test_settings_readd_preserves_same_run_terminal_completion_order(
    tmp_path: Path,
) -> None:
    repository, store = _seed_full_store(
        tmp_path / "settings-readd-completions.sqlite3", ("ebooks", "history")
    )
    for library, library_id, timestamp in (
        ("ebooks", "library-1", 80),
        ("history", "library-2", 81),
    ):
        repository.request_review_scan(
            "primary",
            library,
            library_id,
            "f" * 64,
            timestamp,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
    for index in range(2):
        discovery = repository.claim_review_pipeline_action(82 + index * 2)
        assert discovery is not None and discovery.stage == "discovery"
        repository.complete_review_discovery(
            discovery,
            1,
            f"{index + 1:064x}",
            (
                CatalogueEntry(
                    "primary",
                    discovery.library,
                    "library-1" if discovery.library == "ebooks" else "library-2",
                    f"item-{index}",
                    1,
                    f"Original {index}",
                    ("Example Author",),
                    True,
                    False,
                    "singular-supported",
                    f"{index + 10:064x}",
                    f"/item-{index}.epub",
                    "epub",
                    "books",
                ),
            ),
            83 + index * 2,
        )
    work_rows = repository._connection.execute(
        "SELECT work_id FROM review_preparation_work ORDER BY ordinal,work_id"
    ).fetchall()
    for index, (work_id,) in enumerate(work_rows):
        record_terminal_work(repository._connection, work_id, 90 + index)
        refresh_preparation_work(repository._connection, work_id, 90 + index)
    repository._connection.execute(
        "UPDATE review_preparation_scans SET state='completed',updated_at=92 "
        "WHERE library_name='ebooks'"
    )
    refresh_preparation_presentation(repository._connection, 92)
    repository.request_review_scan(
        "primary",
        "history",
        "library-2",
        "f" * 64,
        93,
        trigger=PreparationTrigger.MANUAL_SCAN,
    )
    before = repository._connection.execute(
        "SELECT display_name,work_outcome,completion_sequence,updated_at "
        "FROM review_preparation_presentation WHERE row_kind='work' "
        "ORDER BY completion_sequence"
    ).fetchall()
    before_view = repository.preparation_presentation(93)

    store.write(_settings_with_libraries(2, ("history",)), 1, (), accepted_at=94)
    store.write(
        _settings_with_libraries(3, ("ebooks", "history")),
        2,
        (),
        accepted_at=95,
    )
    validate_preparation_presentation(repository._connection)
    assert (
        repository._connection.execute(
            "SELECT display_name,work_outcome,completion_sequence,updated_at "
            "FROM review_preparation_presentation WHERE row_kind='work' "
            "ORDER BY completion_sequence"
        ).fetchall()
        == before
    )
    repository.drain_library_additions(
        (
            ("primary", "ebooks", "library-1", "f" * 64),
            ("primary", "history", "library-2", "f" * 64),
        ),
        96,
    )
    after = repository._connection.execute(
        "SELECT display_name,work_outcome,completion_sequence,updated_at "
        "FROM review_preparation_presentation WHERE row_kind='work' "
        "ORDER BY completion_sequence"
    ).fetchall()
    after_view = repository.preparation_presentation(96)
    repository.close()

    assert before == after
    assert before_view is not None and after_view is not None
    assert after_view.run_id == before_view.run_id
    assert after_view.passage == before_view.passage
    assert after_view.recent_completions == before_view.recent_completions
    assert after_view.throughput_per_minute > 0
    reopened = open_repository(
        tmp_path / "settings-readd-completions.sqlite3", create=False
    )
    assert reopened.preparation_presentation(96) == after_view
    reopened.close()


@pytest.mark.parametrize(
    "mutation",
    (
        "UPDATE review_preparation_presentation SET settings_revision=3 "
        "WHERE row_kind='deferred_enrollment'",
        "UPDATE review_preparation_presentation SET library_name='private-target' "
        "WHERE row_kind='deferred_enrollment'",
    ),
)
def test_deferred_settings_authority_corruption_is_value_free(
    tmp_path: Path, mutation: str
) -> None:
    path = tmp_path / "deferred-settings-corruption.sqlite3"
    repository, store = _seed_full_store(path)
    store.write(
        _settings_with_libraries(2, ("ebooks", "history")),
        1,
        (),
        accepted_at=100,
    )
    repository.close()
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute(mutation)
    connection.commit()
    connection.close()
    before = path.read_bytes()

    with pytest.raises(
        MetadataReportError, match="^database is unavailable or incompatible$"
    ) as raised:
        open_repository(path, create=False)

    assert raised.value.__cause__ is None
    assert raised.value.__context__ is None
    assert path.read_bytes() == before


def _edited(
    revision: int, change: Callable[[dict[str, Any]], object]
) -> OwnerSettingsDocument:
    """The seeded document at `revision` with its library on `books` alone,
    edited by `change`."""
    value = _settings_with_libraries(revision, ("ebooks",)).model_dump()
    value["libraries"][0]["provider_connections"] = ["books"]
    change(value)
    return OwnerSettingsDocument.model_validate(value)


def _add_open_library(value: dict[str, Any]) -> None:
    value["libraries"][0]["provider_connections"] = ["books", "open"]


def _store_with_scan(
    path: Path, state: str | None
) -> tuple[SQLiteMetadataReportRepository, OwnerSettingsStore]:
    """A store at revision 2 whose library uses one source and has a scan in
    `state`, or none."""
    seeded, store = _seed_full_store(path)
    repository = cast(SQLiteMetadataReportRepository, seeded)
    store.write(_edited(2, lambda _value: None), 1, (), accepted_at=70)
    if state is not None:
        repository.request_review_scan(
            "primary",
            "ebooks",
            "library-1",
            "f" * 64,
            80,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
        if state != "queued":
            repository._connection.execute(
                "UPDATE review_preparation_scans SET state=?,updated_at=81", (state,)
            )
            refresh_preparation_presentation(repository._connection, 81)
        repository._connection.commit()
    return repository, store


def _scan_rows(repository: SQLiteMetadataReportRepository) -> list[tuple[Any, ...]]:
    return repository._connection.execute(
        "SELECT state,producer_fingerprint,requested_at,updated_at,"
        "rescan_requested,source_added FROM review_preparation_scans"
    ).fetchall()


def _accepted_triggers(
    repository: SQLiteMetadataReportRepository,
) -> list[tuple[str, int]]:
    return repository._connection.execute(
        "SELECT trigger,accepted_count FROM review_preparation_presentation "
        "WHERE row_kind='trigger' ORDER BY trigger_ordinal"
    ).fetchall()


@pytest.mark.parametrize(
    ("state", "scans", "triggers"),
    [
        (None, [], []),
        # Asked for already and not started: the same scan, with its reason.
        ("queued", [("queued", "f" * 64, 100, 100, 0, 0)], [("manual_scan", 1)]),
        (
            "discovering",
            [("discovering", "f" * 64, 80, 100, 1, 0)],
            [("manual_scan", 1), ("source_added", 1)],
        ),
        (
            "processing",
            [("processing", "f" * 64, 80, 100, 1, 0)],
            [("manual_scan", 1), ("source_added", 1)],
        ),
        # Marked, for the start or Resume to request under the new producer.
        ("completed", [("completed", "f" * 64, 80, 81, 0, 1)], [("manual_scan", 1)]),
        (
            "completed_with_failures",
            [("completed_with_failures", "f" * 64, 80, 81, 0, 1)],
            [("manual_scan", 1)],
        ),
    ],
)
def test_a_save_that_gives_a_library_a_source_asks_for_its_scan(
    tmp_path: Path,
    state: str | None,
    scans: list[tuple[Any, ...]],
    triggers: list[tuple[str, int]],
) -> None:
    repository, store = _store_with_scan(tmp_path / "gained.sqlite3", state)
    store.write(_edited(3, _add_open_library), 2, (), accepted_at=100)

    assert _scan_rows(repository) == scans
    assert _accepted_triggers(repository) == triggers
    repository.close()


@pytest.mark.parametrize("state", ["processing", "completed"])
def test_a_save_whose_scan_request_fails_saves_nothing(
    tmp_path: Path, state: str
) -> None:
    repository, store = _store_with_scan(tmp_path / "refused.sqlite3", state)
    before = _scan_rows(repository), _accepted_triggers(repository)
    repository._connection.execute(
        "CREATE TEMP TRIGGER fail_source_scan BEFORE UPDATE OF rescan_requested,"
        "source_added ON review_preparation_scans "
        "BEGIN SELECT RAISE(ABORT,'synthetic scan request failure'); END"
    )

    with pytest.raises(OwnerSettingsError, match="unavailable"):
        store.write(_edited(3, _add_open_library), 2, (), accepted_at=100)

    assert repository._connection.in_transaction is False
    assert store.read().document.revision == 2
    assert (_scan_rows(repository), _accepted_triggers(repository)) == before
    repository.close()


def _add_unused_source(value: dict[str, Any]) -> None:
    value["providers"].insert(
        1, {"name": "inventaire", "adapter": "inventaire", "enabled": True}
    )


@pytest.mark.parametrize(
    ("change", "secrets"),
    [
        pytest.param(lambda _value: None, (), id="nothing"),
        pytest.param(
            lambda value: value["libraries"][0].update(provider_connections=[]),
            (),
            id="removed-source",
        ),
        pytest.param(_add_unused_source, (), id="source-no-library-uses"),
        pytest.param(
            lambda _value: None,
            (
                SecretWrite(
                    field_id="provider.books.key",
                    operation="replace",
                    value="another-secret-1234",
                ),
            ),
            id="key",
        ),
        pytest.param(
            lambda value: value["libraries"][0].update(languages=["de"]),
            (),
            id="languages",
        ),
    ],
)
def test_a_save_that_gives_no_library_a_source_asks_for_no_scan(
    tmp_path: Path,
    change: Callable[[dict[str, Any]], object],
    secrets: tuple[SecretWrite, ...],
) -> None:
    """A library's sources are always saved in name order, so no save can
    reorder them."""
    repository, store = _store_with_scan(tmp_path / "kept.sqlite3", "completed")
    before = _scan_rows(repository), _accepted_triggers(repository)

    store.write(_edited(3, change), 2, secrets, accepted_at=100)

    assert store.read().document.revision == 3
    assert (_scan_rows(repository), _accepted_triggers(repository)) == before
    repository.close()


def test_store_rejects_client_authored_restart_state() -> None:
    store = _store()
    forged = _document(2).model_copy(update={"pending_restart": ["libraries"]})

    with pytest.raises(OwnerSettingsError, match="restart state"):
        store.write(forged, 1, ())

    assert store.read().document.revision == 1


@pytest.mark.parametrize("field", ("mount", "policy_override"))
def test_store_rejects_non_settings_owned_library_mutation(field: str) -> None:
    store = _store()
    value = _document(2).model_dump()
    value["libraries"][0][field] = (
        "other"
        if field == "mount"
        else {"options": {"date_precision": "full_date"}, "destinations": {}}
    )

    with pytest.raises(OwnerSettingsError, match="settings document is invalid"):
        store.write(OwnerSettingsDocument.model_validate(value), 1, ())

    assert store.read().document.libraries[0].mount == "books"
    assert store.read().document.libraries[0].policy_override is None


def test_store_rejects_display_name_mutation_outside_setup() -> None:
    store = _store()
    value = _document(2).model_dump()
    value["libraries"][0]["display_name"] = "Changed in a raw PATCH"

    with pytest.raises(OwnerSettingsError, match="settings document is invalid"):
        store.write(OwnerSettingsDocument.model_validate(value), 1, ())

    assert store.read().document.libraries[0].display_name is None


def test_store_managed_fields_are_live_without_restart_debt() -> None:
    store = _store()
    changed = _document(2).model_copy(update={"provider_recovery_generation": 2})
    result = store.write(changed, 1, ())
    assert result.document.pending_restart == []
    assert (
        next(
            item
            for item in result.fields
            if item.field_id == "provider_recovery_generation"
        ).apply_effect
        == "applied_live"
    )
    live = result.document.model_copy(
        update={"revision": 3, "reduced_motion": "always_reduced"}
    )
    result = store.write(live, 2, ())
    assert result.document.pending_restart == []


def test_runtime_activation_requires_complete_authority_and_ack_clears_applied_debt() -> (
    None
):
    store = _store()
    connection = store._connection
    connection.execute(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        ("owner.password.verifier", "$argon2id$synthetic"),
    )
    connection.commit()
    staged = _document(2).model_copy(
        update={"provider_recovery_generation": 2, "pending_restart": ["providers"]}
    )
    connection.execute(
        "UPDATE owner_settings SET revision=?,document=? WHERE singleton=1",
        (2, _canonical_json(staged.model_dump())),
    )
    connection.commit()

    view, credentials, verifier = store.activate_runtime()

    assert view.document.pending_restart == ["providers"]
    assert credentials == {"connection.primary.key": "target-secret-1234"}
    assert verifier == "$argon2id$synthetic"
    store.acknowledge_runtime(view.document.revision)
    acknowledged = store.read()
    assert acknowledged.document.pending_restart == []
    assert acknowledged.document.revision == 3
    with pytest.raises(OwnerSettingsError, match="stale"):
        store.write(_document(3), 2, ())


def test_runtime_acknowledgement_noop_and_fault_preserve_revision_parity() -> None:
    store = _store()
    store.acknowledge_runtime(1)
    assert store.read().document.revision == 1
    staged = _document(2).model_copy(update={"pending_restart": ["providers"]})
    store._connection.execute(
        "UPDATE owner_settings SET revision=?,document=? WHERE singleton=1",
        (2, _canonical_json(staged.model_dump())),
    )
    store._connection.execute(
        "CREATE TRIGGER reject_owner_settings_ack BEFORE UPDATE ON owner_settings "
        "BEGIN SELECT RAISE(ABORT,'synthetic'); END"
    )
    store._connection.commit()

    with pytest.raises(OwnerSettingsError, match="unavailable"):
        store.acknowledge_runtime(2)

    stored_revision, encoded = store._connection.execute(
        "SELECT revision,document FROM owner_settings"
    ).fetchone()
    assert stored_revision == 2
    assert OwnerSettingsDocument.model_validate_json(encoded).revision == 2
    assert OwnerSettingsDocument.model_validate_json(encoded).pending_restart == [
        "providers"
    ]


def test_write_returns_prevalidated_commit_without_post_commit_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _store()
    monkeypatch.setattr(
        store,
        "read",
        lambda: (_ for _ in ()).throw(OwnerSettingsError("synthetic read failure")),
    )

    committed = store.write(_document(2), 1, ())

    assert committed.document.revision == 2
    stored_revision, encoded = store._connection.execute(
        "SELECT revision,document FROM owner_settings"
    ).fetchone()
    assert stored_revision == 2
    assert OwnerSettingsDocument.model_validate_json(encoded).revision == 2


def test_runtime_activation_refuses_missing_owner_verifier() -> None:
    with pytest.raises(OwnerSettingsError, match="unavailable"):
        _store().activate_runtime()


def test_disabled_provider_credentials_are_retained_until_explicit_clear() -> None:
    store = _store()
    first = store.write(
        _document(2),
        1,
        (
            SecretWrite(
                field_id="provider.books.key",
                operation="set",
                value="google-secret-1234",
            ),
        ),
    )
    disabled = first.document.model_dump()
    disabled["revision"] = 3
    disabled["providers"][0]["enabled"] = False
    disabled["providers"][0]["cover_enabled"] = False
    disabled["libraries"][0]["provider_connections"] = ["open"]
    result = store.write(OwnerSettingsDocument.model_validate(disabled), 2, ())
    assert [item.field_id for item in result.secrets if item.configured] == [
        "connection.primary.key",
        "provider.books.key",
    ]
    store._connection.execute(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        ("owner.password.verifier", "$argon2id$synthetic"),
    )
    store._connection.commit()
    _, runtime_credentials, _ = store.activate_runtime()
    assert runtime_credentials == {"connection.primary.key": "target-secret-1234"}

    disabled_replacement = result.document.model_dump()
    disabled_replacement["revision"] = 4
    replaced = store.write(
        OwnerSettingsDocument.model_validate(disabled_replacement),
        3,
        (
            SecretWrite(
                field_id="provider.books.key",
                operation="replace",
                value="replacement-secret-5678",
            ),
        ),
    )
    assert (
        next(
            item.indicator
            for item in replaced.secrets
            if item.field_id == "provider.books.key"
        )
        == "Configured · ····5678"
    )

    reenabled = replaced.document.model_dump()
    reenabled["revision"] = 5
    reenabled["providers"][0]["enabled"] = True
    reenabled["libraries"][0]["provider_connections"] = ["open"]
    restored = store.write(OwnerSettingsDocument.model_validate(reenabled), 4, ())
    assert restored.document.libraries[0].provider_connections == ["open"]

    disabled_again = restored.document.model_dump()
    disabled_again["revision"] = 6
    disabled_again["providers"][0]["enabled"] = False
    cleared = store.write(
        OwnerSettingsDocument.model_validate(disabled_again),
        5,
        (SecretWrite(field_id="provider.books.key", operation="clear"),),
    )
    assert [item.field_id for item in cleared.secrets if item.configured] == [
        "connection.primary.key"
    ]


def test_enabled_hardcover_requires_a_key() -> None:
    store = _store()
    result = store.read()

    hardcover = result.document.model_dump()
    hardcover["revision"] = 2
    hardcover["providers"] = [
        {
            "name": "hardcover",
            "adapter": "hardcover",
            "enabled": True,
            "cover_enabled": False,
        }
    ]
    hardcover["libraries"][0]["provider_connections"] = ["hardcover"]
    connection = store._connection
    connection.execute(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        ("owner.password.verifier", "$argon2id$synthetic"),
    )
    connection.commit()
    with pytest.raises(OwnerSettingsError, match="required secret"):
        store.write(OwnerSettingsDocument.model_validate(hardcover), 1, ())

    stored = store.write(
        OwnerSettingsDocument.model_validate(hardcover),
        1,
        (
            SecretWrite(
                field_id="provider.hardcover.key",
                operation="set",
                value="hardcover-secret-1234",
            ),
        ),
    )
    _, credentials, _ = store.activate_runtime()
    assert credentials == {
        "connection.primary.key": "target-secret-1234",
        "provider.hardcover.key": "hardcover-secret-1234",
    }
    assert stored.document.revision == 2


def test_store_rejects_new_association_to_a_disabled_provider() -> None:
    value = _document().model_dump()
    value["revision"] = 2
    value["providers"][0]["enabled"] = False
    value["providers"][0]["cover_enabled"] = False

    with pytest.raises(OwnerSettingsError, match="references"):
        _store().write(OwnerSettingsDocument.model_validate(value), 1, ())


def test_legacy_disabled_association_loads_suppressed_and_canonicalises_on_save() -> (
    None
):
    store = _store()
    legacy = _document().model_dump()
    legacy["providers"][0]["enabled"] = False
    legacy["providers"][0]["cover_enabled"] = False
    legacy_document = OwnerSettingsDocument.model_validate(legacy)
    encoded = _canonical_json(legacy_document.model_dump())
    store._connection.execute(
        "UPDATE owner_settings SET document=? WHERE singleton=1", (encoded,)
    )
    store._connection.execute(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        ("provider.books.key", "google-secret-1234"),
    )
    store._connection.execute(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        ("owner.password.verifier", "$argon2id$synthetic"),
    )
    store._connection.commit()

    view = store.read()

    assert view.document.libraries[0].provider_connections == ["open"]
    assert store.read_document() == view.document
    assert store._connection.execute(
        "SELECT document FROM owner_settings WHERE singleton=1"
    ).fetchone() == (encoded,)
    _, runtime_credentials, _ = store.activate_runtime()
    assert runtime_credentials == {"connection.primary.key": "target-secret-1234"}

    candidate = view.document.model_copy(update={"revision": 2})
    snapshot, candidate_credentials, _ = store.activation_snapshot(candidate, 1, ())
    assert snapshot.document.libraries[0].provider_connections == ["open"]
    assert candidate_credentials == {"connection.primary.key": "target-secret-1234"}
    saved = store.write(candidate, 1, ())
    stored = OwnerSettingsDocument.model_validate_json(
        store._connection.execute(
            "SELECT document FROM owner_settings WHERE singleton=1"
        ).fetchone()[0]
    )
    assert stored.libraries[0].provider_connections == ["open"]

    reenabled_value = saved.document.model_dump()
    reenabled_value["revision"] = 3
    reenabled_value["providers"][0]["enabled"] = True
    reenabled = store.write(
        OwnerSettingsDocument.model_validate(reenabled_value), 2, ()
    )
    assert reenabled.document.libraries[0].provider_connections == ["open"]
    _, reenabled_credentials, _ = store.activate_runtime()
    assert reenabled_credentials == {
        "connection.primary.key": "target-secret-1234",
        "provider.books.key": "google-secret-1234",
    }


def test_store_rejects_unknown_or_duplicate_secret_writes_without_mutation() -> None:
    store = _store()
    update = _document(2)
    with pytest.raises(OwnerSettingsError, match="operation"):
        store.write(
            update,
            1,
            (
                SecretWrite(
                    field_id="provider.unknown.key",
                    operation="set",
                    value="secret-1234",
                ),
            ),
        )
    with pytest.raises(OwnerSettingsError, match="operation"):
        store.write(
            update,
            1,
            (
                SecretWrite(
                    field_id="provider.books.key", operation="set", value="secret-1234"
                ),
                SecretWrite(field_id="provider.books.key", operation="clear"),
            ),
        )
    assert store.read().document.revision == 1


def test_file_authority_is_fully_locked_without_store_state() -> None:
    repository = FileOwnerSettingsRepository(_document())
    assert repository.read().authority == "file"
    assert all(item.managed_by_file for item in repository.read().fields)
    with pytest.raises(OwnerSettingsError, match="locked"):
        repository.write(_document(2), 1, ())


@pytest.mark.parametrize("fail_commit", [False, True])
def test_policy_publication_stays_old_until_admitted_settings_commit_finishes(
    tmp_path: Path,
    fail_commit: bool,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from mechanical_librarian.application.operation_admission import OperationAdmission

    entered = threading.Event()
    release = threading.Event()

    class HeldCommit(sqlite3.Connection):
        armed = False

        def commit(self) -> None:
            if self.armed:
                entered.set()
                assert release.wait(5)
                if fail_commit:
                    raise sqlite3.OperationalError("synthetic commit fault")
            super().commit()

    path = tmp_path / "settings.sqlite"
    connection = sqlite3.connect(path, check_same_thread=False, factory=HeldCommit)
    store = _store(connection)
    admission = OperationAdmission()
    store.bind_operation_admission(admission, RLock())
    previous, changed = CoverPolicy(), CoverPolicy(True, True, True)
    bound: list[tuple[str, str]] = []

    def identity():
        assert not admission.held
        return None

    service = CoverConsiderationService(
        cast("CoverConsiderationStore", object()),
        read_preview=lambda *_: b"",
        read_preview_digest=lambda _: b"",
        clock=lambda: 0,
        policy=previous,
        reviewer_identity=identity,
        bind_policy=lambda *value: bound.append(value),
    )
    service.update_policy(previous)
    before = service.current_authority()
    context = service.policy_update(changed, WorkIdentityLevel.IDENTIFIER)
    assert service.current_authority() == before
    connection.armed = True
    try:
        with ThreadPoolExecutor(2) as pool:
            pending = pool.submit(store.write, _cover_document(2), 1, (), context)
            try:
                assert entered.wait(5)
                assert service.current_authority() == before
                with sqlite3.connect(path) as observer:
                    assert observer.execute(
                        "SELECT revision FROM owner_settings"
                    ).fetchone() == (1,)
                queued = pool.submit(store.read)
                with admission._condition:
                    assert admission._condition.wait_for(
                        lambda: len(admission._waiting) == 1, timeout=5
                    )
                assert not queued.done()
            finally:
                release.set()
            if fail_commit:
                with pytest.raises(OwnerSettingsError, match="unavailable"):
                    pending.result(5)
            else:
                assert pending.result(5).document.revision == 2
            assert queued.result(5).document.revision == (1 if fail_commit else 2)
        assert service._policy is (previous if fail_commit else changed)
        assert service.current_authority() == bound[-1][:2]
        assert not admission.held
    finally:
        release.set()
        connection.close()


def test_stale_prepared_policy_context_cannot_restore_a_later_publication() -> None:
    from mechanical_librarian.application.cover_consideration import (
        CoverConsiderationError,
    )

    service = CoverConsiderationService(
        cast("CoverConsiderationStore", object()),
        read_preview=lambda *_: b"",
        read_preview_digest=lambda _: b"",
        clock=lambda: 0,
    )
    abandoned = service.policy_update(
        CoverPolicy(True, False, False), WorkIdentityLevel.IDENTIFIER
    )
    later = CoverPolicy(False, True, False)
    with service.policy_update(later, WorkIdentityLevel.IDENTIFIER):
        pass
    authority = service.current_authority()
    with pytest.raises(CoverConsiderationError, match="stale"), abandoned:
        pytest.fail("stale context entered")
    assert service._policy is later
    assert service.current_authority() == authority


def test_cover_authority_pair_refuses_policy_change_during_external_identity_capture() -> (
    None
):
    from mechanical_librarian.application.cover_consideration import (
        CoverConsiderationError,
    )

    armed = False
    previous, changed = CoverPolicy(), CoverPolicy(True, True, True)

    def identity():
        if armed:
            service._policy = changed
        return None

    service = CoverConsiderationService(
        cast("CoverConsiderationStore", object()),
        read_preview=lambda *_: b"",
        read_preview_digest=lambda _: b"",
        clock=lambda: 0,
        policy=previous,
        reviewer_identity=identity,
    )
    before = service.current_authority()
    armed = True
    with pytest.raises(CoverConsiderationError, match="stale"):
        service.current_authority()
    armed = False
    after = service.current_authority()
    assert before[0] != after[0] and before[1] != after[1]


def test_cover_authority_holds_when_a_save_republishes_the_same_policy() -> None:
    """A read under way outlives a save that leaves the cover policy alone (#2627)."""
    armed = False

    def identity():
        if armed:
            service._policy = CoverPolicy(True, False, False)
        return None

    service = CoverConsiderationService(
        cast("CoverConsiderationStore", object()),
        read_preview=lambda *_: b"",
        read_preview_digest=lambda _: b"",
        clock=lambda: 0,
        policy=CoverPolicy(True, False, False),
        reviewer_identity=identity,
    )
    before = service.current_authority()
    armed = True
    assert service.current_authority() == before


def test_taste_switching_is_stored_closed_and_applied_live() -> None:
    """#1372 PR 5 K3: Suggest only by default; Automatic round-trips."""
    store = _store()
    assert store.read().document.cover_preferences.taste_switching == "suggest_only"
    value = _document(2).model_dump()
    value["cover_preferences"]["taste_switching"] = "automatic"
    store.write(OwnerSettingsDocument.model_validate(value), 1, ())
    assert store.read().document.cover_preferences.taste_switching == "automatic"
    field = next(
        item
        for item in store.read().fields
        if item.field_id == "cover_preferences.taste_switching"
    )
    assert (field.managed_by_file, field.apply_effect) == (False, "applied_live")
    for bad in ("Automatic", "off", True, None):
        value["cover_preferences"]["taste_switching"] = bad
        with pytest.raises(ValidationError):
            OwnerSettingsDocument.model_validate(value)


@pytest.mark.parametrize("value", [0, 0.0], ids=["zero", "zero_point_zero"])
def test_a_number_is_not_a_providers_constant_cover_setting(value: float) -> None:
    """A `Literal[False]` compares by equality, which 0 and 0.0 pass; the
    stored document and the browser's settings body admit the boolean alone."""
    from mechanical_librarian.interfaces.web.app import _OwnerSettingsDocumentCopy

    document = _document().model_dump()
    document["providers"][0]["cover_enabled"] = False
    OwnerSettingsDocument.model_validate(document)
    document["providers"][0]["cover_enabled"] = value
    with pytest.raises(ValidationError):
        OwnerSettingsDocument.model_validate(document)
    del document["schema_version"]
    with pytest.raises(ValidationError):
        _OwnerSettingsDocumentCopy.model_validate(document)
