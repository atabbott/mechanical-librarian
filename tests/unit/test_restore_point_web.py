"""The restore point over HTTP (#2164), in file mode and store mode.

The double's repository reads and deletes a real private folder through the
real `regeneration_backup` functions, so every refusal is proved to leave the
copies as they were, and the delete to remove them. The read carries the day
the server deletes it, and a served generation deletes it on that day
(#2187).
"""

from __future__ import annotations

import errno
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from mechanical_librarian.adapters.persistence import regeneration_backup
from mechanical_librarian.adapters.persistence.regeneration_backup import (
    RESTORE_POINT_DAYS,
)
from tests.support.review_web_doubles import (
    FakeReviewRepository,
    ReviewWebContext,
    review_web_context,
)
from tests.unit.review_app_fixture import TEST_REACT_BUILD_IDENTITY

_PATH = "/api/v1/restore-point"
# Every seeded copy's file time, so its day is fixed: far ahead of any real
# status-change time, which would otherwise decide the day.
_TAKEN = 4_000_000_000
_DAY = _TAKEN + RESTORE_POINT_DAYS * 86_400

Web = ReviewWebContext[FakeReviewRepository]


def _context(
    request: pytest.FixtureRequest, tmp_path: Path, lapse: bool
) -> Iterator[Web]:
    for context in review_web_context(
        FakeReviewRepository,
        store_mode=request.param == "store",
        restore_point_lapse=lapse,
    ):
        root = tmp_path / "data"
        root.mkdir(mode=0o700)
        context.repository.restore_point_parent = root
        yield context


@pytest.fixture(params=["file", "store"], ids=["file", "store"])
def web(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Web]:
    yield from _context(request, tmp_path, lapse=False)


@pytest.fixture(params=["file", "store"], ids=["file", "store"])
def served(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Web]:
    """A generation composed as the server composes it, with its lapse."""
    yield from _context(request, tmp_path, lapse=True)


def _folder(web: Web) -> Path:
    parent = web.repository.restore_point_parent
    assert parent is not None
    return parent / "regeneration-backup"


def _keep(web: Web, *epochs: int) -> Path:
    folder = _folder(web)
    folder.mkdir(mode=0o700)
    for epoch in epochs:
        copy = folder / f"epoch-{epoch}.sqlite3"
        copy.write_bytes(f"copy {epoch}".encode())
        copy.chmod(0o600)
        os.utime(copy, (_TAKEN, _TAKEN))
    return folder


def _kept(web: Web) -> dict[str, bytes] | None:
    folder = _folder(web)
    if not folder.exists():
        return None
    return {name: (folder / name).read_bytes() for name in sorted(os.listdir(folder))}


def _body(web: Web) -> dict[str, object]:
    response = web.client.get(_PATH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"revision", "deletes_at"}
    assert body["revision"] is None or isinstance(body["revision"], str)
    # No restore point has no day.
    assert body["revision"] is not None or body["deletes_at"] is None
    return dict(body)


def _read(web: Web) -> str | None:
    revision = _body(web)["revision"]
    assert revision is None or isinstance(revision, str)
    return revision


def _delete(
    web: Web,
    revision: str | None,
    *,
    csrf: object | None = None,
    headers: dict[str, str] | None = None,
    client: Any = None,
) -> httpx2.Response:
    sent = {**web.origin, **(headers or {})}
    if csrf is not None:
        sent["x-csrf-token"] = str(csrf)
    return (client or web.client).request(
        "DELETE", _PATH, headers=sent, json={"expected_revision": revision}
    )


def _code(response: httpx2.Response) -> str:
    return str(response.json()["error"]["code"])


def _events(stderr: str) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in stderr.splitlines()
        if '"restore_point_delete"' in line
    ]


def test_the_read_needs_a_session_and_says_none_is_kept(web: Web) -> None:
    refused = web.client.get(_PATH)
    assert refused.status_code == 401
    assert _code(refused) == "unauthorized"
    web.login()
    assert _body(web) == {"revision": None, "deletes_at": None}
    _keep(web)
    # An empty folder keeps nothing.
    assert _body(web) == {"revision": None, "deletes_at": None}
    copy = _folder(web) / "epoch-0.sqlite3"
    copy.write_bytes(b"copy")
    copy.chmod(0o600)
    os.utime(copy, (_TAKEN, _TAKEN))
    body = _body(web)
    revision = body["revision"]
    assert isinstance(revision, str) and len(revision) == 64
    assert body["deletes_at"] == _DAY
    # A folder the delete refuses is kept, with no day.
    (_folder(web) / "notes.txt").write_bytes(b"not ours")
    body = _body(web)
    assert body["revision"] is not None and body["deletes_at"] is None


