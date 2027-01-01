from __future__ import annotations

import signal
import sqlite3
import subprocess
import sys
import threading
from _thread import RLock
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Never, cast

import pytest

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
    ReviewerAccessStoreError,
)
from mechanical_librarian.adapters.persistence.schema import _create_schema
from mechanical_librarian.adapters.persistence.transactions import TransactionScope
from mechanical_librarian.application.reviewer_access import (
    OpenedQuestion,
    QuestionRefusal,
)
from mechanical_librarian.application.reviewer_spending import MAX_QUESTION_COST
from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    OpenAITaskSelection,
    OpenRouterTaskSelection,
    ReviewerAccessDocument,
)


def _document(revision: int, model: str = "example/vision") -> ReviewerAccessDocument:
    return ReviewerAccessDocument.model_validate(
        {
            "schema_version": REVIEWER_ACCESS_SCHEMA,
            "revision": revision,
            "cover_observation": {"engine": "openrouter", "model": model},
        }
    )


_OPENROUTER = frozenset({"openrouter"})


def _off(revision: int) -> ReviewerAccessDocument:
    return ReviewerAccessDocument(
        schema_version=REVIEWER_ACCESS_SCHEMA, revision=revision
    )


def _store() -> ReviewerAccessStore:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,document TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,1,?)",
        (
            f'{{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,"cover_taste_judge":null,"description_metadata":null,"description_rewrite":null,"judge_metadata":null,"revision":1,"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}',
        ),
    )
    return ReviewerAccessStore(connection)


class _ReleaseInterruptionLock:
    def __init__(
        self, fault: BaseException, *, before_effect: bool, fault_depth: int
    ) -> None:
        self.lock = RLock()
        self.fault = fault
        self.before_effect = before_effect
        self.fault_depth = fault_depth
        self.armed = False

    def acquire(self) -> None:
        self.lock.acquire()

    def release(self) -> None:
        if (
            self.armed
            and self.before_effect
            and self.lock._recursion_count() == self.fault_depth
        ):
            self.armed = False
            raise self.fault
        self.lock.release()
        if self.armed and self.lock._recursion_count() == self.fault_depth - 1:
            self.armed = False
            raise self.fault

    def _recursion_count(self) -> int:
        return self.lock._recursion_count()


def _interrupt(fault: BaseException) -> Never:
    raise fault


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


@contextmanager
def _connection_store() -> Iterator[tuple[sqlite3.Connection, ReviewerAccessStore]]:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER,revision INTEGER,document TEXT)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT,value TEXT)"
    )
    connection.execute(
        "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,1,?)",
        (
            f'{{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,"cover_taste_judge":null,"description_metadata":null,"description_rewrite":null,"judge_metadata":null,"revision":1,"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}',
        ),
    )
    try:
        yield connection, ReviewerAccessStore(connection)
    finally:
        connection.close()


def test_absent_current_document_reads_as_no_reviewer_and_is_created_by_first_write() -> (
    None
):
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,document TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
    )
    store = ReviewerAccessStore(connection)
    assert store.read()[0].cover_observation is None
    assert store.replace(_document(2), 1)[0].revision == 2


def test_atomic_replace_and_clear_never_expose_the_openrouter_secret() -> None:
    store = _store()
    saved, configured = store.replace(
        _document(2), 1, secret=("openrouter", "secret-key")
    )
    assert saved.revision == 2
    assert configured == _OPENROUTER
    assert store.read() == (saved, _OPENROUTER)
    cleared, configured = store.replace(_off(3), 2, clear="openrouter")
    assert cleared.revision == 3
    assert configured == frozenset()


@pytest.mark.parametrize("fault_type", (KeyboardInterrupt, SystemExit))
def test_reviewer_replace_body_process_control_rolls_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault_type: type[BaseException],
) -> None:
    database = tmp_path / "reviewer.sqlite3"
    connection = sqlite3.connect(database, isolation_level=None)
    _create_schema(connection)
    lock = _ReleaseInterruptionLock(
        SystemExit("unused"), before_effect=False, fault_depth=1
    )
    store = ReviewerAccessStore(connection, cast(RLock, lock))
    fault = fault_type("private reviewer body")
    before = list(connection.iterdump())
    monkeypatch.setattr(store, "_snapshot", lambda: _interrupt(fault))

    with pytest.raises(fault_type) as raised:
        store.replace(_document(2), 1, secret=("openrouter", "secret-key"))

    assert raised.value is fault
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert not connection.in_transaction
    assert list(connection.iterdump()) == before
    assert lock._recursion_count() == 0
    _assert_lock_available(lock)
    second = sqlite3.connect(database, isolation_level=None, timeout=0)
    second.execute("BEGIN IMMEDIATE")
    second.rollback()
    second.close()
    connection.close()


@pytest.mark.parametrize("fault_type", (KeyboardInterrupt, SystemExit))
@pytest.mark.parametrize("before_effect", (False, True))
def test_reviewer_replace_commit_release_propagates_process_control(
    fault_type: type[BaseException], before_effect: bool
) -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,document TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,1,?)",
        (
            f'{{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,"cover_taste_judge":null,"description_metadata":null,"description_rewrite":null,"judge_metadata":null,"revision":1,"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}',
        ),
    )
    fault = fault_type("private reviewer commit release")
    lock = _ReleaseInterruptionLock(fault, before_effect=before_effect, fault_depth=1)
    store = ReviewerAccessStore(connection, cast(RLock, lock))
    lock.armed = True

    with pytest.raises(fault_type) as raised:
        store.replace(_document(2), 1, secret=("openrouter", "secret-key"))

    assert raised.value is fault
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert not connection.in_transaction
    assert store.read() == (_document(2), _OPENROUTER)
    assert lock._recursion_count() == 0
    _assert_lock_available(lock)
    connection.close()


@pytest.mark.parametrize("fault_type", (KeyboardInterrupt, SystemExit))
@pytest.mark.parametrize("before_effect", (False, True))
def test_nested_reviewer_read_release_preserves_outer_authority(
    fault_type: type[BaseException], before_effect: bool
) -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,document TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,1,?)",
        (
            f'{{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,"cover_taste_judge":null,"description_metadata":null,"description_rewrite":null,"judge_metadata":null,"revision":1,"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}',
        ),
    )
    fault = fault_type("private nested reviewer read release")
    lock = _ReleaseInterruptionLock(fault, before_effect=before_effect, fault_depth=2)
    store = ReviewerAccessStore(connection, cast(RLock, lock))
    transaction = TransactionScope(
        connection, "nested_reviewer_read", serialization_lock=cast(RLock, lock)
    )
    transaction.begin()
    connection.execute(
        "INSERT INTO reviewer_access_secrets(field_id,value) VALUES('openrouter.api_key','secret-key')"
    )
    lock.armed = True

    with pytest.raises(fault_type) as raised:
        try:
            store.read()
        except BaseException as error:
            transaction.rollback()
            raise error from None

    assert raised.value is fault
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert not connection.in_transaction
    assert connection.execute("SELECT * FROM reviewer_access_secrets").fetchall() == []
    assert lock._recursion_count() == 0
    _assert_lock_available(lock)
    connection.close()


