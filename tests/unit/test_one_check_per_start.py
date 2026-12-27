"""A container start runs the whole content check once, in either start mode.

An install set up in the browser used to open and check its database to learn
that setup had finished, close it, then open and check it again to serve it
(#2852). The start now serves the store that first check admitted. Each start
here is the real entry point over a small volume, with only Uvicorn's own
serving replaced.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, Mock

import pytest
import uvicorn

from mechanical_librarian.adapters.persistence import metadata_reports
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_report import (
    LedgerFromNewerBuild,
    MetadataReportError,
)
from mechanical_librarian.bootstrap import composition, container
from mechanical_librarian.infrastructure.first_boot import (
    FirstBootError,
    FirstBootMode,
    VolumeStore,
    select_first_boot_mode,
)
from mechanical_librarian.infrastructure.settings_authority import VARIABLE_PREFIX
from tests.support.ledger_partition import opens
from tests.support.ports import ReservedPort
from tests.support.start_volume import StartVolume

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

_MODES = ["file", "store"]


class _Start:
    """One volume, the checks its starts ran and whether /data stayed held."""

    def __init__(
        self, tmp_path: Path, mode: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with closing(ReservedPort()) as reservation:
            port = reservation.number
        self.volume = StartVolume(tmp_path, mode, port)
        self.checks = 0
        self.held: list[bool] = []
        self.documents: list[tuple[object, ...]] = []
        self.on_check: Callable[[], None] = lambda: None
        self.on_serve: Callable[[], None] = lambda: None
        data = self.volume.data
        monkeypatch.setattr(container, "DATA", data)
        monkeypatch.setattr(container, "CONFIG", data / "config.json")
        monkeypatch.setattr(container, "DATABASE", self.volume.database)
        monkeypatch.setattr(container, "CATALOGUE", data / "catalogue.sqlite3")
        monkeypatch.setattr(container, "ARTIFACTS", data / "artifacts")
        monkeypatch.setattr(container, "HOST", "127.0.0.1")
        monkeypatch.setattr(container, "PORT", port)
        monkeypatch.setattr(container, "STOP_GRACE_SECONDS", 0)
        for name in [name for name in os.environ if name.startswith(VARIABLE_PREFIX)]:
            monkeypatch.delenv(name)
        for name, value in self.volume.environment.items():
            monkeypatch.setenv(name, value)
        check = metadata_reports._validate_existing_read_only

        def checked(*arguments: Any, **keywords: Any) -> None:
            self.checks += 1
            self.documents.append(arguments[2:])
            self.on_check()
            check(*arguments, **keywords)

        def serve(
            server: uvicorn.Server, sockets: list[socket.socket] | None = None
        ) -> None:
            # Uvicorn's own start and stop of the application, and no listener.
            server.started = True
            for listener in sockets or ():
                listener.close()
            messages = iter(
                ({"type": "lifespan.startup"}, {"type": "lifespan.shutdown"})
            )

            async def receive() -> dict[str, str]:
                return next(messages)

            async def send(_message: object) -> None:
                return None

            before = self.checks
            self.held.append(not opens(self.volume.database))
            self.checks = before
            self.on_serve()
            asyncio.run(
                cast(Any, server.config.app)({"type": "lifespan"}, receive, send)
            )

        monkeypatch.setattr(metadata_reports, "_validate_existing_read_only", checked)
        monkeypatch.setattr(uvicorn.Server, "run", serve)

    def left_behind(self) -> list[str]:
        return [name for name in os.listdir(self.volume.data) if name.startswith(".")]


@pytest.fixture
def start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[str], _Start]]:
    handler = signal.getsignal(signal.SIGTERM)
    yield lambda mode: _Start(tmp_path, mode, monkeypatch)
    signal.signal(signal.SIGTERM, handler)


@pytest.mark.parametrize("mode", _MODES)
def test_a_start_checks_the_database_once_and_serves_what_it_checked(
    start: Callable[[str], _Start], mode: str
) -> None:
    started = start(mode)
    container.main([])
    assert started.checks == 1
    assert started.held == [True]
    # Stopping released the volume and removed the private name it was held by.
    assert started.left_behind() == []
    assert opens(started.volume.database)


@pytest.mark.parametrize("mode", _MODES)
def test_the_name_a_killed_start_held_the_database_by_is_cleared_away(
    start: Callable[[str], _Start], mode: str
) -> None:
    """The upgrade step clears it too; the server's own open does not rely on
    that, as before."""
    started = start(mode)
    alias = f".metadata-report-binding-{'b' * 32}.sqlite"
    os.link(started.volume.database, started.volume.data / alias)
    container._start_server()
    assert started.held == [True]
    assert started.left_behind() == []


def test_the_server_gets_the_store_on_the_terms_it_opens_one_itself(
    start: Callable[[str], _Start], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests use the store from other threads, one admission orders its
    owner operations, and it keeps Activity's documents for the readers."""
    started = start("store")
    handed: list[Any] = []
    server = container.run_review_server

    def serving(*arguments: Any, **keywords: Any) -> None:
        handed.append(keywords["repository"])
        server(*arguments, **keywords)

    activated: list[dict[str, Any]] = []
    activation = composition._StoreRuntimeActivation

    def activating(*arguments: Any, **keywords: Any) -> Any:
        activated.append(keywords)
        return activation(*arguments, **keywords)

    used: list[object] = []

    def use() -> None:
        def read() -> None:
            try:
                used.append(handed[0].owner_settings_store().activate_runtime())
            except Exception as error:
                used.append(error)

        request = threading.Thread(target=read)
        request.start()
        request.join(30)

    started.on_serve = use
    monkeypatch.setattr(container, "run_review_server", serving)
    monkeypatch.setattr(composition, "_StoreRuntimeActivation", activating)
    container.main([])
    (store,) = handed
    (keywords,) = activated
    assert len(used) == 1 and not isinstance(used[0], Exception), used
    assert store.operation_admission is not None
    assert keywords["operation_admission"] is store.operation_admission
    # The ones the check itself read and kept, so they are not read again.
    assert started.documents == [(store.activity_documents,)]
    assert keywords["activity_documents"] is store.activity_documents


