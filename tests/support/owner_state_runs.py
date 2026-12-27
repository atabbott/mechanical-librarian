"""Run the regeneration command over a store that holds the owner's answers."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.regenerate_derived import (
    Outcome,
    regenerate_derived,
)
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support.ledger_partition import rewrite


def _store_mode() -> Any:
    raise FileNotFoundError


def _another_build(path: Path) -> None:
    """The ledger names a derived partition this build did not make, as an
    upgrade leaves it."""
    assert (
        rewrite(
            path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
        )
        == 1
    )


def _run(path: Path, *, retire_pending: bool = False) -> tuple[int, list[str], Outcome]:
    outcome = regenerate_derived(
        SQLiteRegenerationStore(path, lambda: 1_700_000_000),
        retire_pending=retire_pending,
        configuration=_store_mode,
    )
    out = io.StringIO()
    status = cli.render(outcome, out.write)
    return status, out.getvalue().splitlines(), outcome