def test_compare_and_swap_refuses_a_lost_writer() -> None:
    store = _store()
    store.replace(_document(2), 1)
    with pytest.raises(ReviewerAccessStoreError, match="stale"):
        store.replace(_document(2), 1)


@pytest.mark.parametrize(
    "mutation",
    (
        "DELETE FROM reviewer_access",
        "UPDATE reviewer_access SET revision=x'31'",
        "UPDATE reviewer_access SET document='{}'",
        f'INSERT INTO reviewer_access VALUES(1,1,\'{{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,"cover_taste_judge":null,"description_metadata":null,"description_rewrite":null,"judge_metadata":null,"revision":1,"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}\')',
    ),
)
def test_corrupt_duplicate_or_missing_singleton_state_fails_closed(
    mutation: str,
) -> None:
    with _connection_store() as (connection, store):
        connection.execute(mutation)
        if mutation == "DELETE FROM reviewer_access":
            connection.execute(
                "INSERT INTO reviewer_access_secrets VALUES('openrouter.api_key','secret-key')"
            )
        with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
            store.read()


@pytest.mark.parametrize(
    "rows",
    (
        (("unexpected", "secret-key"),),
        (("openrouter.api_key", ""),),
        (("openrouter.api_key", "secret-key"), ("openrouter.api_key", "other")),
    ),
)
def test_corrupt_or_duplicate_secret_rows_fail_closed(
    rows: tuple[tuple[str, str], ...],
) -> None:
    with _connection_store() as (connection, store):
        connection.executemany("INSERT INTO reviewer_access_secrets VALUES(?,?)", rows)
        with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
            store.read()


def test_stale_compare_and_swap_rolls_back_secret_replacement() -> None:
    with _connection_store() as (connection, store):
        connection.execute(
            "INSERT INTO reviewer_access_secrets VALUES('openrouter.api_key','original')"
        )
        with pytest.raises(ReviewerAccessStoreError, match="stale"):
            store.replace(_document(3), 2, secret=("openrouter", "replacement"))
        assert connection.execute(
            "SELECT value FROM reviewer_access_secrets"
        ).fetchall() == [("original",)]


def test_secret_write_failure_rolls_back_document_replacement() -> None:
    store = _store()
    connection = store._connection
    connection.execute(
        "CREATE TRIGGER reject_reviewer_secret BEFORE INSERT ON reviewer_access_secrets "
        "BEGIN SELECT RAISE(ABORT,'refused'); END"
    )
    with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
        store.replace(_document(2), 1, secret=("openrouter", "secret-key"))
    document, configured = store.read()
    assert document.revision == 1
    assert configured == frozenset()


def test_public_projection_never_contains_the_secret_value() -> None:
    store = _store()
    saved, configured = store.replace(
        _document(2), 1, secret=("openrouter", "secret-key")
    )
    assert configured == _OPENROUTER
    assert "secret-key" not in saved.model_dump_json()
    assert "secret-key" not in repr(store.read())


def test_independent_connections_never_mix_document_and_secret_snapshots(
    tmp_path: Path,
) -> None:
    path = tmp_path / "reviewer.sqlite3"
    writer_connection = sqlite3.connect(
        path, isolation_level=None, check_same_thread=False
    )
    writer_connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,document TEXT NOT NULL)"
    )
    writer_connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
    )
    reader_connection = sqlite3.connect(path, isolation_level=None)
    writer = ReviewerAccessStore(writer_connection)
    reader = ReviewerAccessStore(reader_connection)
    writer.replace(_document(2, "example/model-a"), 1, secret=("openrouter", "key-a"))
    finished = threading.Event()

    def replace_repeatedly() -> None:
        revision = 2
        for index in range(80):
            suffix = "b" if index % 2 == 0 else "a"
            writer.replace(
                _document(revision + 1, f"example/model-{suffix}"),
                revision,
                secret=("openrouter", f"key-{suffix}"),
            )
            revision += 1
        finished.set()

    thread = threading.Thread(target=replace_repeatedly)
    thread.start()
    while not finished.is_set():
        document, keys = reader.snapshot()
        assert isinstance(document.cover_observation, OpenRouterTaskSelection)
        key = keys["openrouter"]
        assert (
            document.cover_observation.model.rsplit("-", 1)[1] == key.rsplit("-", 1)[1]
        )
    thread.join(timeout=2)
    assert not thread.is_alive()


def test_exact_predecessor_empty_reviewer_table_is_rejected_without_mutation():
    from mechanical_librarian.adapters.persistence.schema import (
        _register_casefold,
        _validate_schema,
    )
    from mechanical_librarian.application.metadata_report import MetadataReportError

    connection = sqlite3.connect(":memory:", isolation_level=None)
    _register_casefold(connection)
    _create_schema(connection)
    _validate_schema(connection)
    connection.execute("DROP TABLE reviewer_access")
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY NOT NULL CHECK(singleton=1),revision INTEGER NOT NULL CHECK(revision>=1),document TEXT NOT NULL CHECK(typeof(document)='text' AND length(CAST(document AS BLOB)) BETWEEN 2 AND 262144))"
    )
    before = tuple(connection.iterdump())
    with pytest.raises(MetadataReportError):
        _validate_schema(connection)
    assert tuple(connection.iterdump()) == before
    connection.close()


def test_predecessor_description_price_document_reads_as_current() -> None:
    predecessor = (
        '{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,'
        '"cover_taste_judge":null,"description_metadata":'
        '{"completion_price":"0.000002","model":"example/b","observed_at":1,'
        '"prompt_price":"0.000001","request_price":"0","structured_outputs":true,'
        '"text_input":true,"text_output":true},"description_rewrite":'
        '{"engine":"openrouter","model":"example/b"},"judge_metadata":null,"revision":2,'
        f'"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}'
    )
    unpriced = predecessor.replace('"request_price":"0"', '"request_price":null')
    keyless = predecessor.replace('"request_price":"0",', "")

    def stored(payload: str) -> ReviewerAccessStore:
        connection = sqlite3.connect(":memory:", isolation_level=None)
        connection.execute(
            "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,document TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,2,?)",
            (payload,),
        )
        return ReviewerAccessStore(connection)

    for payload, request_price in ((predecessor, "0"), (unpriced, None)):
        document, configured = stored(payload).read()
        assert document.description_metadata is not None
        assert document.description_metadata.request_price == request_price
        assert not configured
        assert _canonical_json(document.model_dump()) == payload
    with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
        stored(keyless).read()


def _store_with(payload: str) -> ReviewerAccessStore:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute(
        "CREATE TABLE reviewer_access (singleton INTEGER PRIMARY KEY CHECK(singleton=1),revision INTEGER NOT NULL,document TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE reviewer_access_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO reviewer_access(singleton,revision,document) VALUES(1,2,?)",
        (payload,),
    )
    return ReviewerAccessStore(connection)


