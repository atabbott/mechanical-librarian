"""Run the product through simulated weeks in hours, and say what grew.

The real container entry point runs under a virtual clock against a fake
Audiobookshelf and fake metadata sources, over a library of generated EPUB and
MP4 files. Nothing leaves this computer. A run can be stopped and resumed.

    python -m scripts.soak run <folder> --works 200 --days 33
    python -m scripts.soak report <folder>

`ML_REACT_ASSET_DIR` names a built frontend, as the browser tier needs one.
Preparing the library takes about a second of real time a book, and a day after
that a few minutes at most. `docs/development/soak.md` says how to read the
report.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from scripts.soak.audiobookshelf import ACCESS_KEY, LIBRARIES

from mechanical_librarian.application.configuration import CONFIG_SCHEMA

_ROOT = Path(__file__).parents[2]
_START = 1_798_761_600  # 1 January 2027, 00:00 UTC
_PASSWORD = "soak password"
_EBOOK_SOURCES = ("open-library", "google-books", "hardcover", "inventaire")
_AUDIO_SOURCES = ("audible", "audnexus", "audiosilo", "itunes", "hardcover")


def _provider(name: str, adapter: str, cover: bool, **extra: Any) -> dict[str, Any]:
    kept = {"enabled": True, "cover_enabled": cover, "secret_file": None}
    return {"name": name, "adapter": adapter, **kept, **extra}


def _configuration(run: Path, port: int, poll: int, secrets: dict[str, str]) -> Any:
    def library(name: str, sources: tuple[str, ...]) -> dict[str, Any]:
        return {
            "name": name,
            "connection": "primary",
            "library_id": name,
            "mount": name,
            "provider_connections": list(sources),
            "languages": ["en"],
        }

    return {
        "schema_version": CONFIG_SCHEMA,
        "provider_recovery_generation": 1,
        "connections": [
            {
                "name": "primary",
                "adapter": "audiobookshelf",
                "endpoint": f"http://127.0.0.1:{port + 1}",
                "secret_file": secrets["shelf"],
            }
        ],
        "libraries": [
            library("books", _EBOOK_SOURCES),
            library("audiobooks", _AUDIO_SOURCES),
        ],
        "mounts": [
            {
                "name": name,
                "container_path": str(run / "media" / name),
                "service_path": f"/abs/{name}",
                "read_only": True,
            }
            for name in LIBRARIES
        ],
        "providers": [
            _provider(
                "open-library", "open_library", True, contact_email="soak@example.com"
            ),
            _provider(
                "google-books", "google_books", False, secret_file=secrets["source"]
            ),
            _provider("hardcover", "hardcover", True, secret_file=secrets["source"]),
            _provider("inventaire", "inventaire", True),
            _provider("audible", "audible_catalog", True, marketplaces=["us", "uk"]),
            _provider("audnexus", "audnexus", False),
            _provider("audiosilo", "audiosilo", False),
            _provider("itunes", "itunes_search", True),
        ],
        "review": {
            "canonical_origin": f"http://127.0.0.1:{port}",
            "owner_password_hash_file": secrets["owner"],
            "library_polling_interval_seconds": poll,
        },
    }


def prepare(run: Path, options: argparse.Namespace) -> None:
    """Write a new run's plan, state, secrets and configuration."""
    for folder in ("data/artifacts", "secrets", "media/books", "media/audiobooks"):
        (run / folder).mkdir(parents=True, mode=0o700)
    for folder in ("data", "data/artifacts", "secrets"):
        (run / folder).chmod(0o700)
    secrets = {}
    for name, value in (
        ("shelf", ACCESS_KEY),
        ("source", "soak-source-key"),
        ("owner", PasswordHasher().hash(_PASSWORD)),
    ):
        path = run / "secrets" / name
        path.write_text(value)
        path.chmod(0o600)
        secrets[name] = str(path)
    plan = {
        "works": options.works,
        "days": options.days,
        "step": options.step,
        "port": options.port,
        "start": _START,
        "password": _PASSWORD,
        "hardcover_daily": options.hardcover_daily,
        "google_daily": options.google_daily,
    }
    (run / "plan.json").write_text(json.dumps(plan))
    configuration = _configuration(run, options.port, options.poll, secrets)
    (run / "data/config.json").write_text(json.dumps(configuration))
    state = {"now": _START, "day": 0, "done": [], "used": [], "upgrades": 0}
    _keep(run, {**state, "stopped": "nothing", "running": False})


def _state(run: Path) -> dict[str, Any]:
    return dict(json.loads((run / "state.json").read_text()))


