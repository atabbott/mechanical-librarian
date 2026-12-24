"""The README screenshot capture, in one theme, against the built frontend.

It runs the whole capture: the setup pages, write permission, the owner's
choices and the outside edit that leaves Pride and Prejudice asked again,
which the capture itself refuses to go past if it does not happen.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from PIL import Image
from scripts.readme_screenshots import CaptureError, capture
from scripts.verify_playwright_browser import verify_playwright_browser


@pytest.fixture(scope="module", autouse=True)
def _verified_playwright_browser() -> None:
    """Refuse the module before its first test, naming the browser it ran
    (as tests/browser/test_review_browser.py does)."""
    print(
        json.dumps(verify_playwright_browser(), sort_keys=True, separators=(",", ":")),
        file=sys.__stderr__,
        flush=True,
    )


def test_capture_writes_each_screen_at_its_size(tmp_path: Path) -> None:
    assets = Path(os.environ["ML_REACT_ASSET_DIR"])
    try:
        written = capture(tmp_path / "shots", assets, themes=("light",))
    except CaptureError as error:
        pytest.fail(f"{error}\n{error.log}", pytrace=False)

    sizes = {path.name: Image.open(path).size for path in written}
    desktop = (2560, 1720)
    assert sizes == {
        "activity-light.png": desktop,
        "covers-light.png": desktop,
        "library-light.png": desktop,
        "phones-light.png": (2532, 1784),
        "policy-light.png": desktop,
    }
