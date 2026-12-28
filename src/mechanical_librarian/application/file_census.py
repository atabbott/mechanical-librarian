"""The book files on each media mount beside the ones Audiobookshelf has added
(#1344, ADR-0121).

One daemon thread per served generation walks each mount once a day, reading
names, sizes and modification times and opening no file, and compares what it
saw with the item lists the catalogue keeps. It takes no admission and no gate,
so it holds up neither a request nor preparation. The File health page reads the
stored result. A path appears only there: never in an event, a log or an error.
"""

from __future__ import annotations

import hashlib
import posixpath
import time
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass
from functools import partial
from threading import Event, Lock, Thread
from typing import Final, Literal, Protocol

from mechanical_librarian.application.batch import catalogue_fingerprint
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CatalogueStaleError,
    ItemFile,
    LibraryListing,
)
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.failure_diagnostics import emit_mount_census
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.same_file import (
    NO_SAME_FILES,
    HashFile,
    HashStore,
    MountedLibrary,
    SameFiles,
    hash_tied_files,
    held_contents,
    run_due,
    same_files,
)
from mechanical_librarian.domain.evidence_bounds import has_forbidden_codepoints
from mechanical_librarian.domain.file_census import (
    CensusFile,
    Comparison,
    Gap,
    ListedFile,
    ListedItem,
    SeenFile,
    compare,
)
from mechanical_librarian.domain.identifiers import canonical_json

ReviewFileCensusSchemaVersion = Literal["review-file-census-v1"]
REVIEW_FILE_CENSUS_SCHEMA: Final[ReviewFileCensusSchemaVersion] = (
    "review-file-census-v1"
)
FILE_CENSUS_PAGE_SIZE: Final = 100
MAX_LISTED_GAPS: Final = 50_000
# How often the worker looks for work, how often it walks a mount, and how long
# it leaves one that failed.
_WAKE_SECONDS: Final = 60
_WALK_SECONDS: Final = 86_400
_RETRY_SECONDS: Final = 3_600
# The reading of size-tied files, beside the mounts' own keys.
_HASHING: Final = "hashing"

WalkState = Literal["complete", "partial", "failed"]
WalkStop = Literal[
    "entries",
    "folders",
    "depth",
    "folder_entries",
    "files",
    "time",
    "unreadable_root",
]
ResultState = Literal["ready", "partial", "unavailable", "folder_mismatch"]
Library = tuple[str, str]


class MountUnavailableError(Exception):
    """A folder on a mount could not be read. It never says which one."""


class _Stopped(Exception):
    pass


@dataclass(frozen=True, slots=True)
class WalkOutcome:
    """How one walk of a mount ended, and what it counted but does not list."""

    state: WalkState
    stopped_by: WalkStop | None = None
    files: int = 0
    links: int = 0
    hidden_folders: int = 0
    unreadable_folders: int = 0


@dataclass(frozen=True, slots=True)
class FinishedWalk:
    walk_id: int
    finished_at: int
    outcome: WalkOutcome


@dataclass(frozen=True, slots=True)
class CensusResult:
    """What the last comparison of one mount found."""

    # A digest of what it compared, so nothing is compared twice.
    inputs: str
    compared_at: int
    state: ResultState
    added: int = 0
    recent: int = 0
    unknown: int = 0
    # Every gap found; the store holds the first `MAX_LISTED_GAPS`.
    gaps: int = 0
    # What the walk compared counted.
    files: int = 0
    links: int = 0
    hidden_folders: int = 0
    unreadable_folders: int = 0


class MountCensusStore(HashStore, Protocol):
    def begin_walk(self, mount: str, started_at: int) -> int: ...
    def add_files(
        self, walk_id: int, files: Iterable[CensusFile], seen_at: int
    ) -> bool:
        """Keep one batch; False once another walk has taken this one's place."""

    def finish_walk(
        self, walk_id: int, outcome: WalkOutcome, finished_at: int
    ) -> bool: ...
    def walking(self, mount: str) -> bool: ...
    def last_walk(self, mount: str) -> FinishedWalk | None: ...
    def files(self, walk_id: int) -> Iterator[SeenFile]: ...
    def result(self, mount: str) -> CensusResult | None: ...
    def keep_result(
        self, mount: str, result: CensusResult, gaps: Iterable[Gap]
    ) -> None: ...
    def gaps(self, mount: str, after: int, limit: int) -> tuple[Gap, ...]: ...
    def forget_others(self, mounts: Iterable[str]) -> None: ...
    def close(self) -> None: ...


