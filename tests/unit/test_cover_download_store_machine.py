"""The cover-download store against a plain model, over generated histories.

Every history keeps, reads and removes downloads under a small ceiling, with
another writer sometimes holding the lock, and restarts the store. After each
step the store holds what the model holds: a hit is the newest download kept
under its address, the pictures stay under the ceiling and are kept once, and
a download whose removal could not commit is a miss until it is removed or
replaced (#2151, ADR-0113).
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import tempfile
from pathlib import Path

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from mechanical_librarian.adapters.persistence import cover_downloads
from mechanical_librarian.adapters.persistence.cover_downloads import (
    KeptCover,
    SQLiteCoverDownloadStore,
)
from mechanical_librarian.application.metadata_report import CoverRedirects
from mechanical_librarian.domain.cover_evidence import CoverFinalHost

_CEILING = 1_000
_PICTURES = [
    bytes([65 + index]) * size for index, size in enumerate((1, 120, 400, 650))
]
_ADDRESSES = ["https://covers.example.invalid/0.jpg"]
_Route = tuple[CoverRedirects, CoverFinalHost | None]
_ROUTES: list[_Route] = [
    (CoverRedirects.NONE, None),
    (CoverRedirects.OPEN_LIBRARY_ARCHIVE, CoverFinalHost.ARCHIVE),
]
_Key = tuple[str, CoverRedirects]
# The picture, its media type, its final host and when it was fetched.
_Held = tuple[bytes, str, CoverFinalHost | None, int]


class _DownloadStore(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self._folder = Path(tempfile.mkdtemp(prefix="cover-downloads-"))
        self._path = self._folder / "cover-downloads.sqlite"
        self._ceiling = cover_downloads.MAX_STORE_BYTES
        self._blocker: sqlite3.Connection | None = None
        self._model: dict[_Key, _Held] = {}
        self._withdrawn: set[_Key] = set()
        # Past zero, so a download fetched a little earlier still has a time.
        self._step = 100

    @initialize()
    def start(self) -> None:
        cover_downloads.MAX_STORE_BYTES = _CEILING
        self._store = self._open()

    def teardown(self) -> None:
        if self._blocker is not None:
            self._blocker.close()
        self._store.close()
        cover_downloads.MAX_STORE_BYTES = self._ceiling
        shutil.rmtree(self._folder, ignore_errors=True)

    def _open(self) -> SQLiteCoverDownloadStore:
        store = SQLiteCoverDownloadStore.open(self._path)
        # A refused write answers at once, so a history stays quick.
        store._connection.execute("PRAGMA busy_timeout=0")
        return store

    @rule()
    @precondition(lambda self: self._blocker is None)
    def another_writer_takes_the_lock(self) -> None:
        self._blocker = sqlite3.connect(self._path, isolation_level=None)
        self._blocker.execute("BEGIN IMMEDIATE")

    @rule()
    @precondition(lambda self: self._blocker is not None)
    def the_other_writer_lets_go(self) -> None:
        assert self._blocker is not None
        self._blocker.execute("ROLLBACK")
        self._blocker.close()
        self._blocker = None

    @rule()
    @precondition(lambda self: self._blocker is None)
    def restart(self) -> None:
        self._store.close()
        self._store = self._open()
        # A removal that could not commit is remembered only while open.
        self._withdrawn.clear()

    @rule(
        address=st.sampled_from(_ADDRESSES),
        route=st.sampled_from(_ROUTES),
        picture=st.sampled_from(_PICTURES),
        media_type=st.sampled_from(["image/jpeg", "image/png", "image/webp"]),
        age=st.integers(-3, 1),
    )
    def keep(
        self, address: str, route: _Route, picture: bytes, media_type: str, age: int
    ) -> None:
        self._step += 1
        # Unique, so the download fetched longest ago is never a tie.
        fetched = (self._step + age * 3) * 1_000 + self._step
        redirects, host = route
        kept = self._store.keep(address, redirects, picture, media_type, host, fetched)
        assert kept is (self._blocker is None)
        if not kept:
            return
        key = (address, redirects)
        held = self._model.get(key)
        if held is None or fetched >= held[3]:
            self._model[key] = (picture, media_type, host, fetched)
            self._withdrawn.discard(key)
        while sum(len(one) for one in {value[0] for value in self._model.values()}) > (
            _CEILING
        ):
            del self._model[min(self._model, key=lambda one: self._model[one][3])]

    @rule(
        address=st.sampled_from(_ADDRESSES),
        route=st.sampled_from(_ROUTES),
        refused=st.none() | st.sampled_from(_PICTURES),
        before=st.none() | st.integers(-6, 3),
    )
    def discard(
        self, address: str, route: _Route, refused: bytes | None, before: int | None
    ) -> None:
        key = (address, route[0])
        before_us = None if before is None else (self._step + before) * 1_000
        self._store.discard(address, route[0], refused=refused, before_us=before_us)
        if self._blocker is not None:
            if refused is None:
                self._withdrawn.add(key)
            return
        held = self._model.get(key)
        if held is None:
            self._withdrawn.discard(key)
        elif (refused is None or held[0] == refused) and (
            before_us is None or held[3] < before_us
        ):
            del self._model[key]
            self._withdrawn.discard(key)

    @rule(address=st.sampled_from(_ADDRESSES), route=st.sampled_from(_ROUTES))
    @precondition(lambda self: self._blocker is None)
    def a_removal_cannot_commit(self, address: str, route: _Route) -> None:
        self.another_writer_takes_the_lock()
        self._store.discard(address, route[0])
        self.the_other_writer_lets_go()
        self._withdrawn.add((address, route[0]))

    @rule(address=st.sampled_from(_ADDRESSES), route=st.sampled_from(_ROUTES))
    def get(self, address: str, route: _Route) -> None:
        key = (address, route[0])
        held = self._model.get(key)
        expected = (
            None
            if held is None or key in self._withdrawn
            else KeptCover(held[0], held[1], held[2])
        )
        assert self._store.get(address, route[0]) == expected

    @invariant()
    def the_file_holds_the_model_under_its_ceiling(self) -> None:
        reader = sqlite3.connect(f"file:{self._path}?mode=ro", uri=True)
        try:
            pictures = dict(
                reader.execute(
                    "SELECT content_digest,content_bytes FROM cover_download_contents"
                )
            )
            named = [
                digest
                for (digest,) in reader.execute(
                    "SELECT content_digest FROM cover_downloads"
                )
            ]
        finally:
            reader.close()
        assert sum(pictures.values()) <= _CEILING
        assert sorted(named) == sorted(
            hashlib.sha256(value[0]).hexdigest() for value in self._model.values()
        )
        # Each picture is kept once, and none is left that no address names.
        assert set(named) == set(pictures)


TestCoverDownloadStore = _DownloadStore.TestCase
TestCoverDownloadStore.settings = settings(
    max_examples=80, stateful_step_count=25, deadline=None, derandomize=True
)
