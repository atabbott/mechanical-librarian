"""Same-file evidence: which book files on the media mounts hold the same
bytes (#1344, ADR-0121 as amended).

Once a day, after the mounts are walked, the census worker reads the files
whose size another file shares, within a budget of bytes and time, and keeps
the SHA-256 of what it read. It opens nothing else. A read is checked against
the walk before and after, and a file that changed is not used. Duplicates
reads the result to show the copies of a work that hold the same file, inside
another work or not added by Audiobookshelf. The digests decide, merge and
write nothing, and never leave Mechanical Librarian.
"""

from __future__ import annotations

import posixpath
import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Final, Literal, Protocol

from mechanical_librarian.application.catalogue import CatalogueEntry, ItemFile
from mechanical_librarian.domain.file_census import (
    CensusFile,
    Gap,
    file_kind,
    main_among,
)
from mechanical_librarian.domain.same_file import (
    END_SAMPLE,
    Content,
    HashFailure,
    HashPart,
    HashStop,
    Name,
    Storage,
    StoredFile,
    TiedFile,
    bytes_to_read,
    contents,
    next_reads,
    set_key,
)

# What one run may read, and for how long, and how often runs start.
MAX_RUN_BYTES: Final = 20 * 1024**3
MAX_RUN_SECONDS: Final = 1_800
# How often a read in progress counts its bytes and time to its run.
NOTE_SECONDS: Final = 60
RUN_SECONDS: Final = 86_400

# (connection, library, item): one catalogue entry, as Duplicates names it.
ItemIdentity = tuple[str, str, str]
Placement = Literal["inside_item", "not_added"]


class HashStoppedError(Exception):
    """The read was stopped between two chunks."""


class _NotReadError(Exception):
    def __init__(self, *, opened: bool = True) -> None:
        super().__init__()
        # False when nothing of the file was read, so no bytes count.
        self.opened = opened


class FileChangedError(_NotReadError):
    """The file is not as the walk saw it, or changed while it was read."""


class FileUnreadableError(_NotReadError):
    """The file could not be opened or read."""


class NameRefusedError(Exception):
    """The file's path is one Mechanical Librarian does not open."""


class HashFile(Protocol):
    def __call__(
        self,
        container_path: str,
        file: CensusFile,
        *,
        part: HashPart,
        stopped: Callable[[], bool],
    ) -> str:
        """The SHA-256 of the file's samples or whole bytes, read only if the
        file is still as the walk saw it, and as it was when the read began."""


@dataclass(frozen=True, slots=True)
class HashRun:
    started_at: int
    finished_at: int | None
    bytes_read: int
    stopped_by: HashStop | None
    day_started_at: int
    # The mounts it read.
    mounts: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class HashDay:
    """A run just begun, and what its day has used before it."""

    run_id: int
    day: int
    bytes_used: int
    seconds_used: int


class HashStore(Protocol):
    def last_hash_run(self) -> HashRun | None: ...
    def begin_hash_run(
        self, started_at: int, mounts: Iterable[str] = ()
    ) -> HashDay: ...
    def next_tied_size(self, after: int) -> int | None: ...
    def tied_files(self, size: int, day: int) -> tuple[TiedFile, ...]: ...
    def keep_hash(
        self,
        run_id: int,
        mount: str,
        file: CensusFile,
        part: HashPart,
        value: str | None,
        failure: HashFailure | None,
        bytes_read: int,
        day: int,
        seconds: int,
    ) -> None: ...
    def note_progress(self, run_id: int, bytes_read: int, seconds: int) -> None: ...
    def cut_sizes(self, day: int) -> tuple[int, ...]: ...
    def finish_hash_run(
        self,
        run_id: int,
        finished_at: int,
        stopped_by: HashStop,
        bytes_read: int,
        seconds: int,
    ) -> None: ...
    def unread_files(self) -> int: ...
    def hashable(self, mount: str) -> bool: ...
    def stored_files(self) -> Iterable[StoredFile]: ...
    def walked_paths(self) -> Iterable[tuple[str, bytes]]: ...
    def all_gaps(self, mount: str) -> tuple[Gap, ...]: ...
    def files_under(self, mount: str, folder: bytes) -> int: ...


def run_due(last: HashRun | None, now: int) -> bool:
    """One day's run a day; one that was interrupted, or never finished, goes
    on at once."""
    return (
        last is None
        or last.stopped_by in {None, "interrupted"}
        or not 0 <= now - last.day_started_at < RUN_SECONDS
    )