class OpenMountCensus(Protocol):
    def __call__(self, *, create: bool) -> MountCensusStore | None:
        """The store, or None when it does not exist and is not created."""


class ItemLists(Protocol):
    """What the census reads from the catalogue."""

    def library_reads(self, fingerprint: str) -> tuple[LibraryListing, ...]: ...
    def item_files(
        self, connection: str, library: str
    ) -> Iterator[tuple[str, ItemFile]]: ...
    def inspect(
        self,
        fingerprint: str,
        items: Collection[tuple[str, str, str]] | None = None,
    ) -> tuple[CatalogueEntry, ...]: ...
    def close(self) -> None: ...


class WalkMount(Protocol):
    def __call__(
        self,
        container_path: str,
        *,
        keep: Callable[[list[CensusFile]], None],
        stopped: Callable[[], bool],
    ) -> WalkOutcome | None:
        """Walk the mount; None when it was stopped."""


@dataclass(frozen=True, slots=True)
class CensusMount:
    # What the store knows the mount by: another folder is another mount.
    key: str
    container_path: str
    service_path: str
    libraries: tuple[Library, ...]


def census_mounts(configuration: ApplicationConfiguration) -> tuple[CensusMount, ...]:
    """Each mount a library uses, in name order."""
    return tuple(
        CensusMount(
            hashlib.sha256(
                canonical_json(
                    [mount.name, mount.container_path, mount.service_path]
                ).encode()
            ).hexdigest(),
            mount.container_path,
            mount.service_path,
            libraries,
        )
        for mount in configuration.mounts
        if (
            libraries := tuple(
                (library.connection, library.name)
                for library in configuration.libraries
                if library.mount == mount.name
            )
        )
    )