def test_deleting_removes_the_copies_and_a_second_press_is_the_same(
    web: Web, capsys: pytest.CaptureFixture[str]
) -> None:
    login = web.login()
    _keep(web, 0, 1)
    revision = _read(web)
    capsys.readouterr()

    deleted = _delete(web, revision, csrf=login["csrf_token"])

    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b""
    assert _kept(web) is None
    assert _read(web) is None
    again = _delete(web, revision, csrf=login["csrf_token"])
    assert again.status_code == 204
    assert _events(capsys.readouterr().err) == [
        {"event": "restore_point_delete", "outcome": "deleted"},
        {"event": "restore_point_delete", "outcome": "absent"},
    ]


def _no_cookie(web: Web, revision: str, csrf: str) -> httpx2.Response:
    cookie = web.client.cookies.pop("ml_session")
    try:
        return _delete(web, revision, csrf=csrf)
    finally:
        web.client.cookies.set("ml_session", cookie)


def _no_csrf(web: Web, revision: str, _csrf: str) -> httpx2.Response:
    return _delete(web, revision)


def _wrong_csrf(web: Web, revision: str, _csrf: str) -> httpx2.Response:
    return _delete(web, revision, csrf="y" * 43)


def _wrong_origin(web: Web, revision: str, csrf: str) -> httpx2.Response:
    return _delete(
        web, revision, csrf=csrf, headers={"Origin": "https://elsewhere.test"}
    )


def _foreign_host(web: Web, revision: str, csrf: str) -> httpx2.Response:
    return _delete(web, revision, csrf=csrf, headers={"Host": "elsewhere.invalid"})


def _no_build(web: Web, revision: str, csrf: str) -> httpx2.Response:
    del web.client.headers["x-ml-build-identity"]
    try:
        return _delete(web, revision, csrf=csrf)
    finally:
        web.client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY


def _old_build(web: Web, revision: str, csrf: str) -> httpx2.Response:
    return _delete(web, revision, csrf=csrf, headers={"x-ml-build-identity": "f" * 64})


@pytest.mark.parametrize(
    ("send", "status", "code"),
    [
        pytest.param(_no_cookie, 401, "unauthorized", id="no_cookie"),
        pytest.param(_no_csrf, 422, "invalid", id="no_csrf"),
        pytest.param(_wrong_csrf, 403, "csrf", id="wrong_csrf"),
        pytest.param(_wrong_origin, 403, "origin", id="wrong_origin"),
        pytest.param(_foreign_host, 400, "invalid_origin", id="foreign_host"),
        pytest.param(_no_build, 409, "browser_build_mismatch", id="no_build"),
        pytest.param(_old_build, 409, "browser_build_mismatch", id="old_build"),
    ],
)
def test_a_refused_delete_removes_nothing(
    web: Web,
    capsys: pytest.CaptureFixture[str],
    send: Callable[[Web, str, str], httpx2.Response],
    status: int,
    code: str,
) -> None:
    login = web.login()
    _keep(web, 0, 1)
    revision = _read(web)
    assert revision is not None
    before = _kept(web)
    capsys.readouterr()

    refused = send(web, revision, str(login["csrf_token"]))

    assert refused.status_code == status, refused.text
    assert _code(refused) == code
    assert _kept(web) == before
    assert _read(web) == revision
    assert _events(capsys.readouterr().err) == []
    # The same request with the session's token deletes it.
    assert _delete(web, revision, csrf=login["csrf_token"]).status_code == 204
    assert _kept(web) is None


def test_a_malformed_revision_is_refused_before_the_call(web: Web) -> None:
    login = web.login()
    _keep(web, 0)
    before = _kept(web)
    refused = _delete(web, "ABC", csrf=login["csrf_token"])
    assert refused.status_code == 422
    assert _kept(web) == before


