"""Crash the real service at any moment of a run, restart it, and check it.

One run of the service is recorded: every file change it makes, every write
the library accepts, and every answer the owner gets. Each case then picks one
moment of that run and one kind of crash, writes out the data directory that
crash leaves, puts the library back as it stood, starts the real service on
it, and lets the owner finish. The service must

- start without a command and refuse no store,
- still hold every step it acknowledged to the owner (after a power cut, every
  step it acknowledged before the last sync: #2587),
- send no write to the library twice, and
- end with the same library, and every write in Activity.

Run it widely with `python -m tests.support.crash_consistency --help`. A
failing case keeps its data directory and prints the case that rebuilds it.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import pickle
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from tests.support.crash_service import (
    Broken,
    LibraryWrite,
    Owner,
    RecordingAudiobookshelf,
    Service,
    write_shell,
)
from tests.support.crash_volume import (
    Change,
    Kind,
    PowerCut,
    Volume,
    described,
    read_trace,
)
from tests.support.ports import ReservedPort

RECORDER_SOURCE = Path(__file__).with_name("crash_recorder.c")
KILLED = "killed"
# A later look at a book records what it kept, and closes a change prepared for
# it that was not sent yet. How many there are depends on when each look falls.
_TIMING_ROWS = {"recorded", "no_change_required", "superseded"}
CRASHES = (KILLED, *(how.value for how in PowerCut))


def build_recorder(directory: Path) -> Path:
    """Compile the change recorder; a host without a C compiler cannot run it."""

    compiler = shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")
    if compiler is None or sys.platform != "linux":
        raise RuntimeError("the crash recorder needs Linux and a C compiler")
    output = directory / "crash_recorder.so"
    command = [compiler, "-O2", "-Wall", "-Werror", "-shared", "-fPIC"]
    subprocess.run([*command, "-o", output, RECORDER_SOURCE], check=True)
    return output


@dataclass(frozen=True, slots=True)
class Event:
    """One thing that happened outside the data directory."""

    time: int
    write: LibraryWrite | None = None
    asked: str | None = None
    acknowledged: str | None = None


@dataclass(frozen=True, slots=True)
class Case:
    """One crash: the moment in the recording, its kind and its random seed."""

    moment: int
    crash: str
    seed: int


@dataclass(frozen=True, slots=True)
class LibraryStart:
    """What the library held when a recording started, and every cover in it."""

    items: str
    covers: dict[str, bytes]
    known: dict[str, bytes]


@dataclass(slots=True)
class Recording:
    """One finished run, ready to be crashed anywhere.

    Its stores hold the bench's directory and library port, so a saved
    recording is replayed over the same ones.
    """

    root: Path
    port: int
    run: str
    before: Volume
    library: LibraryStart
    asked: dict[str, int]
    acknowledged: dict[str, int]
    timeline: list[Change | Event]
    outcome: dict[str, object]

    def moments(self, wanted: Callable[[Change | Event], bool]) -> list[int]:
        """The moments just after each entry `wanted` accepts."""

        return [n + 1 for n, entry in enumerate(self.timeline) if wanted(entry)]


class Bench:
    """One library, one port for it, and the service over one directory."""

    def __init__(self, root: Path, recorder: Path, port: int = 0) -> None:
        self.root = root
        self.recorder = recorder
        media = root / "media" / "books"
        media.mkdir(parents=True, exist_ok=True)
        self.build = write_shell(root / "shell")
        self.library = RecordingAudiobookshelf(media, port)
        self.library.start()

    def close(self) -> None:
        self.library.close()

    def service(self, *, trace: Path | None = None) -> Service:
        port = ReservedPort()
        number = port.number
        port.release()
        log = self.root / "service.log"
        log.unlink(missing_ok=True)
        return Service(self.root, number, log, self.recorder, trace)

    # ------------------------------------------------------------- library

    def library_state(self) -> dict[str, object]:
        """What the library holds now, without its change times."""

        items = json.loads(json.dumps(self.library.items))
        for item in items.values():
            del item["updatedAt"]
        return {"items": items, "covers": sorted(_digests(self.library.covers))}

    def reset_library(self, start: LibraryStart, writes: list[LibraryWrite]) -> None:
        """Put the library back to its start, then land `writes` again."""

        library = self.library
        library.items = json.loads(start.items)
        library.covers = dict(start.covers)
        library.writes.clear()
        library.landed.clear()
        for write in writes:
            if write.field == "cover":
                content = b"\r\n\r\n" + start.known[write.value] + b"\r\n--"
                library.upload_cover(write.item_id, content)
            elif write.field == "tags":
                library.update_media(write.item_id, {"tags": json.loads(write.value)})
            else:
                values = {write.field: json.loads(write.value)}
                library.update_media(write.item_id, {"metadata": values})

    # ----------------------------------------------------------- recording

    def record(self, run: str, earlier: Owner | None = None) -> Recording:
        """Record one of the owner's runs over the directory as it stands.

        `earlier` is the owner of the run that left it so.
        """

        data = self.root / "data"
        data.mkdir(mode=0o700, exist_ok=True)
        before = Volume(data)
        volume = copy.deepcopy(before)
        trace = self.root / "trace"
        trace.unlink(missing_ok=True)
        service = self.service(trace=trace)
        owner = Owner(service, self.library, self.build)
        if earlier is not None:
            owner.asked = dict(earlier.asked)
            owner.acknowledged = dict(earlier.acknowledged)
        held_asked, held_acknowledged = dict(owner.asked), dict(owner.acknowledged)
        items = json.dumps(self.library.items)
        covers = dict(self.library.covers)
        self.library.landed.clear()
        service.start()
        try:
            service.wait_ready()
            getattr(owner, run)()
            outcome = self._outcome(owner)
            if service.stop() != 0:
                raise Broken("stop_failed", service.tail())
        finally:
            service.kill()
        changes = read_trace(trace)
        for change in changes:
            volume.apply(change)
        replayed = self.root / "replayed"
        shutil.rmtree(replayed, ignore_errors=True)
        volume.write_killed(replayed)
        if described(replayed) != described(data):
            raise AssertionError("the recording does not rebuild the real directory")
        shutil.rmtree(replayed)
        events = [Event(write.time, write=write) for write in self.library.landed]
        for step, moment in owner.asked.items():
            if step not in held_asked:
                events.append(Event(moment, asked=step))
        for step, moment in owner.acknowledged.items():
            if step not in held_acknowledged:
                events.append(Event(moment, acknowledged=step))
        timeline: list[Change | Event] = [*changes, *events]
        timeline.sort(key=lambda entry: entry.time)
        known = {
            _digest(content): content
            for content in [*covers.values(), *self.library.covers.values()]
        }
        return Recording(
            self.root,
            int(self.library.endpoint.rsplit(":", 1)[1]),
            run,
            before,
            LibraryStart(items, covers, known),
            held_asked,
            held_acknowledged,
            timeline,
            outcome,
        )

    def _outcome(self, owner: Owner) -> dict[str, object]:
        rows = [row for row in owner.activity() if row["state"] not in _TIMING_ROWS]
        return {
            "library": self.library_state(),
            "activity": sorted(
                [
                    str(row[name])
                    for name in ("work_id", "destination", "change", "state")
                ]
                for row in rows
            ),
        }

    # ------------------------------------------------------------- crashes

    def crash(self, recording: Recording, case: Case) -> tuple[Owner, set[str]]:
        """Leave the directory and the library as `case` would.

        Also returns the items whose write reached the library with no record of
        it left on the disk, which only a power cut can do (#2587).
        """

        data = self.root / "data"
        shutil.rmtree(data, ignore_errors=True)
        volume = copy.deepcopy(recording.before)
        writes: list[tuple[int, LibraryWrite]] = []
        asked, acknowledged = dict(recording.asked), dict(recording.acknowledged)
        answered: dict[str, tuple[int, int]] = {}
        for entry in recording.timeline[: case.moment]:
            if isinstance(entry, Change):
                volume.apply(entry)
            elif entry.write is not None:
                writes.append((volume.applied, entry.write))
            elif entry.asked is not None:
                asked[entry.asked] = entry.time
            elif entry.acknowledged is not None:
                answered[entry.acknowledged] = volume.applied, entry.time
        if case.crash == KILLED:
            volume.write_killed(data)
            kept = volume.applied
        else:
            rng = random.Random(case.seed)
            kept = volume.write_power_cut(data, PowerCut(case.crash), rng)
        for step, (applied, moment) in answered.items():
            if applied <= kept:
                acknowledged[step] = moment
        unrecorded = {write.item_id for applied, write in writes if applied > kept}
        for step in [*acknowledged]:
            # Its answer landed with no record of that, so it can be asked again.
            if step.partition(":")[2] in unrecorded:
                del acknowledged[step]
        self.reset_library(recording.library, [write for _, write in writes])
        owner = Owner(self.service(), self.library, self.build)
        owner.asked, owner.acknowledged = asked, acknowledged
        return owner, unrecorded

    def check(self, recording: Recording, case: Case) -> None:
        """Crash, restart, finish the run, and compare; `Broken` on a failure."""

        owner, unrecorded = self.crash(recording, case)
        service = owner.service
        service.start()
        try:
            service.wait_ready()
            getattr(owner, recording.run)()
            outcome = self._outcome(owner)
            sent = Counter(
                (write.item_id, write.field, write.value)
                for write in self.library.landed
            )
            twice = sorted(key for key, count in sent.items() if count > 1)
            if twice:
                raise Broken("write_sent_twice", str(twice))
            for name, expected in recording.outcome.items():
                found = outcome[name]
                if name == "activity":
                    expected, found = (
                        [row for row in rows if row[0] not in unrecorded]
                        for rows in (expected, found)
                    )
                if found != expected:
                    raise Broken(f"{name}_differs", _difference(expected, found))
            if service.stop() != 0:
                raise Broken("stop_failed", service.tail())
        finally:
            service.kill()
        check_stores(self.root / "data")


# --------------------------------------------------------------------- runs


def first_run(made: Bench) -> Recording:
    """Setup, the first preparation, the owner's answers and every write."""

    return made.record("first_run")


def later_changes(made: Bench) -> Recording:
    """A settled install: new settings and password, a changed library."""

    new = made.library.items.pop("li_sherlock")
    settled = made.record("first_run")
    owner, _ = made.crash(settled, Case(len(settled.timeline), KILLED, 0))
    made.library.items["li_sherlock"] = new
    made.library.rename("li_pride", "My Pride and Prejudice")
    return made.record("later_changes", owner)


def after_kill(made: Bench) -> Recording:
    """The restart after a kill among the preparations, to crash once more."""

    earlier = made.record("first_run")
    (begun,) = earlier.moments(
        lambda entry: isinstance(entry, Event) and entry.acknowledged == "kick_off"
    )
    (written, *_) = earlier.moments(
        lambda entry: isinstance(entry, Event) and bool(entry.write)
    )
    owner, _ = made.crash(earlier, Case((begun + written) // 2, KILLED, 0))
    return made.record("first_run", owner)


def after_upgrade(made: Bench) -> Recording:
    """An upgrade that starts on a store killed among its writes."""

    earlier = made.record("first_run")
    writes = earlier.moments(
        lambda entry: isinstance(entry, Event) and bool(entry.write)
    )
    owner, _ = made.crash(earlier, Case(writes[len(writes) // 2], KILLED, 0))
    database = made.root / "data" / "application.sqlite3"
    with contextlib.closing(sqlite3.connect(database)) as connection, connection:
        # Another build's derived tables: the start copies the store to a
        # restore point and makes them again.
        connection.execute("UPDATE ledger_meta SET derived_version=derived_version+1")
    return made.record("after_upgrade", owner)


RUNS: dict[str, Callable[[Bench], Recording]] = {
    "first_run": first_run,
    "later_changes": later_changes,
    "after_kill": after_kill,
    "after_upgrade": after_upgrade,
}


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _digests(covers: dict[str, bytes]) -> Iterator[tuple[str, str]]:
    for item, content in covers.items():
        yield item, _digest(content)


def _difference(expected: object, found: object, path: str = "") -> str:
    """The first places two nested values differ."""

    if isinstance(expected, dict) and isinstance(found, dict):
        parts = [
            _difference(expected.get(key), found.get(key), f"{path}/{key}")
            for key in sorted({*expected, *found}, key=str)
            if expected.get(key) != found.get(key)
        ]
        return "; ".join(parts)
    if isinstance(expected, list) and isinstance(found, list):
        left, right = (
            Counter(json.dumps(value) for value in side) for side in (expected, found)
        )
        missing, added = [*(left - right).elements()], [*(right - left).elements()]
        return f"{path}: missing {missing}, added {added}"
    return f"{path}: expected {expected}, found {found}"


def check_stores(data: Path) -> None:
    """Every database is whole and closed, and nothing was moved aside."""

    if (data / "set-aside").exists():
        moved = [path.name for path in (data / "set-aside").iterdir()]
        raise Broken("store_set_aside", str(moved))
    left = [path.name for path in data.rglob("*-journal")]
    if left:
        raise Broken("journal_left", str(left))
    for path in [*data.glob("*.sqlite3"), *(data / "private").glob("*.sqlite")]:
        with contextlib.closing(sqlite3.connect(path)) as connection:
            for check in ("integrity_check", "foreign_key_check"):
                rows = connection.execute(f"PRAGMA {check}").fetchall()
                if rows not in ([], [("ok",)]):
                    raise Broken("store_damaged", f"{path.name} {check} {rows[:3]}")


# ---------------------------------------------------------------- exploring


def is_commit(entry: Change | Event) -> bool:
    """The end of a SQLite transaction: its journal's removal."""

    return (
        isinstance(entry, Change)
        and entry.kind is Kind.UNLINK
        and entry.first.endswith("-journal")
    )


def is_name_change(entry: Change | Event) -> bool:
    """A file or folder made, linked, moved or removed, but not a commit."""

    content = (Kind.WRITE, Kind.TRUNCATE, Kind.FSYNC, Kind.FDATASYNC)
    return (
        isinstance(entry, Change)
        and entry.kind not in content
        and not entry.first.endswith("-journal")
    )


def is_event(entry: Change | Event) -> bool:
    return isinstance(entry, Event)


def _open_defect(recording: Recording) -> set[int]:
    """The moments of open defects, which would hide every other failure.

    A first start cut short before its stores are complete never starts again
    (#2552), and neither does a crash while Start preparation is saved (#2565).
    """

    steps = {
        entry.asked or f"{entry.acknowledged} done": number + 1
        for number, entry in enumerate(recording.timeline)
        if isinstance(entry, Event) and entry.write is None
    }
    if "password" not in steps:
        return set()
    return {
        *range(steps["password"]),
        *range(steps["kick_off"], steps["kick_off done"]),
    }


def random_cases(recording: Recording, rng: random.Random) -> Iterator[Case]:
    """Moments of every kind, for ever, each kind as often as the others.

    A run spends most of its changes on a few large transactions, so moments
    drawn evenly would seldom meet the small ones between them.
    """

    refused = _open_defect(recording)

    points = [
        recording.moments(is_event),
        recording.moments(is_commit),
        recording.moments(is_name_change),
        list(range(len(recording.timeline) + 1)),
    ]
    while True:
        moment = rng.choice(rng.choice(points)) + rng.choice((0, 0, -1, -2, 1))
        moment = min(max(moment, 0), len(recording.timeline))
        if moment in refused:
            continue
        yield Case(moment, rng.choice(CRASHES), rng.randrange(2**32))


@contextlib.contextmanager
def bench(directory: Path | None = None) -> Iterator[Bench]:
    with tempfile.TemporaryDirectory(prefix="ml-crash-", dir=directory) as name:
        root = Path(name).resolve()
        made = Bench(root, build_recorder(root))
        try:
            yield made
        finally:
            made.close()


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.support.crash_consistency")
    parser.add_argument("--run", choices=RUNS, default="first_run")
    parser.add_argument("--seconds", type=float, default=600)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--directory", type=Path, help="a fast disk to work on")
    parser.add_argument("--results", type=Path, required=True)
    values = parser.parse_args(arguments)
    values.results.mkdir(parents=True, exist_ok=True)
    rng = random.Random(values.seed)
    with bench(values.directory) as made:
        recording = RUNS[values.run](made)
        with (values.results / f"recording-{values.run}-{values.seed}.pickle").open(
            "wb"
        ) as saved:
            pickle.dump(recording, saved)
        print(f"recorded {len(recording.timeline)} entries", flush=True)
        deadline = time.monotonic() + values.seconds
        for case in random_cases(recording, rng):
            if time.monotonic() > deadline:
                return
            _explore(made, recording, case, values.results, values.seed)


def _explore(
    made: Bench, recording: Recording, case: Case, results: Path, seed: int
) -> None:
    started = time.monotonic()
    code, detail = "ok", ""
    try:
        made.check(recording, case)
    except Broken as error:
        code, detail = error.code, str(error)
    except Exception:
        code, detail = "harness_error", traceback.format_exc()
    near = [
        _named(entry)
        for entry in recording.timeline[max(0, case.moment - 3) : case.moment + 2]
    ]
    line = {
        **asdict(case),
        "code": code,
        "seconds": round(time.monotonic() - started, 1),
        "near": near,
        "detail": detail[-6000:],
    }
    with (results / f"results-{recording.run}-{seed}.jsonl").open("a") as output:
        output.write(json.dumps(line) + "\n")
    print(case.moment, case.crash, code, line["seconds"], flush=True)
    if code != "ok":
        name = f"{recording.run}-{seed}-{case.moment}-{case.crash}-{case.seed}"
        kept = results / f"failure-{name}"
        shutil.rmtree(kept, ignore_errors=True)
        kept.mkdir()
        if (made.root / "service.log").exists():
            shutil.copy(made.root / "service.log", kept)
        made.crash(recording, case)
        # Links stay links: the service refuses a store whose aliases are copies.
        subprocess.run(["cp", "-a", made.root / "data", kept], check=True)


def _named(entry: Change | Event) -> str:
    if isinstance(entry, Change):
        size = len(entry.data) or ""
        return f"{entry.kind.name} {entry.first or entry.inode} {size}".strip()
    if entry.asked is not None:
        return f"ASKED {entry.asked}"
    if entry.write is not None:
        return f"LANDED {entry.write.item_id} {entry.write.field}"
    return f"ACKNOWLEDGED {entry.acknowledged}"


if __name__ == "__main__":
    # A saved recording names its classes by this module, not by `__main__`.
    from tests.support.crash_consistency import main as explore

    explore()
