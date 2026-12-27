"""What Settings says is running: a release, a commit, or neither (#2910)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

from mechanical_librarian import _version
from mechanical_librarian.interfaces.web import app

_ROOT = Path(__file__).resolve().parents[2]
_REPOSITORY = "https://github.com/atabbott/mechanical-librarian"
_COMMIT = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("version", "commit", "shown", "ref"),
    (
        ("1.0.0", _COMMIT, "1.0.0", "v1.0.0"),
        ("1.0.0rc1", None, "1.0.0-rc.1", "v1.0.0-rc.1"),
        ("1.1.0.dev0", _COMMIT, None, _COMMIT),
        ("0.0.0", None, None, "main"),
    ),
)
def test_settings_names_the_running_build_and_its_own_source(
    monkeypatch: pytest.MonkeyPatch,
    version: str,
    commit: str | None,
    shown: str | None,
    ref: str,
) -> None:
    monkeypatch.setattr(_version, "__version__", version)
    monkeypatch.setattr(app, "source_commit", lambda: commit)

    assert app._running_build().model_dump() == {
        "version": shown,
        "commit": commit,
        "source_url": f"{_REPOSITORY}/tree/{ref}",
        "licence_url": f"{_REPOSITORY}/blob/{ref}/LICENSE",
    }


@pytest.mark.parametrize(
    ("written", "read"),
    (
        (f"{_COMMIT}\n", _COMMIT),
        ("", None),
        ("main\n", None),
        (f"{_COMMIT}\n{_COMMIT}\n", None),
        (None, None),
    ),
)
def test_a_build_reads_only_a_whole_commit(
    tmp_path: Path, written: str | None, read: str | None
) -> None:
    if written is not None:
        (tmp_path / "source-commit").write_text(written, encoding="ascii")
    assert _version.source_commit(str(tmp_path)) == read


def _written_by_the_image_build(context: Path, output: Path) -> str:
    """Run the `Dockerfile`'s own step over `context`."""
    step = re.search(
        r"^RUN --mount=type=bind,target=/context \\\n((?:.*\\\n)*.*)$",
        (_ROOT / "Dockerfile").read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    assert step is not None
    script = step[1].replace("\\\n", "")
    script = script.replace("/context", str(context)).replace(
        "/source-commit", str(output)
    )
    subprocess.run(("sh", "-c", script), check=True, timeout=10)
    return output.read_text(encoding="ascii")


@pytest.mark.parametrize(
    ("files", "written"),
    (
        ({"HEAD": f"{_COMMIT}\n"}, f"{_COMMIT}\n"),
        (
            {"HEAD": "ref: refs/heads/main\n", "refs/heads/main": f"{_COMMIT}\n"},
            f"{_COMMIT}\n",
        ),
        (
            {
                "HEAD": "ref: refs/heads/main\n",
                "packed-refs": "# pack-refs with: peeled\n"
                f"{'f' * 40} refs/heads/main-2\n{_COMMIT} refs/heads/main\n",
            },
            f"{_COMMIT}\n",
        ),
        ({"HEAD": "ref: refs/heads/unborn\n"}, ""),
        (None, ""),
    ),
    ids=("detached", "branch", "packed", "unborn", "no-git"),
)
def test_the_image_records_the_commit_it_was_built_from(
    tmp_path: Path, files: dict[str, str] | None, written: str
) -> None:
    context = tmp_path / "context"
    context.mkdir()
    for name, content in (files or {}).items():
        path = context / ".git" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="ascii")

    assert _written_by_the_image_build(context, tmp_path / "written") == written


def test_the_image_build_sees_only_the_names_of_commits() -> None:
    ignored = (_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert ".git" in ignored
    assert [line for line in ignored if line.startswith("!.git")] == [
        "!.git/HEAD",
        "!.git/packed-refs",
        "!.git/refs/heads",
    ]
