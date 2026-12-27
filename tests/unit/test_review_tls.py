from __future__ import annotations

import asyncio
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch

import httpx
import pytest
import uvicorn
from argon2 import PasswordHasher
from uvicorn.config import Config, create_ssl_context
from uvicorn.server import ServerState

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.configuration import (
    CONFIG_SCHEMA,
    ApplicationConfiguration,
    ConfigurationError,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.bootstrap import container_health
from mechanical_librarian.bootstrap.composition import (
    run_review_server,
    serve_upgrade_waiting,
)
from mechanical_librarian.infrastructure.security.review_protocol import (
    MAX_REVIEW_CONNECTIONS,
    REVIEW_HEADER_TIMEOUT_SECONDS,
    REVIEW_TLS_CIPHERS,
    BoundedReviewH11Protocol,
)
from mechanical_librarian.infrastructure.security.review_tls import (
    REJECT_ENCRYPTED_PRIVATE_KEY_PASSWORD,
    open_review_tls_identity,
)
from mechanical_librarian.infrastructure.settings_authority import (
    ORIGIN_VARIABLE,
    REVIEW_BOOTSTRAP_SCHEMA,
    TLS_CERTIFICATE_VARIABLE,
    TLS_PRIVATE_KEY_VARIABLE,
    TRUSTED_PROXIES_VARIABLE,
    VARIABLE_PREFIX,
    resolve_review_bootstrap,
)
from mechanical_librarian.interfaces.web.upgrade_waiting import ResetPending, Waiting
from tests.support.ports import ReservedPort
from tests.support.tls import synthetic_tls_identity


def _encrypted_private_key(source: Path, destination: Path, password: str) -> Path:
    subprocess.run(
        [
            "openssl",
            "pkey",
            "-in",
            str(source),
            "-aes256",
            "-passout",
            "pass:" + password,
            "-out",
            str(destination),
        ],
        check=True,
        capture_output=True,
    )
    os.chmod(destination, 0o600)
    return destination


def test_matching_owner_only_identity_is_descriptor_bound_and_reopenable() -> None:
    with tempfile.TemporaryDirectory() as directory:
        certificate, private_key = synthetic_tls_identity(Path(directory))
        for _ in range(2):
            with open_review_tls_identity(
                str(certificate), str(private_key)
            ) as identity:
                assert Path(identity.certificate_file).exists()
                assert Path(identity.private_key_file).exists()
            assert not Path(identity.certificate_file).exists()
            assert not Path(identity.private_key_file).exists()


def test_incomplete_mismatched_linked_or_exposed_identity_fails_closed() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        certificate, private_key = synthetic_tls_identity(root, "first")
        _, other_key = synthetic_tls_identity(root, "second")
        linked = root / "linked.key"
        linked.symlink_to(private_key)
        exposed = root / "exposed.key"
        exposed.write_bytes(private_key.read_bytes())
        os.chmod(exposed, 0o644)
        encrypted = _encrypted_private_key(
            private_key,
            root / "encrypted.key",
            "synthetic-test-password",
        )
        empty_encrypted = _encrypted_private_key(
            private_key, root / "empty-encrypted.key", ""
        )
        assert empty_encrypted.read_bytes().startswith(
            b"-----BEGIN ENCRYPTED PRIVATE KEY-----"
        )
        for candidate_certificate, candidate_key in (
            (None, str(private_key)),
            (str(certificate), None),
            (str(certificate), str(other_key)),
            (str(certificate), str(linked)),
            (str(certificate), str(exposed)),
            (str(certificate), str(encrypted)),
            (str(certificate), str(empty_encrypted)),
        ):
            with pytest.raises(ConfigurationError):
                with open_review_tls_identity(candidate_certificate, candidate_key):
                    pytest.fail("invalid TLS identity was admitted")


def test_uvicorn_second_load_rejects_encrypted_keys_noninteractively() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        certificate, private_key = synthetic_tls_identity(root)
        encrypted = _encrypted_private_key(
            private_key,
            root / "encrypted.key",
            "synthetic-test-password",
        )
        arguments = {
            "password": REJECT_ENCRYPTED_PRIVATE_KEY_PASSWORD,
            "ssl_version": ssl.PROTOCOL_TLS_SERVER,
            "cert_reqs": ssl.CERT_NONE,
            "ca_certs": None,
            "ciphers": "TLSv1",
        }
        create_ssl_context(str(certificate), str(private_key), **arguments)
        with pytest.raises(ssl.SSLError):
            create_ssl_context(str(certificate), str(encrypted), **arguments)


def test_encrypted_envelopes_fail_before_ssl_parsing() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        certificate, private_key = synthetic_tls_identity(root)
        encrypted = (
            _encrypted_private_key(
                private_key,
                root / ("empty.key" if password == "" else "protected.key"),
                password,
            )
            for password in ("", "synthetic-test-password")
        )
        with patch(
            "mechanical_librarian.infrastructure.security.review_tls.ssl.SSLContext"
        ) as context:
            for candidate in encrypted:
                with pytest.raises(ConfigurationError):
                    with open_review_tls_identity(str(certificate), str(candidate)):
                        pytest.fail("encrypted key reached SSL parsing")
        context.assert_not_called()


@pytest.fixture
def protocol_environment() -> Iterator[tuple[Config, asyncio.AbstractEventLoop]]:
    """One loaded uvicorn config over its own event loop, closed after use."""

    loop = asyncio.new_event_loop()

    async def app(scope, receive, send):
        return None

    config = Config(app, log_config=None)
    config.load()
    yield config, loop
    loop.close()


def _protocol(
    environment: tuple[Config, asyncio.AbstractEventLoop],
    state: ServerState | None = None,
) -> tuple[BoundedReviewH11Protocol, Mock]:
    config, loop = environment
    protocol = BoundedReviewH11Protocol(config, state or ServerState(), {}, _loop=loop)
    transport = Mock()
    transport.get_extra_info.side_effect = lambda name: {
        "sockname": ("127.0.0.1", 8443),
        "peername": ("127.0.0.1", 50000),
        "sslcontext": object(),
    }.get(name)
    transport.is_closing.return_value = False
    return protocol, transport


def test_incomplete_headers_are_closed_on_the_fixed_timeout(
    protocol_environment: tuple[Config, asyncio.AbstractEventLoop],
) -> None:
    protocol, transport = _protocol(protocol_environment)
    protocol.connection_made(transport)
    assert REVIEW_HEADER_TIMEOUT_SECONDS == 10.0
    protocol.data_received(b"GET /login HTTP/1.1\r\nHost:")
    assert protocol._review_header_timeout is not None
    protocol._expire_review_header()
    transport.close.assert_called_once_with()
    protocol.connection_lost(None)


def test_excess_connections_are_closed_before_request_processing(
    protocol_environment: tuple[Config, asyncio.AbstractEventLoop],
) -> None:
    state = ServerState()
    state.connections.update(Mock() for _ in range(MAX_REVIEW_CONNECTIONS))
    protocol, transport = _protocol(protocol_environment, state)
    protocol.connection_made(transport)
    transport.close.assert_called_once_with()
    assert protocol._review_header_timeout is None
    protocol.connection_lost(None)


def test_installed_command_serves_only_the_canonical_https_boundary() -> None:
    with (
        tempfile.TemporaryDirectory() as directory,
        closing(ReservedPort()) as reservation,
    ):
        root = Path(directory)
        certificate, private_key = synthetic_tls_identity(root)
        owner_hash = root / "owner.hash"
        owner_hash.write_text(
            PasswordHasher().hash("synthetic password"), encoding="utf-8"
        )
        os.chmod(owner_hash, 0o600)
        target_secret = root / "target.secret"
        target_secret.write_text("synthetic-target-secret", encoding="ascii")
        os.chmod(target_secret, 0o600)
        database = root / "application.sqlite3"
        open_repository(database).close()
        port = reservation.number
        origin = f"https://127.0.0.1:{port}"
        config = root / "config.json"
        config.write_text(
            json.dumps(
                {
                    "schema_version": CONFIG_SCHEMA,
                    "provider_recovery_generation": 1,
                    "connections": [
                        {
                            "name": "target",
                            "adapter": "audiobookshelf",
                            "endpoint": "https://target.invalid",
                            "secret_file": str(target_secret),
                        }
                    ],
                    "libraries": [
                        {
                            "name": "books",
                            "connection": "target",
                            "library_id": "synthetic-library",
                            "mount": None,
                            "provider_connections": [],
                        }
                    ],
                    "mounts": [],
                    "providers": [],
                    "review": {
                        "canonical_origin": origin,
                        "owner_password_hash_file": str(owner_hash),
                        "tls_certificate_file": str(certificate),
                        "tls_private_key_file": str(private_key),
                    },
                }
            ),
            encoding="utf-8",
        )
        # The child binds the number it is handed on its command line, so the
        # reservation cannot be carried past this statement: two live binds on
        # one loopback port is what the operating system exists to refuse.
        reservation.release()
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "mechanical_librarian",
                "review-serve",
                "--config",
                str(config),
                "--database",
                str(database),
                "--catalogue",
                str(root / "catalogue.sqlite3"),
                "--artifacts",
                str(root / "artifacts"),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 10
            with httpx.Client(verify=False, trust_env=False) as client:
                while True:
                    if process.poll() is not None:
                        _, error = process.communicate()
                        pytest.fail(
                            "review server exited before HTTPS qualification: "
                            + error.decode("utf-8", "replace")
                        )
                    try:
                        health = client.get(origin + "/health/live")
                        break
                    except httpx.TransportError:
                        if time.monotonic() >= deadline:
                            pytest.fail("review server did not start")
                        time.sleep(0.02)
                assert health.status_code == 200
                assert "max-age=" in health.headers["strict-transport-security"]
                hostile_host = client.get(
                    origin + "/login", headers={"Host": "hostile.invalid"}
                )
                assert hostile_host.status_code == 400
                forwarded_host = client.get(
                    origin + "/login",
                    headers={"X-Forwarded-Host": "127.0.0.1"},
                )
                assert forwarded_host.status_code == 400
                hostile_origin = client.post(
                    origin + "/api/v1/session/login",
                    headers={"Origin": "https://hostile.invalid"},
                    json={"password": "synthetic password"},
                )
                assert hostile_origin.status_code == 403
        finally:
            if process.poll() is None:
                process.terminate()
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate(timeout=5)


@pytest.mark.parametrize("mode", ["direct", "http", "proxy"])
def test_server_uses_validated_tls_before_opening_the_database(mode: str) -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        certificate, private_key = synthetic_tls_identity(root)
        review = ReviewWebConfiguration(
            canonical_origin="http://127.0.0.1:8443"
            if mode == "http"
            else "https://127.0.0.1:8443",
            trusted_proxy_ips=("127.0.0.1",) if mode == "proxy" else (),
            owner_password_hash_file=str(root / "owner.hash"),
            tls_certificate_file=str(certificate) if mode == "direct" else None,
            tls_private_key_file=str(private_key) if mode == "direct" else None,
        )
        repository = Mock()
        review_application = Mock()
        database = root / "application.sqlite3"
        catalogue = root / "catalogue.sqlite3"
        artifacts = root / "artifacts"

        def qualified_run(app, **arguments):
            if mode != "direct":
                assert not any(key.startswith("ssl_") for key in arguments)
                assert arguments["http"] is BoundedReviewH11Protocol
                assert arguments["proxy_headers"] is False
                assert arguments["limit_concurrency"] == MAX_REVIEW_CONNECTIONS
                assert arguments["h11_max_incomplete_event_size"] == 16_384
                return
            assert Path(arguments["ssl_certfile"]).exists()
            assert Path(arguments["ssl_keyfile"]).exists()
            assert (
                arguments["ssl_keyfile_password"]
                == REJECT_ENCRYPTED_PRIVATE_KEY_PASSWORD
            )
            assert not arguments["proxy_headers"]
            assert arguments["http"] is BoundedReviewH11Protocol
            assert arguments["limit_concurrency"] == MAX_REVIEW_CONNECTIONS
            assert arguments["backlog"] == MAX_REVIEW_CONNECTIONS
            assert arguments["h11_max_incomplete_event_size"] == 16_384
            assert arguments["ssl_ciphers"] == REVIEW_TLS_CIPHERS
            assert arguments["host"] == "127.0.0.1"
            assert arguments["port"] == 8443
            certificate.write_text("replaced certificate", encoding="ascii")
            private_key.write_text("replaced private key", encoding="ascii")
            context = create_ssl_context(
                arguments["ssl_certfile"],
                arguments["ssl_keyfile"],
                password=arguments["ssl_keyfile_password"],
                ssl_version=ssl.PROTOCOL_TLS_SERVER,
                cert_reqs=ssl.CERT_NONE,
                ca_certs=None,
                ciphers=arguments["ssl_ciphers"],
            )
            tls12 = [
                cipher["name"]
                for cipher in context.get_ciphers()
                if cipher["protocol"] == "TLSv1.2"
            ]
            assert tls12
            assert all("GCM" in name or "CHACHA20" in name for name in tls12)

        downloads = Mock()

        def open_review_repository(*args: object, **kwargs: object) -> Mock:
            assert identity.call_count == (1 if mode == "direct" else 0)
            admission = kwargs["admission"]
            assert isinstance(admission, OperationAdmission)
            repository.operation_admission = admission
            return repository

        with (
            patch(
                "mechanical_librarian.bootstrap.composition.open_review_tls_identity",
                wraps=open_review_tls_identity,
            ) as identity,
            patch(
                "mechanical_librarian.bootstrap.composition.load_configuration_file",
                return_value=ApplicationConfiguration(
                    review=review, connections=(), providers=(), libraries=(), mounts=()
                ),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.open_repository",
                side_effect=open_review_repository,
            ) as opened,
            patch(
                "mechanical_librarian.bootstrap.composition.create_review_app",
                return_value=object(),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.file_settings_projection",
                return_value=SimpleNamespace(document=Mock(), secrets=()),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.compose_review_application",
                return_value=review_application,
            ) as composed,
            patch(
                "mechanical_librarian.bootstrap.composition.load_owner_password_binding",
                return_value=(lambda _: False, lambda _: "d" * 64, lambda _: "e" * 64),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.create_review_pipeline",
                return_value=Mock(),
            ) as pipeline,
            patch(
                "mechanical_librarian.bootstrap.composition.uvicorn.run",
                side_effect=qualified_run,
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.open_cover_download_store",
                return_value=downloads,
            ),
        ):
            repository.reviewer_access_store.return_value.read.return_value = (
                SimpleNamespace(cover_observation=None),
                frozenset(),
            )
            repository.reviewer_access_store.return_value.snapshot.return_value = (
                SimpleNamespace(cover_observation=None),
                {},
            )
            run_review_server(
                Path("/config.json"),
                database,
                catalogue,
                artifacts,
                "127.0.0.1",
                8443,
            )
        assert identity.call_count == (1 if mode == "direct" else 0)
        opened.assert_called_once_with(
            database,
            create=True,
            cross_thread=True,
            admission=repository.operation_admission,
            recover_stale_bindings=True,
            activity_documents=ANY,
            request_cache=True,
        )
        assert pipeline.call_args.kwargs["admission"] is repository.operation_admission
        assert composed.call_args.kwargs["admission"] is repository.operation_admission
        # A file-managed server's Find this book previews read through the
        # kept cover downloads it opened (#2151).
        search = composed.call_args.kwargs["owner_search"]
        assert search._fetch_preview.keywords["downloads"] is downloads
        assert catalogue.is_file()
        assert artifacts.is_dir()
        review_application.start_dormant.assert_called_once_with()
        review_application.admit.assert_called_once_with()
        # A file-managed server aligns every case to the file's Book matching
        # level as the application admits its generation (#1355).
        repository.align_book_matching.assert_not_called()
        composed.call_args.kwargs["align_book_matching"](1_700_000_000)
        repository.align_book_matching.assert_called_once_with(
            review.work_identity.value,
            1_700_000_000,
            # Only the configured libraries' cases, and the file lists none
            # (#2657).
            libraries=(),
        )
        # Admission, not composition, lets the Activity projector step (#2122).
        gate = composed.call_args.kwargs["admit_activity_projection"]
        assert type(gate.__self__) is threading.Event
        assert gate == gate.__self__.set
        assert not gate.__self__.is_set()
        # Policy reads the file's matching check from the same repository.
        file_settings = composed.call_args.kwargs["settings"]._repository
        assert file_settings._matching_check is repository.matching_check


def test_missing_or_invalid_tls_fails_before_database_or_server() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        certificate = root / "invalid.crt"
        private_key = root / "invalid.key"
        certificate.write_text("not a certificate", encoding="ascii")
        private_key.write_text("not a private key", encoding="ascii")
        os.chmod(certificate, 0o600)
        os.chmod(private_key, 0o600)
        valid_certificate, valid_key = synthetic_tls_identity(root, "valid")
        encrypted_key = _encrypted_private_key(
            valid_key,
            root / "encrypted.key",
            "synthetic-test-password",
        )
        empty_encrypted_key = _encrypted_private_key(
            valid_key, root / "empty-encrypted.key", ""
        )
        configurations = (
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(root / "owner.hash"),
            ),
            ReviewWebConfiguration(
                canonical_origin="https://review.test",
                owner_password_hash_file=str(root / "owner.hash"),
                tls_certificate_file=str(certificate),
                tls_private_key_file=str(private_key),
            ),
            ReviewWebConfiguration(
                canonical_origin="https://review.test",
                owner_password_hash_file=str(root / "owner.hash"),
                tls_certificate_file=str(valid_certificate),
                tls_private_key_file=str(encrypted_key),
            ),
            ReviewWebConfiguration(
                canonical_origin="https://review.test",
                owner_password_hash_file=str(root / "owner.hash"),
                tls_certificate_file=str(valid_certificate),
                tls_private_key_file=str(empty_encrypted_key),
            ),
        )
        for review in configurations:
            with (
                patch(
                    "mechanical_librarian.bootstrap.composition.load_configuration_file",
                    return_value=SimpleNamespace(review=review),
                ),
                patch(
                    "mechanical_librarian.bootstrap.composition.open_repository"
                ) as opened,
                patch(
                    "mechanical_librarian.bootstrap.composition.uvicorn.run"
                ) as served,
                pytest.raises(ConfigurationError),
            ):
                run_review_server(
                    Path("/config.json"),
                    Path("/application.sqlite3"),
                    Path("/catalogue.sqlite3"),
                    Path("/artifacts"),
                    "127.0.0.1",
                    8443,
                )
            opened.assert_not_called()
            served.assert_not_called()


