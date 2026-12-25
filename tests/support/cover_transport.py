"""A cover download over a scripted transport, with no network."""

import socket
from unittest.mock import patch

from mechanical_librarian.adapters.providers.remote_cover import (
    CoverDeadline,
    RemoteCover,
    fetch_remote_cover,
)
from mechanical_librarian.application.metadata_report import CoverRedirects


class _FakeSocket:
    def __init__(self, headers: bytes, body: bytes = b"") -> None:
        self.headers = bytearray(headers)
        self.body = bytearray(body)
        self.body_bytes_read = 0
        self.maximum_recv = 0
        self.sent = bytearray()

    def __enter__(self) -> "_FakeSocket":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def close(self) -> None:
        return None

    def getpeername(self) -> tuple[str, int]:
        return ("8.8.8.8", 443)

    def recv(self, maximum: int) -> bytes:
        self.maximum_recv = max(self.maximum_recv, maximum)
        source = self.headers if self.headers else self.body
        if not source:
            return b""
        size = min(maximum, len(source))
        value = bytes(source[:size])
        del source[:size]
        if source is self.body:
            self.body_bytes_read += size
        return value

    def sendall(self, value: bytes) -> None:
        self.sent.extend(value)

    def settimeout(self, _value: float) -> None:
        return None


class _FakeContext:
    """Record each TLS host name; assert it when one host is expected."""

    def __init__(self, expected: str | None = "example.com") -> None:
        self.expected = expected
        self.hostnames: list[str] = []

    def wrap_socket(self, raw: _FakeSocket, *, server_hostname: str) -> _FakeSocket:
        if self.expected is not None and server_hostname != self.expected:
            raise AssertionError(server_hostname)
        self.hostnames.append(server_hostname)
        return raw


# Open Library's closed archive route (#1752). Every id, item, zip, datanode and
# Location below is synthetic.
_COVER_URL = "https://covers.openlibrary.org/b/id/7-L.jpg?default=false"
_HOP1 = "https://archive.org/download/olcovers0/olcovers0-L.zip/7-L.jpg"
_HOP2 = (
    "https://ia800100.us.archive.org/view_archive.php"
    "?archive=/12/items/olcovers0/olcovers0-L.zip&file=7-L.jpg"
)


_AGENT = "Mechanical-Librarian (operator@example.invalid)"


def _redirect(location: str) -> _FakeSocket:
    return _FakeSocket(
        b"HTTP/1.1 302 Found\r\nLocation: "
        + location.encode("ascii")
        + b"\r\nContent-Length: 8\r\n\r\n",
        b"redirect",
    )


def _image(body: bytes = b"cover") -> _FakeSocket:
    return _FakeSocket(
        b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\nContent-Length: "
        + str(len(body)).encode("ascii")
        + b"\r\n\r\n",
        body,
    )


class _Route:
    """Fake DNS, pinned sockets and TLS for each hop of one closed chain."""

    def __init__(
        self, *sockets: object, answers: dict[str, tuple[str, ...]] | None = None
    ) -> None:
        self.sockets = sockets
        self.answers = answers or {}
        self.lookups: list[str] = []
        self.context = _FakeContext(None)
        self.connects = 0

    def _lookup(
        self, host: str, port: int, type: int
    ) -> list[tuple[int, int, int, str, tuple[str, int]]]:
        assert (port, type) == (443, socket.SOCK_STREAM)
        self.lookups.append(host)
        return [
            (2, 1, 6, "", (address, 443))
            for address in self.answers.get(host, ("8.8.8.8",))
        ]

    def _connect(self, address: tuple[str, int], timeout: float) -> object:
        assert address == ("8.8.8.8", 443)
        assert 0 < timeout <= 5.0
        value = self.sockets[self.connects]
        self.connects += 1
        return value

    def fetch(
        self,
        url: str = _COVER_URL,
        *,
        deadline: CoverDeadline | float | None = None,
        user_agent: str | None = _AGENT,
    ) -> RemoteCover:
        with (
            patch("socket.getaddrinfo", side_effect=self._lookup),
            patch("socket.create_connection", side_effect=self._connect),
            patch("ssl.create_default_context", return_value=self.context),
        ):
            return fetch_remote_cover(
                url,
                deadline=CoverDeadline.start() if deadline is None else deadline,
                redirects=CoverRedirects.OPEN_LIBRARY_ARCHIVE,
                user_agent=user_agent,
            )
