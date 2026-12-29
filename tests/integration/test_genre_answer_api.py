"""The genre answer routes over the real application and store (#1347 PR C).

Apply needs a session, its CSRF token, an allowed Origin, an idempotency key
and a bounded body; each refusal answers its one closed code; and the owner
event a press writes carries counts only, never a name, a genre or a
library.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.application.genre_answers import (
    GENRE_ANSWER_APPLICATION_SCHEMA,
)
from mechanical_librarian.application.genre_lists import REVIEW_GENRE_WORKS_SCHEMA
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from tests.support.genre_list_store import LIBRARY, name_token, prepare_again
from tests.support.genre_list_web import SENTINEL, _live
from tests.support.signed_in_app import ORIGIN, _Live

APPLY = "/api/v1/library/genres/apply"
HORROR = genre_id_for_starter("Horror")


def _map(revision: int = 0) -> dict[str, object]:
    return {
        "library": LIBRARY,
        "revision": revision,
        "change": "map_name",
        "name_token": name_token(SENTINEL),
        "genres": [HORROR],
        "replace": False,
    }


def _post(live: _Live, body: object, key: str):
    return live.client.post(
        "/api/v1/library/genres/changes",
        json=body,
        headers={**live.headers, "Idempotency-Key": key},
    )


def _answer(live: _Live, revision: int, key: str) -> None:
    """Map the name, then finish preparing the works the change restarted:
    until then they are not offered (S-7)."""
    assert _post(live, _map(revision), key).status_code == 200
    prepare_again(live.repository, ("item-0", "item-1"))


def _works(live: _Live) -> dict[str, Any]:
    _, _, _, works = live.call(
        "GET",
        f"/api/v1/library/genres/works?library={LIBRARY}&name={name_token(SENTINEL)}",
    )
    assert isinstance(works, dict)
    assert works["schema_version"] == REVIEW_GENRE_WORKS_SCHEMA
    return works


def _body(offer: dict[str, Any], **fields: object) -> dict[str, object]:
    return {
        "library": LIBRARY,
        "revision": offer["revision"],
        "name_token": name_token(SENTINEL),
        "group_digest": offer["group_digest"],
        "works": offer["works"],
        **fields,
    }


def _apply(live: _Live, body: object, key: str, **headers: str):
    return live.client.post(
        APPLY, json=body, headers={**live.headers, "Idempotency-Key": key, **headers}
    )


def test_apply_is_offered_only_once_the_name_has_an_answer(tmp_path: Path) -> None:
    with _live(tmp_path) as live:
        assert _works(live)["apply"] is None
        _answer(live, 0, "genre-change-key-0101")
        offer = _works(live)["apply"]
        assert (offer["revision"], offer["listing_total"]) == (1, 1)
        assert offer["latest"] is None
        assert [work["item_id"] for work in offer["works"]] == ["item-0"]


def test_a_press_without_write_permission_skips_and_counts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The library has no write permission: the press is recorded, the work
    is skipped and counted, a replay answers the same, and the event names
    counts only."""
    with _live(tmp_path) as live:
        _answer(live, 0, "genre-change-key-0102")
        offer = _works(live)["apply"]
        capsys.readouterr()
        pressed = _apply(live, _body(offer), "genre-apply-key-0102")
        assert pressed.status_code == 200, pressed.text
        answer = pressed.json()
        assert answer["schema_version"] == GENRE_ANSWER_APPLICATION_SCHEMA
        assert (answer["listed"], answer["chosen"], answer["replayed"]) == (
            1,
            0,
            False,
        )
        assert answer["skipped"]["no_permission"] == 1
        # The name reaches the owner's own answer only as Activity's search
        # for the press's row (S-8); the event below carries none.
        assert pressed.text.count(SENTINEL) == 1
        assert SENTINEL in answer["activity"]["q"]
        replayed = _apply(live, _body(offer), "genre-apply-key-0102")
        assert replayed.json()["replayed"] is True
        latest = _works(live)["apply"]
        assert latest["latest"]["application_id"] == answer["application_id"]
        retried = live.client.post(
            f"/api/v1/library/genres/applications/{answer['application_id']}/retry",
            headers=live.headers,
        )
        assert retried.status_code == 200, retried.text
    events = [
        json.loads(line)
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("{")
    ]
    pressed_events = [
        event for event in events if event.get("event") == "genre_answer_apply"
    ]
    assert [(event["action"], event["outcome"]) for event in pressed_events] == [
        ("apply", "recorded"),
        ("apply", "replayed"),
        ("retry", "recorded"),
    ]
    assert all(
        set(event) == {"event", "action", "outcome", "listed", "chosen", "skipped"}
        for event in pressed_events
    )
    text = json.dumps(pressed_events).lower()
    for secret in (SENTINEL.lower(), LIBRARY, "horror", HORROR.lower()):
        assert secret not in text


