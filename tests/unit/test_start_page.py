"""The listener a start answers on before its server exists (#2852).

`StartPage` serves from its own thread, hands the listener over without a
refused or reset connection, and may use only its share of a processor however
much it is asked. The last tests run the container's own start as a process.
"""

from __future__ import annotations

import http.client
import json
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import uvicorn

from mechanical_librarian.application.metadata_report import LedgerFromNewerBuild
from mechanical_librarian.bootstrap import composition, container_health
from mechanical_librarian.infrastructure import start_page as start_page_module
from mechanical_librarian.infrastructure.review_server import (
    ReviewServer,
    open_start_page,
    review_listener_config,
)
from mechanical_librarian.infrastructure.start_page import StartPage
from mechanical_librarian.interfaces.web.upgrade_waiting import (
    checking_html,
    create_checking_app,
)
from tests.support.ledger_partition import opens, rewrite
from tests.support.ports import ReservedPort
from tests.support.start_volume import StartVolume
from tests.support.tls import synthetic_tls_identity

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

_CHECKING = (503, b"checking\n")
_READY = (200, b"ready\n")


def _port() -> int:
    with closing(ReservedPort()) as reservation:
        return reservation.number


async def _ready(scope: Any, receive: Any, send: Any) -> None:
    """A server's readiness, and its lifespan."""
    if scope["type"] == "lifespan":
        for word in ("startup", "shutdown"):
            await receive()
            await send({"type": f"lifespan.{word}.complete"})
        return
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ready\n"})


def _config(
    port: int, identity: tuple[Path, Path] | None = None, application: Any = None
) -> uvicorn.Config:
    certificate, key = identity or (None, None)
    return review_listener_config(
        application
        or create_checking_app(
            canonical_origin=f"http://127.0.0.1:{port}",
            trusted_proxy_ips=(),
            require_forwarding=False,
        ),
        "127.0.0.1",
        port,
        None if certificate is None else str(certificate),
        None if key is None else str(key),
        shutdown_seconds=1,
    )


def _ask(
    port: int,
    path: str = "/health/ready",
    *,
    tls: ssl.SSLContext | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, bytes]:
    answer, body = _asked(port, path, tls=tls, headers=headers)
    return answer.status, body