def hash_tied_files(
    store: HashStore,
    container_paths: Mapping[str, str],
    hash_file: HashFile,
    *,
    stopped: Callable[[], bool],
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
) -> HashStop:
    """One run over the tied files of the mounts in `container_paths`, in
    order of size, within what is left of the day's bytes and time.

    Each read's result is kept as soon as it is known, so a run that ends
    anywhere reads no finished file again, and a read's bytes and time are
    counted to the run about once a minute as it goes, and when it is ended. No store is held while a file is
    read. A file that needs more than is left of the day's bytes waits for a
    later day while smaller ones are read; one that needs more than a whole
    day's bytes is kept as not read until it changes. Time ends a read between
    two chunks: the day's first read is kept as too slow until the file
    changes, and one that others took time from is cut and read first on the
    next day. A stop ends a read the same way, and it is read again next time.
    """
    today = store.begin_hash_run(int(clock()), container_paths)
    began = monotonic()
    # The run's own bytes, those of the read in progress apart.
    read = begun = 0
    noted = [began]
    # What this run's reads took. The store's own time is not a read's.
    read_for = 0.0
    skipped: set[tuple[str, bytes, HashPart]] = set()

    def seconds() -> int:
        """The run's own time."""
        return int(monotonic() - began)

    def late() -> bool:
        return today.seconds_used + monotonic() - began > MAX_RUN_SECONDS

    def reading() -> bool:
        """Before each MiB: count the bytes and time so far once a minute,
        then say whether the read must end."""
        nonlocal begun
        if monotonic() - noted[0] >= NOTE_SECONDS:
            noted[0] = monotonic()
            store.note_progress(today.run_id, read + begun, seconds())
        if stopped() or late():
            return True
        begun += END_SAMPLE
        return False

    def keep(
        tied: TiedFile,
        part: HashPart,
        value: str | None,
        failure: HashFailure | None,
    ) -> None:
        store.keep_hash(
            today.run_id,
            tied.mount,
            tied.file,
            part,
            value,
            failure,
            read,
            today.day,
            seconds(),
        )

    def one_size(size: int) -> HashStop | None:
        """Read what is due of one size; how the run ends, if it must."""
        nonlocal read, begun, read_for
        while reads := [
            (tied, part)
            for tied, part in next_reads(
                [
                    tied
                    for tied in store.tied_files(size, today.day)
                    if tied.mount in container_paths
                ]
            )
            if (tied.mount, tied.file.path, part) not in skipped
        ]:
            for tied, part in reads:
                if stopped():
                    return "interrupted"
                if late():
                    return "time"
                need = bytes_to_read(part, tied.file.size)
                if need > MAX_RUN_BYTES:
                    keep(tied, part, None, "too_large")
                    continue
                if today.bytes_used + read + need > MAX_RUN_BYTES:
                    skipped.add((tied.mount, tied.file.path, part))
                    continue
                start = monotonic()
                # No earlier read took any of the day's time from it.
                whole_day = today.seconds_used + read_for < 1
                try:
                    value, failure, spent = _read(
                        hash_file,
                        container_paths[tied.mount],
                        tied.file,
                        part,
                        reading,
                    )
                except HashStoppedError:
                    # What was read counts, though nothing is known from it.
                    read, begun = read + min(begun, need), 0
                    if stopped():
                        return "interrupted"
                    keep(tied, part, None, "too_slow" if whole_day else "cut")
                    return "time"
                read, begun = read + spent, 0
                read_for += monotonic() - start
                keep(tied, part, value, failure)
        return None

    # Until the run reaches its end, a fault ends it as interrupted.
    ended: HashStop = "interrupted"
    try:
        # A file an earlier day's time cut goes first, so it has the day.
        for size in store.cut_sizes(today.day):
            if (stop := one_size(size)) is not None:
                ended = stop
                return ended
        size = 0
        while (found := store.next_tied_size(size)) is not None:
            size = found
            if (stop := one_size(size)) is not None:
                ended = stop
                return ended
        ended = "bytes" if skipped else "done"
        return ended
    finally:
        store.finish_hash_run(
            today.run_id, int(clock()), ended, read + begun, seconds()
        )


def _read(
    hash_file: HashFile,
    container_path: str,
    file: CensusFile,
    part: HashPart,
    stopped: Callable[[], bool],
) -> tuple[str | None, HashFailure | None, int]:
    """What one read found, and the bytes it is counted at: none when the file
    was not opened or its name is refused."""
    spent = bytes_to_read(part, file.size)
    try:
        return (
            hash_file(container_path, file, part=part, stopped=stopped),
            None,
            spent,
        )
    except FileChangedError as error:
        return None, "changed", spent if error.opened else 0
    except FileUnreadableError as error:
        return None, "unreadable", spent if error.opened else 0
    except NameRefusedError:
        return None, "name_refused", 0


