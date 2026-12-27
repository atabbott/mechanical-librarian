"""The offline `regenerate-derived` command's decisions (ADR-0108).

The store side lives in `adapters/persistence/regeneration.py` and the words
in `interfaces/cli/regenerate.py`. This module holds the order of the steps
and the decision rule: admission, nothing to do, the free-space reserve, the
index update, the report, the retained backup and the one transaction. When
only plain indexes on derived tables differ, the run takes the retained
backup and updates them in place, with no report, as it retires nothing, and
once saved deletes that backup and keeps the earlier restore point (#2187); a
full volume or temporary area rolls that back and the run goes on as a
regeneration, with the backup it already took (#2149). A write that may have
reached Audiobookshelf stops nothing: every run keeps it for the server to
read back (#2200).
Without the flag, an open Resume request or policy check stops the run after
the report is printed, so the flag only ever confirms a report the owner has
read (ADR-0108 step 4); no list stops it, as each is kept or asked again
(decisions 7 and 10, #2154). Every run closes writes never sent. Admission's scratch copy of the ledger is the run's first write, so the
store checks the same reserve before it, and a write that meets a full volume
later is the same refusal. It returns what happened; the caller prints it and turns it into the
exit status. Releasing the database after the run can fail: a saved change
stays saved, says so and the server's open recovers what is left, as after a
crash; with nothing saved the run failed (#2180).

The container entry point runs the same steps with the flag when it starts
(`upgrade_on_start`, #2155): before the server opens the database, it updates
plain indexes, regenerates or migrates exactly as `regenerate-derived
--retire-pending` does and serves, or names the one reason it cannot go ahead
so the entry point shows the waiting page. It waits for the lock only, makes
one attempt per start, and prints no report: the notice lists what the run
set aside.

A pending migration that resets what it cannot keep (#2156) stops both: the
command names what it resets, and a start waits for the owner to read the
same words on the page and confirm with the owner password. The page hands
back the digest it showed; one more attempt runs with it, and goes ahead
only while the ledger and the steps still match it (`wait_for_upgrade`).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Literal, Protocol

from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    ConfigurationError,
)
from mechanical_librarian.application.failure_diagnostics import (
    emit_derived_index_update,
    emit_derived_regeneration,
    emit_upgrade_waiting,
)
from mechanical_librarian.application.metadata_report import (
    LedgerAltered,
    LedgerFromNewerBuild,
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
    # The process may not use the database's files: another owner, a wrong
    # mode or a read-only folder (#2285).
    NO_ACCESS = "no_access"


class RegenerationRefusal(MetadataReportError):
    """A refusal the command names; nothing was changed."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


class RestorePointChanged(MetadataReportError):
    """The restore point is not the one the page read; nothing was deleted."""

    def __init__(self) -> None:
        super().__init__("restore point changed")


class InsufficientSpace(MetadataReportError):
    """The volume cannot hold what the run writes: found before a write, or
    a write that met a full volume. Nothing was changed."""

    def __init__(self, free: int, needed: int, backup_held: bool) -> None:
        super().__init__("insufficient space")
        self.free = free
        self.needed = needed
        self.backup_held = backup_held


class Reason(StrEnum):
    """What a waiting item is waiting for."""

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
    """One waiting item the report names. A policy check names no work or
    field."""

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
class LibraryReport:
    """Report lists 1 to 5 for one library, by item key and destination.

    List 3 is split: `authored` descriptions are kept if the same question
    is asked again, and `authored_earlier` ones, chosen before ledger format
    3, are asked again (#2153). So is list 4, the record's cover choices not
    yet written: `covers` are kept if the same picture is offered again, and
    `covers_asked`, a Put back or a larger copy, are asked again (#2154).
    `readback` counts the writes that may have reached Audiobookshelf, each
    read back when the server starts; it stops nothing (#2200).
    """

    connection: str
    library: str
    unwritten: tuple[WorkField, ...] = ()
    written: int = 0
    authored: tuple[WorkField, ...] = ()
    authored_earlier: tuple[WorkField, ...] = ()
    covers: tuple[WorkField, ...] = ()
    covers_asked: tuple[WorkField, ...] = ()
    stopped: tuple[WorkField, ...] = ()
    readback: int = 0

    @property
    def empty(self) -> bool:
        return not (
            self.unwritten
            or self.written
            or self.authored
            or self.authored_earlier
            or self.covers
            or self.covers_asked
            or self.stopped
            or self.readback
        )