def _asked(
    port: int,
    path: str,
    *,
    tls: ssl.SSLContext | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[http.client.HTTPResponse, bytes]:
    with closing(
        http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        if tls is None
        else http.client.HTTPSConnection("127.0.0.1", port, timeout=20, context=tls)
    ) as connection:
        connection.request("GET", path, headers=headers or {})
        answer = connection.getresponse()
        return answer, answer.read()


@contextmanager
def _asked_without_pause(
    ask: Callable[[], object], clients: int
) -> Iterator[Counter[object]]:
    """Every answer, or the kind of failure, that so many clients get."""
    seen: Counter[object] = Counter()
    stop = threading.Event()

    def client() -> None:
        while not stop.is_set():
            try:
                seen[ask()] += 1
            except (OSError, http.client.HTTPException) as error:
                seen[repr(error)] += 1

    threads = [threading.Thread(target=client, daemon=True) for _ in range(clients)]
    for thread in threads:
        thread.start()
    try:
        yield seen
    finally:
        stop.set()
        for thread in threads:
            thread.join(30)


@contextmanager
def _taken_over(page: StartPage, config: uvicorn.Config) -> Iterator[ReviewServer]:
    server = ReviewServer(config)
    thread = threading.Thread(target=lambda: server.serve_review(page), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.should_exit = True
        thread.join(15)
        assert not thread.is_alive()


@pytest.mark.parametrize("direct", [False, True], ids=["plain", "tls"])
def test_the_server_takes_the_listener_over_without_losing_a_request(
    tmp_path: Path, direct: bool
) -> None:
    identity = synthetic_tls_identity(tmp_path) if direct else None
    context = ssl._create_unverified_context() if direct else None
    port = _port()
    page = StartPage(_config(port, identity))
    with _asked_without_pause(lambda: _ask(port, tls=context), 12) as seen:
        while seen[_CHECKING] < 50:
            time.sleep(0.01)
        with _taken_over(page, _config(port, identity, _ready)):
            deadline = time.monotonic() + 30
            while seen[_READY] < 100 and time.monotonic() < deadline:
                time.sleep(0.01)
            answers = dict(seen)
            # Uvicorn's own stop, below, is not the hand-over's.
    assert set(answers) == {_CHECKING, _READY}
    assert answers[_READY] >= 100


def test_a_request_still_arriving_at_the_hand_over_is_answered() -> None:
    port = _port()
    page = StartPage(_config(port))
    with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
        client.sendall(b"GET /health/ready HTTP/1.1\r\n")
        _ask(port)
        thread = threading.Thread(target=page.hand_over)
        thread.start()
        time.sleep(0.2)
        client.sendall(b"Host: x\r\n\r\n")
        answer = b""
        while block := client.recv(4096):
            answer += block
        thread.join(10)
    page.close()
    assert answer.startswith(b"HTTP/1.1 503") and answer.endswith(b"checking\n")


def test_a_connection_that_never_asks_does_not_hold_the_server_up() -> None:
    """A browser keeps an unused connection ready; the start does not wait
    for one, and a flood of them is let go within the drain."""
    port = _port()
    page = StartPage(_config(port))
    with socket.create_connection(("127.0.0.1", port), timeout=10):
        _ask(port)
        time.sleep(start_page_module._DRAIN_SECONDS)
        started = time.monotonic()
        page.hand_over()
        assert time.monotonic() - started < 0.5
    page.close()


def test_a_closed_page_refuses_and_leaves_no_thread() -> None:
    port = _port()
    page = StartPage(_config(port))
    assert _ask(port) == _CHECKING
    page.close()
    page.close()
    assert not page._thread.is_alive()
    with pytest.raises(ConnectionRefusedError):
        _ask(port)
    # The address is free at once for the waiting page or the next start.
    StartPage(_config(port)).close()


def test_the_page_is_held_to_its_share_of_a_processor() -> None:
    """Eight clients that never pause use up what was saved, then get only
    the share; a client that asks now and then is still answered soon."""
    port = _port()
    page = StartPage(_config(port))
    try:
        assert page._thread.ident is not None
        clock = time.pthread_getcpuclockid(page._thread.ident)
        with _asked_without_pause(lambda: _ask(port), 8) as seen:
            time.sleep(1.0)
            used, at = time.clock_gettime(clock), time.monotonic()
            time.sleep(3.0)
            share = (time.clock_gettime(clock) - used) / (time.monotonic() - at)
            asked = time.monotonic()
            assert _ask(port) == _CHECKING
            waited = time.monotonic() - asked
        assert set(seen) == {_CHECKING}
    finally:
        page.close()
    assert share < 2 * start_page_module._SHARE
    assert waited < 2


def test_the_share_is_kept_by_sleeping_and_never_delays_a_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=100.0, used=0.0)
    slept: list[float] = []

    def wait(_read: object, _write: object, _error: object, seconds: float) -> None:
        slept.append(seconds)
        clock.now += seconds

    monkeypatch.setattr(
        start_page_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, thread_time=lambda: clock.used),
    )
    monkeypatch.setattr(start_page_module, "select", SimpleNamespace(select=wait))
    selector = start_page_module._Sparing(None)  # type: ignore[arg-type]
    try:
        for _ in range(1000):
            selector.select(0)
            clock.used += 0.01
            clock.now += 0.01
    finally:
        selector.close()
    # Ten seconds of work take what was saved, then the share of the time.
    assert clock.used / (clock.now - 100.0) == pytest.approx(
        start_page_module._SHARE, rel=0.05
    )
    assert len(slept) > 900


def test_a_long_quiet_time_saves_up_no_more_than_one_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=100.0, used=0.0)
    slept: list[float] = []
    monkeypatch.setattr(
        start_page_module,
        "time",
        SimpleNamespace(monotonic=lambda: clock.now, thread_time=lambda: clock.used),
    )
    monkeypatch.setattr(
        start_page_module,
        "select",
        SimpleNamespace(select=lambda *waited: slept.append(waited[3])),
    )
    selector = start_page_module._Sparing(None)  # type: ignore[arg-type]
    try:
        selector.select(0)
        clock.now += 3600.0
        selector.select(0)
        clock.used += start_page_module._SAVED_SECONDS + 0.01
        selector.select(0)
    finally:
        selector.close()
    assert slept == [pytest.approx(0.01 / start_page_module._SHARE)]


def test_a_handshake_that_never_comes_is_let_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(start_page_module, "REVIEW_HEADER_TIMEOUT_SECONDS", 0.3)
    port = _port()
    page = StartPage(_config(port, synthetic_tls_identity(tmp_path)))
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
            assert client.recv(1) == b""
    finally:
        page.close()


def test_a_stop_ends_the_pages_sleep_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(start_page_module, "_SHARE", 0.00001)
    monkeypatch.setattr(start_page_module, "_SAVED_SECONDS", 0.0)
    port = _port()
    page = StartPage(_config(port))
    with socket.create_connection(("127.0.0.1", port), timeout=10):
        time.sleep(0.3)
        started = time.monotonic()
        page.close()
        assert time.monotonic() - started < 0.5


