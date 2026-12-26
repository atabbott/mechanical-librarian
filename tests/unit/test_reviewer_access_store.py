from __future__ import annotations

import sqlite3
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
    # Nothing goes through before the check is due, and one question at most.
    assert store.claim_hold("openrouter", 2, 3_699) is False
    assert store.claim_hold("anthropic", 2, 3_700) is False
    assert store.claim_hold("openrouter", 1, 3_700) is False
    assert store.claim_hold("openrouter", 2, 3_700) is True
    assert store.claim_hold("openrouter", 2, 3_700) is False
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
        assert store.claim_hold("openrouter", 2, now) is True
    assert paces == [7_200, 14_400, 28_800, 57_600, 86_400, 86_400, 86_400]
    assert refusals == 8
    # An answer at an older revision ends nothing.
    assert store.release_hold("openrouter", 1, now) is False
    assert len(store.holds()) == 1
    store.replace(_document(3), 2)
    assert store.holds() == ()
    assert store.claim_hold("openrouter", 2, now + 86_400) is False
    # A refusal at the new revision starts a new pause from the first pace.
    store.record_refusal("openrouter", "quota_exhausted", 3, now, checked=True)
    assert _holds(store) == [("openrouter", "quota_exhausted", 1, now + 3_600)]
    assert store.release_hold("openrouter", 3, now) is True
    assert store.release_hold("openrouter", 3, now) is False
    assert store.holds() == ()
    repository.close()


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
    first refusal's time is kept; reading the limit counts nothing (#2773)."""
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    path = tmp_path / "library.sqlite3"
    repository = open_repository(path)
    store = repository.reviewer_access_store()
    day = 5 * 86_400
    assert store.count_request("cover_observation", day + 10, 2) is True
    repository.close()
    repository = open_repository(path, create=False)
    store = repository.reviewer_access_store()
    assert store.at_limit("cover_observation", day + 20, 2) is False
    assert store.count_request("cover_observation", day + 30, 2) is True
    assert store.count_request("cover_observation", day + 40, 2) is False
    assert store.at_limit("cover_observation", day + 50, 2) is True
    assert store.count_request("description_rewrite", day + 60, 1) is True
    assert store.count_request("cover_observation", day + 86_400, 2) is True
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


@pytest.mark.parametrize(
    ("task", "now", "limit"),
    [
        ("cover_taste_judge", 1, 1),
        ("cover_observation", -1, 1),
        ("cover_observation", True, 1),
        ("cover_observation", 1, 0),
    ],
)
def test_a_count_outside_its_contract_is_refused(
    tmp_path: Path, task: str, now: object, limit: int
) -> None:
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    repository = open_repository(tmp_path / "library.sqlite3")
    store = repository.reviewer_access_store()
    with pytest.raises(ReviewerAccessStoreError, match="invalid"):
        store.count_request(cast("Any", task), cast("Any", now), limit)
    assert _counts(store) == []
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
    store.count_request("description_rewrite", day, 1)
    store.count_request("description_rewrite", day + 10, 1)
    store.count_request("description_rewrite", day + 86_400, 9)
    store.count_request("cover_observation", day, 1)
    store.count_request("cover_observation", day + 10, 1)
    assert store.resume_limited_descriptions(day + 86_399) is False
    assert store.resume_limited_descriptions(day + 86_400) is True
    assert store.resume_limited_descriptions(day + 2 * 86_400) is False
    assert [row[0:2] + row[4:] for row in _counts(store)] == [
        ("cover_observation", 5, day + 10, None),
        ("description_rewrite", 5, day + 10, day + 86_400),
        ("description_rewrite", 6, None, None),
    ]
    repository.close()