def test_taste_selection_round_trips_and_v5_is_refused() -> None:
    """reviewer-access-v7 stores the taste task on any engine (#1372)."""
    current = (
        '{"cover_metadata":null,"cover_observation":null,"cover_taste_build":'
        '{"engine":"openrouter","model":"example/vision"},"cover_taste_judge":null,'
        '"description_metadata":null,"description_rewrite":null,"judge_metadata":null,'
        '"revision":2,'
        f'"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":'
        '{"completion_price":null,"image_price":"0.0048","model":"example/vision",'
        '"observed_at":1,"prompt_price":"0.000003","request_price":null}}'
    )
    document, _configured = _store_with(current).read()
    assert isinstance(document.cover_taste_build, OpenRouterTaskSelection)
    assert document.cover_taste_build.model == "example/vision"
    assert _canonical_json(document.model_dump()) == current
    lab = (
        '{"cover_metadata":null,"cover_observation":null,"cover_taste_build":'
        '{"engine":"openai","family":"gpt_sol"},"cover_taste_judge":null,'
        '"description_metadata":null,'
        '"description_rewrite":null,"judge_metadata":null,"revision":2,'
        f'"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}'
    )
    document, _configured = _store_with(lab).read()
    assert document.cover_taste_build == OpenAITaskSelection(
        engine="openai", family="gpt_sol"
    )
    assert _canonical_json(document.model_dump()) == lab
    # A v5 reader knows no judge task, so v5 is refused whole (#1372 PR 4).
    for frozen in (
        current.replace(REVIEWER_ACCESS_SCHEMA, "reviewer-access-v5"),
        '{"cover_metadata":null,"cover_observation":null,"description_metadata":null,'
        '"description_rewrite":null,"judge_metadata":null,"revision":2,"schema_version":"reviewer-access-v3"}',
    ):
        with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
            _store_with(frozen).read()
    # Taste prices beside a lab selection, and a Codex selection, are refused.
    with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
        _store_with(
            lab.replace('{"engine":"openai","family":"gpt_sol"}', '{"engine":"codex"}')
        ).read()
    with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
        _store_with(
            lab.replace(
                '"taste_metadata":null',
                '"taste_metadata":{"completion_price":null,"image_price":null,'
                '"model":"example/vision","observed_at":1,"prompt_price":null,'
                '"request_price":null}',
            )
        ).read()
    # Taste prices for another model than the selected one are refused.
    with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
        _store_with(
            current.replace(
                '"model":"example/vision","observed_at"',
                '"model":"example/other","observed_at"',
            )
        ).read()


def test_judge_selection_round_trips_on_any_engine() -> None:
    """reviewer-access-v7 stores the suggestion task beside the builder's,
    with prices only for its own OpenRouter model (#1372 PR 4)."""
    openrouter = (
        '{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,'
        '"cover_taste_judge":{"engine":"openrouter","model":"example/judge"},'
        '"description_metadata":null,"description_rewrite":null,"judge_metadata":'
        '{"completion_price":null,"image_price":"0.0048","model":"example/judge",'
        '"observed_at":1,"prompt_price":"0.000003","request_price":null},'
        f'"revision":2,"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}'
    )
    document, _configured = _store_with(openrouter).read()
    assert document.cover_taste_judge == OpenRouterTaskSelection(
        engine="openrouter", model="example/judge"
    )
    assert _canonical_json(document.model_dump()) == openrouter
    lab = (
        '{"cover_metadata":null,"cover_observation":null,"cover_taste_build":null,'
        '"cover_taste_judge":{"engine":"anthropic","family":"claude_haiku"},'
        '"description_metadata":null,'
        '"description_rewrite":null,"judge_metadata":null,"revision":2,'
        f'"schema_version":"{REVIEWER_ACCESS_SCHEMA}","taste_metadata":null}}'
    )
    document, _configured = _store_with(lab).read()
    assert document.cover_taste_judge is not None
    assert document.cover_taste_judge.engine == "anthropic"
    for refused in (
        # Judge prices for another model, or beside a lab judge, and the
        # builder's prices for the judge's model.
        openrouter.replace(
            '"model":"example/judge","observed_at"',
            '"model":"example/other","observed_at"',
        ),
        lab.replace(
            '"judge_metadata":null',
            '"judge_metadata":{"completion_price":null,"image_price":null,'
            '"model":"example/judge","observed_at":1,"prompt_price":null,'
            '"request_price":null}',
        ),
        openrouter.replace('"judge_metadata":{', '"judge_metadata":null,"x":{'),
        lab.replace('"family":"claude_haiku"', '"family":"gpt_luna"'),
        lab.replace(
            '{"engine":"anthropic","family":"claude_haiku"}', '{"engine":"codex"}'
        ),
    ):
        with pytest.raises(ReviewerAccessStoreError, match="unavailable"):
            _store_with(refused).read()


def test_one_snapshot_holds_every_engines_key_and_refuses_another_field() -> None:
    """Each engine's key is its own write-only row; the document and all
    three keys come from one read, and an unknown field fails closed
    (ADR-0109 s5)."""
    store = _store()
    store.replace(_document(2), 1, secret=("openrouter", "key-openrouter"))
    store.replace(_document(3), 2, secret=("anthropic", "key-anthropic"))
    saved, engines = store.replace(_document(4), 3, secret=("openai", "key-openai"))
    assert engines == frozenset({"anthropic", "openai", "openrouter"})
    assert store.snapshot() == (
        saved,
        {
            "anthropic": "key-anthropic",
            "openai": "key-openai",
            "openrouter": "key-openrouter",
        },
    )
    assert store.read() == (saved, engines)
    assert "key-" not in repr(store.read())
    store._connection.execute(
        "INSERT INTO reviewer_access_secrets VALUES('codex.api_key','key-codex')"
    )
    with pytest.raises(
        ReviewerAccessStoreError, match="^reviewer access is unavailable$"
    ):
        store.snapshot()


def test_the_current_schema_refuses_an_unknown_key_field() -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    _create_schema(connection)
    for field in ("anthropic.api_key", "openai.api_key", "openrouter.api_key"):
        connection.execute(
            "INSERT INTO reviewer_access_secrets VALUES(?,'secret-key')", (field,)
        )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO reviewer_access_secrets VALUES('codex.api_key','secret-key')"
        )
    connection.close()


def test_a_cleared_engine_keeps_no_task_and_other_keys_stay() -> None:
    """Clearing a key turns off every task on that engine: the store refuses
    a document that still maps one, and keeps the other engines' keys."""
    store = _store()
    lab = ReviewerAccessDocument.model_validate(
        {
            "schema_version": REVIEWER_ACCESS_SCHEMA,
            "revision": 2,
            "cover_observation": {"engine": "openrouter", "model": "example/vision"},
            "cover_taste_judge": {"engine": "openai", "family": "gpt_luna"},
        }
    )
    store.replace(lab, 1, secret=("openai", "key-openai"))
    store.replace(
        lab.model_copy(update={"revision": 3}), 2, secret=("openrouter", "key-or")
    )
    with pytest.raises(ReviewerAccessStoreError, match="^reviewer access is invalid$"):
        store.replace(lab.model_copy(update={"revision": 4}), 3, clear="openai")
    with pytest.raises(ReviewerAccessStoreError, match="^reviewer access is invalid$"):
        store.replace(_off(4), 3, secret=("openai", "key-openai"), clear="openrouter")
    off = lab.model_copy(update={"revision": 4, "cover_taste_judge": None})
    saved, engines = store.replace(off, 3, clear="openai")
    assert engines == _OPENROUTER
    assert store.snapshot() == (saved, {"openrouter": "key-or"})


