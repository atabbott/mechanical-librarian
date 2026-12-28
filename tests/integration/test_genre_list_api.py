"""The genre list routes over the real application and store (#1347 contract 4).

Signed-out reads and writes are refused, a write needs its CSRF token, an
allowed Origin and a bounded body, every query is closed, and each refusal
answers its one closed code in the frozen precedence. A name travels only as
its token, which carries none of its text, and the owner event a change
writes names no name, genre or library.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from mechanical_librarian.application.genre_lists import (
    GENRE_LIST_CHANGE_SCHEMA,
    REVIEW_GENRE_LIST_SCHEMA,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.domain.genre_list import (
    genre_id_for_owner,
    genre_id_for_starter,
)
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from tests.support.genre_list_store import LIBRARY, genre_store, name_token
from tests.support.signed_in_app import ORIGIN, _Live, _signed_in

HORROR = genre_id_for_starter("Horror")
SENTINEL = "Sentinelshelf Quillwood"
CHANGES = "/api/v1/library/genres/changes"


def _settings() -> OwnerSettingsOperations:
    return OwnerSettingsOperations(
        FileOwnerSettingsRepository(
            OwnerSettingsDocument.model_validate(
                {
                    "schema_version": OWNER_SETTINGS_SCHEMA,
                    "revision": 1,
                    "connections": [
                        {
                            "name": "primary",
                            "endpoint": "https://library.example.invalid",
                        }
                    ],
                    "libraries": [
                        {
                            "name": LIBRARY,
                            "connection": "primary",
                            "library_id": "lib-1",
                            "media_kind": "ebook",
                        }
                    ],
                }
            )
        )
    )


@contextmanager
def _live(tmp_path: Path) -> Iterator[_Live]:
    repository, _ = genre_store(
        tmp_path / "store",
        (
            ((SENTINEL, "Fantasy"), (SENTINEL,)),
            ((SENTINEL,), None),
        ),
        cross_thread=True,
    )
    try:
        with _signed_in(tmp_path, repository, settings=_settings()) as live:
            yield live
    finally:
        repository.close()


def _post(live: _Live, body: object, key: str, **headers: str):
    return live.client.post(
        CHANGES,
        json=body,
        headers={**live.headers, "Idempotency-Key": key, **headers},
    )


def _map(revision: int = 0, **fields: object) -> dict[str, object]:
    return {
        "library": LIBRARY,
        "revision": revision,
        "change": "map_name",
        "name_token": name_token(SENTINEL),
        "genres": [HORROR],
        "replace": False,
        **fields,
    }


def test_the_reads_answer_the_library_list_by_token(tmp_path: Path) -> None:
    with _live(tmp_path) as live:
        _, _, _, summary = live.call("GET", "/api/v1/library/genres")
        assert isinstance(summary, dict)
        assert summary["schema_version"] == REVIEW_GENRE_LIST_SCHEMA
        assert summary["library"] == LIBRARY
        (unknown,) = summary["unknown"]["names"]
        assert unknown == {
            "token": name_token(SENTINEL),
            "name": SENTINEL,
            "held": 1,
            "offered": 1,
        }
        _, _, _, page = live.call(
            "GET", f"/api/v1/library/genres/unknown?library={LIBRARY}"
        )
        assert page["names"] == summary["unknown"]["names"]
        _, _, _, found = live.call(
            "GET", f"/api/v1/library/genres/search?library={LIBRARY}&q=sentinelshelf"
        )
        assert found["exact_token"] is None
        assert [row["name"] for row in found["names"]] == [SENTINEL]
        _, _, _, works = live.call(
            "GET",
            f"/api/v1/library/genres/works?library={LIBRARY}"
            f"&name={name_token(SENTINEL)}",
        )
        assert works["total"] == 1
        assert works["works"][0]["item_id"] == "item-0"
        # No token carries the name's text.
        for token in (unknown["token"],):
            assert SENTINEL.lower() not in token.lower()


@pytest.mark.parametrize(
    ("path", "status", "code"),
    [
        (f"/api/v1/library/genres?library={LIBRARY}&extra=1", 422, "invalid"),
        ("/api/v1/library/genres?library=unconfigured", 404, "library_unknown"),
        (f"/api/v1/library/genres/unknown?library={LIBRARY}&cursor=x", 422, "invalid"),
        (
            f"/api/v1/library/genres/search?library={LIBRARY}&q=" + "x" * 513,
            422,
            "invalid",
        ),
        (f"/api/v1/library/genres/search?library={LIBRARY}&q=%20", 422, "invalid"),
        (
            f"/api/v1/library/genres/works?library={LIBRARY}&name={SENTINEL}",
            422,
            "invalid",
        ),
    ],
)
def test_a_read_outside_its_bounds_answers_one_code(
    tmp_path: Path, path: str, status: int, code: str
) -> None:
    with _live(tmp_path) as live:
        response = live.client.get(path, headers=live.headers)
        assert response.status_code == status, response.text
        assert response.json()["error"]["code"] == code
        assert SENTINEL not in response.text


def test_a_change_is_kept_replayed_and_refused_in_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with _live(tmp_path) as live:
        capsys.readouterr()
        kept = _post(live, _map(), "genre-change-key-0001")
        assert kept.status_code == 200, kept.text
        assert kept.json() == {
            "schema_version": GENRE_LIST_CHANGE_SCHEMA,
            "library": LIBRARY,
            "revision": 1,
            "replayed": False,
            "restarted": 2,
        }
        replayed = _post(live, _map(), "genre-change-key-0001")
        assert replayed.json()["replayed"] is True
        refusals = [
            (
                _map(),
                "genre-change-key-0001",
                409,
                "idempotency_conflict",
                {"replace": True},
            ),
            (_map(), "genre-change-key-0002", 409, "genre_list_changed", {}),
            (_map(1), "genre-change-key-0003", 422, "name_has_meaning", {}),
            (
                _map(1, name_token=None, name="Horror"),
                "genre-change-key-0004",
                422,
                "genre_exists",
                {"replace": True},
            ),
            (_map(1, name_token="0" * 64), "genre-change-key-0005", 422, "invalid", {}),
            (
                _map(1, name_token=None, name="x" * 513),
                "genre-change-key-0006",
                422,
                "name_too_long",
                {},
            ),
            (
                _map(1, name_token=None, name="bad\u0000name"),
                "genre-change-key-0007",
                422,
                "name_unsafe",
                {},
            ),
            (
                _map(1, library="unconfigured"),
                "genre-change-key-0008",
                404,
                "library_unknown",
                {},
            ),
            (_map(1, genres=[]), "genre-change-key-0009", 422, "invalid", {}),
            (
                _map(1, name_token=None, name="..."),
                "genre-change-key-0010",
                422,
                "invalid",
                {},
            ),
        ]
        for body, key, status, code, extra in refusals:
            body = {
                name: value
                for name, value in {**body, **extra}.items()
                if value is not None
            }
            response = _post(live, body, key)
            assert (response.status_code, response.json()["error"]["code"]) == (
                status,
                code,
            ), (key, response.text)
            assert SENTINEL not in response.text
        _, _, _, summary = live.call("GET", "/api/v1/library/genres")
        assert summary["revision"] == 1
    events = [
        json.loads(line)
        for line in capsys.readouterr().err.splitlines()
        if line.startswith("{")
    ]
    changes = [event for event in events if event.get("event") == "genre_list_change"]
    assert [event["outcome"] for event in changes][:3] == [
        "recorded",
        "replayed",
        "idempotency_conflict",
    ]
    assert all(
        set(event) == {"event", "action", "outcome", "restarted"} for event in changes
    )
    text = json.dumps(events)
    for secret in (SENTINEL.lower(), LIBRARY, "horror"):
        assert secret not in text.lower()


def test_an_added_genre_is_found_by_its_id_in_the_refreshed_list(
    tmp_path: Path,
) -> None:
    """An added genre answers no name row of its own: the screen opens it by
    the id the refreshed list and a search give it, beside its name."""
    name = "Zzqx Cosy Crime"
    with _live(tmp_path) as live:
        answer = _post(
            live,
            {"library": LIBRARY, "revision": 0, "change": "add_genre", "name": name},
            "add-genre-key-0001",
        )
        assert answer.status_code == 200, answer.text
        assert answer.json()["revision"] == 1
        expected = genre_id_for_owner(LIBRARY, 1)
        _, _, _, summary = live.call("GET", "/api/v1/library/genres")
        added = [row for row in summary["genres"] if row["name"] == name]
        assert [row["id"] for row in added] == [expected]
        assert all(row["name"] != name for row in summary["names"])
        _, _, _, found = live.call(
            "GET",
            f"/api/v1/library/genres/search?library={LIBRARY}&q=zzqx%20cosy%20crime",
        )
        assert found["genres"] == [expected]
        assert found["exact_genre_id"] == expected
        assert found["exact_token"] is None


def test_the_longest_name_is_kept_escaped_or_not(tmp_path: Path) -> None:
    """512 code points outside the basic plane, each twelve bytes as JSON
    surrogate pairs, fit the request's bound as they do in UTF-8."""
    name = "\U00010400" * 512
    with _live(tmp_path) as live:
        for revision, escaped in enumerate((True, False)):
            body = json.dumps(
                {
                    "library": LIBRARY,
                    "revision": revision,
                    "change": "map_name",
                    "name": name,
                    "genres": [HORROR],
                    "replace": True,
                },
                ensure_ascii=escaped,
            )
            answer = live.client.post(
                CHANGES,
                content=body.encode(),
                headers={
                    **live.headers,
                    "Content-Type": "application/json",
                    "Idempotency-Key": f"long-name-key-000{revision}",
                },
            )
            assert answer.status_code == 200, answer.text


