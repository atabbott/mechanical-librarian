"""The picture of an owner's earlier cover choice, asked again after an
upgrade (#2154, Q2 B).

The real `regenerate-derived` run and the real question check build each
store (`test_cover_choice_carry._upgraded`); the real app serves it. The
route names only the case: it serves the preview the record's own cover
answer names while that case asks it again and it is unwritten, and refuses
everything else with the not-found the other cover routes use.
"""

from __future__ import annotations

import dataclasses
import hashlib
import secrets
import sqlite3
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from tests.integration import test_cover_choice_carry as covers
from tests.support.owner_field_record import request_resume
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

_ORIGIN = "https://review.test"
_PASSWORD = "correct horse"
_ROUTE = "/api/v1/covers/earlier-choice"


@contextmanager
def _client(upgraded: covers._Upgraded, root: Path) -> Iterator[TestClient]:
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
    password.chmod(0o600)
    app = create_transport_test_app(
        upgraded.later.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=_ORIGIN,
            owner_password_hash_file=str(password),
        ),
        cover_considerations=upgraded.service,
    )
    with TestClient(app, base_url=_ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": _PASSWORD},
            headers={"Origin": _ORIGIN},
        )
        assert login.status_code == 200, login.text
        client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY
        yield client


def _picture(client: TestClient, case: str) -> Any:
    return client.get(_ROUTE, params={"case": case})


def _asked_cover(client: TestClient, case: str) -> dict[str, Any]:
    detail = client.get(f"/api/v1/review-cases/{case}")
    assert detail.status_code == 200, detail.text
    (field,) = [row for row in detail.json()["fields"] if row["destination"] == "cover"]
    return dict(field)


def _assert_not_found(response: Any) -> None:
    assert response.status_code == 404, response.text
    assert response.json() == {
        "error": {"code": "not_found"},
        "schema_version": "review-error-v1",
    }
    assert response.headers["content-type"].startswith("application/json")


def _hostile(path: Path, sql: str, parameters: tuple[object, ...] = ()) -> None:
    """Change stored rows behind the product's own writers, as a test-side
    edit, on a second connection to the open store."""
    connection = sqlite3.connect(path)
    try:
        triggers = connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        with connection:
            for name, _ in triggers:
                connection.execute(f'DROP TRIGGER "{name}"')
            connection.execute(sql, parameters)
            for _, statement in triggers:
                connection.execute(statement)
    finally:
        connection.close()


