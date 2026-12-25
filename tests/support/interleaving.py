"""Run real code from several actors in one chosen, repeatable order.

One actor runs at a time. It hands over only at a scheduling point: before it
takes a product lock, before it is admitted to the database, or before a call
it marks itself. Database work happens whole between two points, so runs cover
every order the transactions of the real service can commit in. They cover some
it cannot, too: the priority of owner requests for the database is not modelled.

A schedule is a list of steps, `("a", 3)` for "let a pass three points" and
`("b", None)` for "let b finish". The same schedule gives the same run. An
actor that waits for a lock another actor holds steps aside until it is free;
when nobody can run, the run is reported as a deadlock with every stack.
"""

from __future__ import annotations

import _thread
import random
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import ModuleType
from typing import Self
from unittest.mock import patch

from mechanical_librarian.application.operation_admission import OperationAdmission

Step = tuple[str, int | None]
_ACTOR: ContextVar[str | None] = ContextVar("interleaving_actor", default=None)
# An actor that reaches no point for this long waits on something the harness
# does not see, such as a thread join, so the others are let on.
_STALL_SECONDS = 5.0
_DEADLOCK_SECONDS = 40.0


class DeadlockError(AssertionError):
    """No actor could run."""


@dataclass(slots=True)
class Outcome:
    value: object = None
    error: BaseException | None = None


@dataclass(slots=True)
class Run:
    outcomes: dict[str, Outcome]
    # Every point passed, in order: who, and what it was about to do.
    trace: list[tuple[str, str]]
    stalled: list[str]

    def schedule(self) -> list[Step]:
        """The steps that repeat this run."""
        steps: list[Step] = []
        for actor, _label in self.trace:
            if steps and steps[-1][0] == actor:
                steps[-1] = (actor, (steps[-1][1] or 0) + 1)
            else:
                steps.append((actor, 1))
        return steps

    def points(self, actor: str) -> int:
        return sum(1 for name, _ in self.trace if name == actor)


@dataclass(slots=True)
class _Actor:
    name: str
    # What it waits for, when that is a lock another actor holds.
    free: Callable[[], bool] | None = None
    parked: bool = True
    done: bool = False
    stalled: bool = False

    def runnable(self) -> bool:
        return (
            self.parked and not self.done and (self.free is None or bool(self.free()))
        )


