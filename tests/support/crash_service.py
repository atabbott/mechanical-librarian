"""The real container service and its owner, for the crash consistency test.

The service is `container.main`, the image's own entry point, in a child
process over the README demo's library and providers. The only other changes
are the data directory, the port, and a short wait between provider requests.
`Service` starts and kills it, optionally under the change recorder.

`Owner` does what an owner does in the browser, over HTTP. Each step looks
first and acts only when there is something left to do, so the same steps
finish a run that a crash cut short. A step the service once acknowledged must
never need doing again: finding one that does raises `Broken`.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch

import httpx

from mechanical_librarian.bootstrap import composition, container
from tests.support.readme_demo import (
    AUDIOBOOKSHELF_KEY,
    CONTACT_EMAIL,
    GOOGLE_BOOKS_KEY,
    LIBRARY_ID,
    OWNER_PASSWORD,
    ROOT,
    FakeAudiobookshelf,
    demo_service,
)

_PACERS = ("GoogleBooksPacer", "OpenLibraryPacer")


class Broken(AssertionError):
    """The service did not keep a promise after a crash."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


# ------------------------------------------------------------------ library


@dataclass(frozen=True, slots=True)
class LibraryWrite:
    """One change Audiobookshelf accepted from the service."""

    time: int
    item_id: str
    field: str
    value: str


class RecordingAudiobookshelf(FakeAudiobookshelf):
    """The demo library, remembering each accepted write and when it landed."""

    def __init__(self, media_root: Path, port: int = 0) -> None:
        super().__init__(media_root, port)
        self.landed: list[LibraryWrite] = []

    def update_media(self, item_id: str, body: dict[str, object]) -> bytes | None:
        answer = super().update_media(item_id, body)
        moment = time.monotonic_ns()
        metadata = body.get("metadata", {})
        assert type(metadata) is dict
        fields = {**metadata, **({"tags": body["tags"]} if "tags" in body else {})}
        for name, value in fields.items():
            text = json.dumps(value, sort_keys=True)
            self.landed.append(LibraryWrite(moment, item_id, name, text))
        return answer

    def upload_cover(self, item_id: str, content: bytes) -> bytes | None:
        answer = super().upload_cover(item_id, content)
        digest = hashlib.sha256(self.covers[item_id]).hexdigest()
        moment = time.monotonic_ns()
        self.landed.append(LibraryWrite(moment, item_id, "cover", digest))
        return answer

    def rename(self, item_id: str, title: str) -> None:
        """The owner gives a book another title in Audiobookshelf itself."""

        self.edit_on_next_read(item_id, title)
        self.read_item(item_id)


# ------------------------------------------------------------------ frontend


