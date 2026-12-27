from __future__ import annotations

import socket
import ssl
import threading
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from mechanical_librarian.infrastructure.security.credentials import (
    _TargetAuth,
    target_client_token,
)
from tests.support.tls import synthetic_tls_identity

_RESPONSE = (
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
)


@pytest.mark.parametrize(
    ("method", "path", "authorization"),
    (
        ("GET", "/api/me", "Bearer synthetic-token"),
        ("GET", "/api/libraries/library/items", "Bearer synthetic-token"),
        ("GET", "/api/items/item/cover", "Bearer synthetic-token"),
        ("PATCH", "/api/items/item/media", "Bearer synthetic-token"),
        ("POST", "/api/items/item/cover", "Bearer synthetic-token"),
        ("POST", "/api/items/item/media", None),
    ),
    ids=(
        "get_me",
        "get_library_items",
        "get_cover",
        "patch_media",
        "post_cover",
        "post_media_refused",
    ),
)
def test_authorizes_only_supported_field_effect_paths(
    method: str, path: str, authorization: str | None
) -> None:
    auth = _TargetAuth("http://127.0.0.1:8080", "synthetic-token")
    request = httpx.Request(method, "http://127.0.0.1:8080" + path)
    assert next(auth.auth_flow(request)).headers.get("Authorization") == authorization


def test_a_target_client_keeps_the_configured_origin_and_timeout() -> None:
    # A host name may be written in capitals, with no port and a final slash.
    with target_client_token("http://MEDIABOX/", "synthetic-token", 7) as client:
        request = client.build_request("GET", "/api/me")

        assert request.url == httpx.URL("http://mediabox/api/me")
        assert client.auth is not None
        authorized = next(client.auth.auth_flow(request))
        assert authorized.headers["Authorization"] == "Bearer synthetic-token"
        assert client.timeout == httpx.Timeout(7.0)


def test_a_target_client_checks_the_certificate_against_its_own_trust_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A certificate the environment trusts is still refused by a target client."""
    certificate, private_key = synthetic_tls_identity(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(certificate), str(private_key))
    with closing(socket.create_server(("127.0.0.1", 0))) as listener:
        listener.settimeout(5)

        def serve() -> None:
            try:
                raw, _ = listener.accept()
                with context.wrap_socket(raw, server_side=True) as stream:
                    stream.recv(4096)
                    stream.sendall(_RESPONSE)
            except OSError:
                # A client that refuses the certificate ends the handshake.
                pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        port = listener.getsockname()[1]
        with target_client_token(
            f"https://127.0.0.1:{port}", "synthetic-token", 5
        ) as client:
            with pytest.raises(httpx.ConnectError) as refused:
                client.get("/api/me")
        thread.join(timeout=5)

    causes: list[BaseException] = []
    error: BaseException | None = refused.value
    while error is not None:
        causes.append(error)
        error = error.__cause__ or error.__context__
    assert any(isinstance(cause, ssl.SSLCertVerificationError) for cause in causes)


def test_a_target_client_opens_one_connection_at_a_time_and_never_reuses_it() -> None:
    accepted: list[socket.socket] = []
    first_waiting = threading.Event()
    second_sending = threading.Event()
    second_connected = threading.Event()
    held: list[tuple[bool, bool]] = []

    def answer(connection: socket.socket, index: int) -> None:
        with connection:
            while connection.recv(65_536):
                if index == 0 and not first_waiting.is_set():
                    # Hold the first answer until the second request is being
                    # sent, then give it time to open a connection of its own.
                    first_waiting.set()
                    held.append((second_sending.wait(5), second_connected.wait(1.0)))
                connection.sendall(_RESPONSE)

    with closing(socket.create_server(("127.0.0.1", 0))) as listener:

        def accept() -> None:
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                accepted.append(connection)
                if len(accepted) == 2:
                    second_connected.set()
                threading.Thread(
                    target=answer, args=(connection, len(accepted) - 1), daemon=True
                ).start()

        acceptor = threading.Thread(target=accept, daemon=True)
        acceptor.start()
        port = listener.getsockname()[1]
        statuses: list[int] = []
        sent: list[httpx.Request] = []

        def sending(request: httpx.Request) -> None:
            # Runs after the first request is sent, just before the second
            # asks the client for a connection.
            sent.append(request)
            if len(sent) == 2:
                second_sending.set()

        with target_client_token(
            f"http://127.0.0.1:{port}", "synthetic-token", 5
        ) as client:
            client.event_hooks = {"request": [sending], "response": []}

            def read() -> None:
                statuses.append(client.get("/api/me").status_code)

            first = threading.Thread(target=read)
            first.start()
            assert first_waiting.wait(5)
            second = threading.Thread(target=read)
            second.start()
            first.join(5)
            second.join(5)
        # Wakes the blocked accept so its thread ends with the test.
        listener.shutdown(socket.SHUT_RDWR)
        acceptor.join(5)
        assert not acceptor.is_alive()

    assert statuses == [200, 200]
    # The second request was being sent while the first was held, and it
    # opened no connection until the first answer was complete.
    assert held == [(True, False)]
    assert len(accepted) == 2
