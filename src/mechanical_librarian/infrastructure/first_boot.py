"""Fail-closed process-entry selection for file, normal-store, and setup mode."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from contextlib import closing, suppress
from enum import Enum
from pathlib import Path
from typing import Generic, Protocol, Self, TypeVar

from mechanical_librarian.application.metadata_report import PersistedStateRefusal
from mechanical_librarian.infrastructure.setup_claim_token import (
    SETUP_CLAIM_TOKEN_NAME,
)


class FirstBootError(ValueError):
    """The data volume is neither a supported normal store nor first boot."""


class VolumeUnrecognised(FirstBootError):
    """The volume could be read, holds no application database, and what it
    holds is none of the states first boot knows; a failure while reading it,
    or a volume with a database, stays a `FirstBootError`."""


class FirstBootMode(str, Enum):
    FILE = "file"
    NORMAL = "normal"
    INITIALIZE_SETUP = "initialize_setup"
    RESUME_SETUP = "resume_setup"


class _OwnerSettings(Protocol):
    def activate_runtime(self) -> object: ...


class _SetupState(Protocol):
    def read(self) -> object: ...
    def is_exact_schema_only(self) -> bool: ...


class _Store(Protocol):
    def owner_settings_store(self) -> _OwnerSettings: ...
    def setup_state_store(self) -> _SetupState: ...
    def close(self) -> None: ...


_StoreT = TypeVar("_StoreT", bound=_Store)


class VolumeStore(Generic[_StoreT]):
    """What the volume's application database says of first boot, and the one
    open a start hands to its server.

    Every open runs the whole content check, minutes on a large library. So
    `repository`, once `complete` found a finished setup in it, is opened as
    the server opens it and stays open: the server uses that one, and nothing
    else can take the volume in between. A database that is not complete is
    closed before the next question. Leaving the `with` block closes
    `repository`, whether or not a server took and closed it.
    """

    def __init__(
        self, opened: Callable[[], _StoreT], *, checked: Callable[[], _StoreT]
    ) -> None:
        self._opened = opened
        self._checked = checked
        self.repository: _StoreT | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exception: object) -> None:
        if self.repository is not None:
            self.repository.close()

    def complete(self) -> bool:
        repository = self._checked()
        try:
            repository.owner_settings_store().activate_runtime()
            self.repository = repository
        except Exception:
            return False
        finally:
            if self.repository is None:
                repository.close()
        return True

    def resumable_setup(self) -> bool:
        with closing(self._opened()) as repository, suppress(Exception):
            repository.setup_state_store().read()
            return True
        return False

    def uninitialized_setup(self) -> bool:
        with closing(self._opened()) as repository:
            return repository.setup_state_store().is_exact_schema_only()


def _reviewer_setup_entries(data_path: Path) -> bool:
    """Validate the fixed reviewer directories; report whether all are empty."""
    root = data_path / "reviewer"
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        information = os.fstat(descriptor)
        if (
            information.st_uid != os.geteuid()
            or stat.S_IMODE(information.st_mode) != 0o700
        ):
            raise VolumeUnrecognised("first boot state is unavailable")
        names: list[str] = []
        with os.scandir(descriptor) as entries:
            for entry in entries:
                if len(names) == 66 or (
                    entry.name not in {"auth", "jobs"}
                    and re.fullmatch(r"reviewer-auth-[a-z0-9_]{8}", entry.name) is None
                ):
                    raise VolumeUnrecognised("first boot state is unavailable")
                names.append(entry.name)
        empty = True
        for name in names:
            child = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor
            )
            try:
                information = os.fstat(child)
                if (
                    information.st_uid != os.geteuid()
                    or stat.S_IMODE(information.st_mode) != 0o700
                ):
                    raise VolumeUnrecognised("first boot state is unavailable")
                with os.scandir(child) as entries:
                    if next(entries, None) is not None:
                        empty = False
            finally:
                os.close(child)
        return empty and set(names) <= {"auth", "jobs"}
    finally:
        os.close(descriptor)


def _private_file(path: Path) -> bool:
    try:
        information = path.lstat()
    except OSError as error:
        # Unreadable is not unrecognised: keep the cause (#2379).
        raise FirstBootError("first boot state is unavailable") from error
    return (
        stat.S_ISREG(information.st_mode)
        and stat.S_IMODE(information.st_mode) == 0o600
        and information.st_uid == os.geteuid()
    )


# `regenerate-derived` keeps its restore point in this directory of the volume,
# and a container start moves a store of another schema into the second
# (ADR-0108). First-boot detection ignores each when it is the private
# directory they make; anything else under either name keeps failing closed.
_REGENERATION_BACKUP = "regeneration-backup"
_SET_ASIDE = "set-aside"


def _private_directory(path: Path) -> bool:
    try:
        information = path.lstat()
    except OSError as error:
        # Unreadable is not unrecognised: keep the cause (#2379).
        raise FirstBootError("first boot state is unavailable") from error
    return (
        stat.S_ISDIR(information.st_mode)
        and stat.S_IMODE(information.st_mode) == 0o700
        and information.st_uid == os.geteuid()
    )


# The folders a start makes when it moves a kept store of another schema
# aside (store_set_aside.py, #2244).
_KEPT_SET_ASIDE = re.compile(
    r"(provider_responses|reviewer_answers|cover_downloads)-\d{4}-\d\d-\d\dT\d{6}Z"
)


def _kept_set_aside(path: Path) -> bool:
    """Whether `path` is the owner's set-aside folder holding only kept
    stores a start moved, so it shows a clean rebuild's kept stores and no
    other runtime state."""
    if not _private_directory(path):
        return False
    try:
        return all(_KEPT_SET_ASIDE.fullmatch(entry.name) for entry in path.iterdir())
    except OSError as error:
        # Unreadable is not unrecognised: keep the cause (#2379).
        raise FirstBootError("first boot state is unavailable") from error


# The stores an owner may carry across a clean rebuild: the providers' answers
# (ADR-0101), the reviewer's (ADR-0112) and the downloaded covers (ADR-0113).
# Each is `journal_mode=DELETE`, so only a rollback journal can sit beside it.
_KEPT_STORES = frozenset(
    {
        "provider-responses.sqlite",
        "reviewer-answers.sqlite",
        "cover-downloads.sqlite",
    }
)
_KEPT_NAMES = _KEPT_STORES | {name + "-journal" for name in _KEPT_STORES}


def _kept_stores(private: Path, names: set[str]) -> bool:
    """Whether the kept stores among `names` are the owner's files, each
    journal beside its own store.

    First boot never opens a store. Its own admission at the first
    preparation refuses a damaged or foreign file without changing it and asks
    live, so a bad kept file cannot stop setup.
    """
    kept = names & _KEPT_NAMES
    return all(name.removesuffix("-journal") in kept for name in kept) and all(
        _private_file(private / name) for name in kept
    )


def _only_kept_stores(private: Path, *, emptied: bool = False) -> bool:
    """Whether `private/` is the owner's directory holding only kept stores,
    or, when a start has `emptied` it by moving them aside, nothing."""
    try:
        information = private.lstat()
        names = {entry.name for entry in private.iterdir()}
    except OSError as error:
        # Unreadable is not unrecognised: keep the cause (#2379).
        raise FirstBootError("first boot state is unavailable") from error
    return (
        stat.S_ISDIR(information.st_mode)
        and stat.S_IMODE(information.st_mode) == 0o700
        and information.st_uid == os.geteuid()
        and (bool(names & _KEPT_STORES) or (emptied and not names))
        and names <= _KEPT_NAMES
        and _kept_stores(private, names)
    )


# What Start preparation makes before it saves setup as complete, besides the
# kept stores: the provider-recovery store and folders that stay empty until
# preparation runs. A start stopped in between, or one that could not finish,
# leaves them beside an unfinished setup (#2565).
_RECOVERY = "provider-recovery.sqlite"
_RECOVERY_NAMES = frozenset({_RECOVERY, _RECOVERY + "-journal"})
_PREPARATION_FOLDERS = (
    "artifacts",
    "private/cover-recovery",
    "private/retained-covers",
)


def _present(path: Path) -> bool:
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _own_file(path: Path) -> bool:
    information = path.lstat()
    return (
        stat.S_ISREG(information.st_mode)
        and not information.st_mode & 0o022
        and information.st_uid == os.geteuid()
    )


def _unfinished_preparation_start(data_path: Path) -> set[str]:
    """The names, relative to the volume, that such a start left as it makes
    them: the owner's empty folders, and the store with any journal beside
    it, each the owner's own file that no one else can write. The store's
    opener finishes a half-made one."""
    private = data_path / "private"
    left = {
        name
        for name in _PREPARATION_FOLDERS
        if _present(data_path / name)
        and _private_directory(data_path / name)
        and not any((data_path / name).iterdir())
    }
    if _present(private / _RECOVERY) and _own_file(private / _RECOVERY):
        left |= {
            f"private/{name}"
            for name in _RECOVERY_NAMES
            if _present(private / name) and _own_file(private / name)
        }
    return left


def select_first_boot_mode(
    data_path: Path,
    *,
    config_name: str = "config.json",
    database_name: str = "application.sqlite3",
    complete_store: Callable[[], bool],
    resumable_setup: Callable[[], bool],
    uninitialized_setup: Callable[[], bool] = lambda: False,
) -> FirstBootMode:
    """Classify the exact process-entry volume before any runtime artefact exists."""

    config_path = data_path / config_name
    if config_path.exists() or config_path.is_symlink():
        return FirstBootMode.FILE
    try:
        entries = {entry.name for entry in data_path.iterdir()}
    except OSError as error:
        raise FirstBootError("first boot state is unavailable") from error
    reviewer_empty = False
    if "reviewer" in entries:
        try:
            reviewer_empty = _reviewer_setup_entries(data_path)
        except OSError as error:
            raise FirstBootError("first boot state is unavailable") from error
        except VolumeUnrecognised as error:
            # Beside a database this may be an install, which an owner must
            # never be told to empty (#2379).
            if database_name in entries:
                raise FirstBootError("first boot state is unavailable") from error
            raise
    if not entries or (entries == {"reviewer"} and reviewer_empty):
        return FirstBootMode.INITIALIZE_SETUP
    # A clean rebuild may keep the provider and reviewer answers and the
    # downloaded covers, and nothing else. A start may have moved any of them
    # of another schema aside, perhaps leaving `private/` empty (#2244); a
    # set-aside folder holding anything else is other runtime state.
    rebuilt = set(entries)
    emptied = _SET_ASIDE in rebuilt and _kept_set_aside(data_path / _SET_ASIDE)
    if emptied:
        rebuilt.discard(_SET_ASIDE)
    if (
        rebuilt in ({"private"}, {"private", "reviewer"})
        and ("reviewer" not in entries or reviewer_empty)
        and _only_kept_stores(data_path / "private", emptied=emptied)
    ):
        return FirstBootMode.INITIALIZE_SETUP
    if database_name not in entries:
        raise VolumeUnrecognised("first boot state is unavailable")
    try:
        if complete_store():
            return FirstBootMode.NORMAL
        # Root admission may remove verified retained aliases. Inspect what
        # actually remains; never subtract filenames presumed to be recovered.
        entries = {entry.name for entry in data_path.iterdir()}
    except PersistedStateRefusal:
        raise
    except Exception as error:
        raise FirstBootError("first boot state is unavailable") from error
    # The private directory holds the dedicated session database (#912), which
    # setup's first sign-in legitimately creates before setup completes; it is
    # not evidence of a completed runtime. Any other private content, apart
    # from kept stores, is runtime state and keeps the volume
    # failing closed as before.
    setup_entries = set(entries)
    setup_entries.discard("reviewer")
    for kept in (_REGENERATION_BACKUP, _SET_ASIDE):
        if kept in entries and _private_directory(data_path / kept):
            setup_entries.discard(kept)
    try:
        started = _unfinished_preparation_start(data_path)
        setup_entries -= started
        private_entries = (
            {entry.name for entry in (data_path / "private").iterdir()}
            if "private" in entries
            else set()
        )
    except OSError as error:
        raise FirstBootError("first boot state is unavailable") from error
    if "private" in entries:
        # The rollback journal belongs to the session database, not to a
        # completed runtime: a sign-in interrupted mid-write leaves one behind,
        # and the next open rolls it back. Refusing it would turn a crash
        # during setup into a boot that will not resume. Only `-journal` is
        # admitted, because this store is `journal_mode=DELETE` and no WAL is
        # adopted anywhere (ADR-0060).
        # The setup claim token (ADR-0086) and the stores kept across a
        # clean rebuild (ADR-0101, ADR-0112, ADR-0113) are admitted only as
        # the owner's regular 0600 files; a link, directory or wider mode is
        # not one.
        private_entries -= {name.removeprefix("private/") for name in started}
        if private_entries <= {
            "review-sessions.sqlite",
            "review-sessions.sqlite-journal",
            SETUP_CLAIM_TOKEN_NAME,
            *_KEPT_NAMES,
        } and (
            "review-sessions.sqlite-journal" not in private_entries
            or "review-sessions.sqlite" in private_entries
        ):
            if (
                SETUP_CLAIM_TOKEN_NAME not in private_entries
                or _private_file(data_path / "private" / SETUP_CLAIM_TOKEN_NAME)
            ) and _kept_stores(data_path / "private", private_entries):
                setup_entries.discard("private")
    try:
        if (
            setup_entries == {database_name}
            and not started
            and ("reviewer" not in entries or reviewer_empty)
            and uninitialized_setup()
        ):
            return FirstBootMode.INITIALIZE_SETUP
        if setup_entries == {database_name} and resumable_setup():
            return FirstBootMode.RESUME_SETUP
    except PersistedStateRefusal:
        raise
    except Exception as error:
        raise FirstBootError("first boot state is unavailable") from error
    # The volume holds the application database, but the probes could not
    # show it complete or in setup. They answer no for a database that failed
    # to read as well as for a foreign one, so this is not an unrecognised
    # volume: an owner of an install must never be told to empty /data.
    raise FirstBootError("first boot state is unavailable")


__all__ = [
    "FirstBootError",
    "FirstBootMode",
    "VolumeStore",
    "VolumeUnrecognised",
    "select_first_boot_mode",
]