def write_shell(root: Path) -> str:
    """Write the smallest frontend build the service accepts; return its name.

    The service checks each change the owner makes against the build that sent
    it, so it needs one. No test here reads a page.
    """

    payload = b"<!doctype html><html><body></body></html>"
    asset = {
        "kind": "shell",
        "path": "index.html",
        "sha256": hashlib.sha256(payload).hexdigest(),
        "size": len(payload),
    }
    schema = "review-react-assets-v1"
    named = {"schema": schema, "entry": "index.html", "assets": [asset]}
    identity = hashlib.sha256(
        json.dumps(named, separators=(",", ":")).encode()
    ).hexdigest()
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_bytes(payload)
    manifest = {
        "schema": schema,
        "build_identity": identity,
        "entry": "index.html",
        "assets": [asset],
    }
    (root / "review-assets-v1.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return identity


# ------------------------------------------------------------------- service


@dataclass(slots=True)
class Service:
    """The container's process over one data directory."""

    root: Path
    port: int
    log: Path
    recorder: Path | None = None
    trace: Path | None = None
    child: subprocess.Popen[bytes] | None = None

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def data(self) -> Path:
        return self.root / "data"

    def start(self) -> None:
        environment = dict(os.environ)
        if self.recorder is not None and self.trace is not None:
            environment["LD_PRELOAD"] = str(self.recorder)
            environment["CRASH_RECORDER_ROOT"] = str(self.data)
            environment["CRASH_RECORDER_TRACE"] = str(self.trace)
        command = [sys.executable, "-m", "tests.support.crash_service"]
        command += ["--root", str(self.root), "--port", str(self.port)]
        with self.log.open("ab") as output:
            self.child = subprocess.Popen(
                command,
                cwd=ROOT,
                env=environment,
                stdin=subprocess.PIPE,
                stdout=output,
                stderr=output,
                start_new_session=True,
            )

    def wait_ready(self, seconds: float = 60) -> None:
        """Wait until it serves; `Broken` when it stops or asks for help."""

        deadline = time.monotonic() + seconds
        answer = "nothing"
        with httpx.Client(trust_env=False, timeout=5) as client:
            while time.monotonic() < deadline:
                assert self.child is not None
                if self.child.poll() is not None:
                    raise Broken("start_refused", self.tail())
                try:
                    response = client.get(self.origin + "/health/ready")
                    answer = response.text.strip()
                    if response.status_code == 200:
                        return
                    if answer == "upgrade_waiting":
                        raise Broken("start_waiting", self._waiting_page(client))
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
        raise Broken("start_not_ready", f"{answer}\n{self.tail()}")

    def _waiting_page(self, client: httpx.Client) -> str:
        page = client.get(self.origin + "/", headers={"origin": self.origin})
        return " ".join(page.text.split("<main", 1)[-1].split())[:600]

    def tail(self) -> str:
        return "\n".join(self.log.read_text(errors="replace").splitlines()[-60:])

    def stop(self) -> int:
        """Stop it the way a container stops; returns the exit status."""

        assert self.child is not None
        if self.child.poll() is None:
            self.child.send_signal(signal.SIGTERM)
        try:
            return self.child.wait(timeout=60)
        finally:
            self.kill()

    def kill(self) -> None:
        if self.child is None:
            return
        try:
            os.killpg(self.child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.child.wait()
        if self.child.stdin is not None:
            self.child.stdin.close()
        self.child = None


def serve(root: Path, port: int) -> None:
    """Run the container's entry point over `root` (the child process)."""

    data = root / "data"
    places = {
        "DATA": data,
        "CONFIG": data / "config.json",
        "DATABASE": data / "application.sqlite3",
        "CATALOGUE": data / "catalogue.sqlite3",
        "ARTIFACTS": data / "artifacts",
        "HOST": "127.0.0.1",
        "PORT": port,
        "STOP_GRACE_SECONDS": 5,
    }
    with ExitStack() as stack:
        stack.enter_context(demo_service(root, port, root / "shell"))
        for name, value in places.items():
            stack.enter_context(patch.object(container, name, value))
        for name in _PACERS:
            pacer = functools.partial(getattr(composition, name), 0.01)
            stack.enter_context(patch.object(composition, name, pacer))
        container.main([])


# --------------------------------------------------------------------- owner

TITLES = {
    # item: what the owner answers its title question with
    "li_pride": "accept",
    "li_moby": "owner_entered",
    "li_alice": "keep_current",
    "li_frankenstein": "accept",
}
OWNER_TITLE = "Moby-Dick, or The Whale"
NEW_PASSWORD = OWNER_PASSWORD + " again"
POLLING_SECONDS = 1800


@dataclass(slots=True)
class Owner:
    """The owner's side of a run, resumable after any crash."""

    service: Service
    audiobookshelf: RecordingAudiobookshelf
    build: str
    asked: dict[str, int] = field(default_factory=dict)
    acknowledged: dict[str, int] = field(default_factory=dict)
    client: httpx.Client = field(init=False)
    signed_in: bool = False

    def __post_init__(self) -> None:
        self.client = httpx.Client(
            base_url=self.service.origin,
            headers={
                "origin": self.service.origin,
                "x-ml-build-identity": self.build,
            },
            timeout=60,
            trust_env=False,
        )

    def _done(self, step: str) -> None:
        self.acknowledged.setdefault(step, time.monotonic_ns())

    def _doing(self, step: str) -> None:
        """Called before a step that is not done yet."""

        if step in self.acknowledged:
            raise Broken("acknowledged_step_lost", step)
        self.asked.setdefault(step, time.monotonic_ns())

    def _get(self, path: str) -> dict[str, object]:
        response = self.client.get(path)
        if response.status_code != 200:
            raise Broken(
                "read_refused", f"{path} {response.status_code} {response.text}"
            )
        value = response.json()
        assert type(value) is dict
        return value

    # -------------------------------------------------------------- setup

    def set_up(self) -> None:
        """Finish the setup pages, from wherever they stand."""

        claim = self.client.get("/api/setup/claim")
        if claim.status_code != 200:
            return  # set up already: these pages are gone
        password: dict[str, object] = {"password": OWNER_PASSWORD}
        headers = {}
        if not claim.json()["claimed"]:
            self._doing("password")
            token = self.service.data / "private" / "setup-claim-token"
            if not token.is_file():
                raise Broken("claim_token_missing")
            password |= {
                "confirmation": OWNER_PASSWORD,
                "expected_revision": claim.json()["revision"],
                "claim_token": token.read_text().strip(),
            }
            headers = {"x-setup-nonce": claim.json()["nonce"]}
        answer = self.client.post("/api/setup/session", headers=headers, json=password)
        if answer.status_code != 200:
            raise Broken("setup_sign_in_refused", answer.text)
        self._done("password")
        provider = {"enabled": True, "contact_email": None, "key": None}
        bodies: dict[str, tuple[str, dict[str, object]]] = {
            "connect": (
                "/api/setup/connect",
                {
                    "name": "primary",
                    "endpoint": self.audiobookshelf.endpoint,
                    "key": AUDIOBOOKSHELF_KEY,
                },
            ),
            "libraries": (
                "/api/setup/libraries",
                {
                    "libraries": [
                        {
                            "name": "books",
                            "library_id": LIBRARY_ID,
                            "media_kind": "book",
                        }
                    ]
                },
            ),
            "providers": (
                "/api/setup/providers",
                {
                    "providers": [
                        {
                            **provider,
                            "name": "open",
                            "adapter": "open_library",
                            "cover_enabled": True,
                            "contact_email": CONTACT_EMAIL,
                        },
                        {
                            **provider,
                            "name": "google",
                            "adapter": "google_books",
                            "cover_enabled": False,
                            "key": GOOGLE_BOOKS_KEY,
                        },
                    ]
                },
            ),
            "reviewer": ("/api/setup/reviewer", {"outcome": "skipped"}),
        }
        for step, (path, body) in bodies.items():
            state = self._get("/api/setup/state")
            done = state["completed_steps"]
            assert type(done) is list
            if step not in done:
                self._doing(step)
                self._setup_post(path, body, state)
            self._done(step)
        self._doing("kick_off")
        self._setup_post("/api/setup/kick-off", {}, self._get("/api/setup/state"))
        self._done("kick_off")

    def _setup_post(
        self, path: str, body: dict[str, object], state: dict[str, object]
    ) -> None:
        answer = self.client.post(
            path,
            headers={"x-csrf-token": str(state["csrf_token"])},
            json={"expected_revision": state["revision"], **body},
        )
        if answer.status_code not in (200, 202):
            raise Broken("setup_step_refused", f"{path} {answer.text}")

    # ------------------------------------------------------------- review

    def sign_in(self) -> None:
        if self.signed_in:
            return
        password = OWNER_PASSWORD
        if "new_password" in self.acknowledged:
            password = NEW_PASSWORD
        path = "/api/v1/session/login"
        answer = self.client.post(path, json={"password": password})
        if answer.status_code == 401 and "new_password" in self.asked:
            # Asked for and never answered: either password may be the one.
            answer = self.client.post(path, json={"password": NEW_PASSWORD})
        if answer.status_code != 200:
            raise Broken("sign_in_refused", f"{answer.status_code} {answer.text}")
        self.client.headers["x-csrf-token"] = answer.json()["csrf_token"]
        self.signed_in = True

    def _until(self, what: str, ready: Callable[[], bool], seconds: float = 60) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if ready():
                return
            time.sleep(0.1)
        raise Broken("stuck", what)

    def _all_prepared(self) -> bool:
        """Whether every book of the library is prepared and nothing waits."""

        libraries = self._get("/api/v1/review-preparation")["libraries"]
        assert type(libraries) is list
        books = len(self.audiobookshelf.items)
        return bool(libraries) and all(
            row["state"] == "completed"
            and row["ready"] == books
            and not row["rescan_requested"]
            for row in libraries
        )

    def wait_prepared(self) -> None:
        self.sign_in()
        self._until("preparation", self._all_prepared)

    def _attention(self) -> list[dict[str, object]]:
        items = self._get("/api/v1/attention")["items"]
        assert type(items) is list
        return items

    def answer_titles(self) -> None:
        self.sign_in()
        waiting = {str(row["item"]): row for row in self._attention()}
        written = {
            write.item_id
            for write in self.audiobookshelf.landed
            if write.field == "title"
        }
        for item, outcome in TITLES.items():
            step = f"title:{item}"
            if item in waiting:
                self._doing(step)
                if item in written:
                    outcome = "keep_current"  # it is the title they chose
                self._answer(str(waiting[item]["review_case_id"]), "title", outcome)
            self._done(step)

    def answer_cover(self) -> None:
        self.sign_in()
        items = self._get("/api/v1/covers")["items"]
        assert type(items) is list
        for item in items:
            self._doing("cover")
            self._answer(str(item["review_case_id"]), "cover", "accept")
        self._done("cover")

    def _answer(self, case_id: str, destination: str, outcome: str) -> None:
        case = self._get(f"/api/v1/review-cases/{case_id}")
        fields = case["fields"]
        assert type(fields) is list
        (found,) = [row for row in fields if row["destination"] == destination]
        payload = decision_payload(found, outcome)
        answer = self.client.post(
            f"/api/v1/review-cases/{case_id}/decisions",
            headers={"idempotency-key": f"{case_id[-60:]}-{destination}-{outcome}"},
            json=payload,
        )
        if answer.status_code != 200:
            raise Broken("answer_refused", f"{destination} {outcome} {answer.text}")

    def give_permission(self) -> None:
        self.sign_in()
        state = self._get("/api/v1/activity/consent-state")
        capabilities = state["capabilities"]
        assert type(capabilities) is list
        (capability,) = capabilities
        allowed = [
            row["destination"]
            for row in capability["destinations"]
            if row["state"] == "allowed"
        ]
        granted = {
            row["destination"]
            for row in capability["destinations"]
            if row.get("consented") or row.get("granted")
        }
        if not set(allowed) <= granted:
            self._doing("permission")
            grant = {"library": capability["library"], "destinations": allowed}
            answer = self.client.post(
                "/api/v1/activity/consent", json={"grants": [grant]}
            )
            if answer.status_code not in (200, 201, 204):
                raise Broken("permission_refused", answer.text)
        self._done("permission")

    def wait_written(self) -> None:
        self.sign_in()

        def written() -> bool:
            state = self._get("/api/v1/activity")
            waiting, prepared = state["waiting"], state["prepared"]
            assert type(waiting) is dict
            assert type(prepared) is dict
            return not any(waiting.values()) and not prepared["total"]

        self._until("writes", written)
        self._done("written")

    def activity(self) -> list[dict[str, object]]:
        """Every row Activity shows, once each.

        A row that arrives between two pages moves the last one onto the next.
        """

        rows: dict[str, dict[str, object]] = {}
        page = 1
        while True:
            state = self._get(f"/api/v1/activity?page={page}&page_size=100")
            events, ledger = state["events"], state["ledger"]
            assert type(events) is list
            assert type(ledger) is dict
            rows.update({row["event_id"]: row for row in events})
            if page >= ledger["page_count"]:
                return list(rows.values())
            page += 1

    def _post(self, path: str, body: dict[str, object] | None = None) -> None:
        answer = self.client.post(path, json=body)
        if answer.status_code not in (200, 202, 204):
            raise Broken(
                "request_refused", f"{path} {answer.status_code} {answer.text}"
            )

    def pause_writes(self) -> None:
        self.sign_in()
        if "resumed" not in self.asked:
            if self._get("/api/v1/activity")["paused"] is not True:
                self._doing("paused")
                self._post("/api/v1/field-effects/pause")
            self._done("paused")

    def resume_writes(self) -> None:
        if self._get("/api/v1/activity")["paused"] is not False:
            self._doing("resumed")
            self._post("/api/v1/field-effects/resume")
        self._done("resumed")

    def change_settings(self) -> None:
        name = "library_polling_interval_seconds"

        def changed() -> bool:
            document = self._get("/api/v1/settings")["document"]
            assert type(document) is dict
            if document["server"][name] == POLLING_SECONDS:
                return True
            self._doing("settings")
            document["server"][name] = POLLING_SECONDS
            revision = document["revision"]
            document["revision"] = revision + 1
            body = {
                "expected_revision": revision,
                "document": document,
                "secrets": [],
            }
            answer = self.client.patch("/api/v1/settings", json=body)
            if answer.status_code not in (200, 503):
                raise Broken("settings_refused", answer.text)
            # A busy database answers 503, and the page offers Save again.
            return answer.status_code == 200

        self._until("settings", changed)
        self._done("settings")

    def change_password(self) -> None:
        path = "/api/v1/session/login"
        if self.client.post(path, json={"password": NEW_PASSWORD}).status_code != 200:
            self._doing("new_password")
            self._post(
                "/api/v1/session/password",
                {
                    "current_password": OWNER_PASSWORD,
                    "new_password": NEW_PASSWORD,
                    "confirmation": NEW_PASSWORD,
                },
            )
        self._done("new_password")
        self.signed_in = False
        self.sign_in()

    def scan(self) -> None:
        """Scan now, until every book in the library is prepared as it stands."""

        if "scanned" not in self.acknowledged:
            self._post("/api/v1/review-preparation/primary/books/scan")
            self._until("scan", self._all_prepared)
        self._done("scanned")

    def answer_again(self) -> None:
        """Keep the title the owner gave a book in Audiobookshelf."""

        for row in self._attention():
            self._doing("answered_again")
            case_id = str(row["review_case_id"])
            self._answer(case_id, str(row["destination"]), "keep_current")
        self._done("answered_again")

    def delete_restore_point(self) -> None:
        self.sign_in()
        revision = self._get("/api/v1/restore-point")["revision"]
        if revision is not None:
            self._doing("restore_point_deleted")
            answer = self.client.request(
                "DELETE", "/api/v1/restore-point", json={"expected_revision": revision}
            )
            if answer.status_code != 204:
                raise Broken("restore_point_refused", answer.text)
        self._done("restore_point_deleted")

    # ------------------------------------------------------------- whole runs

    def first_run(self) -> None:
        """Set up, prepare, answer every question, and let it write."""

        self.set_up()
        self.wait_prepared()
        self.answer_titles()
        self.answer_cover()
        self.give_permission()
        self.wait_written()

    def later_changes(self) -> None:
        """Change what a settled install holds, then pick up a changed library."""

        self.pause_writes()
        self.change_settings()
        self.change_password()
        self.scan()
        self.answer_again()
        self.resume_writes()
        self.wait_written()

    def after_upgrade(self) -> None:
        """Finish the run an upgrade met half way, then drop its restore point."""

        self.first_run()
        self.delete_restore_point()


def decision_payload(field: dict[str, object], outcome: str) -> dict[str, object]:
    """One decision as the browser sends it for a field it showed."""

    payload: dict[str, object] = {
        "destination": field["destination"],
        "outcome": outcome,
        "proposal_id": field["proposal_id"],
        "target_fingerprint": field["target_fingerprint"],
        "offered_alternatives_digest": field["offer_digest"],
    }
    if outcome == "owner_entered":
        payload["selected_value"] = {"kind": "text", "value": OWNER_TITLE}
    elif outcome == "accept":
        proposed = field["proposed_values"]
        assert type(proposed) is list
        payload["selected_value"] = proposed[0]
    if field["destination"] == "cover":
        consideration = field["cover_consideration"]
        assert type(consideration) is dict
        (candidate,) = [
            row
            for row in consideration["candidates"]
            if row["artifact_id"] == payload["selected_value"]["value"]
        ]
        payload["consideration_id"] = consideration["consideration_id"]
        payload["cover_confirmation"] = {
            "expected_selection_id": field["current_cover_selection_id"],
            "confirm_unverified_match": candidate["match_state"]
            == "match_not_confirmed",
        }
    return payload


def main(arguments: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.support.crash_service")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    values = parser.parse_args(None if arguments is None else list(arguments))
    serve(values.root, values.port)


if __name__ == "__main__":
    main()