@pytest.mark.parametrize(
    "secret",
    (("codex", "secret-key"), ("openai", ""), ("openai", " key"), ("openai",)),
)
def test_an_invalid_secret_is_refused_before_any_write(
    secret: tuple[str, ...],
) -> None:
    store = _store()
    with pytest.raises(ReviewerAccessStoreError, match="^reviewer access is invalid$"):
        store.replace(_document(2), 1, secret=cast("tuple[Any, str]", secret))
    assert store.snapshot() == (_off(1), {})


def test_opening_the_database_snapshots_reviewer_access_whole(tmp_path: Path) -> None:
    """The server opens only over a document and keys one snapshot admits:
    all three keys open, a Codex mapping the v7 model refuses does not."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.metadata_report import MetadataReportError

    path = tmp_path / "library.sqlite3"
    repository = open_repository(path)
    store = repository.reviewer_access_store()
    store.replace(_document(2), 1, secret=("openrouter", "key-openrouter"))
    store.replace(_document(3), 2, secret=("anthropic", "key-anthropic"))
    store.replace(_document(4), 3, secret=("openai", "key-openai"))
    repository.close()
    reopened = open_repository(path, create=False)
    assert len(reopened.reviewer_access_store().snapshot()[1]) == 3
    reopened.close()
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(
        "UPDATE reviewer_access SET document=replace(document,"
        '\'{"engine":"openrouter","model":"example/vision"}\',\'{"engine":"codex"}\')'
    )
    connection.close()
    with pytest.raises(
        MetadataReportError, match="^reviewer access state is unavailable$"
    ):
        open_repository(path, create=False)


def test_a_reviewer_request_is_counted_in_its_own_short_write() -> None:
    """Each count commits on its own and leaves no transaction open (#2189);
    a store that cannot count says so, value-free, and rolls back."""
    from mechanical_librarian.application.metadata_report import (
        MetadataReportError,
    )

    connection = sqlite3.connect(":memory:", isolation_level=None)
    _create_schema(connection)
    lock = RLock()
    store = ReviewerAccessStore(connection, lock)
    store.count_reviewer_request("cover_observation")
    store.count_reviewer_request("cover_observation")
    store.count_reviewer_request("cover_taste_judge")
    assert not connection.in_transaction
    assert cast(Any, lock)._recursion_count() == 0
    assert connection.execute(
        "SELECT task,requests FROM reviewer_requests ORDER BY task"
    ).fetchall() == [("cover_observation", 2), ("cover_taste_judge", 1)]

    connection.execute("DROP TABLE reviewer_requests")
    with pytest.raises(
        MetadataReportError, match="^reviewer request count is unavailable$"
    ):
        store.count_reviewer_request("description_rewrite")
    assert not connection.in_transaction


def _ask(
    store: ReviewerAccessStore,
    now: int,
    *,
    task: str = "cover_observation",
    engine: str = "openrouter",
    revision: int = 2,
    limit: int = 100,
    worst_case: int | None = 1_000,
    early: bool = False,
) -> OpenedQuestion | QuestionRefusal:
    return store.open_question(
        cast("Any", task),
        cast("Any", engine),
        "example/vision",
        revision,
        now,
        limit,
        worst_case,
        early=early,
    )


def _checked(answer: OpenedQuestion | QuestionRefusal) -> bool | str:
    return answer.checked if isinstance(answer, OpenedQuestion) else answer


def _holds(store: ReviewerAccessStore) -> list[tuple[str, str, int, int]]:
    return [
        (hold.engine, hold.reason, hold.refusals, hold.next_check_at)
        for hold in store.holds()
    ]


def test_a_pause_keeps_its_pace_across_a_restart_and_any_save_ends_it(
    tmp_path: Path,
) -> None:
    """A refusal pauses its service at the live revision; the checked
    question's refusals pace it 1, 2, 4, 8, 16 hours, then daily; it outlives
    a reopen of the database and is no pause once any save moves the revision
    (#2279)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    path = tmp_path / "library.sqlite3"
    repository = open_repository(path)
    store = repository.reviewer_access_store()
    store.replace(_document(2), 1, secret=("openrouter", "key-openrouter"))
    # A refusal at an older revision pauses nothing.
    store.record_refusal("openrouter", "quota_exhausted", 1, 100, checked=False)
    assert store.holds() == ()
    store.record_refusal("openrouter", "quota_exhausted", 2, 100, checked=False)
    assert _holds(store) == [("openrouter", "quota_exhausted", 1, 3_700)]
    # A refusal of a question already in flight changes nothing.
    store.record_refusal("openrouter", "spend_limit_reached", 2, 200, checked=False)
    assert _holds(store) == [("openrouter", "quota_exhausted", 1, 3_700)]
    # Nothing goes through before the check is due, and one question at most;
    # another service, or an older revision, is not paused.
    assert _checked(_ask(store, 3_699)) == "quota_exhausted"
    assert _checked(_ask(store, 3_700, engine="anthropic")) is False
    assert _checked(_ask(store, 3_700, revision=1)) is False
    assert _checked(_ask(store, 3_700)) is True
    assert _checked(_ask(store, 3_700)) == "quota_exhausted"
    # An early owner build goes through without the check.
    assert _checked(_ask(store, 3_700, early=True)) is False
    paces = []
    now = 3_700
    for _ in range(7):
        store.record_refusal("openrouter", "spend_limit_reached", 2, now, checked=True)
        [(_engine, reason, refusals, next_check_at)] = _holds(store)
        assert reason == "spend_limit_reached"
        paces.append(next_check_at - now)
        now = next_check_at
        repository.close()
        repository = open_repository(path, create=False)
        store = repository.reviewer_access_store()
        assert _checked(_ask(store, now)) is True
    assert paces == [7_200, 14_400, 28_800, 57_600, 86_400, 86_400, 86_400]
    assert refusals == 8
    # An answer at an older revision ends nothing.
    assert store.release_hold("openrouter", 1, now) is False
    assert len(store.holds()) == 1
    store.replace(_document(3), 2)
    assert store.holds() == ()
    assert _checked(_ask(store, now + 86_400, revision=3)) is False
    # A refusal at the new revision starts a new pause from the first pace.
    store.record_refusal("openrouter", "quota_exhausted", 3, now, checked=True)
    assert _holds(store) == [("openrouter", "quota_exhausted", 1, now + 3_600)]
    assert store.release_hold("openrouter", 3, now) is True
    assert store.release_hold("openrouter", 3, now) is False
    assert store.holds() == ()
    repository.close()


def _asking(repository: Any) -> None:
    """Open the read window, so a monthly limit limits and holds nothing
    (ADR-0120 S8)."""
    repository._connection.execute(
        "INSERT INTO reviewer_spending_state(singleton,asking,asking_since) "
        "VALUES(1,1,0) ON CONFLICT(singleton) DO UPDATE SET asking=1,asking_since=0"
    )
    repository._connection.commit()


def _charges(store: ReviewerAccessStore) -> list[tuple[object, ...]]:
    return store._connection.execute(
        "SELECT month,task,engine,model,worst_case,opened_at "
        "FROM reviewer_open_charges ORDER BY charge_id"
    ).fetchall()


def _spending(store: ReviewerAccessStore) -> list[tuple[object, ...]]:
    return store._connection.execute(
        "SELECT month,task,engine,questions,reported,unconfirmed_questions,"
        "unconfirmed,unpriced_questions FROM reviewer_spending "
        "ORDER BY month,task,engine"
    ).fetchall()


def _counts(store: ReviewerAccessStore) -> list[tuple[object, ...]]:
    return store._connection.execute(
        "SELECT task,day,requests,stopped,reached_at,resumed_at "
        "FROM reviewer_task_requests ORDER BY task,day"
    ).fetchall()


def test_a_daily_count_survives_a_restart_and_records_its_first_refusal(
    tmp_path: Path,
) -> None:
    """Each limited task counts per UTC day in the ledger beside the taste
    profile's, so a reopen keeps it; at the limit nothing is counted and the
    first refusal's time is kept; reading the limit counts nothing (#2773).
    A question is counted as its charge opens (ADR-0120)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    path = tmp_path / "library.sqlite3"
    repository = open_repository(path)
    store = repository.reviewer_access_store()
    day = 5 * 86_400
    assert _checked(_ask(store, day + 10, limit=2)) is False
    repository.close()
    repository = open_repository(path, create=False)
    store = repository.reviewer_access_store()
    assert store.at_limit("cover_observation", day + 20, 2) is False
    assert _checked(_ask(store, day + 30, limit=2)) is False
    assert _ask(store, day + 40, limit=2) == "daily_limit"
    assert store.at_limit("cover_observation", day + 50, 2) is True
    assert _checked(_ask(store, day + 60, task="description_rewrite", limit=1)) is False
    assert _checked(_ask(store, day + 86_400, limit=2)) is False
    assert _counts(store) == [
        ("cover_observation", 5, 2, None, day + 40, None),
        ("cover_observation", 6, 1, None, None, None),
        ("description_rewrite", 5, 1, None, None, None),
    ]
    assert [
        (value.task, value.requests, value.reached_at)
        for value in store.limits_reached(day + 100)
    ] == [("cover_observation", 2, day + 40)]
    assert store.limits_reached(day + 86_400) == ()
    repository.close()


@pytest.mark.parametrize("task", ("cover_taste_build", "cover_taste_judge"))
def test_a_taste_day_stopped_by_an_unknown_charge_refuses_at_open(
    tmp_path: Path, task: str
) -> None:
    """A taste day stopped by an unknown charge refuses its next question in
    the charge's own transaction too, below its limit, opening no charge
    and counting nothing; the next UTC day asks again (ADR-0120)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    day = 5 * 86_400
    store._connection.execute(
        "INSERT INTO reviewer_task_requests(task,day,requests,stopped) "
        "VALUES(?,5,1,'unknown_charge')",
        (task,),
    )
    assert _ask(store, day + 10, task=task, limit=100) == "daily_limit"
    assert _charges(store) == []
    assert _counts(store) == [(task, 5, 1, "unknown_charge", None, None)]
    assert _checked(_ask(store, day + 86_400, task=task, limit=100)) is False
    assert [row[1:4] for row in _counts(store)] == [
        (5, 1, "unknown_charge"),
        (6, 1, None),
    ]
    assert len(_charges(store)) == 1
    repository.close()


@pytest.mark.parametrize(
    ("task", "now", "limit", "worst_case"),
    [
        ("cover_metadata", 1, 1, 1),
        ("cover_observation", -1, 1, 1),
        ("cover_observation", True, 1, 1),
        ("cover_observation", 1, 0, 1),
        ("cover_observation", 1, 1, -1),
        ("cover_observation", 1, 1, True),
        ("cover_observation", 1, 1, 1.5),
        ("cover_observation", 1, 1, MAX_QUESTION_COST + 1),
    ],
)
def test_a_question_outside_its_contract_is_refused(
    tmp_path: Path, task: str, now: object, limit: int, worst_case: object
) -> None:
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    with pytest.raises(ReviewerAccessStoreError, match="invalid"):
        _ask(
            store,
            cast("Any", now),
            task=task,
            limit=limit,
            worst_case=cast("Any", worst_case),
        )
    assert _counts(store) == []
    assert _charges(store) == []
    repository.close()


def test_a_limited_description_day_is_resumed_once_after_its_midnight(
    tmp_path: Path,
) -> None:
    """A description day at its limit is resumed once, and only after its
    UTC midnight; a day that refused nothing, a cover day and a taste day
    are never resumed (#2773)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    day = 5 * 86_400
    _ask(store, day, task="description_rewrite", limit=1)
    _ask(store, day + 10, task="description_rewrite", limit=1)
    _ask(store, day + 86_400, task="description_rewrite", limit=9)
    _ask(store, day, limit=1)
    _ask(store, day + 10, limit=1)
    assert store.resume_limited_descriptions(day + 86_399) is False
    assert store.resume_limited_descriptions(day + 86_400) is True
    assert store.resume_limited_descriptions(day + 2 * 86_400) is False
    assert [row[0:2] + row[4:] for row in _counts(store)] == [
        ("cover_observation", 5, day + 10, None),
        ("description_rewrite", 5, day + 10, day + 86_400),
        ("description_rewrite", 6, None, None),
    ]
    repository.close()


# --- What each question costs (ADR-0120) -------------------------------------


_JANUARY_END = 1_769_903_999  # 2026-01-31T23:59:59Z


def test_a_charge_settles_once_into_the_month_it_was_opened(tmp_path: Path) -> None:
    """A reported cost is added as reported unless it is more than ten worst
    cases; no cost adds the worst case as unconfirmed, or counts the
    question as unpriced when it had none; a release adds nothing; a
    charge already closed is left (ADR-0120)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()

    def charge(worst_case: int | None, *, task: str = "cover_observation") -> int:
        opened = _ask(store, _JANUARY_END, task=task, worst_case=worst_case)
        assert isinstance(opened, OpenedQuestion)
        return opened.charge_id

    store.settle_question(charge(1_000), 400)
    store.settle_question(charge(1_000), 10_000)
    store.settle_question(charge(1_000), 10_001)
    store.settle_question(charge(1_000), None)
    store.settle_question(charge(None), None)
    store.settle_question(charge(None), 250)
    released = charge(1_000, task="cover_taste_judge")
    store.release_question(released)
    twice = charge(2_000, task="description_rewrite")
    store.settle_question(twice, 700)
    store.settle_question(twice, 900)
    store.release_question(twice)
    assert _charges(store) == []
    assert _spending(store) == [
        ("2026-01", "cover_observation", "openrouter", 6, 10_650, 2, 2_000, 1),
        ("2026-01", "description_rewrite", "openrouter", 1, 700, 0, 0, 0),
    ]
    with pytest.raises(ReviewerAccessStoreError, match="invalid"):
        store.settle_question(1, -1)
    with pytest.raises(ReviewerAccessStoreError, match="invalid"):
        store.settle_question(1, cast("Any", True))
    repository.close()


def test_a_month_of_the_most_and_dearest_questions_stays_whole(
    tmp_path: Path,
) -> None:
    """A month holding every question its daily limits allow, each at the
    most a question costs, still settles and survives a start's settling:
    no total leaves SQLite's integers. A reported cost above that most is
    no report (ADR-0120)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    most = 31 * 50_000
    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    # All but the last few questions of the month, already settled.
    store._connection.executemany(
        "INSERT INTO reviewer_spending(month,task,engine,model,questions,"
        "reported,unconfirmed_questions,unconfirmed,unpriced_questions) "
        "VALUES('2026-01',?,'openrouter','example/vision',?,?,?,?,0)",
        [
            (
                "cover_observation",
                most - 6,
                0,
                most - 6,
                (most - 6) * MAX_QUESTION_COST,
            ),
            ("description_rewrite", most - 3, (most - 3) * MAX_QUESTION_COST, 0, 0),
        ],
    )

    def charge(task: str, worst_case: int | None = MAX_QUESTION_COST) -> int:
        opened = _ask(store, _JANUARY_END, task=task, worst_case=worst_case)
        assert isinstance(opened, OpenedQuestion)
        return opened.charge_id

    store.settle_question(charge("cover_observation"), None)
    store.settle_question(charge("cover_observation"), MAX_QUESTION_COST + 1)
    for _ in range(4):
        charge("cover_observation")
    store.settle_question(charge("description_rewrite"), MAX_QUESTION_COST)
    store.settle_question(charge("description_rewrite"), MAX_QUESTION_COST)
    store.settle_question(charge("description_rewrite", None), MAX_QUESTION_COST + 1)
    assert len(_charges(store)) == 4
    store.settle_open_charges()
    assert _charges(store) == []
    dearest = most * MAX_QUESTION_COST
    assert dearest < 2**63
    assert _spending(store) == [
        ("2026-01", "cover_observation", "openrouter", most, 0, most, dearest, 0),
        (
            "2026-01",
            "description_rewrite",
            "openrouter",
            most,
            (most - 1) * MAX_QUESTION_COST,
            0,
            0,
            1,
        ),
    ]
    assert store._connection.execute(
        "SELECT DISTINCT typeof(reported),typeof(unconfirmed) FROM reviewer_spending"
    ).fetchall() == [("integer", "integer")]
    repository.close()


def test_a_refused_question_changes_no_count_check_or_charge(tmp_path: Path) -> None:
    """At its daily limit, or while its paused service's check is not due,
    a question is refused before any count, check or charge."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    store.replace(_document(2), 1, secret=("openrouter", "key-openrouter"))
    day = 5 * 86_400
    assert _checked(_ask(store, day, limit=1)) is False
    store.record_refusal("openrouter", "quota_exhausted", 2, day, checked=False)
    before = (_counts(store), _holds(store), _charges(store))
    assert _ask(store, day + 1, limit=1) == "daily_limit"
    assert _ask(store, day + 1, task="description_rewrite") == "quota_exhausted"
    after = (_counts(store), _holds(store), _charges(store))
    # Only the first refusal's time is kept beside the count.
    assert [row[:4] for row in after[0]] == [row[:4] for row in before[0]]
    assert after[1:] == before[1:]
    repository.close()


def test_racing_questions_open_no_more_than_the_daily_limit(tmp_path: Path) -> None:
    """Questions racing on their own connections are counted and charged
    in one transaction each, so no more than the limit open."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    path = tmp_path / "library.sqlite3"
    open_repository(path).close()
    contenders = 8
    barrier = threading.Barrier(contenders)
    answers: list[object] = []
    lock = threading.Lock()

    def contend() -> None:
        # Each its own connection, as separate processes would have.
        connection = sqlite3.connect(path, isolation_level=None, timeout=30)
        try:
            barrier.wait(10)
            answer = _ask(ReviewerAccessStore(connection), 5 * 86_400, limit=3)
            with lock:
                answers.append(answer)
        finally:
            connection.close()

    threads = [threading.Thread(target=contend) for _ in range(contenders)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert (
        sorted(
            "opened" if isinstance(answer, OpenedQuestion) else str(answer)
            for answer in answers
        )
        == ["daily_limit"] * 5 + ["opened"] * 3
    )
    repository = open_repository(path, create=False)
    store = repository.reviewer_access_store()
    assert [row[2] for row in _counts(store)] == [3]
    assert len(_charges(store)) == 3
    repository.close()


_KILLED = """
import os, signal, sys
from pathlib import Path
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
repository = open_repository(Path(sys.argv[1]), create=False)
store = repository.reviewer_access_store()
if sys.argv[2] == "opening":
    paused = store._paused
    def killed(sql, parameters):
        if sql.startswith("INSERT INTO reviewer_open_charges"):
            os.kill(os.getpid(), signal.SIGKILL)
        return paused(sql, parameters)
    store._paused = killed
store.open_question(
    "cover_observation", "openrouter", "example/vision", 1, 1769903999, 9, 5000,
    early=False,
)
# The question is in flight when the process is stopped.
os.kill(os.getpid(), signal.SIGKILL)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="SIGKILL")
@pytest.mark.parametrize("stopped", ("opening", "asking"))
def test_a_kill_leaves_the_month_at_or_above_what_was_spent(
    tmp_path: Path, stopped: str
) -> None:
    """A process killed while it opens a charge leaves no count and no
    charge; killed while the question is out, it leaves the charge open,
    and the next start settles it at its worst case in the month it was
    opened, never less than the question could have cost (ADR-0120)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    path = tmp_path / "library.sqlite3"
    repository = open_repository(path)
    store = repository.reviewer_access_store()
    settled = _ask(store, _JANUARY_END, revision=1)
    assert isinstance(settled, OpenedQuestion)
    store.settle_question(settled.charge_id, 300)
    repository.close()
    child = subprocess.run(
        [sys.executable, "-c", _KILLED, str(path), stopped],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    repository = open_repository(path, create=False, recover_stale_bindings=True)
    store = repository.reviewer_access_store()
    assert [row[2] for row in _counts(store)] == [1 if stopped == "opening" else 2]
    assert len(_charges(store)) == (0 if stopped == "opening" else 1)
    store.settle_open_charges()
    store.settle_open_charges()
    assert _charges(store) == []
    assert _spending(store) == [
        (
            "2026-01",
            "cover_observation",
            "openrouter",
            *((1, 300, 0, 0, 0) if stopped == "opening" else (2, 300, 1, 5_000, 0)),
        )
    ]
    repository.close()


# --- The monthly limit (ADR-0120, #2278) --------------------------------------


_DOLLAR = 1_000_000_000
_DIGESTS = ("a" * 64, "b" * 64, "c" * 64)


def _state(store: ReviewerAccessStore) -> tuple[object, ...] | None:
    return cast(
        "tuple[object, ...] | None",
        store._connection.execute(
            "SELECT reached_at,reached_month,reached_revision,too_large,"
            "too_large_month,too_large_revision FROM reviewer_spending_state"
        ).fetchone(),
    )


def _bounds(store: ReviewerAccessStore) -> list[tuple[object, ...]]:
    return store._connection.execute(
        "SELECT task,engine,model,worst_case FROM reviewer_question_bounds "
        "ORDER BY task,engine,model"
    ).fetchall()


def test_a_monthly_limit_is_none_until_set_and_a_save_changes_nothing_else(
    tmp_path: Path,
) -> None:
    """The limit is 1 to 10,000 whole dollars or none, none until set; each
    save moves its revision, a stale one is refused, and it survives a
    restart. A save ends no pause, uncounts no question and closes no charge
    (ADR-0120 decisions 1 and 20)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.reviewer_access import SpendingLimit

    path = tmp_path / "library.sqlite3"
    repository = open_repository(path)
    store = repository.reviewer_access_store()
    assert store.spending_limit() == SpendingLimit(None, 0)
    store.record_refusal("openrouter", "quota_exhausted", 1, 100, checked=False)
    opened = _ask(store, _JANUARY_END, revision=1, early=True)
    assert isinstance(opened, OpenedQuestion)
    before = (_holds(store), _counts(store), _charges(store))
    for invalid in (0, 10_001, True, 1.5, "30"):
        with pytest.raises(ReviewerAccessStoreError, match="invalid"):
            store.set_spending_limit(cast("Any", invalid), 0, 200)
    assert store.set_spending_limit(30, 0, 200).limit == SpendingLimit(30, 1)
    with pytest.raises(
        ReviewerAccessStoreError, match="^reviewer spending limit is stale$"
    ):
        store.set_spending_limit(40, 0, 300)
    assert store.set_spending_limit(10_000, 1, 300).limit == SpendingLimit(10_000, 2)
    assert (_holds(store), _counts(store), _charges(store)) == before
    repository.close()
    repository = open_repository(path, create=False)
    store = repository.reviewer_access_store()
    assert store.spending_limit() == SpendingLimit(10_000, 2)
    assert store.set_spending_limit(None, 2, 400).limit == SpendingLimit(None, 3)
    assert store.spending_limit() == SpendingLimit(None, 3)
    assert (_holds(store), _counts(store), _charges(store)) == before
    repository.close()


def test_questions_racing_for_the_last_of_the_limit_send_one(tmp_path: Path) -> None:
    """Eight connections ask at once with room for exactly one worst case:
    one charge opens and seven are refused at the limit (validation 1)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    path = tmp_path / "library.sqlite3"
    repository = open_repository(path)
    repository.reviewer_access_store().set_spending_limit(1, 0, 100)
    _asking(repository)
    repository.close()
    # The database admits one repository: eight raw connections to its file.
    connections = [
        sqlite3.connect(path, isolation_level=None, timeout=60, check_same_thread=False)
        for _ in range(8)
    ]
    barrier = threading.Barrier(8)
    answers: list[OpenedQuestion | QuestionRefusal] = []

    def ask(store: ReviewerAccessStore) -> None:
        barrier.wait()
        answers.append(_ask(store, _JANUARY_END, revision=1, worst_case=_DOLLAR))

    threads = [
        threading.Thread(target=ask, args=(ReviewerAccessStore(each),))
        for each in connections
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(type(answer).__name__ for answer in answers) == [
        "OpenedQuestion",
        *["str"] * 7,
    ]
    assert [answer for answer in answers if isinstance(answer, str)] == [
        "spending_limit"
    ] * 7
    assert [row[4] for row in _charges(ReviewerAccessStore(connections[0]))] == [
        _DOLLAR
    ]
    for each in connections:
        each.close()


def test_a_refusal_at_the_limit_writes_only_its_own_mark(tmp_path: Path) -> None:
    """A question that does not fit is refused before it is counted: the
    day's count, a pause and the open charges stay as they were; the first
    such refusal of the month and limit is kept, and is used up until a new
    month (decisions 2, 4 and 14)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    store.set_spending_limit(1, 0, 100)
    _asking(repository)
    store.record_refusal("anthropic", "quota_exhausted", 1, 100, checked=False)
    assert store.spending_used_up(_JANUARY_END) is False
    first = _ask(store, _JANUARY_END - 20, revision=1, worst_case=600_000_000)
    assert isinstance(first, OpenedQuestion)
    before = (_counts(store), _holds(store), _charges(store))
    for now in (_JANUARY_END - 10, _JANUARY_END):
        assert _ask(store, now, revision=1, worst_case=600_000_000) == "spending_limit"
    assert (_counts(store), _holds(store), _charges(store)) == before
    assert _state(store) == (_JANUARY_END - 10, "2026-01", 1, None, None, None)
    assert store.spending_used_up(_JANUARY_END) is True
    # A smaller question that fits still goes out; a new month starts again.
    assert isinstance(
        _ask(store, _JANUARY_END, revision=1, worst_case=400_000_000), OpenedQuestion
    )
    assert store.spending_used_up(_JANUARY_END + 1) is False
    repository.close()


def test_the_month_is_used_up_when_its_figure_reaches_the_limit(
    tmp_path: Path,
) -> None:
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    opened = _ask(store, _JANUARY_END, revision=1, worst_case=_DOLLAR)
    assert isinstance(opened, OpenedQuestion)
    store.settle_question(opened.charge_id, _DOLLAR)
    assert store.spending_used_up(_JANUARY_END) is False
    store.set_spending_limit(1, 0, 100)
    _asking(repository)
    assert store.spending_used_up(_JANUARY_END) is True
    store.set_spending_limit(2, 1, 100)
    assert store.spending_used_up(_JANUARY_END) is False
    repository.close()


def test_a_model_without_a_usable_price_is_not_asked_while_a_limit_is_set(
    tmp_path: Path,
) -> None:
    """With a limit, a question with no worst case is refused and marks its
    model as unpriced, never the limit reached; without one it is asked and
    the month counts it unpriced; a priced question clears the mark
    (decisions 2 and 8, the settled no-price reading)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    unpriced = frozenset({("cover_observation", "openrouter", "example/vision")})
    opened = _ask(store, _JANUARY_END, revision=1, worst_case=None)
    assert isinstance(opened, OpenedQuestion)
    store.settle_question(opened.charge_id, None)
    month = store.spending_month(_JANUARY_END)
    assert (month.unpriced_questions, month.unpriced) == (1, unpriced)
    store.set_spending_limit(30, 0, 100)
    _asking(repository)
    before = (_counts(store), _charges(store))
    assert _ask(store, _JANUARY_END, revision=1, worst_case=None) == "spending_limit"
    assert (_counts(store), _charges(store)) == before
    month = store.spending_month(_JANUARY_END)
    assert (month.reached_at, month.too_large, month.unpriced) == (
        None,
        None,
        unpriced,
    )
    assert store.spending_used_up(_JANUARY_END) is False
    assert isinstance(
        _ask(store, _JANUARY_END, revision=1, worst_case=700), OpenedQuestion
    )
    assert isinstance(
        _ask(store, _JANUARY_END, revision=1, worst_case=500), OpenedQuestion
    )
    assert _bounds(store) == [
        ("cover_observation", "openrouter", "example/vision", 700)
    ]
    assert store.spending_month(_JANUARY_END).unpriced == frozenset()
    repository.close()


def test_a_question_dearer_than_the_whole_limit_is_refused_as_too_large(
    tmp_path: Path,
) -> None:
    """One whose worst case is more than the whole limit is refused, its
    largest worst case of the month and limit kept, and the limit is not
    reached by it (decisions 11 and 14)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    store.set_spending_limit(1, 0, 100)
    _asking(repository)
    for worst_case in (1_260_000_000, 1_100_000_000):
        assert (
            _ask(store, _JANUARY_END, revision=1, worst_case=worst_case)
            == "spending_limit"
        )
    month = store.spending_month(_JANUARY_END)
    assert (month.too_large, month.reached_at, month.used) == (1_260_000_000, None, 0)
    assert store.spending_used_up(_JANUARY_END) is False
    assert _counts(store) == [] and _charges(store) == [] and _bounds(store) == []
    store.set_spending_limit(2, 1, 100)
    assert store.spending_month(_JANUARY_END).too_large is None
    assert isinstance(
        _ask(store, _JANUARY_END, revision=1, worst_case=1_260_000_000), OpenedQuestion
    )
    repository.close()


def _unconfirmed(store: ReviewerAccessStore, question: str, now: int) -> None:
    opened = _ask(store, now, revision=1, worst_case=1_000)
    assert isinstance(opened, OpenedQuestion), opened
    store.settle_question(opened.charge_id, None, question=question, now=now)


def test_three_different_unconfirmed_questions_in_a_row_pause_their_service(
    tmp_path: Path,
) -> None:
    """While a limit is set, a service that leaves three different questions
    in a row unconfirmed is paused with its own reason from the third; the
    same question again does not count, a confirmed answer starts the run
    again, and without a limit nothing is counted (decision 10)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    a, b, c = _DIGESTS
    for question in (a, b, c):
        _unconfirmed(store, question, 100)
    assert store.holds() == ()
    store.set_spending_limit(30, 0, 100)
    _asking(repository)
    for question in (a, a, a, b, b):
        _unconfirmed(store, question, 200)
    assert store.holds() == ()
    confirmed = _ask(store, 300, revision=1)
    assert isinstance(confirmed, OpenedQuestion)
    store.settle_question(confirmed.charge_id, 400, question=c, now=300)
    for question in (c, a):
        _unconfirmed(store, question, 400)
    assert store.holds() == ()
    _unconfirmed(store, b, 500)
    assert _holds(store) == [("openrouter", "unconfirmed_charges", 1, 4_100)]
    assert store._connection.execute(
        "SELECT held_at FROM reviewer_service_holds"
    ).fetchall() == [(500,)]
    assert (
        store._connection.execute("SELECT * FROM reviewer_unconfirmed_runs").fetchall()
        == []
    )
    # Paused: refused with its own reason until the check is due; another
    # service is asked.
    assert _ask(store, 600, revision=1) == "unconfirmed_charges"
    assert _checked(_ask(store, 600, revision=1, engine="anthropic")) is False
    # The checked question left unconfirmed paces the pause on as it
    # settles, each time; confirmed, it ends it.
    checked = _ask(store, 4_100, revision=1)
    assert isinstance(checked, OpenedQuestion) and checked.checked
    assert (
        store.settle_question(
            checked.charge_id, None, question=a, now=4_100, checked=True
        )
        is False
    )
    assert _holds(store) == [("openrouter", "unconfirmed_charges", 2, 11_300)]
    assert store.release_hold("openrouter", 1, 4_200, confirmed=False) is False
    assert _holds(store) == [("openrouter", "unconfirmed_charges", 2, 11_300)]
    checked = _ask(store, 11_300, revision=1)
    assert isinstance(checked, OpenedQuestion) and checked.checked
    store.settle_question(checked.charge_id, None, question=b, now=11_300, checked=True)
    assert _holds(store) == [("openrouter", "unconfirmed_charges", 3, 25_700)]
    assert store.release_hold("openrouter", 1, 25_700) is True
    assert store.holds() == ()
    repository.close()


def test_a_credit_pause_is_never_replaced_by_unconfirmed_charges(
    tmp_path: Path,
) -> None:
    """While a credit pause stands, unconfirmed answers start no run and
    neither replace that pause nor reset its pace (decision 10)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    store.set_spending_limit(30, 0, 100)
    _asking(repository)
    store.record_refusal("openrouter", "quota_exhausted", 1, 100, checked=False)
    before = _holds(store)
    for question in _DIGESTS:
        opened = _ask(store, 200, revision=1, early=True)
        assert isinstance(opened, OpenedQuestion), opened
        store.settle_question(opened.charge_id, None, question=question, now=200)
    assert _holds(store) == before
    assert before[0][1] == "quota_exhausted"
    assert (
        store._connection.execute("SELECT * FROM reviewer_unconfirmed_runs").fetchall()
        == []
    )
    repository.close()


def test_confirmed_is_the_stores_reading_of_a_reported_cost(tmp_path: Path) -> None:
    """A reported cost above ten worst cases counts as no report: the store
    answers unconfirmed and runs it as one, once (decision 10)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    store.set_spending_limit(30, 0, 100)
    _asking(repository)
    answers = []
    for question in _DIGESTS:
        opened = _ask(store, 200, revision=1, worst_case=1_000)
        assert isinstance(opened, OpenedQuestion), opened
        answers.append(
            store.settle_question(opened.charge_id, 10_001, question=question, now=200)
        )
        answers.append(store.settle_question(opened.charge_id, 5, now=200))
    assert answers == [False, None] * 3
    assert _holds(store) == [("openrouter", "unconfirmed_charges", 1, 3_800)]
    opened = _ask(store, 3_800, revision=1, worst_case=1_000)
    assert isinstance(opened, OpenedQuestion)
    assert store.settle_question(opened.charge_id, 10_000, now=3_800) is True
    repository.close()


def test_without_closes_an_open_window_and_ask_with_no_limit_opens_none(
    tmp_path: Path,
) -> None:
    """'without' at a click holds that click's questions even while a read
    asks under an earlier 'ask', a release or a press: it closes the window
    in its own transaction. 'ask' with no limit set opens no window, so a
    limit set later still holds the read (ADR-0120 decision 12, S8)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()

    def window() -> tuple[object, ...] | None:
        return cast(
            "tuple[object, ...] | None",
            store._connection.execute(
                "SELECT asking,asking_since FROM reviewer_spending_state"
            ).fetchone(),
        )

    store.answer_spending("ask", 900)
    assert window() in (None, (0, None))
    store.set_spending_limit(30, 0, 1_000)
    store.answer_spending("ask", 1_010)
    assert store.spending_held("cover_observation") is False
    store.answer_spending("without", 1_020)
    assert window() == (0, None)
    assert store.spending_held("cover_observation") is True
    repository.close()
