"""One product process of a soak: the container's own entry point under the clock.

Run as `python -m scripts.soak.server <run folder>`, by `scripts.soak`, which
starts it again after each restart. The clock and the fakes are put in place
before the product is imported. A thread then plays the owner and the calendar:
it consents to writes, moves the clock while the server is idle, changes the
library, stops the server on schedule and samples it at the end of each day.
"""

from __future__ import annotations

import functools
import json
import os
import re
import resource
import signal
import sqlite3
import sys
import threading
import traceback
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from scripts.soak import clock

RUN = Path(sys.argv[1])
PLAN = json.loads((RUN / "plan.json").read_text())
STATE = json.loads((RUN / "state.json").read_text())
if __name__ == "__main__":
    clock.install(STATE["now"])

import httpx  # noqa: E402
from scripts.soak.plan import FAULTS, Event, month  # noqa: E402
from scripts.soak.sources import DAY, Sources  # noqa: E402

from mechanical_librarian.adapters import (  # noqa: E402
    cover_evidence_observer,
    owner_previews,
)
from mechanical_librarian.adapters.evidence_extractors import (  # noqa: E402
    process as extractor_process,
)
from mechanical_librarian.adapters.persistence import (  # noqa: E402
    regeneration,
    schema,
)
from mechanical_librarian.bootstrap import composition, container  # noqa: E402
from mechanical_librarian.interfaces.web import app as web_app  # noqa: E402
from mechanical_librarian.interfaces.web import setup as web_setup  # noqa: E402
from mechanical_librarian.interfaces.web.react_assets import (  # noqa: E402
    ReactAssetLoader,
)

DATA = RUN / "data"
ASSETS = Path(os.environ["ML_REACT_ASSET_DIR"])
ORIGIN = f"http://127.0.0.1:{PLAN['port']}"
SHELF = f"http://127.0.0.1:{PLAN['port'] + 1}/__soak"
_CLIENTS = (
    "audible_catalog_client",
    "audiosilo_client",
    "audnexus_client",
    "google_books_client",
    "hardcover_client",
    "hardcover_client_token",
    "inventaire_client",
    "itunes_search_client",
    "open_library_client",
)
# Real seconds between two looks at a busy server.
_LOOK = 20


def put_fakes_in_place() -> Sources:
    sources = Sources(
        works=PLAN["works"] * 2,
        faults=list(FAULTS),
        start=PLAN["start"],
        hardcover_daily=PLAN["hardcover_daily"],
        google_daily=PLAN["google_daily"],
        used=[(s, d, c) for s, d, c in STATE["used"]],
    )
    replacements: list[tuple[Any, str, Any]] = [
        (
            composition,
            name,
            functools.partial(getattr(composition, name), transport=sources),
        )
        for name in _CLIENTS
    ]
    replacements += [
        (cover_evidence_observer, "fetch_remote_cover", sources.cover),
        (owner_previews, "fetch_remote_cover", sources.cover),
        (extractor_process, "time", clock.RealTime),
        # An upgrade is the same build with a later derived version.
        (schema, "DERIVED_VERSION", schema.DERIVED_VERSION + STATE["upgrades"]),
        (
            regeneration,
            "DERIVED_VERSION",
            regeneration.DERIVED_VERSION + STATE["upgrades"],
        ),
        (web_app, "ReactAssetLoader", lambda: ReactAssetLoader(ASSETS)),
        (web_setup, "ReactAssetLoader", lambda: ReactAssetLoader(ASSETS)),
        (container, "DATA", DATA),
        (container, "CONFIG", DATA / "config.json"),
        (container, "DATABASE", DATA / "application.sqlite3"),
        (container, "CATALOGUE", DATA / "catalogue.sqlite3"),
        (container, "ARTIFACTS", DATA / "artifacts"),
        (container, "HOST", "127.0.0.1"),
        (container, "PORT", PLAN["port"]),
    ]
    for owner, name, value in replacements:
        setattr(owner, name, value)
    return sources


def _databases() -> Iterator[Path]:
    yield from sorted(DATA.glob("*.sqlite3"))
    yield from sorted((DATA / "private").glob("*.sqlite"))


