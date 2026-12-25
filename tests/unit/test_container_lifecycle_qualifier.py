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
from mechanical_librarian.infrastructure.settings_authority import (
    review_bootstrap_from_environment,
)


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


@pytest.mark.parametrize("scheme", ["https", "http"])
@pytest.mark.parametrize("declared", ["healthy", "unhealthy"])
def test_first_run_reads_its_bootstrap_from_the_file_or_from_variables(
    monkeypatch: pytest.MonkeyPatch, scheme: str, declared: str
) -> None:
    """The HTTPS run mounts the seeded bootstrap file; the HTTP run mounts no
    `/run/secrets` and sets the variables instead. Either way the image's own
    healthcheck must report healthy before setup begins."""
    qualifier = _qualifier()
    real_run = subprocess.run
    commands: list[list[str]] = []
    asked: list[str] = []

    def run(arguments: list[str], *, capture: bool = True) -> str:
        del capture
        commands.append(arguments)
        if arguments[0] == "openssl":
            real_run(arguments, check=True, capture_output=True)
        if arguments[:2] == ["docker", "port"]:
            return "127.0.0.1:49152"
        return ""

    def declared_health(container: str, deadline: float) -> str:
        del deadline
        asked.append(container)
        return declared

    def setup(*_arguments: object) -> int:
        raise qualifier.QualificationError("synthetic_setup_reached")

    monkeypatch.setattr(qualifier, "_run", run)
    monkeypatch.setattr(qualifier, "_owned", lambda *_arguments: True)
    monkeypatch.setattr(
        qualifier.subprocess,
        "run",
        lambda arguments, **_kwargs: subprocess.CompletedProcess(arguments, 0),
    )
    monkeypatch.setattr(qualifier, "_health", lambda *_arguments: True)
    monkeypatch.setattr(qualifier, "_declared_health", declared_health)
    monkeypatch.setattr(qualifier, "_complete_first_run_setup", setup)

    expected = (
        "synthetic_setup_reached"
        if declared == "healthy"
        else "first_run_declared_health_failed"
    )
    with pytest.raises(qualifier.QualificationError, match=expected):
        qualifier._qualify_first_run("image", "run", "suffix", scheme=scheme)

    assert asked == ["mechanical-librarian-first-run-review-suffix"]
    (review,) = [
        command for command in commands if command[:3] == ["docker", "create", "--init"]
    ]
    variables = [
        review[index + 1] for index, item in enumerate(review) if item == "--env"
    ]
    if scheme == "http":
        assert "secrets" not in json.dumps(commands)
        bootstrap = review_bootstrap_from_environment(
            dict(item.split("=", 1) for item in variables)
        )
        assert bootstrap.canonical_origin == "http://review.test"
        assert [mount.name for mount in bootstrap.mounts] == ["books"]
    else:
        assert variables == []
        assert (
            "type=volume,src=mechanical-librarian-first-run-secrets-suffix,"
            "dst=/run/secrets,readonly"
        ) in review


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
    assert result.stdout == ""
    return result.returncode, set(json.loads(result.stderr)["uncompiled"])


def test_bytecode_check_names_each_loaded_module_without_current_bytecode(
    tmp_path: Path,
) -> None:
    """The image check passes a module whose hash-based bytecode matches its
    source and names one whose bytecode is absent, was compiled from other
    source, is another interpreter's, or is timestamp bytecode, which a build
    that rewrites file times would leave stale. So the gate fails when the
    image would compile a module at every start (#2324).

    Negative control: with the comparison to the source's hash dropped, the
    changed module is not named; with the magic number test dropped, the
    foreign one is not."""
    unchecked = py_compile.PycInvalidationMode.UNCHECKED_HASH
    for name in ("current", "absent", "changed", "foreign", "timed"):
        (tmp_path / f"{name}.py").write_text(f"VALUE = '{name}'\n", encoding="utf-8")
    for name in ("current", "changed", "foreign"):
        py_compile.compile(
            str(tmp_path / f"{name}.py"), doraise=True, invalidation_mode=unchecked
        )
    py_compile.compile(
        str(tmp_path / "timed.py"),
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
    )
    (tmp_path / "changed.py").write_text("VALUE = 'altered'\n", encoding="utf-8")
    foreign = Path(importlib.util.cache_from_source(str(tmp_path / "foreign.py")))
    foreign.write_bytes(b"\0\0\0\0" + foreign.read_bytes()[4:])

    status, named = _bytecode_check(
        tmp_path, "current", "absent", "changed", "foreign", "timed"
    )

    assert status == 1
    assert {"absent", "changed", "foreign", "timed"} <= named
    assert "current" not in named


def test_bytecode_check_names_a_module_only_a_function_imports(
    tmp_path: Path,
) -> None:
    """A module imported inside a function is not loaded when the check
    imports its package, yet the container compiles it when the function
    runs. The check reads every source file of a loaded package, so it names
    the deferred module while its bytecode is absent and stops naming it once
    it is compiled (#2324).

    Negative control: with the walk over a loaded package's files removed,
    the deferred module is never named."""
    unchecked = py_compile.PycInvalidationMode.UNCHECKED_HASH
    package = tmp_path / "deferring"
    (package / "inner").mkdir(parents=True)
    (package / "__init__.py").write_text(
        "def load():\n    from deferring.inner import deferred\n\n"
        "    return deferred\n",
        encoding="utf-8",
    )
    (package / "inner" / "__init__.py").write_text("", encoding="utf-8")
    deferred = package / "inner" / "deferred.py"
    deferred.write_text("VALUE = 'deferred'\n", encoding="utf-8")
    for source in (package / "__init__.py", package / "inner" / "__init__.py"):
        py_compile.compile(str(source), doraise=True, invalidation_mode=unchecked)

    status, named = _bytecode_check(tmp_path, "deferring")

    assert status == 1
    assert str(deferred) in named
    assert not {name for name in named if name.startswith("deferring")}

    py_compile.compile(str(deferred), doraise=True, invalidation_mode=unchecked)

    assert str(deferred) not in _bytecode_check(tmp_path, "deferring")[1]


def test_bytecode_check_imports_what_the_container_processes_load() -> None:
    """The check covers the server, the health check and the four children
    the container starts as their own processes: the ebook and audiobook
    readers, the audiobook probe's shim and the cover child."""
    qualifier = _qualifier()
    assert set(qualifier.BYTECODE_MODULES) == {
        "mechanical_librarian.bootstrap.container",
        "mechanical_librarian.bootstrap.container_health",
        "mechanical_librarian.bootstrap.epub_child",
        "mechanical_librarian.bootstrap.audio_child",
        "mechanical_librarian.bootstrap.probe_shim",
        "mechanical_librarian.bootstrap.cover_child",
    }
    for name in qualifier.BYTECODE_MODULES:
        assert importlib.util.find_spec(name) is not None
