"""The four by-hand commands that read only a configuration file say so when
none is at their ``--config`` path (#2386).

``policy-preview``, ``cover-review``, ``review-activity`` and
``provider-recovery`` have no path for settings saved in the app, so on a
store-mode install, where ``/data/config.json`` does not exist, they run in
file mode only. Each names itself and the path, exits 3 and opens nothing.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile


def _vector(command: str, root: Path, config: Path) -> list[str]:
    database = ["--database", str(root / "application.sqlite3")]
    if command == "policy-preview":
        profile = root / "policy.json"
        profile.write_text(
            json.dumps(MetadataPolicyProfile.builtin().to_data()), encoding="utf-8"
        )
        return [command, "--config", str(config), *database, "--profile", str(profile)]
    if command == "cover-review":
        return [
            command,
            "show",
            "--config",
            str(config),
            *database,
            "--artifacts",
            str(root / "artifacts"),
            "--case",
            "case",
        ]
    if command == "review-activity":
        return [command, "--config", str(config), *database]
    return [
        command,
        "--config",
        str(config),
        *database,
        "--catalogue",
        str(root / "catalogue.sqlite3"),
        "--artifacts",
        str(root / "artifacts"),
    ]


@pytest.mark.parametrize(
    "command",
    ["policy-preview", "cover-review", "review-activity", "provider-recovery"],
    ids=["policy_preview", "cover_review", "review_activity", "provider_recovery"],
)
def test_a_missing_configuration_file_is_named_and_nothing_is_opened(
    tmp_path: Path, command: str
) -> None:
    config = tmp_path / "config.json"
    arguments = _vector(command, tmp_path, config)
    before = sorted(path.name for path in tmp_path.iterdir())
    output, errors = io.StringIO(), io.StringIO()
    code = composition_main(arguments, output, errors)
    assert code == 3
    assert output.getvalue() == ""
    assert errors.getvalue() == (
        f"{command} needs a configuration file and {config} does not exist, so "
        "nothing was changed. It runs only in file mode.\n"
    )
    assert sorted(path.name for path in tmp_path.iterdir()) == before


def test_the_path_is_printed_with_control_characters_escaped(tmp_path: Path) -> None:
    config = tmp_path / "config\n\x1b[2J.json"
    errors = io.StringIO()
    code = composition_main(
        _vector("review-activity", tmp_path, config), io.StringIO(), errors
    )
    assert code == 3
    (line,) = errors.getvalue().splitlines()
    assert "\\n\\x1b[2J.json does not exist" in line


def test_an_unreadable_configuration_file_keeps_its_line(tmp_path: Path) -> None:
    """A file that exists but is not valid settings is another failure."""
    config = tmp_path / "config.json"
    config.write_text("{", encoding="utf-8")
    errors = io.StringIO()
    code = composition_main(
        _vector("review-activity", tmp_path, config), io.StringIO(), errors
    )
    assert code == 3
    assert errors.getvalue() == "Review server failed: configuration unavailable.\n"


def composition_main(
    arguments: list[str], output: io.StringIO, errors: io.StringIO
) -> int:
    from mechanical_librarian.interfaces.cli import main

    return main(
        arguments,
        review_serve_runner=composition.run_review_server,
        policy_preview_runner=composition.run_policy_preview,
        cover_review_runner=composition.run_cover_review,
        review_activity_runner=composition.run_review_activity,
        provider_recovery_runner=composition.run_provider_recovery_once,
        stdout=output,
        stderr=errors,
    )