def test_the_asked_cover_serves_the_earlier_choice_by_case_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The chosen picture is gone after the upgrade, so the cover is asked
    again: the field names the picture by its case, and the route serves the
    exact preview the record's selection names, as a private PNG."""
    with (
        covers._upgraded(
            tmp_path, monkeypatch, retire_pending=False, gone=True
        ) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        case = upgraded.later.review_case_id
        field = _asked_cover(client, case)
        url = f"{_ROUTE}?case={case}"
        assert field["asked_again"]["picture_url"] == url
        assert field["asked_again"]["reason"] == "question_changed"

        response = client.get(url)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/png"
        assert response.headers["content-security-policy"].startswith(
            "default-src 'none'"
        )
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["cache-control"] == "no-store, private"
        assert (
            hashlib.sha256(response.content).hexdigest()
            == upgraded.root_selection["preview_sha256"]
        )

        client.cookies.clear()
        assert client.get(url).status_code == 401


def test_the_route_refuses_another_case_and_a_guessed_or_malformed_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case the owner chose on is no longer the book's current case, so
    its id serves nothing; neither does a guessed id, a malformed one or a
    preview digest passed in place of a case."""
    with (
        covers._upgraded(
            tmp_path, monkeypatch, retire_pending=False, gone=True
        ) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        assert _picture(client, upgraded.later.review_case_id).status_code == 200
        earlier = upgraded.root.review_case_id
        assert earlier != upgraded.later.review_case_id
        _assert_not_found(_picture(client, earlier))
        _assert_not_found(_picture(client, "review_case_" + secrets.token_hex(32)))
        _assert_not_found(_picture(client, "review_case_" + "G" * 64))
        _assert_not_found(_picture(client, upgraded.root_selection["preview_sha256"]))
        assert client.get(_ROUTE).status_code == 422


def test_a_carried_cover_is_not_asked_and_serves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same picture offered again carries the choice: the field is not
    asked again, so it names no picture and the route has none."""
    with (
        covers._upgraded(tmp_path, monkeypatch, retire_pending=False) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        case = upgraded.later.review_case_id
        assert _asked_cover(client, case)["asked_again"] is None
        _assert_not_found(_picture(client, case))


def test_a_written_answer_serves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer the record shows written (a no-change row of it, added as a
    test-side edit) is not the earlier choice of an asked cover, even where
    the check's outcome still asks."""
    with (
        covers._upgraded(
            tmp_path, monkeypatch, retire_pending=False, gone=True
        ) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        case = upgraded.later.review_case_id
        assert _picture(client, case).status_code == 200
        _hostile(
            tmp_path / "reports.sqlite",
            "INSERT INTO field_effect_no_changes(decision_id,review_case_id,"
            "report_id,connection_name,library_name,work_id,destination,"
            "target_fingerprint,target_version,origin,occurred_at,event_id) "
            "VALUES(?,?,?,'synthetic','synthetic','synthetic','cover',"
            "'synthetic','synthetic','human',12,?)",
            (
                upgraded.root.decision_id,
                upgraded.root.review_case_id,
                "report_" + "0" * 64,
                "synthetic-written-" + secrets.token_hex(8),
            ),
        )
        _assert_not_found(_picture(client, case))


def test_a_choice_that_kept_no_preview_names_no_picture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selection whose document names no preview (a test-side edit) still
    asks the cover again with its sentence, but names no picture, and the
    route serves nothing."""
    with (
        covers._upgraded(
            tmp_path, monkeypatch, retire_pending=False, gone=True
        ) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        case = upgraded.later.review_case_id
        _hostile(
            tmp_path / "reports.sqlite",
            "UPDATE owner_cover_selections SET document="
            "json_remove(document,'$.preview_sha256') WHERE selection_id=?",
            (upgraded.root_selection["selection_id"],),
        )
        field = _asked_cover(client, case)
        assert field["asked_again"]["reason"] == "question_changed"
        assert field["asked_again"]["picture_url"] is None
        _assert_not_found(_picture(client, case))


def test_a_cover_not_asked_again_serves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A work with no upgrade behind it whose cover the owner chose: the
    choice is the field's own answer, not asked again, so the field names no
    picture and the route serves none for its case."""
    with covers._cover_prepared(tmp_path, duplicate_size=(1200, 1800)) as prepared:
        covers._service(prepared)
        covers._choose(prepared)
        prepared.repository.close()
    # Cross-thread, so the served client reads it as the product does.
    reopened = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    try:
        later = dataclasses.replace(prepared, repository=reopened)
        served = types.SimpleNamespace(later=later, service=covers._service(later))
        with _client(cast("covers._Upgraded", served), tmp_path) as client:
            case = prepared.review_case_id
            assert _asked_cover(client, case)["asked_again"] is None
            _assert_not_found(_picture(client, case))
    finally:
        reopened.close()


def test_an_open_resume_asks_nothing_and_serves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resume, asked through the product's own request over the record's
    answer, hands the cover to Automatic: while it is open and has not
    failed, nothing is asked again, so the field names no picture and the
    route serves nothing for the case."""
    with (
        covers._upgraded(
            tmp_path, monkeypatch, retire_pending=False, gone=True
        ) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        case = upgraded.later.review_case_id
        assert _picture(client, case).status_code == 200
        assert request_resume(upgraded.later.repository, case, "cover", 40)
        assert _asked_cover(client, case)["asked_again"] is None
        _assert_not_found(_picture(client, case))


def test_swapped_preview_bytes_are_refused_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bytes stored under the selection's digest that do not hash to it (a
    test-side overwrite) are refused as unavailable: the route re-verifies
    the digest, and nothing of the stored file reaches the body."""
    with (
        covers._upgraded(
            tmp_path, monkeypatch, retire_pending=False, gone=True
        ) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        case = upgraded.later.review_case_id
        assert _picture(client, case).status_code == 200
        stored = tmp_path / "artifacts" / upgraded.root_selection["preview_sha256"]
        assert stored.is_file()
        payload = (
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>synthetic</script></svg>'
        )
        stored.write_bytes(payload)

        response = _picture(client, case)
        assert response.status_code == 503, response.text
        assert response.json() == {
            "error": {"code": "unavailable"},
            "schema_version": "review-error-v1",
        }
        assert response.headers["content-type"].startswith("application/json")
        assert response.headers["cache-control"] == "no-store, private"
        assert b"script" not in response.content
        assert b"synthetic" not in response.content