@dataclass(frozen=True, slots=True)
class ResetPending:
    """What the pending migrations reset, which a run does only once the
    owner confirmed it (#2156): each step's words in order, and the digest
    of the ledger's rows and the steps that the confirmation names, keyed so
    that only the store that made it can match it.
    `out_of_date` when a confirmation named another digest. In store mode
    `owner_verifier` is the stored owner password verifier, never shown."""

    words: tuple[str, ...]
    digest: str
    out_of_date: bool = False
    owner_verifier: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Inspection:
    """What admission found, from ledger rows only.

    `retirable` refuses without the flag and is what the flag would close:
    open Resume requests and a processing policy transition. `reset` is what
    the pending migrations reset, if any.
    """

    retirable: tuple[BlockingItem, ...]
    reports: tuple[LibraryReport, ...]
    backup_held: bool
    reset: ResetPending | None = None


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
        earlier epochs stay until a regeneration's transaction commits, and
        an index update keeps them."""
        ...

    def update_indexes(self) -> int | None:
        """Update the plain indexes in place after the backup, then delete
        the update's own copy; the number of tables updated, or None when a
        full volume rolled it back and the copy is the regeneration's."""
        ...

    def regenerate(self, *, retire_pending: bool, inspection: Inspection) -> None: ...

    def rebuilt_at_start(self) -> bool:
        """The derived state is this build's own rebuild at a start whose
        open refused it, and nothing regenerated since."""
        ...

    def close(self) -> None: ...


class RegenerationStore(Protocol):
    def admit(
        self, *, refused: bool = False, checking: Callable[[], None] = ...
    ) -> RegenerationSession:
        """With `refused`, admit as for a run that regenerates, though the
        database is this build's (#2462). `checking` is called once, when
        a run is needed, before the long part of admission (#2574)."""
        ...