def test_a_changed_restore_point_is_refused_and_kept(
    web: Web, capsys: pytest.CaptureFixture[str]
) -> None:
    login = web.login()
    folder = _keep(web, 0)
    revision = _read(web)
    (folder / "epoch-1.sqlite3").write_bytes(b"a newer copy")
    before = _kept(web)
    capsys.readouterr()

    refused = _delete(web, revision, csrf=login["csrf_token"])

    assert refused.status_code == 409
    assert _code(refused) == "restore_point_changed"
    assert _kept(web) == before
    assert _events(capsys.readouterr().err) == [
        {"event": "restore_point_delete", "outcome": "changed"}
    ]


def test_an_unsafe_restore_point_is_offered_and_refused(
    web: Web, capsys: pytest.CaptureFixture[str]
) -> None:
    login = web.login()
    folder = _keep(web, 0)
    (folder / "notes.txt").write_bytes(b"not ours")
    revision = _read(web)
    assert revision is not None
    before = _kept(web)
    capsys.readouterr()

    refused = _delete(web, revision, csrf=login["csrf_token"])

    assert refused.status_code == 409
    assert _code(refused) == "restore_point_unsafe"
    assert _kept(web) == before
    assert _events(capsys.readouterr().err) == [
        {"event": "restore_point_delete", "outcome": "unsafe"}
    ]


def test_a_delete_that_fails_part_way_is_unavailable(
    web: Web, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    login = web.login()
    _keep(web, 0, 1)
    revision = _read(web)
    real_unlink = os.unlink

    def unlink(name: Any, *, dir_fd: int | None = None) -> None:
        if name == "epoch-1.sqlite3":
            raise OSError(errno.EIO, "lost")
        real_unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(regeneration_backup.os, "unlink", unlink)
    capsys.readouterr()

    failed = _delete(web, revision, csrf=login["csrf_token"])

    assert failed.status_code == 503
    assert _code(failed) == "unavailable"
    # The newest copy is whole and offered again, under a new revision.
    assert _kept(web) == {"epoch-1.sqlite3": b"copy 1"}
    again = _read(web)
    assert again is not None and again != revision
    assert _events(capsys.readouterr().err) == [
        {"event": "restore_point_delete", "outcome": "failed"}
    ]
    monkeypatch.setattr(regeneration_backup.os, "unlink", real_unlink)
    assert _delete(web, again, csrf=login["csrf_token"]).status_code == 204
    assert _kept(web) is None


def test_a_failed_read_is_unavailable(
    web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    web.login()

    def fails() -> str | None:
        raise OSError(errno.EIO, "lost")

    monkeypatch.setattr(web.repository, "restore_point_revision", fails)
    refused = web.client.get(_PATH)
    assert refused.status_code == 503
    assert _code(refused) == "unavailable"


def _lapses(stderr: str) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in stderr.splitlines()
        if '"restore_point_lapse"' in line
    ]


def test_a_served_generation_deletes_the_restore_point_on_its_day(
    served: Web, capsys: pytest.CaptureFixture[str]
) -> None:
    _keep(served, 0, 1)
    served.now = _DAY
    capsys.readouterr()

    # The lifespan starts the generation, whose first check deletes it, and
    # its stop waits for that check.
    with served.client:
        pass

    assert _kept(served) is None
    served.login()
    assert _body(served) == {"revision": None, "deletes_at": None}
    assert _lapses(capsys.readouterr().err) == [
        {"event": "restore_point_lapse", "outcome": "deleted"}
    ]


def test_a_served_generation_keeps_the_restore_point_before_its_day(
    served: Web, capsys: pytest.CaptureFixture[str]
) -> None:
    _keep(served, 0)
    before = _kept(served)
    served.now = _DAY - 1
    capsys.readouterr()

    with served.client:
        pass

    assert _kept(served) == before
    served.login()
    assert _body(served)["deletes_at"] == _DAY
    assert _lapses(capsys.readouterr().err) == []


def test_an_admitted_generation_deletes_the_restore_point_on_its_day(
    served: Web, capsys: pytest.CaptureFixture[str]
) -> None:
    """Store mode starts a generation dormant and then admits it: the admit
    is when it starts serving, so its first check runs then."""
    _keep(served, 0)
    served.now = _DAY
    application = served.client.app.state.review_application
    capsys.readouterr()

    application.start_dormant()
    assert _kept(served) is not None
    application.admit()
    application.begin_drain()
    application.stop()

    assert _kept(served) is None
    assert _lapses(capsys.readouterr().err) == [
        {"event": "restore_point_lapse", "outcome": "deleted"}
    ]
