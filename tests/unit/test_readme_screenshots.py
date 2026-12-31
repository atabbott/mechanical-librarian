"""Which page errors the README screenshot capture and the engine tier refuse."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast
from unittest.mock import Mock

import pytest
from playwright.sync_api import Browser
from playwright.sync_api import Error as PlaywrightError
from scripts import readme_screenshots
from scripts.readme_screenshots import CaptureError, Shots

_ORIGIN = "http://127.0.0.1:8080"
_CANCELLED = "/127.0.0.1:8080/api/v1/settings due to access control checks."


def _recorded(engine: str, message: str) -> list[str]:
    """The errors kept after a page in `engine` throws `message`."""

    browser = Mock()
    browser.browser_type.name = engine
    shots = Shots(cast("Browser", browser), _ORIGIN, Path(), Path())
    shots.context({"width": 390, "height": 844})
    ((event, listener),) = [
        call.args for call in browser.new_context.return_value.on.call_args_list
    ]
    assert event == "weberror"
    listener(Mock(error=PlaywrightError(message)))
    return [error.message for error in shots.errors]


def test_webkit_may_report_a_read_its_navigation_cancelled() -> None:
    assert _recorded("webkit", _CANCELLED) == []


@pytest.mark.parametrize(
    ("engine", "message"),
    [
        ("chromium", _CANCELLED),
        ("firefox", _CANCELLED),
        ("webkit", "/example.test/api due to access control checks."),
        ("webkit", "/127.0.0.1:80801/api due to access control checks."),
        ("webkit", f"Import failed: {_CANCELLED}"),
        ("webkit", "Load failed"),
    ],
    ids=("chromium", "firefox", "other-host", "other-port", "longer", "other-error"),
)
def test_every_other_page_error_is_kept(engine: str, message: str) -> None:
    assert _recorded(engine, message) == [message]


def _permission(**changed: Any) -> dict[str, Any]:
    """The service's answer once the demo library can be given permission."""

    return {
        "backup_ready": True,
        "capabilities": [{"library": "books", "state": "allowed"}],
        "configured_libraries": [
            {"library": "books", "prepared": {"total": 2, "stale_manifest": 0}}
        ],
        **changed,
    }


_WAITING = (
    _permission(backup_ready=None),
    _permission(capabilities=[]),
    _permission(capabilities=[{"library": "books", "state": "not_ready"}]),
    _permission(configured_libraries=[{"library": "books", "prepared": None}]),
    _permission(
        configured_libraries=[
            {"library": "books", "prepared": {"total": 2, "stale_manifest": 2}}
        ]
    ),
)


def _asked(monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any]]) -> Mock:
    """A page whose service gives each answer once, a second apart."""

    seconds = iter(range(1000))
    monkeypatch.setattr(
        readme_screenshots,
        "time",
        Mock(monotonic=lambda: next(seconds), sleep=lambda _: None),
    )
    page = Mock()
    page.request.get.side_effect = [
        Mock(ok=True, status=200, json=Mock(return_value=answer)) for answer in answers
    ]
    return page


def test_setup_waits_until_the_library_can_be_given_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _asked(monkeypatch, [*_WAITING, _permission()])
    readme_screenshots._wait_for_permission(page, _ORIGIN, "books")
    assert page.request.get.call_count == len(_WAITING) + 1


def test_a_setup_that_never_gets_permission_fails_with_the_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The box stayed disabled in CI and nothing said which part was missing (#2995)."""

    page = _asked(monkeypatch, [_WAITING[0]] * 1000)
    with pytest.raises(CaptureError, match='books .*"backup_ready": null'):
        readme_screenshots._wait_for_permission(page, _ORIGIN, "books")