@dataclass(frozen=True, slots=True)
class ItemContent:
    """What a work's files hold together: an ebook's main file, or every audio
    file of an audiobook in any order."""

    key: str
    storage: frozenset[Storage]
    # The names on disk it is reached by.
    names: frozenset[Name] = frozenset()


@dataclass(frozen=True, slots=True)
class FileCopy:
    """A file, or a folder of audio files, holding the same bytes as a work
    while it is not that work in Audiobookshelf."""

    of: ItemIdentity
    mount: str
    # Relative to the mount.
    path: bytes
    placement: Placement
    # The library whose folder holds it, None when no one library's does, and
    # the mount's path in the service.
    library: tuple[str, str] | None
    service_path: str
    format: str
    size: int
    tracks: int
    storage: frozenset[Storage]
    names: frozenset[Name] = frozenset()


# Whether every tied file has been compared as the last daily look found it;
# `none` when no mount is walked, so nothing is compared.
Progress = Literal["finished", "in_progress", "not_started", "none"]


@dataclass(frozen=True, slots=True)
class SameFiles:
    items: Mapping[ItemIdentity, ItemContent]
    copies: tuple[FileCopy, ...]
    progress: Progress = "not_started"
    # Files whose size another shares that could not be read.
    unread: int = 0


NO_SAME_FILES: Final = SameFiles({}, ())
NO_CENSUS: Final = SameFiles({}, (), "none")


def progress(last: HashRun | None, mounts: Collection[str] = ()) -> Progress:
    """How far the comparison is: finished only when the last run read every
    mount set up and reached its end."""
    if last is None:
        return "not_started"
    if last.stopped_by == "done" and last.mounts.issuperset(mounts):
        return "finished"
    return "in_progress"


# A library, by connection and name, and one folder of it as the service names it.
LibraryFolder = tuple[tuple[str, str], str]


@dataclass(frozen=True, slots=True)
class MountedLibrary:
    """One library on a mount the census walks, with its items and their
    listed files."""

    mount: str
    service_path: str
    connection: str
    library: str
    entries: tuple[CatalogueEntry, ...]
    files: tuple[tuple[str, ItemFile], ...]


def held_contents(store: HashStore) -> Held:
    """What the census proved each walked path holds."""
    return Held(contents(store.stored_files()), store.walked_paths)


def same_files(
    store: HashStore,
    libraries: Iterable[MountedLibrary],
    held: Held | None = None,
    set_up: Collection[str] = (),
    folders: Mapping[str, Collection[LibraryFolder]] = MappingProxyType({}),
) -> SameFiles:
    """Map what the census proved to the works that hold it. `libraries` need
    hold only the entries whose listed files `held` holds; `set_up` are the
    mounts set up, which the comparison has finished only once it read, and
    `folders` the library folders a file of each mount can lie in."""
    state = progress(store.last_hash_run(), set_up)
    unread = store.unread_files()
    if held is None:
        held = held_contents(store)
    if not held:
        return SameFiles({}, (), state, unread)
    libraries = tuple(libraries)
    for library in libraries:
        held.expect(library.mount, (file.path for _, file in library.files))
    items: dict[ItemIdentity, ItemContent] = {}
    # The files the works are made of, which are no copies beside them: two
    # libraries on one mount can list one file.
    works: set[tuple[str, bytes]] = set()
    # Each work's other files with a content, as copies it might hold.
    inside: list[tuple[str, FileCopy]] = []
    mounts: dict[str, str] = {}
    for library in libraries:
        mounts[library.mount] = library.service_path
        listed: dict[str, list[ItemFile]] = defaultdict(list)
        for item_id, file in library.files:
            listed[item_id].append(file)
        for entry in library.entries:
            identity = (entry.connection, entry.library, entry.item_id)
            files = listed.get(entry.item_id, [])
            content, own = _item_content(library.mount, entry, files, held)
            if content is not None:
                items[identity] = content
                works.update((library.mount, file.path.encode()) for file in own)
            for file in files:
                found = held.get((library.mount, file.path.encode()))
                if file in own or found is None or not _sized(file, found):
                    continue
                inside.append(
                    (
                        found.key,
                        _copy(
                            identity,
                            library.mount,
                            library.service_path,
                            (library.connection, library.library),
                            file.path.encode(),
                            "inside_item",
                            [(file.path.encode(), _size(file), found)],
                        ),
                    )
                )
    loose = [
        copy
        for mount, service_path in sorted(mounts.items())
        for copy in _not_added(store, mount, service_path, folders.get(mount, ()), held)
    ]
    # One name on disk that two mounts or two libraries show is one file, not
    # two: a work of the same files as an earlier one proves nothing, so the
    # two are never called copies, or links that can be removed.
    named = {name for content in items.values() for name in content.names}
    by_key: dict[str, ItemIdentity] = {}
    proven: dict[str, set[Name]] = defaultdict(set)
    for identity in sorted(items):
        content = items[identity]
        if content.names & proven[content.key]:
            del items[identity]
            continue
        proven[content.key] |= content.names
        by_key.setdefault(content.key, identity)
    # A file inside a work that holds the same bytes belongs to that work.
    # Each file is one copy, however many libraries list it.
    copies: dict[tuple[str, bytes], FileCopy] = {}
    for key, copy in [*inside, *loose]:
        place = (copy.mount, copy.path)
        if key not in by_key or place in works or copy.names & named:
            continue
        if (holder := items.get(copy.of)) is not None and holder.key == key:
            copies[place] = copy
        else:
            copies.setdefault(place, _attached(copy, by_key[key]))
    kept: list[FileCopy] = []
    for place in sorted(copies):
        if not copies[place].names & named:
            named |= copies[place].names
            kept.append(copies[place])
    return SameFiles(items, tuple(kept), state, unread)