class FileCensus:
    """The worker that measures each mount, and the page that reads it."""

    def __init__(
        self,
        configuration: ApplicationConfiguration,
        *,
        open_store: OpenMountCensus,
        open_catalogue: Callable[[], ItemLists],
        walk: WalkMount,
        still_there: Callable[[str, CensusFile], bool],
        works: Callable[[], Mapping[Library, int]],
        hash_file: HashFile | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._mounts = census_mounts(configuration)
        self._libraries = tuple(
            (library.connection, library.name) for library in configuration.libraries
        )
        self._library_ids = {
            (library.connection, library.library_id)
            for library in configuration.libraries
        }
        self._unmounted = tuple(
            (library.connection, library.name)
            for library in configuration.libraries
            if library.mount is None
        )
        self._fingerprint = catalogue_fingerprint(configuration)
        self._open_store = open_store
        self._open_catalogue = open_catalogue
        self._walk = walk
        self._still_there = still_there
        self._works = works
        self._hash_file = hash_file
        self._clock = clock
        self._monotonic = monotonic
        self._announce: Callable[[str], object] = lambda _: None
        self._stopped = Event()
        self._lock = Lock()
        self._thread: Thread | None = None
        # When each mount whose last check failed is tried again, and the
        # reading of size-tied files.
        self._retry_at: dict[str, int] = {}

    def attach_updates(self, announce: Callable[[str], object]) -> None:
        self._announce = announce

    def start(self) -> None:
        """Measure now and keep measuring; a second start, or one after
        `stop`, does nothing."""
        with self._lock:
            if self._thread is not None or self._stopped.is_set() or not self._mounts:
                return
            self._thread = Thread(target=self._run, name="file-census", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        """End the walk or comparison under way at its next step."""
        self._stopped.set()

    def join(self, timeout: float) -> None:
        """Wait for the thread, but not for a folder that never answers: a
        call on a mount that hangs cannot be interrupted."""
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _now(self) -> int:
        return int(self._clock())

    def _run(self) -> None:
        while not self._stopped.wait(self.check()):
            pass

    def check(self) -> int:
        """Bring every mount up to date, then read the files whose size
        another shares when a day's run is due; returns the seconds until the
        next check."""
        # Each mount keeps its own time, so one that fails neither hides the
        # others nor holds back their next check. So does the reading.
        waits = [
            self._due(mount.key, partial(self._check, mount)) for mount in self._mounts
        ]
        if self._hash_file is not None and not self._stopped.is_set():
            waits.append(self._due(_HASHING, partial(self._read_tied, self._hash_file)))
        return min(waits)

    def _due(self, key: str, attempt: Callable[[], int]) -> int:
        """Make one attempt, unless its last failed within the hour; returns
        the seconds until the next."""
        left = self._retry_at.get(key, 0) - self._now()
        # More than the hour is left only when the clock was set back.
        if 0 < left <= _RETRY_SECONDS:
            return left
        wait = attempt()
        if wait == _RETRY_SECONDS:
            self._retry_at[key] = self._now() + wait
        else:
            self._retry_at.pop(key, None)
        return wait

    def _read_tied(self, hash_file: HashFile) -> int:
        try:
            self._hash(hash_file)
        except MetadataReportError:
            code = "store"
        except Exception:
            # An injected read or store fault must not end the thread.
            code = "unexpected"
        else:
            return _WAKE_SECONDS
        emit_mount_census("failed", code)
        return _RETRY_SECONDS

    def _hash(self, hash_file: HashFile) -> None:
        """One run, after every mount's walk, at most once a day."""
        store = self._open_store(create=False)
        if store is None:
            return
        with closing(store):
            if not run_due(store.last_hash_run(), self._now()):
                return
            # A mount away, not the library's folder, or whose last walk never
            # ended is left out; with none left, no run starts.
            paths = {
                mount.key: mount.container_path
                for mount in self._mounts
                if store.hashable(mount.key) and not store.walking(mount.key)
            }
            if not paths:
                return
            ended = hash_tied_files(
                store,
                paths,
                hash_file,
                stopped=self._stopped.is_set,
                clock=self._clock,
                monotonic=self._monotonic,
            )
        emit_mount_census("hashed", None if ended == "done" else ended)
        self._announce("library")

    def same_files(self) -> SameFiles:
        """What the last runs proved, by the works that hold it. Nothing when
        the store does not exist yet."""
        store = self._open_store(create=False)
        if store is None:
            return NO_SAME_FILES
        mounts = frozenset(mount.key for mount in self._mounts)
        with closing(store):
            held = held_contents(store)
            if not held:
                return same_files(store, (), held, mounts)
            with closing(self._open_catalogue()) as catalogue:
                listed = {
                    (mount, library): tuple(catalogue.item_files(*library))
                    for mount in self._mounts
                    for library in mount.libraries
                }
                for (mount, _), files in listed.items():
                    held.expect(mount.key, (file.path for _, file in files))
                # Only the entries that hold a file whose bytes are known.
                wanted = {
                    (*library, item_id)
                    for (mount, library), files in listed.items()
                    for item_id, file in files
                    if held.get((mount.key, file.path.encode())) is not None
                }
                entries: dict[Library, list[CatalogueEntry]] = defaultdict(list)
                for entry in catalogue.inspect(self._fingerprint, wanted):
                    entries[entry.connection, entry.library].append(entry)
                reads = catalogue.library_reads(self._fingerprint)
            return same_files(
                store,
                [
                    MountedLibrary(
                        mount.key,
                        mount.service_path,
                        *library,
                        tuple(entries.get(library, ())),
                        files,
                    )
                    for (mount, library), files in listed.items()
                ],
                held,
                mounts,
                {
                    mount.key: [
                        ((read.connection, read.library), folder)
                        for read in reads
                        if read.connection in {name for name, _ in mount.libraries}
                        for folder in read.folders
                    ]
                    for mount in self._mounts
                },
            )

    def _check(self, mount: CensusMount) -> int:
        try:
            with closing(self._open_catalogue()) as catalogue:
                self._check_mount(catalogue, mount)
        except (_Stopped, CatalogueStaleError):
            # Stopping, or not scanned yet under this configuration.
            return _WAKE_SECONDS
        except MountUnavailableError:
            code = "mount"
        except CatalogueError:
            code = "catalogue"
        except MetadataReportError:
            code = "store"
        except Exception:
            # An injected walk or store fault must not end the thread.
            code = "unexpected"
        else:
            return _WAKE_SECONDS
        emit_mount_census("failed", code)
        return _RETRY_SECONDS

    def _check_mount(self, catalogue: ItemLists, mount: CensusMount) -> None:
        reads = self._reads(catalogue, mount)
        if reads is None:
            return
        matched = any(
            mount.service_path in read.folders
            for library, read in reads.items()
            if library in mount.libraries
        )
        store = self._open_store(create=True)
        assert store is not None
        with closing(store):
            store.forget_others(known.key for known in self._mounts)
            held = store.result(mount.key)
            if not matched:
                self._keep_state(store, mount, held, "folder_mismatch")
                return
            walk = self._latest_walk(catalogue, store, mount)
            if _unseen(catalogue, mount, walk.outcome):
                self._keep_state(store, mount, held, "unavailable")
                return
            if held is not None and held.inputs == _inputs(walk, reads, held.recent):
                return
            found = self._compare(catalogue, store, mount, reads, walk)
            if self._reads(catalogue, mount) != reads:
                # A scan replaced the lists while they were read.
                return
            store.keep_result(
                mount.key,
                CensusResult(
                    _inputs(walk, reads, found.recent),
                    self._now(),
                    "partial" if walk.outcome.state == "partial" else "ready",
                    found.added,
                    found.recent,
                    found.unknown,
                    len(found.gaps),
                    walk.outcome.files,
                    walk.outcome.links,
                    walk.outcome.hidden_folders,
                    walk.outcome.unreadable_folders,
                ),
                found.gaps[:MAX_LISTED_GAPS],
            )
        self._announce("library")

    def _reads(
        self, catalogue: ItemLists, mount: CensusMount
    ) -> dict[Library, LibraryListing] | None:
        """The read of every library that could list a file of this mount: its
        own, and any other on the same connection, whose folder can lie inside
        it. None until each has one."""
        connections = {connection for connection, _ in mount.libraries}
        wanted = [library for library in self._libraries if library[0] in connections]
        reads = {
            (read.connection, read.library): read
            for read in catalogue.library_reads(self._fingerprint)
            if read.read_at is not None
        }
        if any(library not in reads for library in wanted):
            return None
        return {library: reads[library] for library in wanted}

    def _keep_state(
        self,
        store: MountCensusStore,
        mount: CensusMount,
        held: CensusResult | None,
        state: ResultState,
    ) -> None:
        """Say why the mount could not be compared."""
        if held is None or held.state != state:
            store.keep_result(mount.key, CensusResult("", self._now(), state), ())
            self._announce("library")

    def _latest_walk(
        self, catalogue: ItemLists, store: MountCensusStore, mount: CensusMount
    ) -> FinishedWalk:
        """The mount's last walk, or a new one when that one is old or was
        interrupted."""
        last = store.last_walk(mount.key)
        if last is not None and not store.walking(mount.key):
            unseen = _unseen(catalogue, mount, last.outcome)
            age = self._now() - last.finished_at
            if 0 <= age < (_RETRY_SECONDS if unseen else _WALK_SECONDS):
                return last
        walk_id = store.begin_walk(mount.key, self._now())
        if store.result(mount.key) is None:
            self._announce("library")
        current = True

        def keep(files: list[CensusFile]) -> None:
            nonlocal current
            current = store.add_files(walk_id, files, self._now())

        outcome = self._walk(
            mount.container_path,
            keep=keep,
            stopped=lambda: self._stopped.is_set() or not current,
        )
        finished_at = self._now()
        if outcome is None or not store.finish_walk(walk_id, outcome, finished_at):
            raise _Stopped
        emit_mount_census(
            outcome.state,
            outcome.stopped_by
            or ("unreadable_folders" if outcome.unreadable_folders else None),
        )
        return FinishedWalk(walk_id, finished_at, outcome)

    def _compare(
        self,
        catalogue: ItemLists,
        store: MountCensusStore,
        mount: CensusMount,
        reads: dict[Library, LibraryListing],
        walk: FinishedWalk,
    ) -> Comparison:
        def still_there(file: CensusFile) -> bool:
            if self._stopped.is_set():
                raise _Stopped
            return self._still_there(mount.container_path, file)

        # A read dated ahead of this clock was made before the clock was set
        # back, so it shows nothing about a file seen since.
        now = self._now()
        read_at = min(
            read.read_at if read.read_at is not None and read.read_at <= now else 0
            for read in reads.values()
        )
        roots = {
            library: known.service_path
            for known in self._mounts
            for library in known.libraries
        }
        entries: dict[Library, list[CatalogueEntry]] = {
            library: [] for library in reads
        }
        for entry in catalogue.inspect(self._fingerprint):
            if (entry.connection, entry.library) in entries:
                entries[entry.connection, entry.library].append(entry)
        return compare(
            store.files(walk.walk_id),
            [
                _listed(
                    catalogue.item_files(*library),
                    roots[library],
                    {entry.item_id: entry.title for entry in entries[library]}
                    if library in mount.libraries
                    else None,
                )
                for library in reads
                if library in roots
            ],
            [
                item
                for library, read in reads.items()
                for item in _items(entries[library], read, roots.get(library))
            ]
            + [
                # Another library lists its own files, and nothing here reads
                # its lists.
                ListedItem(folder.rstrip("/"), False, read.read_at or 0)
                for (connection, _), read in reads.items()
                for library_id, folder in read.others
                if (connection, library_id) not in self._library_ids
            ],
            service_path=mount.service_path,
            read_at=read_at,
            audiobooks_only=all(
                reads[library].audiobooks_only for library in mount.libraries
            ),
            still_there=still_there,
        )

    def read(self, labels: Mapping[Library, str], page: int) -> dict[str, object]:
        """One page of the files to check, and each mount's figures."""
        store = self._open_store(create=False)
        try:
            return self._page(store, self._works(), labels, page)
        finally:
            if store is not None:
                store.close()

    def _page(
        self,
        store: MountCensusStore | None,
        works: Mapping[Library, int],
        labels: Mapping[Library, str],
        page: int,
    ) -> dict[str, object]:
        def block(
            number: int, libraries: tuple[Library, ...], service_path: str | None
        ) -> dict[str, object]:
            return {
                "key": f"m{number}",
                "libraries": [labels.get(library, library[1]) for library in libraries],
                "service_path": service_path,
                "state": "no_mount",
                "files": None,
                "added": None,
                "works": sum(works.get(library, 0) for library in libraries),
                "recent": 0,
                "unknown": 0,
                "links": 0,
                "hidden_folders": 0,
                "unreadable_folders": 0,
                "checked_at": None,
            }

        mounts: list[dict[str, object]] = []
        files: list[dict[str, object]] = []
        total = listed = 0
        skip = (page - 1) * FILE_CENSUS_PAGE_SIZE
        for number, mount in enumerate(self._mounts, 1):
            value = block(number, mount.libraries, mount.service_path)
            mounts.append(value)
            result = None if store is None else store.result(mount.key)
            if store is None or result is None:
                walking = store is not None and store.walking(mount.key)
                value["state"] = "counting" if walking else "waiting"
                continue
            value |= {"state": result.state, "checked_at": result.compared_at}
            if result.state in {"unavailable", "folder_mismatch"}:
                continue
            value |= {
                "files": result.files,
                "added": result.added,
                "recent": result.recent,
                "unknown": result.unknown,
                "links": result.links,
                "hidden_folders": result.hidden_folders,
                "unreadable_folders": result.unreadable_folders,
            }
            held = min(result.gaps, MAX_LISTED_GAPS)
            after = max(0, skip - listed)
            wanted = FILE_CENSUS_PAGE_SIZE - len(files)
            if wanted and after < held:
                files.extend(
                    _file(number, ordinal, gap)
                    for ordinal, gap in enumerate(
                        store.gaps(mount.key, after, wanted), after + 1
                    )
                )
            total += result.gaps
            listed += held
        mounts.extend(
            block(number, (library,), None)
            for number, library in enumerate(self._unmounted, len(mounts) + 1)
        )
        return {
            "schema_version": REVIEW_FILE_CENSUS_SCHEMA,
            "page": page,
            "total": total,
            "listed": listed,
            "mounts": mounts,
            "files": files,
        }


def _unseen(catalogue: ItemLists, mount: CensusMount, walk: WalkOutcome) -> bool:
    """Whether the walk saw nothing of the library: it failed, or it found no
    book file where Audiobookshelf lists one, as below a volume that is not
    mounted."""
    return walk.state == "failed" or (
        not walk.files
        and any(
            True for library in mount.libraries for _ in catalogue.item_files(*library)
        )
    )


def _inputs(
    walk: FinishedWalk,
    reads: Mapping[Library, LibraryListing],
    recent: int,
) -> str:
    """What a comparison rests on. A read that changed no list counts only
    while recent files wait for a later one."""
    return hashlib.sha256(
        canonical_json(
            [
                walk.walk_id,
                [
                    [*library, read.files_revision, read.read_at if recent else None]
                    for library, read in reads.items()
                ],
            ]
        ).encode()
    ).hexdigest()


def _listed(
    files: Iterable[tuple[str, ItemFile]],
    service_path: str,
    titles: Mapping[str, str] | None,
) -> Iterator[ListedFile]:
    """One library's files by their whole service path. An item's extra files
    are for its own mount to list: `titles` names that mount's items."""
    root = service_path.rstrip("/")
    for item_id, file in files:
        yield ListedFile(
            f"{root}/{file.path}".encode(),
            file.size,
            titles.get(item_id) if file.extra and titles is not None else None,
        )


def _items(
    entries: Iterable[CatalogueEntry], read: LibraryListing, service_path: str | None
) -> Iterator[ListedItem]:
    """Where one library's items lie: each in its own folder, and all those
    whose own is not known together in the library's folders."""
    unplaced: list[CatalogueEntry] = []
    for entry in entries:
        if service_path is None or entry.item_path is None:
            unplaced.append(entry)
            continue
        folder = posixpath.join(service_path, entry.item_path)
        yield ListedItem(folder.rstrip("/"), entry.files_known, entry.read_at or 0)
    if unplaced:
        known = all(entry.files_known for entry in unplaced)
        oldest = min(entry.read_at or 0 for entry in unplaced)
        for folder in read.folders:
            yield ListedItem(folder.rstrip("/"), known, oldest)


def _file(mount: int, ordinal: int, gap: Gap) -> dict[str, object]:
    folder, _, name = gap.path.rpartition(b"/")
    return {
        "key": f"m{mount}-{ordinal}",
        "mount": f"m{mount}",
        "folder": _shown(folder),
        "name": _shown(name),
        "size": gap.size,
        "reason": gap.reason,
        "item_title": gap.item_title,
    }


def _shown(path: bytes) -> str:
    """A path as text, with U+FFFD for what cannot be read or shown safely."""
    text = path.decode(errors="replace")
    if not has_forbidden_codepoints(text):
        return text
    return "".join(
        "\N{REPLACEMENT CHARACTER}"
        if has_forbidden_codepoints(character)
        else character
        for character in text
    )


__all__ = [
    "FILE_CENSUS_PAGE_SIZE",
    "MAX_LISTED_GAPS",
    "REVIEW_FILE_CENSUS_SCHEMA",
    "CensusMount",
    "CensusResult",
    "FileCensus",
    "FinishedWalk",
    "ItemLists",
    "MountCensusStore",
    "MountUnavailableError",
    "OpenMountCensus",
    "ReviewFileCensusSchemaVersion",
    "WalkMount",
    "WalkOutcome",
    "census_mounts",
]