def test_a_stop_signal_at_any_line_of_the_hand_over_still_ends_the_page() -> None:
    """The container's stop raises wherever the main thread is. Raised inside
    an event's own lock it once left the page running, and the start with it."""

    def stopped_at(step: int) -> bool:
        page = StartPage(_config(_port()))
        left = step

        def trace(_frame: object, _event: str, _argument: object) -> Any:
            nonlocal left
            left -= 1
            if left == 0:
                raise SystemExit(0)
            return trace

        before = sys.gettrace()
        try:
            sys.settrace(trace)
            page.hand_over()
        except SystemExit:
            pass
        finally:
            sys.settrace(before)
        closing_thread = threading.Thread(target=page.close, daemon=True)
        closing_thread.start()
        closing_thread.join(5)
        assert not closing_thread.is_alive(), step
        assert not page._thread.is_alive()
        return left > 0

    step = 1
    while not stopped_at(step):
        step += 1
    assert step > 10


def test_too_many_open_connections_wait_in_the_queue() -> None:
    port = _port()
    page = StartPage(_config(port))
    held = []
    try:
        for _ in range(start_page_module.MAX_REVIEW_CONNECTIONS + 5):
            held.append(socket.create_connection(("127.0.0.1", port), timeout=10))
        time.sleep(0.5)
        assert page._open() == start_page_module.MAX_REVIEW_CONNECTIONS - 1
        for connection in held:
            connection.close()
        held.clear()
        assert _ask(port) == _CHECKING
    finally:
        for connection in held:
            connection.close()
        page.close()


@pytest.mark.parametrize("cause", ["settings", "port"])
def test_a_start_goes_on_without_the_page_it_cannot_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    volume = StartVolume(tmp_path, "file", _port())
    config = volume.data / "config.json"
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1] if cause == "port" else volume.port
        if cause == "settings":
            config.write_text("{}", encoding="utf-8")
        with composition.checking_page(config, "127.0.0.1", port) as page:
            assert page is None