class Held:
    """What each walked path holds, found by a catalogue path as the census
    comparison pairs them: exactly, or else in composed Unicode form, when one
    walked path alone has that form and one listed path alone asks for it."""

    def __init__(
        self,
        held: Mapping[tuple[str, bytes], Content],
        walked: Callable[[], Iterable[tuple[str, bytes]]] = tuple,
    ) -> None:
        self._held = held
        self._walked = walked
        # Every walked path in another form than ASCII, by its composed form:
        # read only once a path is not found as it is.
        self._spellings: dict[tuple[str, bytes], set[bytes]] | None = None
        self._listed: dict[tuple[str, bytes], set[bytes]] = defaultdict(set)
        forms: dict[tuple[str, bytes], list[tuple[str, bytes]]] = defaultdict(list)
        for mount, path in held:
            if not path.isascii():
                forms[mount, _composed(path)].append((mount, path))
        self._forms = {
            form: paths[0] for form, paths in forms.items() if len(paths) == 1
        }

    def __bool__(self) -> bool:
        return bool(self._held)

    def expect(self, mount: str, paths: Iterable[str]) -> None:
        """Say which paths Audiobookshelf lists on a mount, before `get`."""
        for path in paths:
            if not path.isascii():
                name = path.encode()
                self._listed[mount, _composed(name)].add(name)

    def get(self, key: tuple[str, bytes]) -> Content | None:
        found = self._held.get(key)
        if found is not None or key[1].isascii():
            return found
        mount, path = key
        form = (mount, _composed(path))
        other = self._forms.get(form)
        if other is None or self._listed.get(form, set()) - {path}:
            return None
        if self._spellings is None:
            self._spellings = defaultdict(set)
            for place, name in self._walked():
                if not name.isascii():
                    self._spellings[place, _composed(name)].add(name)
        # The path itself, or a third spelling, may be a file with no proof.
        return self._held[other] if self._spellings[form] == {other[1]} else None


def _composed(path: bytes) -> bytes:
    try:
        return unicodedata.normalize("NFC", path.decode()).encode()
    except UnicodeDecodeError:
        return path


def _sized(file: ItemFile, content: Content) -> bool:
    """A digest counts for a listed file only while the catalogue's size for
    it, when known, is the size hashed."""
    return file.size is None or file.size == content.size


def _size(file: ItemFile) -> int:
    return file.size or 0


def _item_content(
    mount: str,
    entry: CatalogueEntry,
    files: list[ItemFile],
    held: Held,
) -> tuple[ItemContent | None, list[ItemFile]]:
    """A work's content, and the files it is made of."""
    if entry.has_audio:
        own = [
            file
            for file in files
            if file_kind(posixpath.basename(file.path)) == "audio"
        ]
    else:
        main = entry.service_path or main_file(entry, files)
        own = [file for file in files if file.path == main]
    found = [held.get((mount, file.path.encode())) for file in own]
    if not own or any(
        content is None
        or (file.size is not None and file.size <= 0)
        or not _sized(file, content)
        for file, content in zip(own, found, strict=True)
    ):
        return None, own
    known = [content for content in found if content is not None]
    # The catalogue states an audiobook's size only when it placed every track
    # Audiobookshelf plays on this mount, and as the sum of those. So a set with
    # a track elsewhere, or with a file Audiobookshelf leaves out of the
    # recording, is never taken for it.
    if entry.has_audio and sum(content.size for content in known) != entry.size:
        return None, own
    key = set_key(c.key for c in known) if entry.has_audio else known[0].key
    return ItemContent(
        key, frozenset(c.storage for c in known), frozenset(c.name for c in known)
    ), own