def _listener_document(
    root: Path, mode: str, transport: str, port: int, environment: dict[str, str]
) -> tuple[Path, Path]:
    """The listener as the owner configures it: a file's review section, the
    store-mode bootstrap file, or its variables, which this sets in the test
    process's own environment. Returns the config and bootstrap paths."""
    certificate, private_key = synthetic_tls_identity(root)
    listener: dict[str, object] = {
        "canonical_origin": ("http" if transport == "http" else "https")
        + f"://127.0.0.1:{port}",
        "tls_certificate_file": str(certificate) if transport == "direct" else None,
        "tls_private_key_file": str(private_key) if transport == "direct" else None,
        "trusted_proxy_ips": ["127.0.0.1"] if transport == "proxy" else [],
    }
    config, bootstrap = root / "config.json", root / "review-bootstrap.json"
    if mode == "file":
        listener["owner_password_hash_file"] = str(root / "owner.hash")
        document: dict[str, object] = {
            "schema_version": CONFIG_SCHEMA,
            "provider_recovery_generation": 1,
            "connections": [
                {
                    "name": "target",
                    "adapter": "audiobookshelf",
                    "endpoint": "https://target.invalid",
                    "secret_file": str(root / "unused.secret"),
                }
            ],
            "libraries": [
                {
                    "name": "books",
                    "connection": "target",
                    "library_id": "synthetic-library",
                    "mount": None,
                    "provider_connections": [],
                }
            ],
            "mounts": [],
            "providers": [],
            "review": listener,
        }
        config.write_text(json.dumps(document), encoding="utf-8")
    elif mode == "store":
        document = {"schema_version": REVIEW_BOOTSTRAP_SCHEMA, **listener}
        bootstrap.write_text(json.dumps(document), encoding="utf-8")
    else:
        environment[ORIGIN_VARIABLE] = str(listener["canonical_origin"])
        environment[TRUSTED_PROXIES_VARIABLE] = (
            "127.0.0.1" if transport == "proxy" else " "
        )
        if transport == "direct":
            environment[TLS_CERTIFICATE_VARIABLE] = str(certificate)
            environment[TLS_PRIVATE_KEY_VARIABLE] = str(private_key)
    return config, bootstrap


