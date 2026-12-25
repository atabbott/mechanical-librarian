"""The cover artifact store against a plain model, over generated histories.

Each history stages covers, damages or replaces their files, leaves foreign
entries beside them and sweeps the store. After every step the store answers
as the model does: a read returns exactly the staged bytes or refuses, a
sweep removes only unreferenced regular files with a digest's name, and no
call leaves a descriptor open.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from pathlib import Path

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.cover_evidence import CoverArtifact

_COVERS = [
    (f"original {index}".encode() * (index + 1), f"preview {index}".encode())
    for index in range(4)
]
# Entries a sweep must leave alone: none is a lower-case SHA-256 name.
_FOREIGN = ["notes.txt", "A" * 64, "a" * 63, "a" * 65, ("b" * 64) + ".tmp", ".hidden"]


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class _ArtifactStore(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self._root = Path(tempfile.mkdtemp(prefix="cover-artifacts-"))
        self._store = CoverArtifactStore(self._root)
        # Each entry of the directory: the bytes of a regular file, or what
        # else is there under the name.
        self._files: dict[str, bytes | str] = {}
        self._open = len(os.listdir("/dev/fd"))

    def teardown(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)

    def _intact(self, content: bytes) -> bool:
        return self._files.get(_digest(content)) == content

    def _put(self, content: bytes) -> None:
        self._files.setdefault(_digest(content), content)

    @rule(cover=st.sampled_from(_COVERS))
    def stage(self, cover: tuple[bytes, bytes]) -> None:
        original, preview = cover
        artifact = CoverArtifact.create(original, preview, "image/png", 1, 1)
        # The original is staged first, and stays when the preview is refused.
        absent_or_intact = [
            _digest(content) not in self._files or self._intact(content)
            for content in cover
        ]
        if all(absent_or_intact):
            self._store.stage(artifact, original, preview)
            self._put(original)
            self._put(preview)
            return
        with pytest.raises(MetadataReportError):
            self._store.stage(artifact, original, preview)
        if absent_or_intact[0]:
            self._put(original)

    @rule(cover=st.sampled_from(_COVERS))
    def read(self, cover: tuple[bytes, bytes]) -> None:
        original, preview = cover
        artifact = CoverArtifact.create(original, preview, "image/png", 1, 1)
        for content, read in (
            (preview, lambda: self._store.preview(artifact)),
            (original, lambda: self._store.read_original_digest(_digest(original))),
        ):
            if self._intact(content):
                assert content == read()
            else:
                with pytest.raises(MetadataReportError):
                    read()
        if self._intact(original) and self._intact(preview):
            self._store.require_artifact(artifact)
        else:
            with pytest.raises(MetadataReportError):
                self._store.require_artifact(artifact)

    @rule(
        cover=st.sampled_from(_COVERS),
        part=st.integers(0, 1),
        damage=st.sampled_from(["flipped", "torn", "empty", "link", "folder"]),
    )
    def damage(self, cover: tuple[bytes, bytes], part: int, damage: str) -> None:
        content = cover[part]
        path = self._root / _digest(content)
        if path.is_symlink() or not path.is_dir():
            path.unlink(missing_ok=True)
        else:
            path.rmdir()
        if damage == "link":
            path.symlink_to(self._root / "notes.txt")
            self._files[path.name] = "link"
        elif damage == "folder":
            path.mkdir(0o700)
            self._files[path.name] = "folder"
        else:
            written = {
                "flipped": bytes([content[0] ^ 1]) + content[1:],
                "torn": content[: len(content) // 2],
                "empty": b"",
            }[damage]
            path.write_bytes(written)
            path.chmod(0o600)
            self._files[path.name] = written

    @rule(name=st.sampled_from(_FOREIGN))
    def leave_a_foreign_file(self, name: str) -> None:
        (self._root / name).write_bytes(b"foreign")
        self._files[name] = b"foreign"

    @rule(
        referenced=st.sets(st.sampled_from([part for one in _COVERS for part in one]))
    )
    def sweep(self, referenced: set[bytes]) -> None:
        kept = {_digest(content) for content in referenced}
        asked: list[str] = []

        def is_referenced(name: str) -> bool:
            asked.append(name)
            return name in kept

        self._store.recover_unreferenced(is_referenced)
        candidates = {
            name
            for name, held in self._files.items()
            if isinstance(held, bytes)
            and len(name) == 64
            and not set(name) - set("0123456789abcdef")
        }
        # Only a regular file with a digest's name is ever asked about.
        assert candidates == set(asked)
        for name in candidates - kept:
            del self._files[name]

    @invariant()
    def the_directory_is_the_model_and_nothing_is_left_open(self) -> None:
        assert sorted(self._files) == sorted(os.listdir(self._root))
        for name, held in self._files.items():
            if isinstance(held, bytes):
                assert held == (self._root / name).read_bytes()
        assert self._open == len(os.listdir("/dev/fd"))


TestCoverArtifactStore = _ArtifactStore.TestCase
TestCoverArtifactStore.settings = settings(
    max_examples=60, stateful_step_count=30, deadline=None, derandomize=True
)
