"""The offline `regenerate-derived` command's decisions (ADR-0108).

The store side lives in `adapters/persistence/regeneration.py` and the words
in `interfaces/cli/regenerate.py`. This module holds the order of the steps
and the decision rule: admission, nothing to do, the free-space reserve, the
index update, the gate, the report, the retained backup and the one
transaction. When only plain indexes on derived tables differ, the run takes
the retained backup and updates them in place, with no gate and no report, as
it retires nothing; a full volume or temporary area rolls that back and the
run goes on as a regeneration, with the backup it already took (#2149). A
write that may have reached Audiobookshelf stops the run even with
`--retire-pending`.
Without the flag, an open Resume request or policy check, and lists 3 and 4,
stop the run after the report is printed, so the flag only ever confirms a
report the owner has read (ADR-0108 step 4); every run closes writes never
sent. Admission's scratch copy of the ledger is the run's first write, so the
store checks the same reserve before it, and a write that meets a full volume
later is the same refusal. It returns what happened; the caller prints it and turns it into the
exit status.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal, Protocol

from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    ConfigurationError,
)
from mechanical_librarian.application.failure_diagnostics import (
    emit_derived_index_update,
)
from mechanical_librarian.application.metadata_report import (
    MetadataReportError,
    PersistedStateRefusal,
)

Libraries = frozenset[tuple[str, str]]


class Refusal(StrEnum):
    """Why the command changed nothing, before or inside its run."""

    IN_USE = "in_use"
    NO_DATABASE = "no_database"
    INTEGRITY = "integrity"
    BACKUP_UNSAFE = "backup_unsafe"
    BACKUP_MISMATCH = "backup_mismatch"
    ROLLED_BACK = "rolled_back"
    # An altered ledger object: refused before anything else (S1 precedence).
    LEDGER_ALTERED = "ledger_altered"


class RegenerationRefusal(MetadataReportError):
    """A refusal the command names; nothing was changed."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


class InsufficientSpace(MetadataReportError):
    """The volume cannot hold what the run writes: found before a write, or
    a write that met a full volume. Nothing was changed."""

    def __init__(self, free: int, needed: int, backup_held: bool) -> None:
        super().__init__("insufficient space")
        self.free = free
        self.needed = needed
        self.backup_held = backup_held


class Reason(StrEnum):
    """What a blocking item is waiting for."""

    MAY_HAVE_RECEIVED = "may_have_received"
    RESUME = "resume"
    POLICY = "policy"


class Cause(StrEnum):
    """What the command can see offline that keeps an item waiting."""

    WRITES_PAUSED = "writes_paused"
    FIELD_SUSPENDED = "field_suspended"
    CONNECTION_SUSPENDED = "connection_suspended"
    PREPARATION_PAUSED = "preparation_paused"
    LIBRARY_NOT_CONFIGURED = "library_not_configured"


@dataclass(frozen=True, slots=True)
class BlockingItem:
    """One item the gate names. A policy check names no work or field."""

    reason: Reason
    causes: tuple[Cause, ...]
    connection: str | None = None
    library: str | None = None
    item_id: str | None = None
    destination: str | None = None


@dataclass(frozen=True, slots=True)
class WorkField:
    item_id: str
    destination: str


@dataclass(frozen=True, slots=True)
class CoverPointer:
    """A work whose owner pointer names an unwritten choice: it will name the
    work's last written owner choice, or be deleted."""

    item_id: str
    keeps_written: bool


@dataclass(frozen=True, slots=True)
class LibraryReport:
    """Report lists 1 to 5 for one library, by item key and destination.

    List 3 is split: `authored` descriptions are kept if the same question
    is asked again, and `authored_earlier` ones, chosen before ledger format
    3, are asked again (#2153).
    """

    connection: str
    library: str
    unwritten: tuple[WorkField, ...] = ()
    written: int = 0
    authored: tuple[WorkField, ...] = ()
    authored_earlier: tuple[WorkField, ...] = ()
    covers: tuple[CoverPointer, ...] = ()
    stopped: tuple[WorkField, ...] = ()

    @property
    def stops_without_flag(self) -> bool:
        """List 4 needs the owner's confirmation (ADR-0108 step 4)."""
        return bool(self.covers)

    @property
    def empty(self) -> bool:
        return not (
            self.unwritten
            or self.written
            or self.authored
            or self.authored_earlier
            or self.covers
            or self.stopped
        )


@dataclass(frozen=True, slots=True)
class Inspection:
    """What admission found, from ledger rows only.

    `blocking` refuses even with the flag; `retirable` refuses without it and
    is what the flag would close: open Resume requests and a processing
    policy transition.
    """

    blocking: tuple[BlockingItem, ...]
    retirable: tuple[BlockingItem, ...]
    reports: tuple[LibraryReport, ...]
    backup_held: bool


