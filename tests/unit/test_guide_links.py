"""The in-app links to a guide name the version that is running (#2904)."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from mechanical_librarian._version import guide_url, release_tag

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


# Each page's guide links, as a build of `version` renders them: the pages
# compute them when imported, so a fresh interpreter sets the version first.
_RENDERED = r"""
import re, sys
from mechanical_librarian import _version
_version.__version__ = sys.argv[1]
from mechanical_librarian.interfaces.web import (
    review_frontend, setup_frontend, upgrade_waiting,
)
pages = review_frontend.login_html() + setup_frontend.SETUP_JS + upgrade_waiting._GUIDE
print("\n".join(re.findall(r"https://github\.com/[\w./#-]+", pages)))
"""


@pytest.mark.parametrize(
    ("version", "ref"), (("1.0.0rc1", "v1.0.0-rc.1"), ("0.0.0", "main"))
)
def test_every_page_links_its_guide_as_the_running_build_has_it(
    version: str, ref: str
) -> None:
    rendered = subprocess.run(
        (sys.executable, "-c", _RENDERED, version),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()

    assert sorted(rendered) == sorted(
        f"{_REPOSITORY}{ref}/{guide}" for guide in _GUIDES
    )


@pytest.mark.parametrize("guide", _GUIDES)
def test_each_link_lands_on_a_heading_of_its_guide(guide: str) -> None:
    document, anchor = guide.split("#")
    headings = {
        re.sub(r"[^\w\- ]", "", line.lstrip("#").strip().lower()).replace(" ", "-")
        for line in Path(document).read_text(encoding="utf-8").splitlines()
        if line.startswith("#")
    }
    assert anchor in headings