def test_a_change_the_store_cannot_keep_answers_as_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _live(tmp_path) as live:

        def fail(*_args: object, **_fields: object) -> None:
            raise MetadataReportError("genre list persistence failed")

        monkeypatch.setattr(live.repository, "record_genre_list_change", fail)
        answer = _post(live, _map(), "genre-change-key-0020")
        assert answer.status_code == 503, answer.text
        assert SENTINEL not in answer.text


def test_a_change_needs_a_session_a_token_an_origin_and_a_bounded_body(
    tmp_path: Path,
) -> None:
    with _live(tmp_path) as live:
        # A wrong token is refused as every write refuses it (a missing
        # header fails validation first, as on every route).
        refused = _post(
            live, _map(), "genre-change-key-0010", **{"X-CSRF-Token": "x" * 43}
        )
        assert (refused.status_code, refused.json()["error"]["code"]) == (
            403,
            "csrf",
        )
        foreign = _post(
            live, _map(), "genre-change-key-0011", Origin="https://evil.test"
        )
        assert foreign.status_code == 403
        large = _post(live, {**_map(), "name": "x" * 9_000}, "genre-change-key-0012")
        assert large.status_code == 413
        missing_key = live.client.post(CHANGES, json=_map(), headers=live.headers)
        assert missing_key.status_code == 422
        live.client.cookies.clear()
        for method, path in (
            ("GET", "/api/v1/library/genres"),
            ("POST", CHANGES),
        ):
            signed_out = live.client.request(
                method,
                path,
                json=_map() if method == "POST" else None,
                headers={"Origin": ORIGIN, "Idempotency-Key": "genre-change-key-0013"},
            )
            assert signed_out.status_code == 401, (method, signed_out.text)
        assert live.repository.read_genre_list(LIBRARY)[0] == 0