def _keep(run: Path, state: dict[str, Any]) -> None:
    (run / "state.json").write_text(json.dumps(state))


def drive(run: Path) -> int:
    """Start the server again after each stop until the last day is done."""
    plan = json.loads((run / "plan.json").read_text())
    # The loopback addresses must not go through a proxy the shell names.
    environment = {**os.environ, "NO_PROXY": "127.0.0.1"}
    command = [sys.executable, "-m"]
    port, works = str(plan["port"] + 1), str(plan["works"])
    shelf = subprocess.Popen(
        [*command, "scripts.soak.audiobookshelf", str(run), port, works],
        cwd=_ROOT,
        stdout=subprocess.PIPE,
    )
    assert shelf.stdout is not None
    shelf.stdout.readline()
    without_progress = 0
    try:
        while not (state := _state(run)).get("finished"):
            if state["running"]:
                # The run was cut off: its clock may have been a little ahead.
                state |= {"now": state["now"] + 1200, "running": False}
                _keep(run, state | {"stopped": "cut off"})
            with (run / "server.log").open("ab") as log:
                code = subprocess.run(
                    [*command, "scripts.soak.server", str(run)],
                    cwd=_ROOT,
                    env=environment,
                    stdout=log,
                    stderr=log,
                    check=False,
                ).returncode
            print(f"{time.strftime('%H:%M:%S')} server ended with {code}", flush=True)
            after = _state(run)
            moved = after["now"] > state["now"]
            without_progress = 0 if moved else without_progress + 1
            if without_progress == 3:
                print("stopped: three starts made no progress")
                return 1
            # What a restart takes.
            _keep(run, after | {"now": after["now"] + 30})
    finally:
        shelf.terminate()
        shelf.wait()
    return 0


def report(run: Path) -> None:
    """Compare the first and the last finished day, store by store."""
    entries = [
        json.loads(line) for line in (run / "log.jsonl").read_text().splitlines()
    ]
    days = [entry for entry in entries if entry["kind"] == "day"]
    if not days:
        print("no day is finished yet")
        return
    first, last = days[0], days[-1]
    print(f"{'':44}{'day ' + str(first['day']):>14}{'day ' + str(last['day']):>14}")
    for name in ("resident_kib", "threads", "open_files", "log_bytes"):
        print(f"{name:44}{first[name]:>14,}{last[name]:>14,}")
    for group in ("sizes", "rows"):
        print(f"\n{group}")
        for name in sorted(last[group], key=lambda name: -last[group][name]):
            before, after = first[group].get(name, 0), last[group][name]
            if group == "sizes" or after > before:
                print(f"  {name:42}{before:>14,}{after:>14,}")
    print("\nsource requests: most in a day, most in 60 seconds, refused, failed")
    totals: dict[str, list[int]] = {}
    for day in days:
        for row in day["sources"]:
            total = totals.setdefault(row["source"], [0, 0, 0, 0])
            total[0] = max(total[0], row["cost"])
            total[1] = max(total[1], row["most_in_a_minute"])
            total[2] += row.get("refused", 0)
            total[3] += row.get("failed", 0)
    for source, numbers in sorted(totals.items()):
        print(f"  {source:42}" + "".join(f"{number:>9,}" for number in numbers))
    print("\nstarts: seconds until ready")
    for entry in entries:
        if entry["kind"] == "start":
            print(f"  day {entry['at']:7.2f} {entry['seconds']:8.2f}  {entry['after']}")
    print("\nowner word")
    for entry in entries:
        if entry["kind"] == "owner":
            print(f"  day {entry['at']:7.2f} {entry['word']}")


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.soak")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "report"):
        command = commands.add_parser(name)
        command.add_argument("folder", type=Path)
    run = commands.choices["run"]
    run.add_argument("--works", type=int, default=200)
    run.add_argument("--days", type=int, default=33)
    run.add_argument("--port", type=int, default=18700, help="and the one after it")
    run.add_argument("--poll", type=int, default=900, help="seconds between scans")
    run.add_argument(
        "--step", type=float, default=100, help="longest idle jump of the clock"
    )
    run.add_argument("--hardcover-daily", type=int, default=5000)
    run.add_argument("--google-daily", type=int, default=1000)
    options = parser.parse_args()
    folder = options.folder.resolve()
    if options.command == "report":
        report(folder)
        return 0
    if not (folder / "plan.json").exists():
        prepare(folder, options)
    return drive(folder)


if __name__ == "__main__":
    sys.exit(main())
