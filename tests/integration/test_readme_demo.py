"""The README demo library prepares into the state the screenshots show.

Setup runs over HTTP the way the setup pages send it, against the real service
in a child process. The README screenshots are taken from this state, so the
questions, the cover to decide and the automatic changes are pinned here, and
nothing is written to the library before the owner gives write permission.
"""

from __future__ import annotations

from pathlib import Path

import httpx

from mechanical_librarian.domain.preparation_presentation import PreparationRunState
from tests.support.readme_demo import prepared_state, running_demo, set_up_demo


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
            set_up_demo(client, demo)
            assert prepared_state(client) == PreparationRunState.COMPLETED_CLEAN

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