def _genres_answer(live: _Live, case_id: str, key: str):
    field = next(
        f
        for f in live.client.get(f"/api/v1/review-cases/{case_id}").json()["fields"]
        if f["destination"] == "genres"
    )
    return live.client.post(
        f"/api/v1/review-cases/{case_id}/decisions",
        json={
            "destination": "genres",
            "outcome": "accept",
            "proposal_id": field["proposal_id"],
            "target_fingerprint": field["target_fingerprint"],
            "offered_alternatives_digest": field["offer_digest"],
            "selected_value": field["proposed_values"][0],
        },
        headers={**live.headers, "Idempotency-Key": key},
    )


@pytest.mark.parametrize("changed", (True, False))
def test_a_genres_answer_after_a_list_change_is_refused_as_such(
    tmp_path: Path, changed: bool
) -> None:
    """A genres answer on a question the changed list reads differently is
    refused `genre_list_changed`, told apart from a stale case; a change
    that reads the work alike leaves the answer to be recorded."""
    repository, published = genre_store(
        tmp_path / "store", (((SENTINEL, "Fantasy"), None),), cross_thread=True
    )
    try:
        ((_, case_id),) = published
        assert case_id is not None
        with _signed_in(tmp_path, repository, settings=_settings()) as live:
            body: dict[str, object] = (
                _map()
                if changed
                else {
                    "library": LIBRARY,
                    "revision": 0,
                    "change": "leave_out",
                    "name": "Zzqx Unsent",
                }
            )
            assert _post(live, body, "genre-change-key-0101").status_code == 200
            response = _genres_answer(live, case_id, "genre-answer-key-0101")
        if changed:
            assert response.status_code == 409, response.text
            assert response.json()["error"]["code"] == "genre_list_changed"
        else:
            assert response.status_code == 200, response.text
    finally:
        repository.close()