def test_the_start_holds_the_volume_from_the_check_to_the_server(
    start: Callable[[str], _Start], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Between the check and the server's first use nothing else can open the
    database, so what is served is what was checked."""
    started = start("store")
    between: list[bool] = []
    listener = composition._review_listener

    def read_settings(path: Path) -> Any:
        between.append(opens(started.volume.database))
        return listener(path)

    monkeypatch.setattr(composition, "_review_listener", read_settings)
    container.main([])
    assert between == [False]


@pytest.mark.parametrize("mode", _MODES)
def test_a_refused_database_ends_each_start_as_before(
    start: Callable[[str], _Start], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    started = start(mode)
    refusal = MetadataReportError("database is unavailable or incompatible")

    def refuse() -> None:
        raise refusal

    started.on_check = refuse
    monkeypatch.setattr(container, "rebuild_refused_on_start", lambda *_a, **_k: False)
    expected = MetadataReportError if mode == "file" else FirstBootError
    with pytest.raises(expected) as raised:
        container.main([])
    assert raised.value is refusal or raised.value.__cause__ is refusal
    assert started.held == []
    assert started.left_behind() == []


@pytest.mark.parametrize("mode", _MODES)
def test_a_persisted_state_refusal_prints_its_line_and_exits_1(
    start: Callable[[str], _Start], mode: str
) -> None:
    started = start(mode)

    def refuse() -> None:
        raise LedgerFromNewerBuild

    started.on_check = refuse
    with pytest.raises(SystemExit) as exited:
        container.main([])
    assert exited.value.code == str(LedgerFromNewerBuild())
    assert started.checks == 1
    assert started.left_behind() == []


@pytest.mark.parametrize("mode", _MODES)
def test_a_stop_during_the_check_exits_0_and_leaves_nothing(
    start: Callable[[str], _Start], mode: str
) -> None:
    started = start(mode)
    started.on_check = lambda: os.kill(os.getpid(), signal.SIGTERM)
    with pytest.raises(SystemExit) as exited:
        container.main([])
    assert exited.value.code == 0
    assert started.checks == 1
    assert started.left_behind() == []
    started.on_check = lambda: None
    assert opens(started.volume.database)


def test_an_unfinished_setup_closes_the_store_it_asked_and_opens_setup_as_before(
    start: Callable[[str], _Start], monkeypatch: pytest.MonkeyPatch
) -> None:
    started = start("setup")
    seen: list[object] = []

    def server(*_arguments: object, **keywords: object) -> None:
        seen.append(keywords)
        assert opens(started.volume.database)

    monkeypatch.setattr(container, "run_review_server", server)
    container.main([])
    assert seen == [
        {
            "first_boot_mode": FirstBootMode.RESUME_SETUP,
            "repository": None,
            "start_page": ANY,
        }
    ]
    assert started.left_behind() == []


def test_settings_refused_after_the_check_close_the_checked_store(
    start: Callable[[str], _Start], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The settings are read after the check, as before, so a refusal of
    theirs must release the store the start already holds."""
    started = start("store")
    for name in started.volume.environment:
        monkeypatch.delenv(name)
    with pytest.raises(SystemExit) as exited:
        container.main([])
    assert type(exited.value.code) is str
    assert started.checks == 1
    assert started.left_behind() == []
    assert opens(started.volume.database)


def _repository(**answers: object) -> Mock:
    repository = Mock()
    repository.owner_settings_store.return_value.activate_runtime.side_effect = (
        answers.get("settings")
    )
    return repository


@pytest.mark.parametrize("stop", [ValueError("unfinished"), SystemExit(0)])
def test_a_store_that_is_not_complete_is_closed_before_the_next_question(
    stop: BaseException,
) -> None:
    repository = _repository(settings=stop)
    store = VolumeStore(Mock(), checked=lambda: repository)
    with store:
        if isinstance(stop, Exception):
            assert store.complete() is False
        else:
            with pytest.raises(SystemExit):
                store.complete()
        repository.close.assert_called_once_with()
        assert store.repository is None
    repository.close.assert_called_once_with()


def test_a_refusal_while_asking_for_an_unfinished_setup_is_no_answer() -> None:
    """The open's refusal ends the start; only an unreadable setup is a no."""
    refusal = MetadataReportError("database is unavailable or incompatible")
    store = VolumeStore(Mock(side_effect=refusal), checked=Mock())
    with store, pytest.raises(MetadataReportError) as raised:
        store.resumable_setup()
    assert raised.value is refusal


def test_a_complete_store_is_the_one_handed_on_and_is_closed_at_the_end(
    tmp_path: Path,
) -> None:
    path = tmp_path / "application.sqlite3"
    open_repository(path).close()
    repository = _repository()
    with (
        pytest.raises(RuntimeError),
        VolumeStore(
            Mock(side_effect=AssertionError), checked=lambda: repository
        ) as store,
    ):
        mode = select_first_boot_mode(
            tmp_path,
            complete_store=store.complete,
            resumable_setup=store.resumable_setup,
            uninitialized_setup=store.uninitialized_setup,
        )
        assert mode is FirstBootMode.NORMAL
        assert store.repository is repository
        repository.close.assert_not_called()
        raise RuntimeError
    repository.close.assert_called_once_with()
