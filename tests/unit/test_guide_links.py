"""The in-app links to a guide name the version that is running (#2904)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from mechanical_librarian._version import guide_url, release_tag
from mechanical_librarian.interfaces.web import (
    review_frontend,
    setup_frontend,
    upgrade_waiting,
)

_REPOSITORY = "https://github.com/atabbott/mechanical-librarian/blob/"
# Each page's guide, as the page links it.
_GUIDES = (
    "docs/operations/deployment.md#forgotten-owner-password",
    "docs/operations/deployment.md#media-mounts",
    "docs/operations/upgrades.md#the-waiting-page",
)


@pytest.mark.parametrize(
    ("version", "ref"),
    (
        ("1.0.0", "v1.0.0"),
        ("1.0.0rc1", "v1.0.0-rc.1"),
        ("1.2.10rc12", "v1.2.10-rc.12"),
        # Untagged: the pre-stable placeholder and a development build.
        ("0.0.0", "main"),
        ("1.1.0.dev3", "main"),
    ),
)
def test_a_guide_link_names_the_tag_of_a_released_build(version: str, ref: str) -> None:
    assert guide_url(_GUIDES[0], version) == f"{_REPOSITORY}{ref}/{_GUIDES[0]}"
    assert release_tag(version) == (None if ref == "main" else ref)


def test_every_page_links_its_guide_for_the_running_version() -> None:
    assert guide_url(_GUIDES[0]) in review_frontend.login_html()
    assert f"const mountGuide={guide_url(_GUIDES[1])!r}".replace("'", '"') in (
        setup_frontend.SETUP_JS
    )
    assert upgrade_waiting._GUIDE == guide_url(_GUIDES[2])
    pages = (
        review_frontend.login_html() + setup_frontend.SETUP_JS + upgrade_waiting._GUIDE
    )
    # No guide link names a branch of its own.
    assert re.findall(r"blob/main/", pages) == ["blob/main/"] * 3


@pytest.mark.parametrize("guide", _GUIDES)
def test_each_link_lands_on_a_heading_of_its_guide(guide: str) -> None:
    document, anchor = guide.split("#")
    headings = {
        re.sub(r"[^\w\- ]", "", line.lstrip("#").strip().lower()).replace(" ", "-")
        for line in Path(document).read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
    }
    assert anchor in headings