def test_a_page_whose_thread_cannot_start_leaves_the_address_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A process out of threads has no page, and its server binds as before."""
    volume = StartVolume(tmp_path, "file", _port())
    tried: list[str] = []

    def refused(thread: threading.Thread) -> None:
        tried.append(thread.name)
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refused)
    with composition.checking_page(
        volume.data / "config.json", "127.0.0.1", volume.port
    ) as page:
        assert page is None
        assert tried == ["start-page"]
        socket.create_server(("127.0.0.1", volume.port)).close()


def test_the_page_speaks_the_listeners_own_tls(tmp_path: Path) -> None:
    volume = StartVolume(tmp_path, "file", _port(), tls=True)
    context = ssl.create_default_context(cafile=str(volume.certificate))
    context.check_hostname = False
    with composition.checking_page(
        volume.data / "config.json", "127.0.0.1", volume.port
    ) as page:
        assert page is not None
        assert _ask(volume.port, tls=context) == _CHECKING
        # At the origin itself, and with no forwarding asked for.
        status, body = _ask(volume.port, "/", tls=context)
        assert status == 503 and body.startswith(b"<!doctype html>")


@pytest.mark.parametrize("trusted", [True, False], ids=["proxy", "stranger"])
def test_the_page_trusts_the_proxies_the_settings_name(
    tmp_path: Path, trusted: bool
) -> None:
    """Behind a proxy that ends TLS the page answers what the proxy forwards
    for the public origin, and nothing that names no forwarding."""
    volume = StartVolume(tmp_path, "file", _port())
    config = volume.data / "config.json"
    document = json.loads(config.read_text(encoding="utf-8"))
    document["review"].update(
        canonical_origin="https://library.example",
        trusted_proxy_ips=["127.0.0.1" if trusted else "192.0.2.1"],
    )
    config.write_text(json.dumps(document), encoding="utf-8")
    forwarded = {
        "Host": "library.example",
        "X-Forwarded-Host": "library.example",
        "X-Forwarded-Proto": "https",
    }
    with composition.checking_page(config, "127.0.0.1", volume.port) as page:
        assert page is not None
        assert _ask(volume.port, "/", headers=forwarded)[0] == (503 if trusted else 400)
        direct = {"Host": "library.example"}
        assert _ask(volume.port, "/", headers=direct)[0] == 400


@pytest.mark.parametrize(
    ("origin", "tls", "forwarded"),
    [
        ("https://library.example", False, True),
        (None, True, False),
        (None, False, False),
    ],
    ids=["proxy", "direct", "plain"],
)
def test_the_page_asks_for_forwarding_where_the_server_does(
    tmp_path: Path, origin: str | None, tls: bool, forwarded: bool
) -> None:
    volume = StartVolume(tmp_path, "file", _port(), tls=tls)
    config = volume.data / "config.json"
    if origin is not None:
        document = json.loads(config.read_text(encoding="utf-8"))
        document["review"].update(
            canonical_origin=origin, trusted_proxy_ips=["192.0.2.9", "192.0.2.1"]
        )
        config.write_text(json.dumps(document), encoding="utf-8")
    given: list[dict[str, object]] = []

    def application(**settings: Any) -> Any:
        given.append(settings)
        return create_checking_app(**settings)

    with open_start_page(
        composition._review_listener, application, config, "127.0.0.1", volume.port
    ) as page:
        assert page is not None
    assert given == [
        {
            "canonical_origin": origin or volume.origin,
            "trusted_proxy_ips": ("192.0.2.1", "192.0.2.9") if origin else (),
            "require_forwarding": forwarded,
        }
    ]


def test_a_page_closes_before_the_starts_failure_leaves(tmp_path: Path) -> None:
    volume = StartVolume(tmp_path, "file", _port())
    with pytest.raises(RuntimeError, match="refused"):
        with composition.checking_page(
            volume.data / "config.json", "127.0.0.1", volume.port
        ) as page:
            assert page is not None
            assert _ask(volume.port) == _CHECKING
            assert (
                container_health.check(volume.data / "config.json", port=volume.port)
                == "not_ready_503"
            )
            raise RuntimeError("refused")
    with pytest.raises(ConnectionRefusedError):
        _ask(volume.port)


@pytest.mark.parametrize("command", [False, True], ids=["store", "command"])
def test_a_served_command_ends_as_uvicorns_own_run_does(command: bool) -> None:
    """`review-serve` swallows Ctrl-C and exits 3 when it never started, as
    `uvicorn.run` does; the store-mode server never did either."""
    server = ReviewServer(_config(_port(), application=_ready))

    def interrupted(_server: uvicorn.Server) -> None:
        server.started = True
        raise KeyboardInterrupt

    with patch.object(uvicorn.Server, "run", interrupted):
        if command:
            server.serve_review(command=True)
        else:
            with pytest.raises(KeyboardInterrupt):
                server.serve_review()
    server.started = False
    with patch.object(uvicorn.Server, "run"):
        if command:
            with pytest.raises(SystemExit) as exited:
                server.serve_review(command=True)
            assert exited.value.code == 3
        else:
            server.serve_review()


# The container's own start, as a process ---------------------------------


@contextmanager
def _started(volume: StartVolume, wait: float, **options: bool) -> Iterator[Any]:
    process = volume.start(wait, **options)
    try:
        yield process
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=30)


def _follow(
    volume: StartVolume,
    process: subprocess.Popen[str],
    until: tuple[int, bytes] | None,
) -> list[object]:
    """Each different answer the start's port gives, in order."""
    seen: list[object] = []
    deadline = time.monotonic() + 90
    while process.poll() is None and time.monotonic() < deadline:
        try:
            answer: object = _ask(volume.port)
        except OSError:
            answer = "none"
        if not seen or seen[-1] != answer:
            seen.append(answer)
        if until is not None and answer == until:
            return seen
        time.sleep(0.02)
    assert process.poll() is not None
    return seen


@pytest.mark.parametrize("mode", ["file", "store", "setup"])
def test_a_start_answers_checking_then_serves(tmp_path: Path, mode: str) -> None:
    volume = StartVolume(tmp_path, mode, _port())
    with _started(volume, 0.5) as process:
        assert _follow(volume, process, _READY) == ["none", _CHECKING, _READY]
        process.send_signal(signal.SIGTERM)
        output, log = process.communicate(timeout=60)
    assert process.returncode == 0
    # Two probes and the server's own open follow the first question of an
    # unfinished setup, as before; any other start checks once.
    assert output.count("check\n") == (4 if mode == "setup" else 1)
    # The page adds no line, and the server still says where it listens.
    assert log.count("Started server process") == 1
    assert (
        f"Uvicorn running on http://127.0.0.1:{volume.port} (Press CTRL+C to quit)"
        in log
    )