@dataclass(slots=True)
class Interleaver:
    """One run's scheduler. `rng` picks at random where no step decides."""

    steps: Sequence[Step] = ()
    rng: random.Random | None = None
    switch: float = 0.3
    _condition: threading.Condition = field(default_factory=threading.Condition)
    _actors: dict[str, _Actor] = field(default_factory=dict)
    _running: str | None = None
    _progress: int = 0
    _trace: list[tuple[str, str]] = field(default_factory=list)
    _stalled: list[str] = field(default_factory=list)
    _abandoned: bool = False
    _left: list[Step] = field(default_factory=list)

    def run(self, actors: Mapping[str, Callable[[], object]]) -> Run:
        outcomes = {name: Outcome() for name in actors}
        self._left = list(self.steps)
        self._actors = {name: _Actor(name) for name in actors}
        threads = [
            threading.Thread(
                target=self._body, args=(name, call, outcomes[name]), daemon=True
            )
            for name, call in actors.items()
        ]
        global _active
        assert _active is None, "one interleaved run at a time"
        _active = self
        try:
            for thread in threads:
                thread.start()
            with self._condition:
                self._hand_over()
            self._watch()
        finally:
            _active = None
        for thread in threads:
            thread.join(timeout=10)
        return Run(outcomes, self._trace, self._stalled)

    def _body(self, name: str, call: Callable[[], object], outcome: Outcome) -> None:
        _ACTOR.set(name)
        actor = self._actors[name]
        with self._condition:
            self._condition.wait_for(lambda: self._running == name or self._abandoned)
            actor.parked = False
        try:
            outcome.value = call()
        except BaseException as error:  # noqa: BLE001 - reported by the run
            outcome.error = error
        finally:
            with self._condition:
                actor.done = True
                self._progress += 1
                if self._running == name:
                    self._hand_over()
                self._condition.notify_all()

    def point(self, name: str, label: str) -> None:
        """Hand over if the schedule says so, then go on once chosen again."""
        with self._condition:
            self._park(self._actors[name], None)
            self._trace.append((name, label))
            self._spend(name)

    def block(self, name: str, free: Callable[[], bool]) -> None:
        """Step aside until `free`, which another actor's release makes true."""
        with self._condition:
            self._park(self._actors[name], free)

    def wait_for_others(self, name: str) -> None:
        """Step aside until some other actor has moved on."""
        seen = self._moves()
        self.block(name, lambda: self._moves() != seen)

    def _moves(self) -> int:
        return len(self._trace) + sum(actor.done for actor in self._actors.values())

    def released(self) -> None:
        with self._condition:
            self._condition.notify_all()
            if self._running is None:
                self._hand_over()

    def _park(self, actor: _Actor, free: Callable[[], bool] | None) -> None:
        self._end_if_abandoned()
        actor.free = free
        actor.parked = True
        actor.stalled = False
        self._progress += 1
        if self._running in (None, actor.name):
            self._hand_over(actor.name)
        self._condition.wait_for(lambda: self._running == actor.name or self._abandoned)
        self._end_if_abandoned()
        actor.parked = False
        actor.free = None

    def _end_if_abandoned(self) -> None:
        if self._abandoned:
            raise DeadlockError("the run was given up")

    def _spend(self, name: str) -> None:
        if self._left and self._left[0][0] == name:
            count = self._left[0][1]
            if count is not None:
                self._left[0] = (name, count - 1)

    def _hand_over(self, current: str | None = None) -> None:
        """Choose who runs next; the caller holds the condition."""
        while self._left and (
            self._left[0][1] == 0 or self._actors[self._left[0][0]].done
        ):
            self._left.pop(0)
        ready = [name for name, actor in self._actors.items() if actor.runnable()]
        # The next step's actor may wait for another's lock; a later step's goes on.
        chosen = next((name for name, _ in self._left if name in ready), None)
        if chosen is not None:
            pass
        elif not ready:
            chosen = None
        elif self.rng is not None and not self._left:
            stay = current in ready and self.rng.random() >= self.switch
            chosen = current if stay else self.rng.choice(ready)
        else:
            chosen = current if current in ready else ready[0]
        self._running = chosen
        self._condition.notify_all()

    def _watch(self) -> None:
        """Wait for every actor, letting others past one that has stalled."""
        seen, since = -1, time.monotonic()
        with self._condition:
            while not all(actor.done for actor in self._actors.values()):
                self._condition.wait(timeout=0.2)
                if self._running is None:
                    self._hand_over()
                if self._progress != seen:
                    seen, since = self._progress, time.monotonic()
                    continue
                quiet = time.monotonic() - since
                if quiet > _DEADLOCK_SECONDS:
                    self._abandoned = True
                    self._condition.notify_all()
                    raise DeadlockError(self._stacks())
                running = self._running
                if quiet > _STALL_SECONDS and running is not None:
                    if not self._actors[running].stalled:
                        self._actors[running].stalled = True
                        self._stalled.append(running)
                    self._hand_over()

    def _stacks(self) -> str:
        frames = sys._current_frames()
        lines = [f"no actor can run; schedule so far {self._trace[-12:]}"]
        for thread in threading.enumerate():
            frame = frames.get(thread.ident or -1)
            if frame is not None and thread is not threading.main_thread():
                stack = [
                    line
                    for line in traceback.format_stack(frame)
                    if "mechanical_librarian" in line
                ]
                if stack:
                    lines.append(f"--- {thread.name}\n" + "".join(stack[-14:]))
        return "\n".join(lines)


_active: Interleaver | None = None


def current_actor() -> tuple[Interleaver, str] | None:
    """The run and actor this thread belongs to, if any."""
    run, name = _active, _ACTOR.get()
    return None if run is None or name is None else (run, name)


def scheduling_point(label: str) -> None:
    """Mark a call out of the process, such as one to Audiobookshelf."""
    actor = current_actor()
    if actor is not None:
        actor[0].point(actor[1], label)


def wait_until(free: Callable[[], bool]) -> None:
    """Hold this actor until another one has made `free` true."""
    actor = current_actor()
    while actor is not None and not free():
        actor[0].block(actor[1], free)


class VisibleCondition(threading.Condition):
    """A condition the product polls, whose waits the scheduler can see."""

    def wait(self, timeout: float | None = None) -> bool:
        actor = current_actor()
        if actor is None:
            return super().wait(timeout)
        self.release()
        try:
            actor[0].wait_for_others(actor[1])
        finally:
            self.acquire()
        return True


