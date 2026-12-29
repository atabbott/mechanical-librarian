"""Every proposal reading names the genre list it reads under (#1347, ADR-0118).

`evaluate_report` reads offered genre names through a list, and without one
it reads the shipped list. A library whose owner changed its list must never
be read through the shipped list by mistake, so every call under `src/`
passes `genre_list=` explicitly. The allowlist names the calls that read no
genre field, each with its reason; a new call fails here and is reviewed.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).parents[2]
SOURCE = ROOT / "src" / "mechanical_librarian"
_ALLOWED: dict[str, str] = {
    # Reads only the TITLE result of the reading (contract 3.2 #12).
    "application/cover_policy.py::_title_conflict": "title_only",
    # Proves a shadow packet's source against the default reading; only tests
    # parse packets with sources, and no `src` caller does (contract 3.2 #11).
    "domain/shadow_review.py::ShadowReviewPacket.validate_source": "test_only",
}


def _calls_without_list(tree: ast.AST) -> list[str]:
    """Each `evaluate_report(` call that omits `genre_list=`, by its
    enclosing function's qualified name."""
    found: list[str] = []

    def visit(node: ast.AST, scope: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = (*scope, child.name)
            if (
                isinstance(child, ast.Call)
                and (
                    (
                        isinstance(child.func, ast.Name)
                        and child.func.id == "evaluate_report"
                    )
                    or (
                        isinstance(child.func, ast.Attribute)
                        and child.func.attr == "evaluate_report"
                    )
                )
                and not any(keyword.arg == "genre_list" for keyword in child.keywords)
            ):
                found.append(".".join(scope) or "<module>")
            visit(child, inner)

    visit(tree, ())
    return found


def _source_calls_without_list() -> set[str]:
    found: set[str] = set()
    for path in sorted(SOURCE.rglob("*.py")):
        relative = path.relative_to(SOURCE).as_posix()
        for scope in _calls_without_list(ast.parse(path.read_text(encoding="utf-8"))):
            found.add(f"{relative}::{scope}")
    return found


def test_every_source_reading_names_its_genre_list() -> None:
    assert _source_calls_without_list() == set(_ALLOWED)


def test_a_reading_without_a_list_is_found() -> None:
    """Negative control: a synthetic module whose call omits the list."""
    tree = ast.parse(
        "def read(report):\n"
        "    return evaluate_report(report, None, None, derived_epoch=0)\n"
        "class Store:\n"
        "    def check(self, report, current):\n"
        "        proposal_set.evaluate_report(report)\n"
        "        return evaluate_report(report, genre_list=current)\n"
    )
    assert _calls_without_list(tree) == ["read", "Store.check"]
