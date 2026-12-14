"""A start that sets aside one thing of each kind (#2155).

The store is real: one work prepared under an Automatic policy, regenerated
once, then read again; the owner asks Resume over their Authors answer and a
policy change is still checking works. A start then regenerates it with
``--retire-pending``'s rules, closing the request and settling the check.
Lists 3 and 4's asked-again entries need a ledger written before formats 3
and 4, so the inspection reports one of each for the same work; every other
step, the transaction that lists them included, is the run's own.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationSession,
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.regenerate_derived import (
    LibraryReport,
    WorkField,
    upgrade_on_start,
)
from tests.support.ledger_fixture import _check_the_policy_again
from tests.support.ledger_partition import rewrite
from tests.support.owner_field_record import request_resume
from tests.support.prepared_library import accept, prepared, regenerate

# (kind, destination) in the order the run lists them.
SET_ASIDE_ORDER = (
    ("resume_closed", "authors"),
    ("policy_settled", None),
    ("description_asked", "description"),
    ("cover_asked", "cover"),
)


def _store_mode() -> ApplicationConfiguration:
    """No configuration file: the run reads the store's settings."""
    raise FileNotFoundError


def _with_earlier_choices(
    reports: tuple[LibraryReport, ...], work: tuple[str, str, str]
) -> tuple[LibraryReport, ...]:
    connection, library, item = work
    (report,) = [
        found
        for found in reports
        if (found.connection, found.library) == (connection, library)
    ] or [LibraryReport(connection, library)]
    return (
        dataclasses.replace(
            report,
            authored_earlier=(WorkField(item, "description"),),
            covers_asked=(WorkField(item, "cover"),),
        ),
    )


def set_aside_of_each_kind(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Start over a store of another build that sets aside one thing of each
    kind; return its database, regenerated. ``root`` must be private."""
    with prepared(root, automatic=True, library_model="publication") as library:
        library.root.record_human_decision(
            accept(library.case(), "authors", "set-aside-authors", 11)
        )
        regenerate(library, 20)
        assert request_resume(library.root, library.case_id(), "authors", 30)
        _check_the_policy_again(library, 31)
        (work,) = library.root._connection.execute(
            "SELECT DISTINCT connection_name,library_name,item_id "
            "FROM owner_field_answers"
        ).fetchall()
        library.close()
    path = root / "application.sqlite3"
    rewrite(path, "UPDATE ledger_meta SET derived_version=derived_version+1")
    reports = SQLiteRegenerationSession._reports

    def reported(session: SQLiteRegenerationSession) -> tuple[LibraryReport, ...]:
        return _with_earlier_choices(reports(session), work)

    with monkeypatch.context() as patched:
        patched.setattr(SQLiteRegenerationSession, "_reports", reported)
        assert (
            upgrade_on_start(
                SQLiteRegenerationStore(path, lambda: 1_700_000_000),
                configuration=_store_mode,
                grace_seconds=0,
            )
            is None
        )
    return path
