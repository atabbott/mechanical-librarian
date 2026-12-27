"""A small /data volume in each start mode, and the container's start over it.

`file` is an install with a `config.json`, `store` one whose setup finished in
the browser, `setup` one whose setup did not. Synthetic values only.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from argon2 import PasswordHasher

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.configuration import CONFIG_SCHEMA
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.setup_state import claim_token_digest
from mechanical_librarian.infrastructure.settings_authority import (
    ORIGIN_VARIABLE,
    TLS_CERTIFICATE_VARIABLE,
    TLS_PRIVATE_KEY_VARIABLE,
    VARIABLE_PREFIX,
)
from tests.support.tls import synthetic_tls_identity

PASSWORD = "synthetic owner password"

# The entry point over another folder and port. `wait` holds each whole content
# check that long, as a large library does, and `refuse` makes it refuse as a
# newer build's ledger does; every check is printed.
# It waits in short steps, as a check is many short calls: one long sleep can
# begin just after a stop signal and then hide it to its end.
_START = """
import sys, time
from pathlib import Path
from mechanical_librarian.adapters.persistence import metadata_reports
from mechanical_librarian.application.metadata_report import LedgerFromNewerBuild
from mechanical_librarian.bootstrap import container
data, port, wait = Path(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3])
container.DATA, container.CONFIG = data, data / "config.json"
container.DATABASE = data / "application.sqlite3"
container.CATALOGUE, container.ARTIFACTS = data / "catalogue.sqlite3", data / "artifacts"
container.HOST, container.PORT = "127.0.0.1", port
container.STOP_GRACE_SECONDS = 0
real = metadata_reports._validate_existing_read_only
def checked(*arguments, **keywords):
    print("check", flush=True)
    until = time.monotonic() + wait
    while time.monotonic() < until:
        time.sleep(0.02)
    if sys.argv[4] == "refuse":
        raise LedgerFromNewerBuild
    return real(*arguments, **keywords)
metadata_reports._validate_existing_read_only = checked
container.main([])
"""


class StartVolume:
    """One volume and the settings its start reads. With `tls` the listener
    is direct HTTPS over a synthetic identity."""

    def __init__(self, root: Path, mode: str, port: int, *, tls: bool = False) -> None:
        self.data = root / "data"
        self.data.mkdir(mode=0o700)
        self.database = self.data / "application.sqlite3"
        self.port = port
        self.origin = f"{'https' if tls else 'http'}://127.0.0.1:{port}"
        self.environment: dict[str, str] = {}
        certificate, key = synthetic_tls_identity(root) if tls else (None, None)
        self.certificate: Path | None = certificate
        verifier = PasswordHasher().hash(PASSWORD)
        if mode == "file":
            hashed = root / "owner.hash"
            hashed.write_text(verifier, encoding="utf-8")
            hashed.chmod(0o600)
            secret = root / "primary.secret"
            secret.write_text("synthetic-key", encoding="utf-8")
            secret.chmod(0o600)
            document = {
                "schema_version": CONFIG_SCHEMA,
                "provider_recovery_generation": 1,
                "connections": [
                    {
                        "name": "primary",
                        "adapter": "audiobookshelf",
                        "endpoint": "http://127.0.0.1:9",
                        "secret_file": str(secret),
                    }
                ],
                "libraries": [
                    {
                        "name": "books",
                        "connection": "primary",
                        "library_id": "library-1",
                        "mount": None,
                        "provider_connections": [],
                    }
                ],
                "mounts": [],
                "providers": [],
                "review": {
                    "canonical_origin": self.origin,
                    "tls_certificate_file": None
                    if key is None
                    else str(self.certificate),
                    "tls_private_key_file": None if key is None else str(key),
                    "trusted_proxy_ips": [],
                    "owner_password_hash_file": str(hashed),
                },
            }
            config = self.data / "config.json"
            config.write_text(json.dumps(document), encoding="utf-8")
            config.chmod(0o600)
        else:
            self.environment[ORIGIN_VARIABLE] = self.origin
            if key is not None:
                self.environment[TLS_CERTIFICATE_VARIABLE] = str(self.certificate)
                self.environment[TLS_PRIVATE_KEY_VARIABLE] = str(key)
        repository = open_repository(self.database)
        try:
            if mode == "setup":
                repository.setup_state_store().initialize(claim_token_digest("t" * 43))
            elif mode == "store":
                settings = OwnerSettingsDocument.model_validate(
                    {
                        "schema_version": OWNER_SETTINGS_SCHEMA,
                        "revision": 1,
                        "connections": [
                            {"name": "primary", "endpoint": "http://127.0.0.1:9"}
                        ],
                        "providers": [],
                        "libraries": [
                            {
                                "name": "books",
                                "connection": "primary",
                                "library_id": "library-1",
                                "media_kind": "ebook",
                                "provider_connections": [],
                            }
                        ],
                    }
                )
                repository._connection.execute(
                    "INSERT INTO owner_settings VALUES(1,1,?)",
                    (_canonical_json(settings.model_dump()),),
                )
                repository._connection.executemany(
                    "INSERT INTO owner_setting_secrets VALUES(?,?)",
                    (
                        ("connection.primary.key", "synthetic-key"),
                        ("owner.password.verifier", verifier),
                    ),
                )
                repository._connection.commit()
        finally:
            repository.close()

    def start(
        self, wait: float = 0.0, *, refuse: bool = False
    ) -> subprocess.Popen[str]:
        """The container's start over this volume, as its own process."""
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith(VARIABLE_PREFIX)
        }
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                _START,
                str(self.data),
                str(self.port),
                str(wait),
                "refuse" if refuse else "",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**environment, **self.environment},
        )


__all__ = ["PASSWORD", "StartVolume"]