def test_a_press_is_refused_in_order_with_one_code(tmp_path: Path) -> None:
    with _live(tmp_path) as live:
        # The list moved but the name still has no answer.
        _post(
            live,
            {"library": LIBRARY, "revision": 0, "change": "add_genre", "name": "Zzqx"},
            "genre-change-key-0200",
        )
        offer: dict[str, Any] = {
            "revision": 1,
            "group_digest": "0" * 64,
            "works": [
                {"connection": "primary", "item_id": "item-0", "review_case_id": None}
            ],
        }
        unanswered = _apply(live, _body(offer), "genre-apply-key-0201")
        assert (unanswered.status_code, unanswered.json()["error"]["code"]) == (
            422,
            "not_applicable",
        )
        _answer(live, 1, "genre-change-key-0201")
        offer = _works(live)["apply"]
        for body, key, status, code in (
            (
                _body(offer, revision=1),
                "genre-apply-key-0202",
                409,
                "genre_list_changed",
            ),
            (
                _body(offer, group_digest="f" * 64),
                "genre-apply-key-0203",
                409,
                "genre_group_changed",
            ),
            (
                _body(offer, works=offer["works"] * 2),
                "genre-apply-key-0204",
                422,
                "invalid",
            ),
            (_body(offer, works=[]), "genre-apply-key-0205", 422, "invalid"),
            (
                _body(
                    offer,
                    works=[
                        {
                            "connection": "primary",
                            "item_id": f"i-{n}",
                            "review_case_id": None,
                        }
                        for n in range(201)
                    ],
                ),
                "genre-apply-key-0206",
                422,
                "invalid",
            ),
            (_body(offer, extra=1), "genre-apply-key-0207", 422, "invalid"),
            (
                _body(offer, library="unconfigured"),
                "genre-apply-key-0208",
                404,
                "library_unknown",
            ),
        ):
            response = _apply(live, body, key)
            assert (response.status_code, response.json()["error"]["code"]) == (
                status,
                code,
            ), (key, response.text)
            assert SENTINEL not in response.text
        assert _apply(live, _body(offer), "genre-apply-key-0209").status_code == 200
        conflict = _apply(live, _body(offer, revision=1), "genre-apply-key-0209")
        assert (conflict.status_code, conflict.json()["error"]["code"]) == (
            409,
            "idempotency_conflict",
        )
        unknown = live.client.post(
            "/api/v1/library/genres/applications/" + "a" * 64 + "/retry",
            headers=live.headers,
        )
        assert (unknown.status_code, unknown.json()["error"]["code"]) == (
            404,
            "not_found",
        )
        malformed = live.client.post(
            "/api/v1/library/genres/applications/nothex/retry", headers=live.headers
        )
        assert malformed.status_code == 404


def test_a_press_needs_a_session_a_token_an_origin_and_a_bounded_body(
    tmp_path: Path,
) -> None:
    with _live(tmp_path) as live:
        _answer(live, 0, "genre-change-key-0301")
        offer = _works(live)["apply"]
        refused = _apply(
            live, _body(offer), "genre-apply-key-0301", **{"X-CSRF-Token": "x" * 43}
        )
        assert (refused.status_code, refused.json()["error"]["code"]) == (
            403,
            "csrf",
        )
        foreign = _apply(
            live, _body(offer), "genre-apply-key-0302", Origin="https://evil.test"
        )
        assert foreign.status_code == 403
        # One byte over the route's limit is refused before it is read.
        filler = "x" * (524_288 - len(json.dumps(_body(offer, pad=""))) + 1)
        large = live.client.post(
            APPLY,
            content=json.dumps(_body(offer, pad=filler)),
            headers={
                **live.headers,
                "Idempotency-Key": "genre-apply-key-0303",
                "Content-Type": "application/json",
            },
        )
        assert large.status_code == 413
        missing_key = live.client.post(APPLY, json=_body(offer), headers=live.headers)
        assert missing_key.status_code == 422
        live.client.cookies.clear()
        signed_out = live.client.post(
            APPLY,
            json=_body(offer),
            headers={"Origin": ORIGIN, "Idempotency-Key": "genre-apply-key-0304"},
        )
        assert signed_out.status_code == 401
        assert (
            live.repository._connection.execute(
                "SELECT count(*) FROM genre_answer_applications"
            ).fetchone()[0]
            == 0
        )


def test_the_press_status_leads_to_its_own_activity_row(tmp_path: Path) -> None:
    """S-8: the status carries the Activity search and days that show the
    press's own row; Activity's route, given them, lists that row and no
    work's decision row."""
    with _live(tmp_path, activity=True) as live:
        _answer(live, 0, "genre-change-key-0401")
        offer = _works(live)["apply"]
        pressed = _apply(live, _body(offer), "genre-apply-key-0401")
        assert pressed.status_code == 200, pressed.text
        answer = pressed.json()
        assert answer["activity"] == {
            "q": f"Chose Horror for {SENTINEL} on 0 works",
            "range_days": 30,
        }
        assert _works(live)["apply"]["latest"]["activity"] == answer["activity"]
        found = live.client.get(
            "/api/v1/activity",
            params={
                "q": answer["activity"]["q"],
                "range_days": answer["activity"]["range_days"],
            },
            headers=live.headers,
        )
        assert found.status_code == 200, found.text
        (row,) = found.json()["events"]
        assert row["event_id"] == answer["application_id"]
        assert row["change"] == answer["activity"]["q"]
