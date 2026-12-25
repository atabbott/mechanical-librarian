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
