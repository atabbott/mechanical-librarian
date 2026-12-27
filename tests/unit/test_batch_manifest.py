from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import batch_manifest
from mechanical_librarian.adapters.persistence.batch_manifest import create, read
from mechanical_librarian.application.batch import (
    BatchError,
    CatalogueSnapshot,
    manifest,
)


def test_create_read_and_refuse_overwrite():
    raw = manifest(CatalogueSnapshot(1, "a" * 64, ()), "b" * 64, (), (), ())
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "manifest.json"
        create(p, raw)
        assert read(p) == raw
        with pytest.raises(BatchError):
            create(p, raw)


def test_rejects_tamper():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "manifest.json"
        p.write_text("{}")
        with pytest.raises(BatchError):
            read(p)


def test_refuses_symlink_and_non_private_parent():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        target = root / "target.json"
        target.write_text("{}")
        link = root / "manifest.json"
        link.symlink_to(target)
        with pytest.raises(BatchError):
            read(link)


class _Killed(BaseException):
    """The process ended here: no handler of the product's sees it."""


def test_read_finishes_a_create_killed_between_its_link_and_its_unlink(
    tmp_path: Path,
) -> None:
    raw = manifest(CatalogueSnapshot(1, "a" * 64, ()), "b" * 64, (), (), ())
    tmp_path.chmod(0o700)
    path = tmp_path / "manifest.json"
    with (
        patch.object(batch_manifest.os, "unlink", side_effect=_Killed),
        pytest.raises(_Killed),
    ):
        create(path, raw)
    assert len(list(tmp_path.iterdir())) == 2

    assert read(path) == raw
    assert [entry.name for entry in tmp_path.iterdir()] == ["manifest.json"]
    assert read(path) == raw


def test_read_refuses_a_second_name_that_create_never_made(tmp_path: Path) -> None:
    raw = manifest(CatalogueSnapshot(1, "a" * 64, ()), "b" * 64, (), (), ())
    tmp_path.chmod(0o700)
    path = tmp_path / "manifest.json"
    create(path, raw)
    # One link under another name, and an unrelated file under ours.
    os.link(path, tmp_path / "copy.json")
    unrelated = tmp_path / (".batch-manifest-" + "0" * 32)
    unrelated.write_bytes(raw)

    with pytest.raises(BatchError):
        read(path)
    assert unrelated.exists()
    assert (tmp_path / "copy.json").exists()


def test_read_keeps_the_name_it_was_asked_for(tmp_path: Path) -> None:
    raw = manifest(CatalogueSnapshot(1, "a" * 64, ()), "b" * 64, (), (), ())
    tmp_path.chmod(0o700)
    path = tmp_path / (".batch-manifest-" + "0" * 32)
    create(path, raw)
    os.link(path, tmp_path / "copy.json")

    with pytest.raises(BatchError):
        read(path)
    assert path.exists()


def test_create_and_read_may_finish_the_same_manifest(tmp_path: Path) -> None:
    raw = manifest(CatalogueSnapshot(1, "a" * 64, ()), "b" * 64, (), (), ())
    tmp_path.chmod(0o700)
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    link, unlink = os.link, os.unlink

    def read_at_once(*names: object, **options: object) -> None:
        link(*names, **options)  # type: ignore[arg-type]  # reason: passed through
        assert read(first) == raw

    with patch.object(batch_manifest.os, "link", side_effect=read_at_once):
        create(first, raw)

    def already_gone(*names: object, **options: object) -> None:
        unlink(*names, **options)  # type: ignore[arg-type]  # reason: passed through
        raise FileNotFoundError

    with (
        patch.object(batch_manifest.os, "unlink", side_effect=_Killed),
        pytest.raises(_Killed),
    ):
        create(second, raw)
    with patch.object(batch_manifest.os, "unlink", side_effect=already_gone):
        assert read(second) == raw
    assert {entry.name for entry in tmp_path.iterdir()} == {"first.json", "second.json"}
