"""The live latency probe's address, request and summary rules (#2341).

``tests/browser/test_owner_latency_probe_browser.py`` runs the probe itself.
"""

from __future__ import annotations

import argparse
import io
import json

import pytest
import scripts.owner_latency_probe as probe
from playwright.sync_api import Error as PlaywrightError

from mechanical_librarian.domain.search_fold import search_fold

ORIGIN = "http://192.0.2.10:8080"


@pytest.mark.parametrize(
    ("value", "origin"),
    (
        (ORIGIN, ORIGIN),
        (ORIGIN + "/", ORIGIN),
        ("https://library.example.invalid", "https://library.example.invalid"),
        # As the browser writes them, so its requests are recognised.
        ("https://Library.Example.invalid:443", "https://library.example.invalid"),
        ("http://192.0.2.10:80", "http://192.0.2.10"),
        ("https://192.0.2.10:80", "https://192.0.2.10:80"),
        ("http://[2001:DB8::1]:8080", "http://[2001:db8::1]:8080"),
    ),
)
def test_the_install_is_named_by_its_address(value: str, origin: str) -> None:
    assert probe.install_origin(value) == origin


@pytest.mark.parametrize(
    "value",
    (
        "192.0.2.10:8080",
        "file:///library",
        "http://owner:secret@192.0.2.10",
        ORIGIN + "/library",
        ORIGIN + "/?q=1",
        ORIGIN + "/#x",
    ),
)
def test_anything_but_an_address_is_refused(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        probe.install_origin(value)


@pytest.mark.parametrize(
    ("method", "url", "allowed"),
    (
        ("GET", ORIGIN + "/api/v1/library", True),
        ("HEAD", ORIGIN + "/library", True),
        ("POST", ORIGIN + "/api/v1/session/login", True),
        ("POST", ORIGIN + "/api/v1/session/logout", True),
        ("POST", ORIGIN + "/api/v1/session/logout-others", False),
        ("POST", ORIGIN + "/api/v1/review-preparation", False),
        ("PUT", ORIGIN + "/api/v1/settings", False),
        ("PATCH", ORIGIN + "/api/v1/settings", False),
        ("DELETE", ORIGIN + "/api/v1/restore-point", False),
        # Nothing leaves the install, even a read.
        ("GET", "http://192.0.2.10:8081/api/v1/library", False),
        ("GET", "https://192.0.2.10:8080/api/v1/library", False),
        ("GET", "https://covers.example.invalid/a.png", False),
        ("POST", "https://covers.example.invalid/api/v1/session/login", False),
    ),
)
def test_only_reads_and_the_session_reach_the_install(
    method: str, url: str, allowed: bool
) -> None:
    assert probe.request_allowed(ORIGIN, method, url) is allowed


def test_samples_are_summarised_as_the_slow_tier_does() -> None:
    values = [float(value) for value in range(30, 0, -1)]

    assert probe.summary(values) == {
        "n": 30,
        "p50_ms": 15.5,
        "p95_ms": 29.0,
        "max_ms": 30.0,
    }


def test_a_failed_run_prints_a_code_and_never_the_browsers_words(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    given: list[tuple[str, str]] = []

    def failing(origin: str, password: str, **_: object) -> dict[str, object]:
        given.append((origin, password))
        raise PlaywrightError(f"net::ERR at {ORIGIN}/library?q=Private title")

    monkeypatch.setattr(probe, "measure", failing)
    monkeypatch.setattr("sys.stdin", io.StringIO("synthetic-owner\n"))

    assert probe.main([ORIGIN]) == 1

    printed = capsys.readouterr()
    assert given == [(ORIGIN, "synthetic-owner")]
    assert printed.out == ""
    assert json.loads(printed.err) == {"error": "browser_failed"}


@pytest.mark.parametrize(
    "label",
    (
        # Stored decomposed: without composing, the word would stop at "Cafe",
        # which Activity's search does not find in "Café".
        "Cafe\u0301 Society",
        "Ra\u0308uber Hotzenplotz",
        "\u0130stanbul",
        "Stra\u00dfe",
    ),
)
def test_the_activity_search_word_is_found_in_its_label(label: str) -> None:
    word = probe.search_word(label)

    assert word is not None
    assert search_fold(word) in search_fold(label)


def test_the_activity_search_word_keeps_a_composed_accent() -> None:
    assert probe.search_word("Cafe\u0301 Society") == "Caf\u00e9"
    # Marks alone are no word, so the probe leaves the search out.
    assert probe.search_word("\u0915\u093f\u0924\u093e\u092c") is None