class RegenerationSession(Protocol):
    """The admitted database, held exclusively until `close`."""

    def up_to_date(self) -> bool:
        """No migration is pending and derived state is this build's."""
        ...

    def free_space(self) -> tuple[int, int]:
        """Bytes free on the volume, counting a held restore point the run
        replaces, and bytes the run needs."""
        ...

    def store_libraries(self) -> Libraries | None:
        """The libraries the stored settings name, or None when unknown."""
        ...

    def inspect(self, configured: Libraries | None) -> Inspection: ...

    def indexes_only(self) -> bool:
        """Only plain indexes on derived tables differ from this build's."""
        ...

    def back_up(self, *, keep_earlier: bool = False) -> None:
        """Take the verified restore point; with `keep_earlier`, copies of
        earlier epochs stay until the run's transaction commits."""
        ...

    def update_indexes(self) -> int | None:
        """Update the plain indexes in place after the backup; the number of
        tables updated, or None when a full volume rolled it back."""
        ...

    def regenerate(self, *, retire_pending: bool, inspection: Inspection) -> None: ...

    def close(self) -> None: ...


class RegenerationStore(Protocol):
    def admit(self) -> RegenerationSession: ...


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the run did. `kind` decides the words and the exit status.

    `startup` carries a startup refusal's own guidance as `message`; a
    `failed` run carries no text, as nothing internal is shown. `gate` names
    what must finish first; `report` stops for the owner to read the report,
    with `items` the waiting things the flag would close.
    """

    kind: Literal[
        "refused",
        "startup",
        "failed",
        "nothing_to_do",
        "no_space",
        "gate",
        "report",
        "indexes_updated",
        "regenerated",
    ]
    refusal: Refusal | None = None
    message: str | None = None
    free: int = 0
    needed: int = 0
    backup_held: bool = False
    items: tuple[BlockingItem, ...] = ()
    reports: tuple[LibraryReport, ...] = field(default=())


def configured_libraries(
    configuration: Callable[[], ApplicationConfiguration],
    session: RegenerationSession,
) -> Libraries | None:
    """The configured libraries: the file's in file mode, the stored
    settings' in store mode, or None when neither can be read."""
    try:
        loaded = configuration()
    except FileNotFoundError:
        return session.store_libraries()
    except ConfigurationError:
        return None
    return frozenset((library.connection, library.name) for library in loaded.libraries)


def regenerate_derived(
    store: RegenerationStore,
    *,
    retire_pending: bool,
    configuration: Callable[[], ApplicationConfiguration],
) -> Outcome:
    """Run the command once. Nothing is written unless it returns
    `indexes_updated` or `regenerated`."""
    try:
        session = store.admit()
    except (MetadataReportError, OSError) as error:
        return _stopped(error)
    try:
        return _run(session, retire_pending, configuration)
    except (MetadataReportError, OSError) as error:
        return _stopped(error)
    finally:
        session.close()


def _stopped(error: MetadataReportError | OSError) -> Outcome:
    """The outcome of a run that stopped with nothing changed: a refusal the
    command names, a full volume, a startup refusal, or else a failure."""
    if isinstance(error, RegenerationRefusal):
        return Outcome("refused", refusal=error.refusal)
    if isinstance(error, InsufficientSpace):
        return Outcome(
            "no_space",
            free=error.free,
            needed=error.needed,
            backup_held=error.backup_held,
        )
    if isinstance(error, PersistedStateRefusal):
        return Outcome("startup", message=str(error))
    return Outcome("failed")


def _run(
    session: RegenerationSession,
    retire_pending: bool,
    configuration: Callable[[], ApplicationConfiguration],
) -> Outcome:
    if session.up_to_date():
        return Outcome("nothing_to_do")
    inspection = session.inspect(configured_libraries(configuration, session))
    free, needed = session.free_space()
    if free < needed:
        return Outcome(
            "no_space", free=free, needed=needed, backup_held=inspection.backup_held
        )
    indexes_only = session.indexes_only()
    if indexes_only:
        # The last regeneration's restore point stays until something is
        # saved, as the fallback may still stop at the gate or the report
        # (#2149).
        session.back_up(keep_earlier=True)
        tables = session.update_indexes()
        emit_derived_index_update(tables)
        if tables is not None:
            return Outcome("indexes_updated", backup_held=inspection.backup_held)
    if inspection.blocking:
        return Outcome("gate", items=inspection.blocking)
    stops = inspection.retirable or any(
        report.stops_without_flag for report in inspection.reports
    )
    if stops and not retire_pending:
        return Outcome(
            "report",
            items=inspection.retirable,
            reports=inspection.reports,
            backup_held=inspection.backup_held,
        )
    if not indexes_only:
        session.back_up()
    session.regenerate(retire_pending=retire_pending, inspection=inspection)
    return Outcome(
        "regenerated",
        reports=inspection.reports,
        backup_held=inspection.backup_held,
    )


__all__ = [
    "BlockingItem",
    "Cause",
    "CoverPointer",
    "InsufficientSpace",
    "Inspection",
    "LibraryReport",
    "Outcome",
    "Reason",
    "Refusal",
    "RegenerationRefusal",
    "RegenerationSession",
    "RegenerationStore",
    "WorkField",
    "configured_libraries",
    "regenerate_derived",
]