def main_file(entry: CatalogueEntry, files: Iterable[ItemFile]) -> str | None:
    """An ebook work's main file when the entry names none, as for one of
    several books: the one listed file that is no extra and of its extras'
    format (`main_among`), which the duplicates read names too."""
    if entry.has_audio:
        return None
    return main_among((file.path, file.extra) for file in files)


def _copy(
    of: ItemIdentity,
    mount: str,
    service_path: str,
    library: tuple[str, str] | None,
    path: bytes,
    placement: Placement,
    files: list[tuple[bytes, int, Content]],
) -> FileCopy:
    names = [name for name, _, _ in files]
    return FileCopy(
        of,
        mount,
        path,
        placement,
        library,
        service_path,
        posixpath.splitext(names[0].decode(errors="replace"))[1][1:].lower(),
        sum(size for _, size, _ in files),
        len(files),
        frozenset(content.storage for _, _, content in files),
        frozenset(content.name for _, _, content in files),
    )


def _attached(copy: FileCopy, of: ItemIdentity) -> FileCopy:
    return replace(copy, of=of)


def _library_around(
    service_path: str, path: bytes, folders: Iterable[LibraryFolder]
) -> tuple[str, str] | None:
    """The library whose folder is the nearest around a file of the mount; None
    when it lies in no library's folder, or two libraries share that folder.
    Of folders that differ only in Unicode form, the one spelled as the file's
    path is."""
    exact = service_path.rstrip("/").encode() + b"/" + path
    whole = _composed(exact)
    around: dict[int, set[tuple[bool, tuple[str, str]]]] = defaultdict(set)
    for library, folder in folders:
        root = folder.rstrip("/").encode() + b"/"
        if whole.startswith(_composed(root)):
            around[len(_composed(root))].add((exact.startswith(root), library))
    nearest = around[max(around)] if around else set()
    spelled = {library for same, library in nearest if same}
    found = spelled or {library for _, library in nearest}
    return next(iter(found)) if len(found) == 1 else None


def _not_added(
    store: HashStore,
    mount: str,
    service_path: str,
    libraries: Collection[LibraryFolder],
    held: Held,
) -> list[tuple[str, FileCopy]]:
    """The files of a mount that Audiobookshelf has not added and whose bytes
    are known: an ebook file alone, and a folder of audio files only as a
    whole, when no other book file is counted in it."""
    found: list[tuple[str, FileCopy]] = []
    folders: dict[bytes, list[tuple[bytes, int, Content]]] = defaultdict(list)
    for gap in store.all_gaps(mount):
        if gap.reason == "several_in_item":
            continue
        content = held.get((mount, gap.path))
        if content is None:
            continue
        size = gap.size or 0
        if file_kind(posixpath.basename(gap.path.decode(errors="replace"))) == "audio":
            folders[posixpath.dirname(gap.path)].append((gap.path, size, content))
            continue
        found.append(
            (
                content.key,
                _copy(
                    ("", "", ""),
                    mount,
                    service_path,
                    _library_around(service_path, gap.path, libraries),
                    gap.path,
                    "not_added",
                    [(gap.path, size, content)],
                ),
            )
        )
    for folder, files in folders.items():
        # The folder is moved as a whole, so it must hold no other book file.
        if not folder or store.files_under(mount, folder) != len(files):
            continue
        found.append(
            (
                set_key(content.key for _, _, content in files),
                _copy(
                    ("", "", ""),
                    mount,
                    service_path,
                    _library_around(service_path, files[0][0], libraries),
                    folder,
                    "not_added",
                    files,
                ),
            )
        )
    return found


__all__ = [
    "MAX_RUN_BYTES",
    "MAX_RUN_SECONDS",
    "NO_CENSUS",
    "NO_SAME_FILES",
    "RUN_SECONDS",
    "FileChangedError",
    "FileCopy",
    "FileUnreadableError",
    "HashDay",
    "HashFile",
    "HashRun",
    "HashStore",
    "HashStoppedError",
    "Held",
    "ItemContent",
    "ItemIdentity",
    "MountedLibrary",
    "NameRefusedError",
    "Placement",
    "Progress",
    "SameFiles",
    "hash_tied_files",
    "held_contents",
    "main_file",
    "progress",
    "run_due",
    "same_files",
]
