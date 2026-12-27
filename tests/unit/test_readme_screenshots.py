"""Which page errors the README screenshot capture and the engine tier refuse."""

from __future__ import annotations

from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from playwright.sync_api import Browser
from playwright.sync_api import Error as PlaywrightError
from scripts.readme_screenshots import Shots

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
