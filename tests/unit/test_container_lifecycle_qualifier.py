from __future__ import annotations

import importlib.util
import json
import re
import subprocess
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