@dataclass(frozen=True, slots=True)
class Outcome:
    """What the run did. `kind` decides the words and the exit status.

    `startup` carries a startup refusal's own guidance as `message`; a
    `failed` run carries no text, as nothing internal is shown. `report`
    stops for the owner to read the report, with `items` the waiting things
    the flag would close. `reset` stops for the owner to confirm what the
    pending migrations reset (#2156). `closed` is False when a saved run
    could not release the database afterwards (#2180).
    """

    kind: Literal[
        "refused",
        "startup",
        "failed",
        "nothing_to_do",
        "no_space",
        "report",
        "reset",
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
    reset: ResetPending | None = None
    closed: bool = True


# The outcomes that saved the run's change.
_SAVED = frozenset({"indexes_updated", "regenerated"})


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
    `indexes_updated` or `regenerated`; one that then could not release the
    database says so in `closed`, and any other run that could not is
    `failed` (#2180)."""
    try:
        session = store.admit(checking=_checking)
    except (MetadataReportError, OSError) as error:
        return _stopped(error)
    closed = True
    try:
        outcome = _run(session, retire_pending, configuration)
    except (MetadataReportError, OSError) as error:
        outcome = _stopped(error)
    finally:
        # An exception still on its way out is released and kept.
        try:
            session.close()
        except (MetadataReportError, OSError):
            closed = False
    if closed:
        return outcome
    if outcome.kind in _SAVED:
        return replace(outcome, closed=False)
    return Outcome("failed")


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
    confirmation: str | None = None,
    *,
    refused: bool = False,
) -> Outcome:
    """With `refused`, the server's own open refused this build's derived
    state, so it is regenerated whole even though it is this build's."""
    if not refused and session.up_to_date():
        return Outcome("nothing_to_do")
    inspection = session.inspect(configured_libraries(configuration, session))
    free, needed = session.free_space()
    if free < needed:
        return Outcome(
            "no_space", free=free, needed=needed, backup_held=inspection.backup_held
        )
    indexes_only = not refused and session.indexes_only()
    if indexes_only and _update_in_place(session):
        return Outcome("indexes_updated")
    # A reset goes ahead only for the digest the owner confirmed, compared in
    # the session that holds the database, so nothing changes in between.
    pending = inspection.reset
    if pending is not None and confirmation != pending.digest:
        return Outcome(
            "reset", reset=replace(pending, out_of_date=confirmation is not None)
        )
    if inspection.retirable and not retire_pending:
        return Outcome(
            "report",
            items=inspection.retirable,
            reports=inspection.reports,
            backup_held=inspection.backup_held,
        )
    # A run can take minutes with nothing listening, so it says when it
    # starts and when it is done (#2155).
    emit_derived_regeneration("started")
    if not indexes_only:
        session.back_up()
    session.regenerate(retire_pending=retire_pending, inspection=inspection)
    emit_derived_regeneration("regenerated")
    return Outcome(
        "regenerated",
        reports=inspection.reports,
        backup_held=inspection.backup_held,
    )


def _update_in_place(session: RegenerationSession) -> bool:
    """Take the restore point and update the plain indexes in place; False
    when a full volume or temporary area rolled the update back.

    The last regeneration's restore point stays: a saved update deletes only
    its own copy (#2187), and the command's fallback may still stop at the
    report before its regeneration replaces it (#2149).
    """
    session.back_up(keep_earlier=True)
    tables = session.update_indexes()
    emit_derived_index_update(tables)
    return tables is not None


class Waiting(StrEnum):
    """Why a container start shows the waiting page instead of serving."""

    NO_SPACE = "no_space"
    INTEGRITY = "integrity"
    BACKUP_UNSAFE = "backup_unsafe"
    IN_USE = "in_use"
    NEWER_BUILD = "newer_build"
    STOPPED = "stopped"
    NO_ACCESS = "no_access"
    SET_ASIDE_UNFINISHED = "set_aside_unfinished"
    # The upgrade resets what it cannot keep and waits for the owner (#2156).
    RESET = "reset"


# Admission refusals by what the start does with them. A missing database is
# created by today's path; an altered ledger object stops the start here
# (`_refused_at_admission`); any refusal not listed is a failure.
_ADMISSION: dict[Refusal, Waiting | None] = {
    Refusal.IN_USE: Waiting.IN_USE,
    Refusal.INTEGRITY: Waiting.INTEGRITY,
    Refusal.BACKUP_UNSAFE: Waiting.BACKUP_UNSAFE,
    Refusal.NO_ACCESS: Waiting.NO_ACCESS,
    Refusal.NO_DATABASE: None,
}


# A run's outcome by what the start does with it: what it saved, or nothing
# to do, serves; a full volume waits. The report never stops a run with the
# flag, so it is a failure.
_OUTCOMES: dict[str, Waiting | None] = {
    "nothing_to_do": None,
    "indexes_updated": None,
    "regenerated": None,
    "no_space": Waiting.NO_SPACE,
}


def upgrade_on_start(
    store: RegenerationStore,
    *,
    configuration: Callable[[], ApplicationConfiguration],
    grace_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    confirmation: str | None = None,
) -> Waiting | ResetPending | None:
    """Bring the database up to this build before the server opens it.

    None means go on to today's path: the database is absent or current, it
    was updated, regenerated or migrated, or it is refused there as before.
    Otherwise the reason the start waits, logged as one `upgrade_waiting`
    event: a pending reset the owner has not confirmed with
    `confirmation` is its `ResetPending`. Only taking the lock is retried,
    once a second until `grace_seconds` pass; once held, the start admits
    once and runs the command's own steps with `--retire-pending` at most
    once.
    """
    deadline = clock() + grace_seconds
    while True:
        try:
            session = store.admit(checking=_checking)
        except (MetadataReportError, OSError) as error:
            in_use = (
                type(error) is RegenerationRefusal and error.refusal is Refusal.IN_USE
            )
            if in_use and clock() < deadline:
                sleep(1)
                continue
            return _waiting(_refused_at_admission(error))
        break
    return _waiting(
        _start_run(session, configuration, confirmation=confirmation, refused=False)
    )


def start_rebuilding_refused(
    start: Callable[[], None],
    rebuild: Callable[[], Waiting | bool],
    *,
    refused: Callable[[], bool],
    refusals: tuple[type[Exception], ...],
    serve_waiting: Callable[[Waiting], object],
) -> None:
    """Start the server; a database this build made whose derived state the
    open refuses is regenerated once, then started again (ADR-0108, #2462).

    Any other failure among `refusals`, and a refusal the command's own
    admission shares, stops the start as before with the server's own
    error. A rebuild that waits serves its waiting page; one that leaves the
    open still refusing stops this start, and the next waits."""
    try:
        start()
    except refusals as error:
        if isinstance(error, PersistedStateRefusal) or not refused():
            raise
        rebuilt = rebuild()
        if rebuilt is False:
            raise
        if rebuilt is not True:
            serve_waiting(rebuilt)
            return
        if refused():
            raise
        start()


def rebuild_refused_on_start(
    store: RegenerationStore,
    *,
    configuration: Callable[[], ApplicationConfiguration],
) -> Waiting | bool:
    """Regenerate derived state the server's open refused, once (#2462).

    Called only after the open refused a database that `upgrade_on_start`
    found current. True means it was regenerated: go on to today's path.
    False means the command's own admission refused it too, as before a
    regeneration, so the open's refusal stands as today. Otherwise the
    reason the start waits: `stopped` when this build's own rebuild left the
    state, since another would leave the same. The run is the command's own
    with `--retire-pending`, its backup included.
    """
    try:
        session = store.admit(refused=True, checking=_checking)
    except (MetadataReportError, OSError) as error:
        # A full volume is the one admission refusal the owner can clear
        # without the earlier build: it waits, as an upgrade on start does.
        if type(error) is InsufficientSpace:
            emit_upgrade_waiting(Waiting.NO_SPACE.value)
            return Waiting.NO_SPACE
        return False
    try:
        again = session.rebuilt_at_start()
    except (MetadataReportError, OSError):
        again = None
    if again is not False:
        try:
            session.close()
        except (MetadataReportError, OSError):
            pass
        if again is None:
            return False
        emit_upgrade_waiting(Waiting.STOPPED.value)
        return Waiting.STOPPED
    emit_derived_regeneration("refused")
    reason = _start_run(session, configuration, refused=True)
    if reason is None:
        return True
    # A database this build's open reads has no pending step to reset.
    waiting = Waiting.STOPPED if isinstance(reason, ResetPending) else reason
    _waiting(waiting)
    return waiting


def _start_run(
    session: RegenerationSession,
    configuration: Callable[[], ApplicationConfiguration],
    *,
    confirmation: str | None = None,
    refused: bool,
) -> Waiting | ResetPending | None:
    """Run the command's steps once on an admitted session, and close it."""
    saved = False
    reason: Waiting | ResetPending | None
    try:
        outcome = _run(session, True, configuration, confirmation, refused=refused)
        saved = outcome.kind in _SAVED
        reason = (
            outcome.reset
            if outcome.kind == "reset"
            else _OUTCOMES.get(outcome.kind, Waiting.STOPPED)
        )
    except (MetadataReportError, OSError) as error:
        reason = _failed(error)
    finally:
        try:
            session.close()
        except (MetadataReportError, OSError):
            # Releasing the database failed. A saved update left it current,
            # and the close released the lock: the server's open recovers a
            # leftover binding as after a crash. Otherwise nothing was
            # changed, and the start stops rather than serve.
            if not saved:
                reason = Waiting.STOPPED
    return reason


def _checking() -> None:
    """A database that needs a run is checked first, for minutes on a large
    library and at admission's memory peak, so a start stopped there from
    outside still leaves a line (#2574)."""
    emit_derived_regeneration("checking")


def _refused_at_admission(error: MetadataReportError | OSError) -> Waiting | None:
    """Matched by exact type: a startup refusal other than a newer build's
    ledger refuses as today, so its message stays the one shown. An altered
    ledger object ends the start here, before the start moves any companion
    store aside, so its one line can say nothing was changed (#2379)."""
    if type(error) is RegenerationRefusal:
        if error.refusal is Refusal.LEDGER_ALTERED:
            raise LedgerAltered from None
        return _ADMISSION.get(error.refusal, Waiting.STOPPED)
    if type(error) is LedgerFromNewerBuild:
        return Waiting.NEWER_BUILD
    if isinstance(error, PersistedStateRefusal):
        return None
    return _failed(error)


def _failed(error: MetadataReportError | OSError) -> Waiting:
    """A failure the start names; any other is `stopped`, never today's
    exit, so a failed upgrade does not restart in a loop."""
    if type(error) is InsufficientSpace:
        return Waiting.NO_SPACE
    if type(error) is RegenerationRefusal and error.refusal is Refusal.BACKUP_UNSAFE:
        return Waiting.BACKUP_UNSAFE
    return Waiting.STOPPED


def _waiting(reason: Waiting | ResetPending | None) -> Waiting | ResetPending | None:
    if isinstance(reason, ResetPending):
        emit_upgrade_waiting(Waiting.RESET.value)
    elif reason is not None:
        emit_upgrade_waiting(reason.value)
    return reason


def wait_for_upgrade(
    attempt: Callable[[str | None], Waiting | ResetPending | None],
    page: Callable[[Waiting | ResetPending], object],
) -> bool:
    """Run the start's upgrade, serving the waiting page while it cannot go
    ahead; True when the server may start. A reset's page hands back the
    digest the owner confirmed, as a plain `str`, and buys exactly one more
    attempt with it (#2156); any other page ends the start."""
    confirmation = None
    while (waiting := attempt(confirmation)) is not None:
        confirmed = page(waiting)
        if type(waiting) is not ResetPending or type(confirmed) is not str:
            return False
        confirmation = confirmed
    return True


__all__ = [
    "BlockingItem",
    "Cause",
    "InsufficientSpace",
    "Inspection",
    "LibraryReport",
    "Outcome",
    "Reason",
    "Refusal",
    "RegenerationRefusal",
    "RegenerationSession",
    "RegenerationStore",
    "ResetPending",
    "Waiting",
    "WorkField",
    "configured_libraries",
    "rebuild_refused_on_start",
    "regenerate_derived",
    "upgrade_on_start",
    "wait_for_upgrade",
]
