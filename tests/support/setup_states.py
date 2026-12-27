"""Setup states kept by earlier versions."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from mechanical_librarian.adapters.persistence.schema import _create_schema

_OWNER = "$argon2id$v=19$m=65536,t=3,p=4$b3duZXI$hash"


# Produced once by main 1e40063's own SetupStateStore (claimed, connected,
# Hardcover with its key) and frozen here; it is never rebuilt.
_V4_DOCUMENT = (
    '{"bootstrap_verifier_digest":"0000000000000000000000000000000000000000000000000000000000000000",'
    '"claim_token_digest":null,"claimed":true,'
    '"completed_steps":["claim","connect","providers"],'
    '"connection":{"endpoint":"https://abs.example.invalid","name":"primary"},'
    '"libraries":[],"mounts":[],'
    '"providers":[{"adapter":"hardcover","cover_enabled":false,"enabled":true,"name":"hardcover"}],'
    '"reviewer_setup":null,"revision":4,"schema_version":"setup-state-v4"}'
)


def _retain_v4(path: Path) -> None:
    connection = sqlite3.connect(path, isolation_level=None)
    _create_schema(connection)
    connection.execute(
        "INSERT INTO owner_settings(singleton,revision,document) VALUES(1,4,?)",
        (_V4_DOCUMENT,),
    )
    connection.executemany(
        "INSERT INTO owner_setting_secrets(field_id,value) VALUES(?,?)",
        (
            ("connection.primary.key", "abs-secret"),
            ("owner.password.verifier", _OWNER),
            ("provider.hardcover.key", "hc-secret"),
        ),
    )
    connection.close()