class _Lock:
    """A product lock whose waits the scheduler can see."""

    def __init__(self, label: str, *, reentrant: bool) -> None:
        self._lock = threading.RLock() if reentrant else threading.Lock()
        self._reentrant = reentrant
        self._owner: int | None = None
        self._depth = 0
        self._label = label

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        me = threading.get_ident()
        actor = current_actor()
        if self._reentrant and self._owner == me:
            self._lock.acquire()
            self._depth += 1
            return True
        if actor is not None and blocking and not _in_database():
            actor[0].point(actor[1], self._label)
        if actor is None or not blocking:
            if not self._lock.acquire(blocking, timeout):
                return False
        else:
            while not self._lock.acquire(blocking=False):
                actor[0].block(actor[1], lambda: self._owner is None)
        self._owner, self._depth = me, 1
        return True

    def release(self) -> None:
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
        self._lock.release()
        if self._depth == 0 and _active is not None:
            _active.released()

    def locked(self) -> bool:
        return self._owner is not None

    def _recursion_count(self) -> int:
        """The depth the store's own lock observer reads (transactions.py)."""
        return self._depth if self._owner == threading.get_ident() else 0

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()


class _Threading(ModuleType):
    """`threading` as one product module sees it, with visible locks."""

    def __init__(self, owner: str) -> None:
        super().__init__("threading")
        self._where = owner.removeprefix("mechanical_librarian.")

    def __getattr__(self, name: str) -> object:
        return getattr(threading, name)

    def Lock(self) -> _Lock:  # noqa: N802 - threading's own name
        return _Lock(self._label(), reentrant=False)

    def RLock(self) -> _Lock:  # noqa: N802 - threading's own name
        return _Lock(self._label(), reentrant=True)

    def _label(self) -> str:
        return f"lock {self._where}:{sys._getframe(2).f_lineno}"


_admitted = threading.local()


def _in_database() -> bool:
    return getattr(_admitted, "depth", 0) > 0


_acquire = OperationAdmission.acquire
_release = OperationAdmission.release
_try_acquire = OperationAdmission.try_acquire


def _visible_acquire(
    self: OperationAdmission, check_active: Callable[[], None] | None = None
) -> None:
    actor = current_actor()
    if actor is not None and not self.held:
        if not _in_database():
            actor[0].point(actor[1], "database")
        while self._active is not None:
            actor[0].block(actor[1], lambda: self._active is None)
    _acquire(self, check_active)
    _admitted.depth = getattr(_admitted, "depth", 0) + 1


def _visible_try_acquire(self: OperationAdmission) -> bool:
    taken = _try_acquire(self)
    if taken:
        _admitted.depth = getattr(_admitted, "depth", 0) + 1
    return taken


def _visible_release(self: OperationAdmission) -> None:
    _release(self)
    _admitted.depth -= 1
    if not self.held and _active is not None:
        _active.released()


_workers = OperationAdmission.workers


@contextmanager
def _visible_workers(
    self: OperationAdmission, lane: str, runtime: object, stopped: Callable[[], bool]
) -> Iterator[bool]:
    scheduling_point(f"{lane} workers")
    with _workers(self, lane, runtime, stopped) as taken:
        yield taken
    if _active is not None:
        _active.released()


@contextmanager
def visible_locks() -> Iterator[None]:
    """Let runs see the locks product objects made inside this block create."""
    with ExitStack() as stack:
        for name, module in list(sys.modules.items()):
            if not name.startswith("mechanical_librarian."):
                continue
            if name.endswith(".operation_admission"):
                continue
            seen = _Threading(name)
            if getattr(module, "threading", None) is threading:
                stack.enter_context(patch.object(module, "threading", seen))
            for kind, real in (
                ("Lock", threading.Lock),
                ("RLock", threading.RLock),
                ("RLock", _thread.RLock),
            ):
                if getattr(module, kind, None) is real:
                    stack.enter_context(patch.object(module, kind, getattr(seen, kind)))
        for name, visible in (
            ("acquire", _visible_acquire),
            ("release", _visible_release),
            ("try_acquire", _visible_try_acquire),
            ("workers", _visible_workers),
        ):
            stack.enter_context(patch.object(OperationAdmission, name, visible))
        yield
