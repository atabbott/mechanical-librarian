"""The page a start answers with while it checks its database (#2852).

The check stays in the main thread, in its own order; `StartPage` answers on
the review listener from a second thread. It is given the listener's settings
and one small application, and no database path, store or credential. When the
server is ready it takes the listener over still listening: a connection that
arrives in between waits in the listener's queue, so none is refused.

Anyone who can reach the port can ask without end, and what the page spends
the check loses. So the page's thread may use only `_SHARE` of a processor,
whatever it is asked: past that it sleeps, and requests wait in the queue.
"""

from __future__ import annotations

import asyncio
import select
import selectors
import socket
import threading
import time
from contextlib import suppress

import uvicorn
from uvicorn.server import ServerState

from mechanical_librarian.infrastructure.security.review_protocol import (
    MAX_REVIEW_CONNECTIONS,
    REVIEW_HEADER_TIMEOUT_SECONDS,
)

# The page's bound: this share of one processor, after this many seconds of it
# saved up while nobody asked, enough for a browser to load the page at once.
_SHARE = 0.05
_SAVED_SECONDS = 0.25
# How long a connection the page accepted may still take to be answered once
# the server is ready.
_DRAIN_SECONDS = 1.0


class _Sparing(selectors.DefaultSelector):
    """The page's event loop asks this for work, so sleeping here is what
    holds the whole thread, handshakes and half-sent requests included, to its
    share. `stopping` turning readable ends the sleep and the bound."""

    def __init__(self, stopping: socket.socket) -> None:
        super().__init__()
        self._stopping = stopping
        self._saved = _SAVED_SECONDS
        self._at = time.monotonic()
        self._used: float | None = None

    def select(
        self, timeout: float | None = None
    ) -> list[tuple[selectors.SelectorKey, int]]:
        now, used = time.monotonic(), time.thread_time()
        spent = 0.0 if self._used is None else used - self._used
        self._saved = min(
            _SAVED_SECONDS, self._saved + (now - self._at) * _SHARE - spent
        )
        self._at, self._used = now, used
        if self._saved < 0:
            select.select([self._stopping], [], [], -self._saved / _SHARE)
        return super().select(timeout)


class StartPage:
    """One application answered on `config`'s address from its own thread,
    until `hand_over` or `close`. Raises, holding nothing, when the address
    cannot be bound or the thread cannot start."""

    def __init__(self, config: uvicorn.Config) -> None:
        config.load()
        self._config = config
        self._state = ServerState()
        self._welcoming: set[asyncio.Task[None]] = set()
        self._accepted = 0.0
        self._drain = False
        # A byte on this pair is what stops the thread. A stop signal can raise
        # in the main thread at any line, and one raised inside a lock's or an
        # event's own code would leave that locked and the thread running.
        self._stopping, self._stop_now = socket.socketpair()
        self._stopping.setblocking(False)
        self._stop_now.setblocking(False)
        self._stop = asyncio.Event()
        self._listener = socket.create_server(
            (config.host, config.port), backlog=config.backlog
        )
        try:
            self._listener.setblocking(False)
            self._loop = asyncio.SelectorEventLoop(_Sparing(self._stopping))
            self._thread = threading.Thread(
                target=self._run, name="start-page", daemon=True
            )
            self._thread.start()
        except Exception:
            # The server binds the address itself when there is no page.
            self._listener.close()
            raise

    def hand_over(self) -> socket.socket:
        """Answer what was accepted, stop, and return the open listener."""
        self._drain = True
        self._end()
        return self._listener

    def close(self) -> None:
        """Stop at once and close the listener; safe after `hand_over`."""
        self._end()
        self._listener.close()
        self._stop_now.close()

    def _end(self) -> None:
        # Refused when the thread has stopped already.
        with suppress(OSError):
            self._stop_now.send(b"0")
        # Its own waits end well within this; a start never hangs on the page.
        self._thread.join(10 * _DRAIN_SECONDS)

    def _run(self) -> None:
        try:
            self._loop.run_until_complete(self._answer())
        finally:
            self._loop.close()
            self._stopping.close()

    async def _answer(self) -> None:
        self._loop.add_reader(self._stopping, self._stop.set)
        self._listen()
        await self._stop.wait()
        self._loop.remove_reader(self._stopping)
        self._loop.remove_reader(self._listener)
        # Not for a connection that has long said nothing, as a browser keeps
        # one ready.
        deadline = self._loop.time()
        if self._drain:
            deadline = self._accepted + _DRAIN_SECONDS
        while self._open() and self._loop.time() < deadline:
            await asyncio.sleep(0.01)
        for task in self._welcoming:
            task.cancel()
        for connection in list(self._state.connections):
            transport = connection.transport
            assert isinstance(transport, asyncio.Transport)
            transport.abort()
        # The aborted connections close on the loop's next turns.
        closed_by = self._loop.time() + _DRAIN_SECONDS
        while self._open() and self._loop.time() < closed_by:
            await asyncio.sleep(0)

    def _open(self) -> int:
        return len(self._welcoming) + len(self._state.connections)

    def _listen(self) -> None:
        if not self._stop.is_set():
            self._loop.add_reader(self._listener, self._accept)

    def _accept(self) -> None:
        """Take one connection and count it at once, so a stop never drops one
        it took. While too many are open, or none can be taken, the rest wait
        in the queue."""
        connection = None
        if self._open() < MAX_REVIEW_CONNECTIONS - 1:
            with suppress(OSError):
                connection, _ = self._listener.accept()
        if connection is None:
            self._loop.remove_reader(self._listener)
            self._loop.call_later(0.1, self._listen)
            return
        connection.setblocking(False)
        self._accepted = self._loop.time()
        task = self._loop.create_task(self._welcome(connection))
        self._welcoming.add(task)
        task.add_done_callback(self._welcoming.discard)

    async def _welcome(self, connection: socket.socket) -> None:
        tls = self._config.ssl
        try:
            await self._loop.connect_accepted_socket(
                self._protocol,
                connection,
                ssl=tls,
                ssl_handshake_timeout=None
                if tls is None
                else REVIEW_HEADER_TIMEOUT_SECONDS,
            )
        except OSError:
            # The client left, or its TLS handshake failed or took too long.
            connection.close()

    def _protocol(self) -> asyncio.Protocol:
        protocol: asyncio.Protocol = self._config.http_protocol_class(  # type: ignore[call-arg]
            config=self._config,
            server_state=self._state,
            app_state={},
            _loop=self._loop,
        )
        return protocol


__all__ = ["StartPage"]