def sizes() -> dict[str, int]:
    """Bytes on disk by store; a hard link is not a second copy."""
    found: dict[str, int] = {}
    seen: set[int] = set()
    for folder, _, names in os.walk(DATA):
        for name in sorted(names, key=lambda name: name.startswith(".")):
            path = Path(folder, name)
            try:
                about = path.stat()
            except FileNotFoundError:
                continue
            if about.st_ino in seen:
                continue
            seen.add(about.st_ino)
            store = path.relative_to(DATA).as_posix()
            if store.startswith("artifacts/"):
                store = "artifacts"
                found["artifact files"] = found.get("artifact files", 0) + 1
            found[store] = found.get(store, 0) + about.st_blocks * 512
    return found


def rows() -> dict[str, int]:
    """The rows of every table of every store."""
    found = {}
    for path in _databases():
        database = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            tables = database.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
            for (table,) in tables:
                count = database.execute(f'SELECT count(*) FROM "{table}"').fetchone()
                found[f"{path.stem}.{table}"] = int(count[0])
        finally:
            database.close()
    return found


def process() -> dict[str, float]:
    status = Path("/proc/self/status").read_text()
    used = resource.getrusage(resource.RUSAGE_SELF)

    def field(name: str) -> int:
        found = re.search(rf"^{name}:\s+(\d+)", status, re.MULTILINE)
        return int(found.group(1)) if found else 0

    return {
        "resident_kib": field("VmRSS"),
        "threads": field("Threads"),
        "open_files": len(os.listdir("/proc/self/fd")),
        "processor_seconds": round(used.ru_utime + used.ru_stime, 1),
        "log_bytes": (RUN / "server.log").stat().st_size,
    }


