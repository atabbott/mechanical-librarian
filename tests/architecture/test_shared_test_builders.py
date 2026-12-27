"""Test modules share builders through `tests/support`, never each other (#2470).

A test module that imports from another cannot be changed on its own: renaming
a private helper in one breaks the collection of the other. Imports from before
the rule are moved family by family, and REMAINING is their exact count, so it
only falls: lower it when a family moves. To share a helper from a new test,
move the helper to `tests/support` instead of raising it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

TESTS = Path(__file__).parents[1]
# Pairs of a module and a test module it imports from.
# 283 since bundle 19: PR 2677's Activity tests (#2518, #2613) predate this rule
# and import witness builders from other test modules (four pairs). 277 since
# the settled-library report (#2340) moved six cold-start and owner-settings
# builders into tests/support, 275 since the signed-in client joined them, and
# 269 since the browser tests' cohort page got its own module (#1343), and 232
# since modules import a helper that lives in tests/support from there, and 177
# since nine families of helpers moved into tests/support, and 85 since 39 more
# followed, and 22 since all but these did (#2470), and 20 since the audiobook
# pair moved (#2270): families that an open pull request edits, a test that a
# second module runs whole, and three guards in this folder that read another
# guard's pinned table or digest, which stays with it.
REMAINING = 20


def imported_test_modules(source: str) -> set[str]:
    """The test modules a source imports from, at any depth and in any form."""
    named: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            named.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # A relative import reaches no further than the tests either.
            module = node.module or ""
            if node.level:
                module = f"tests.{module}".rstrip(".")
            named.add(module)
            named.update(f"{module}.{alias.name}" for alias in node.names)
    found = (
        re.match(r"tests\.(?!support\.)(?:\w+\.)*?test_\w+", name) for name in named
    )
    return {match.group() for match in found if match}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from tests.unit.test_a import _b, c", {"tests.unit.test_a"}),
        ("from tests.unit.test_a import test_b", {"tests.unit.test_a"}),
        ("from tests.unit import test_a", {"tests.unit.test_a"}),
        ("import tests.browser.test_a as a", {"tests.browser.test_a"}),
        ("def f():\n    from tests.unit.test_a import b", {"tests.unit.test_a"}),
        ("from tests.slow.test_a import b", {"tests.slow.test_a"}),
        ("from .test_a import b", {"tests.test_a"}),
        ("from . import test_a", {"tests.test_a"}),
        ("from tests.support.review_cases import _report", set()),
        ("from tests.support.review_cases import test_access", set()),
        ("from scripts import run_test_tier", set()),
    ],
    ids=[
        "names",
        "a-test",
        "module",
        "plain-import",
        "inside-a-function",
        "another-tier",
        "relative",
        "relative-module",
        "support",
        "support-name",
        "script",
    ],
)
def test_an_import_from_a_test_module_is_seen(source: str, expected: set[str]) -> None:
    assert imported_test_modules(source) == expected


def test_no_more_modules_import_from_a_test_module() -> None:
    pairs = [
        f"{path.relative_to(TESTS)} imports {module}"
        for path in sorted(TESTS.rglob("*.py"))
        for module in sorted(imported_test_modules(path.read_text(encoding="utf-8")))
    ]
    assert len(pairs) == REMAINING, "\n".join(pairs)