@pytest.mark.parametrize("transport", ["direct", "proxy", "http"])
@pytest.mark.parametrize("mode", ["file", "store", "environment"])
def test_the_waiting_page_serves_on_the_servers_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, transport: str
) -> None:
    """A start that waits binds the server's own listener: the same TLS
    identity, protocol, limits and canonical-origin check, and the health
    probe reads it as not ready (#2163)."""
    with closing(ReservedPort()) as reservation:
        port = reservation.number
        environment: dict[str, str] = {}
        config, bootstrap = _listener_document(
            tmp_path, mode, transport, port, environment
        )
        # The listener reads the process environment, so a setting a
        # developer's shell happens to export must not reach this one.
        for name in list(os.environ):
            if name.startswith(VARIABLE_PREFIX):
                monkeypatch.delenv(name)
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        certificate = tmp_path / "review.crt"
        base = f"{'https' if transport == 'direct' else 'http'}://127.0.0.1:{port}"
        seen: dict[str, object] = {}
        real_run = uvicorn.Server.run

        def run(server: uvicorn.Server) -> None:
            settings = server.config
            assert settings.http is BoundedReviewH11Protocol
            assert settings.proxy_headers is False
            assert settings.server_header is False
            assert settings.limit_concurrency == MAX_REVIEW_CONNECTIONS
            assert settings.backlog == MAX_REVIEW_CONNECTIONS
            assert settings.h11_max_incomplete_event_size == 16_384
            if transport == "direct":
                assert Path(str(settings.ssl_certfile)).exists()
                assert (
                    settings.ssl_keyfile_password
                    == REJECT_ENCRYPTED_PRIVATE_KEY_PASSWORD
                )
                assert settings.ssl_ciphers == REVIEW_TLS_CIPHERS
            else:
                assert settings.ssl_certfile is None
            reservation.release()
            thread = threading.Thread(target=real_run, args=(server,), daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert server.started
                seen["probe"] = container_health.check(
                    config, bootstrap_path=bootstrap, port=port
                )
                with httpx.Client(
                    verify=(
                        ssl.create_default_context(cafile=str(certificate))
                        if transport == "direct"
                        else False
                    ),
                    timeout=5,
                ) as client:
                    host = {"host": f"127.0.0.1:{port}"}
                    forwarded = {
                        "x-forwarded-host": f"127.0.0.1:{port}",
                        "x-forwarded-proto": "https",
                    }
                    seen["page"] = client.get(base + "/", headers=host).status_code
                    seen["forwarded"] = client.get(
                        base + "/", headers=host | forwarded
                    ).status_code
                    seen["rebound"] = client.get(
                        base + "/", headers={"host": "rebound.example"}
                    ).status_code
            finally:
                server.should_exit = True
                thread.join(timeout=10)

        with (
            patch(
                "mechanical_librarian.bootstrap.composition.resolve_review_bootstrap",
                lambda environment: resolve_review_bootstrap(environment, bootstrap),
            ),
            patch.object(uvicorn.Server, "run", run),
        ):
            serve_upgrade_waiting(config, "127.0.0.1", port, Waiting.NEWER_BUILD)
    assert seen["probe"] == "not_ready_503"
    # A proxied origin needs the trusted proxy's forwarding, as on the server.
    assert seen["page"] == (400 if transport == "proxy" else 503)
    assert seen["forwarded"] == (503 if transport == "proxy" else 400)
    assert seen["rebound"] == 400


@pytest.mark.parametrize("transport", ["direct", "proxy", "http"])
@pytest.mark.parametrize("mode", ["file", "store"])
def test_a_confirmed_reset_stops_the_waiting_server_and_returns_its_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, transport: str
) -> None:
    """#2156 over the server's own listener: a wrong password is refused,
    the owner password from the hash file or the store finishes the
    upgrade, and the server then stops by itself, handing back the
    page's digest."""
    password = "correct horse battery"
    verifier = PasswordHasher().hash(password)
    digest = "d" * 64
    with closing(ReservedPort()) as reservation:
        port = reservation.number
        config, bootstrap = _listener_document(tmp_path, mode, transport, port, {})
        for name in list(os.environ):
            if name.startswith(VARIABLE_PREFIX):
                monkeypatch.delenv(name)
        if mode == "file":
            (tmp_path / "owner.hash").write_text(verifier, encoding="utf-8")
            (tmp_path / "owner.hash").chmod(0o600)
        certificate = tmp_path / "review.crt"
        origin = ("http" if transport == "http" else "https") + f"://127.0.0.1:{port}"
        base = f"{'https' if transport == 'direct' else 'http'}://127.0.0.1:{port}"
        seen: dict[str, object] = {}
        real_run = uvicorn.Server.run

        def run(server: uvicorn.Server) -> None:
            reservation.release()
            thread = threading.Thread(target=real_run, args=(server,), daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not server.started and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert server.started
                headers = {"host": f"127.0.0.1:{port}", "origin": origin}
                if transport == "proxy":
                    headers |= {
                        "x-forwarded-host": f"127.0.0.1:{port}",
                        "x-forwarded-proto": "https",
                        "x-forwarded-for": "192.0.2.1",
                    }
                with httpx.Client(
                    verify=(
                        ssl.create_default_context(cafile=str(certificate))
                        if transport == "direct"
                        else False
                    ),
                    timeout=5,
                ) as client:
                    page = client.get(base + "/", headers=headers)
                    seen["page"] = page.status_code
                    token = re.search(r'name="token" value="([^"]+)"', page.text)
                    assert token is not None
                    form = {"token": token.group(1), "digest": digest}
                    seen["wrong"] = client.post(
                        base + "/finish-update",
                        headers=headers,
                        data=form | {"password": "wrong"},
                    ).status_code
                    finished = client.post(
                        base + "/finish-update",
                        headers=headers,
                        data=form | {"password": password},
                    )
                    seen["finished"] = (
                        finished.status_code,
                        "Upgrading" in finished.text,
                    )
                thread.join(timeout=10)
                seen["stopped"] = not thread.is_alive()
            finally:
                server.should_exit = True
                thread.join(timeout=10)

        with (
            patch(
                "mechanical_librarian.bootstrap.composition.resolve_review_bootstrap",
                lambda environment: resolve_review_bootstrap(environment, bootstrap),
            ),
            patch.object(uvicorn.Server, "run", run),
        ):
            confirmed = serve_upgrade_waiting(
                config,
                "127.0.0.1",
                port,
                ResetPending(
                    ("the test shelf and its labels",),
                    digest,
                    owner_verifier=None if mode == "file" else verifier,
                ),
            )
    assert seen == {"page": 503, "wrong": 401, "finished": (200, True), "stopped": True}
    assert confirmed == digest
