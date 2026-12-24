from __future__ import annotations

import importlib.util
import json
import os
import py_compile
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from mechanical_librarian.application.configuration import CONFIG_SCHEMA
from mechanical_librarian.infrastructure.configuration import ConfigurationInput


def _qualifier() -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / "qualify_container_lifecycle.py"
    specification = importlib.util.spec_from_file_location(
        "qualify_container_lifecycle", path
    )
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def test_generated_container_configuration_admits_the_current_schema() -> None:
    configuration = _qualifier()._configuration()

    admitted = ConfigurationInput.model_validate(configuration)

    assert admitted.schema_version == CONFIG_SCHEMA


def test_first_run_partial_volume_creation_enters_owned_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qualifier = _qualifier()
    created: set[str] = set()
    removed: list[str] = []

    def fail_second_create(arguments: list[str], *, capture: bool = True) -> str:
        del capture
        if arguments[:3] != ["docker", "volume", "create"]:
            raise AssertionError(arguments)
        name = arguments[-1]
        created.add(name)
        if len(created) == 2:
            raise qualifier.QualificationError("synthetic_partial_create")
        return name

    def owned(kind: str, name: str, run_id: str) -> bool:
        return kind == "volume" and name in created and run_id == "synthetic-run"

    def remove(
        arguments: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if arguments[:3] == ["docker", "volume", "rm"]:
            removed.append(arguments[-1])
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(qualifier, "_run", fail_second_create)
    monkeypatch.setattr(qualifier, "_owned", owned)
    monkeypatch.setattr(qualifier.subprocess, "run", remove)

    with pytest.raises(qualifier.QualificationError, match="synthetic_partial_create"):
        qualifier._qualify_first_run("synthetic-image", "synthetic-run", "suffix")

    assert set(removed) == created
    assert len(removed) == len(created)


def test_recovery_identity_expects_the_dockerfile_runtime_python(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qualifier = _qualifier()
    dockerfile = (Path(__file__).parents[2] / "Dockerfile").read_text()
    runtime = re.search(r"^FROM python:(\S+)-slim-bookworm@\S+$", dockerfile, re.M)
    assert runtime is not None
    assert qualifier._runtime_python(dockerfile) == runtime[1]

    def proof(arguments: list[str], *, capture: bool = True) -> str:
        del arguments, capture
        return json.dumps({"python": "3.0.0", "installed_origin": True})

    monkeypatch.setattr(qualifier, "_run", proof)
    with pytest.raises(
        qualifier.QualificationError, match="recovery_runtime_identity_mismatch"
    ):
        qualifier._qualify_retained_recovery("image", "run", runtime[1])


@pytest.mark.parametrize("count", [0, 2])
def test_runtime_python_pin_requires_one_final_stage(count: int) -> None:
    qualifier = _qualifier()
    runtime = "FROM python:3.14.8-slim-bookworm@sha256:" + "0" * 64
    dockerfile = "\n".join([runtime + " AS build", *[runtime] * count])
    with pytest.raises(
        qualifier.QualificationError, match="runtime_python_pin_unsupported"
    ):
        qualifier._runtime_python(dockerfile)


def _bytecode_check(root: Path, *modules: str) -> tuple[int, set[str]]:
    """Run the qualifier's bytecode check on ``modules`` found under ``root``,
    with this interpreter writing none; its exit status and the modules it
    names."""
    result = subprocess.run(
        [sys.executable, "-B", "-c", _qualifier().BYTECODE_CHECK, *modules],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(root), "PYTHONDONTWRITEBYTECODE": "1"},
    )
    return result.returncode, set(json.loads(result.stdout)["uncompiled"])


@pytest.mark.parametrize(
    "mode",
    [
        py_compile.PycInvalidationMode.UNCHECKED_HASH,
        py_compile.PycInvalidationMode.TIMESTAMP,
    ],
    ids=["unchecked_hash", "timestamp"],
)
def test_bytecode_check_names_each_loaded_module_without_current_bytecode(
    tmp_path: Path, mode: py_compile.PycInvalidationMode
) -> None:
    """The image check passes a module whose bytecode matches its source and
    names one whose bytecode is absent, was compiled from other source, or is
    another interpreter's, so the gate fails when the image would compile a
    module at every start (#2324).

    Negative control: with the comparison to the source dropped, the changed
    module is not named."""
    for name in ("current", "absent", "changed", "foreign"):
        (tmp_path / f"{name}.py").write_text(f"VALUE = '{name}'\n", encoding="utf-8")
    for name in ("current", "changed", "foreign"):
        py_compile.compile(
            str(tmp_path / f"{name}.py"), doraise=True, invalidation_mode=mode
        )
    # The same size a second later: neither its hash nor its time matches.
    changed = tmp_path / "changed.py"
    changed.write_text("VALUE = 'altered'\n", encoding="utf-8")
    later = changed.stat().st_mtime + 10
    os.utime(changed, (later, later))
    foreign = Path(importlib.util.cache_from_source(str(tmp_path / "foreign.py")))
    foreign.write_bytes(b"\0\0\0\0" + foreign.read_bytes()[4:])

    status, named = _bytecode_check(tmp_path, "current", "absent", "changed", "foreign")

    assert status == 1
    assert {"absent", "changed", "foreign"} <= named
    assert "current" not in named


def test_bytecode_check_imports_what_the_container_processes_load() -> None:
    """The check covers the server, the health check and the three reader
    children, each of which the container starts as its own process."""
    qualifier = _qualifier()
    assert set(qualifier.BYTECODE_MODULES) == {
        "mechanical_librarian.bootstrap.container",
        "mechanical_librarian.bootstrap.container_health",
        "mechanical_librarian.bootstrap.epub_child",
        "mechanical_librarian.bootstrap.audio_child",
        "mechanical_librarian.bootstrap.cover_child",
    }
    for name in qualifier.BYTECODE_MODULES:
        assert importlib.util.find_spec(name) is not None
