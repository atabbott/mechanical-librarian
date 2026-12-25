"""Test modules share builders through `tests/support`, never each other (#2470).

A test module that imports from another cannot be changed on its own: renaming
a private helper in one breaks the collection of the other. Imports from before
the rule are moved family by family, and CEILING only falls. Lower it when a
family moves; to share a helper from a new test, move the helper to
`tests/support` instead of raising it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

TESTS = Path(__file__).parents[1]
TIERS = "architecture|browser|integration|unit"
# Pairs of a module and a test module it imports from.
CEILING = 267


def imported_test_modules(source: str) -> set[str]:
    """The test modules a source imports from, at any depth and in any form."""
    named: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            named.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            named.add(node.module)
            named.update(f"{node.module}.{alias.name}" for alias in node.names)
    found = (re.match(rf"tests\.(?:{TIERS})\.test_\w+", name) for name in named)
    return {match.group() for match in found if match}


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("from tests.unit.test_a import _b, c", {"tests.unit.test_a"}),
        ("from tests.unit import test_a", {"tests.unit.test_a"}),
        ("import tests.browser.test_a as a", {"tests.browser.test_a"}),
        ("def f():\n    from tests.unit.test_a import b", {"tests.unit.test_a"}),
        ("from tests.support.review_cases import _report", set()),
        ("from scripts import run_test_tier", set()),
    ],
    ids=["names", "module", "plain-import", "inside-a-function", "support", "script"],
)
def test_an_import_from_a_test_module_is_seen(source: str, expected: set[str]) -> None:
    assert imported_test_modules(source) == expected


def test_no_more_modules_import_from_a_test_module() -> None:
    pairs = [
        f"{path.relative_to(TESTS)} imports {module}"
        for path in sorted(TESTS.rglob("*.py"))
        for module in sorted(imported_test_modules(path.read_text(encoding="utf-8")))
    ]
    assert len(pairs) <= CEILING, "\n".join(pairs)