@pytest.mark.parametrize("mode", ["file", "store", "setup"])
def test_the_server_answers_what_the_page_before_it_asks_for(
    tmp_path: Path, mode: str
) -> None:
    """A page that arrives just before the hand-over asks for its script and
    styling just after it. Whichever server follows gives the same answer."""
    volume = StartVolume(tmp_path, mode, _port())

    def loaded() -> dict[str, tuple[int, dict[str, str], bytes]]:
        page = checking_html()
        answers = {}
        for path in re.findall(r'(?:src|href)="([^"]+)"', page):
            answer, body = _asked(volume.port, path)
            headers = {name.lower(): value for name, value in answer.getheaders()}
            headers.pop("connection", None)
            # The server alone names the build its workspace came from.
            headers.pop("x-ml-build-identity", None)
            assert "no-store" in headers["cache-control"]
            if mode == "setup":
                # Setup sets security headers of its own on all it answers.
                headers = {"content-type": headers["content-type"]}
            answers[path] = (answer.status, headers, body)
        return answers

    with _started(volume, 1.0) as process:
        _follow(volume, process, _CHECKING)
        before = loaded()
        _follow(volume, process, _READY)
        after = loaded()
        process.send_signal(signal.SIGTERM)
        process.communicate(timeout=60)
    assert len(before) == 3 and {status for status, _, _ in before.values()} == {200}
    assert after == before


@pytest.mark.parametrize("mode", ["file", "store"])
def test_a_refused_start_closes_the_page_and_prints_its_one_line(
    tmp_path: Path, mode: str
) -> None:
    volume = StartVolume(tmp_path, mode, _port())
    with _started(volume, 1.0, refuse=True) as process:
        seen = _follow(volume, process, None)
        output, log = process.communicate(timeout=60)
    assert seen[:2] == ["none", _CHECKING]
    assert seen[2:] in ([], ["none"])
    assert process.returncode == 1
    assert log == f"{LedgerFromNewerBuild()}\n"


@pytest.mark.parametrize("mode", ["file", "store"])
def test_a_refusal_the_start_rebuilds_from_shows_the_page_twice(
    tmp_path: Path, mode: str
) -> None:
    """Derived state the open refuses is regenerated once, with nothing
    listening, and the second attempt answers again before it serves."""
    volume = StartVolume(tmp_path, mode, _port())
    assert (
        rewrite(
            volume.database,
            "INSERT INTO review_preparation_presentation(row_id,row_kind,run_id,"
            "state,started_at,updated_at,total,active_count,read,"
            "searches_finished,compared,checked,ready,failed,completion_count) "
            "VALUES('run','run','preparation_run_'||printf('%064d',0),'running',"
            "1,1,0,0,0,0,0,0,0,0,0)",
        )
        == 1
    )
    with _started(volume, 1.0) as process:
        seen = _follow(volume, process, _READY)
        process.send_signal(signal.SIGTERM)
        _, log = process.communicate(timeout=60)
    assert seen == ["none", _CHECKING, "none", _CHECKING, _READY]
    assert '"outcome":"regenerated"' in log
    assert process.returncode == 0


@pytest.mark.parametrize("mode", ["file", "store"])
def test_a_stop_during_the_check_ends_the_start_at_once(
    tmp_path: Path, mode: str
) -> None:
    volume = StartVolume(tmp_path, mode, _port())
    with _started(volume, 60.0) as process:
        _follow(volume, process, _CHECKING)
        # The page answers a moment before the check begins.
        assert process.stdout.readline() == "check\n"
        with socket.create_connection(("127.0.0.1", volume.port), timeout=10):
            stopped = time.monotonic()
            process.send_signal(signal.SIGTERM)
            _, log = process.communicate(timeout=30)
            assert time.monotonic() - stopped < 5
    assert process.returncode == 0
    assert log == ""
    assert opens(volume.database)
    assert not [name for name in volume.data.iterdir() if name.name.startswith(".")]


def test_a_taken_port_fails_the_start_where_it_did(tmp_path: Path) -> None:
    with socket.create_server(("127.0.0.1", 0)) as taken:
        volume = StartVolume(tmp_path, "file", taken.getsockname()[1])
        with _started(volume, 0.0) as process:
            output, log = process.communicate(timeout=60)
    assert process.returncode == 3
    assert output == "check\n"
    assert "address already in use" in log


def test_ctrl_c_ends_a_served_file_mode_start_without_a_traceback(
    tmp_path: Path,
) -> None:
    volume = StartVolume(tmp_path, "file", _port())
    with _started(volume, 0.0) as process:
        _follow(volume, process, _READY)
        process.send_signal(signal.SIGINT)
        _, log = process.communicate(timeout=60)
    assert process.returncode == 0
    assert "Traceback" not in log
