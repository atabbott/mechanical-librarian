"""The README demo library prepares into the state the screenshots show.

Setup runs over HTTP the way the setup pages send it, against the real service
in a child process. The README screenshots are taken from this state, so the
questions, the cover to decide and the automatic changes are pinned here, and
nothing is written to the library before the owner gives write permission.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path

import httpx

from mechanical_librarian.domain.preparation_presentation import PreparationRunState
from tests.support.readme_demo import (
    AUDIOBOOKSHELF_KEY,
    CONTACT_EMAIL,
    GOOGLE_BOOKS_KEY,
    LIBRARY_ID,
    OWNER_PASSWORD,
    RunningDemo,
    running_demo,
)


def _step(client: httpx.Client, path: str, body: Mapping[str, object]) -> None:
    """Send one setup step at the current revision."""

    state = client.get("/api/setup/state")
    assert state.status_code == 200, state.text
    client.headers["x-csrf-token"] = state.json()["csrf_token"]
    response = client.post(
        path, json={"expected_revision": state.json()["revision"], **body}
    )
    assert response.status_code in (200, 202), (path, response.text)


def _set_up(client: httpx.Client, demo: RunningDemo) -> None:
    claim = client.get("/api/setup/claim").json()
    login = client.post(
        "/api/setup/session",
        headers={"x-setup-nonce": claim["nonce"]},
        json={
            "password": OWNER_PASSWORD,
            "confirmation": OWNER_PASSWORD,
            "expected_revision": claim["revision"],
            "claim_token": demo.claim_token,
        },
    )
    assert login.status_code == 200, login.text
    connection = {
        "name": "primary",
        "endpoint": demo.audiobookshelf.endpoint,
        "key": AUDIOBOOKSHELF_KEY,
    }
    _step(client, "/api/setup/connect", connection)
    library = {"name": "books", "library_id": LIBRARY_ID, "media_kind": "book"}
    _step(client, "/api/setup/libraries", {"libraries": [library]})
    open_library = {
        "name": "open",
        "adapter": "open_library",
        "enabled": True,
        "cover_enabled": True,
        "contact_email": CONTACT_EMAIL,
        "key": None,
    }
    google_books = {
        "name": "google",
        "adapter": "google_books",
        "enabled": True,
        "cover_enabled": False,
        "contact_email": None,
        "key": GOOGLE_BOOKS_KEY,
    }
    _step(client, "/api/setup/providers", {"providers": [open_library, google_books]})
    _step(client, "/api/setup/reviewer", {"outcome": "skipped"})
    _step(client, "/api/setup/kick-off", {})


def _prepared(client: httpx.Client) -> str:
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        response = client.get("/api/v1/review-preparation")
        if response.status_code == 200:
            presentation = response.json()["presentation"] or {}
            state = presentation.get("state", "")
            if state.startswith("completed"):
                return str(state)
        time.sleep(1)
    raise AssertionError("preparation did not finish in 180 seconds")


def test_demo_library_prepares_into_what_the_readme_shows(tmp_path: Path) -> None:
    with running_demo(tmp_path) as demo:
        # The demo is on loopback, so no proxy from the environment applies.
        client = httpx.Client(
            base_url=demo.origin,
            headers={"origin": demo.origin},
            timeout=30,
            trust_env=False,
        )
        with client:
            _set_up(client, demo)
            assert _prepared(client) == PreparationRunState.COMPLETED_CLEAN

            attention = client.get("/api/v1/attention").json()["items"]
            assert {(item["item"], item["destination"]) for item in attention} == {
                ("li_pride", "title"),
                ("li_moby", "title"),
                ("li_alice", "title"),
                ("li_frankenstein", "title"),
            }
            assert not any(item["asked_again"] for item in attention)

            covers = client.get("/api/v1/covers").json()
            assert covers["counts"]["decide"] == 1
            assert [
                (
                    item["review_case_id"] != "",
                    item["title"],
                    item["suggestion"]["reason"],
                )
                for item in covers["items"]
            ] == [(True, "Frankenstein", "below_floor")]

            consent = client.get("/api/v1/activity/consent-state").json()
            (capability,) = consent["capabilities"]
            prepared = {
                value["destination"]: value["prepared"]
                for value in capability["destinations"]
                if value["prepared"]
            }
            assert prepared == {
                "authors": 1,
                "isbn": 6,
                "language": 6,
                "publishedDate": 2,
                "publisher": 6,
            }
            (library,) = consent["configured_libraries"]
            assert library["prepared"] == {
                "automatic": 21,
                "human": 0,
                "total": 21,
                "stale_manifest": 0,
            }
            assert consent["waiting"]["awaiting_permission"] == 21
        # Nothing is written before write permission is given.
        assert demo.audiobookshelf.writes == []