class Controller:
    def __init__(self, sources: Sources) -> None:
        self._sources = sources
        self._events = month(PLAN["works"], PLAN["days"])
        self._done = set(STATE["done"])
        self._day = int(STATE["day"])
        self._retry: dict[int, float] = {}
        self._owner = ""
        self._saved = (0.0, 0.0)
        self._log = (RUN / "log.jsonl").open("a", buffering=1)
        self._client = httpx.Client(
            base_url=ORIGIN, headers={"Origin": ORIGIN}, timeout=900, trust_env=False
        )

    def run(self) -> None:
        clock.exempt()
        try:
            self._start()
            while self._day < PLAN["days"]:
                self._turn()
            self._write("finished")
            self._save(finished=True)
            os.kill(os.getpid(), signal.SIGTERM)
        except BaseException:
            self._write("harness-error", text=traceback.format_exc()[-3000:])
            os._exit(70)

    def _write(self, kind: str, **values: Any) -> None:
        at = round((clock.now() - PLAN["start"]) / DAY, 4)
        real = round(clock.real_time(), 1)
        self._log.write(json.dumps({"kind": kind, "at": at, "real": real} | values))
        self._log.write("\n")

    def _save(self, **changed: Any) -> None:
        """Keep the state, so a stopped machine loses seconds and never sets
        the clock back."""
        self._saved = (clock.now(), clock.real_monotonic())
        STATE.update(
            now=clock.now(),
            used=self._sources.used,
            day=self._day,
            done=sorted(self._done),
            running=not changed,
        )
        STATE.update(changed)
        part = RUN / "state.part"
        part.write_text(json.dumps(STATE))
        part.replace(RUN / "state.json")

    def _start(self) -> None:
        began = _BEGAN
        while True:
            try:
                if self._client.get("/health/ready").status_code == 200:
                    break
            except httpx.TransportError:
                pass
            clock.real_sleep(0.1)
        seconds = round(clock.real_monotonic() - began, 2)
        self._write("start", seconds=seconds, after=STATE["stopped"], **process())
        self._sign_in()

    def _sign_in(self) -> None:
        self._signed_in = clock.now()
        password = {"password": PLAN["password"]}
        self._client.headers.pop("x-csrf-token", None)
        answer = self._client.post("/api/v1/session/login", json=password)
        answer.raise_for_status()
        manifest = json.loads((ASSETS / "review-assets-v1.json").read_text())
        self._client.headers["x-ml-build-identity"] = manifest["build_identity"]
        page = self._client.get("/library")
        token = re.search(r'data-csrf-token="([A-Za-z0-9_-]+)"', page.text)
        if token is None:
            raise RuntimeError("the signed-in page carries no request token")
        self._client.headers["x-csrf-token"] = token.group(1)

    def _read(self, address: str) -> Any:
        if clock.now() - self._signed_in > 5 * DAY:
            self._sign_in()
        return self._client.get(address).raise_for_status().json()

    def _turn(self) -> None:
        """Do what is due, then move the clock while the server is idle."""
        at = (clock.now() - PLAN["start"]) / DAY
        for number, event in enumerate(self._events):
            due = self._retry.get(number, event.day)
            if number not in self._done and at >= due:
                self._done.add(number)
                self._act(number, event)
        if at >= self._day + 1:
            self._sample()
        busy_since = clock.real_monotonic()
        looked = busy_since
        settled = 0
        # Three looks in a row, so a thread between two waits counts as busy.
        while settled < 3:
            settled = settled + 1 if clock.idle() else 0
            clock.real_sleep(0.002)
            if clock.real_monotonic() - looked > _LOOK:
                looked = clock.real_monotonic()
                self._look()
                self._save()
        busy = clock.real_monotonic() - busy_since
        if busy > 1:
            self._write("busy", seconds=round(busy, 2))
            self._look()
        due_days = [
            self._retry.get(number, event.day)
            for number, event in enumerate(self._events)
            if number not in self._done
        ]
        now = (clock.now() - PLAN["start"]) / DAY
        next_day = min([self._day + 1.0, *due_days])
        clock.jump(max(0.01, min(PLAN["step"], (next_day - now) * DAY)))
        saved_at, saved_real = self._saved
        if clock.now() - saved_at > 600 or clock.real_monotonic() - saved_real > 5:
            self._save()

    def _look(self) -> None:
        """Note preparation's progress, and each change of the owner word."""
        libraries = self._read("/api/v1/review-preparation")["libraries"]
        shown = ("library", "state", "checked", "total", "blocked")
        states = [{name: row.get(name) for name in shown} for row in libraries]
        self._write("look", libraries=states, **process())
        owner = self._client.get("/health/owner").text.strip()
        if owner != self._owner:
            self._owner = owner
            self._write("owner", word=owner)

    def _act(self, number: int, event: Event) -> None:
        self._write("event", what=event.kind, change=event.change)
        if event.kind == "shelf":
            step = {**(event.change or {}), "at": clock.now()}
            httpx.post(SHELF, json=step, timeout=600, trust_env=False)
        elif event.kind == "consent":
            if not self._consent():
                self._done.discard(number)
                self._retry[number] = event.day + 0.05 + self._retry.get(number, 0)
        else:
            upgrades = STATE["upgrades"] + (event.kind == "upgrade")
            self._save(stopped=event.kind, upgrades=upgrades)
            kill = event.kind == "kill"
            os.kill(os.getpid(), signal.SIGKILL if kill else signal.SIGTERM)
            clock.real_sleep(3600)

    def _consent(self) -> bool:
        """Consent to every field the page offers; refused before a first scan."""
        ready = self._read("/api/v1/activity/permission-readiness")
        grants = [
            {
                "library": library["library"],
                "destinations": [
                    offer["destination"]
                    for offer in library["destinations"]
                    if offer["state"] == "allowed"
                ],
            }
            for library in ready["capabilities"]
        ]
        answer = self._client.post("/api/v1/activity/consent", json={"grants": grants})
        self._write("consent", status=answer.status_code)
        return answer.status_code == 200

    def _sample(self) -> None:
        operations = self._read("/api/v1/operations/status")
        shelf = httpx.get(SHELF, timeout=60, trust_env=False).json()
        self._write(
            "day",
            day=self._day,
            sizes=sizes(),
            rows=rows(),
            sources=self._sources.take_day(self._day),
            shelf=shelf,
            incidents=operations["incidents"],
            owner=self._client.get("/health/owner").text.strip(),
            **process(),
        )
        self._day += 1
        self._save()


_BEGAN = clock.real_monotonic()


def main() -> None:
    controller = Controller(put_fakes_in_place())
    threading.Thread(target=controller.run, name="soak", daemon=True).start()
    container.main([])


if __name__ == "__main__":
    main()
