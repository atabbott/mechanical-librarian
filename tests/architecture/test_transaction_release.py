"""A transaction is released however the write or read it holds ends (#2594).

A handler that names some exceptions leaves the transaction open, and its lock
held, on every other one: later writes are then reported as saved and are not.
So whatever opens a transaction in `src/` sits in a `try` that releases it on
every exception, and a handler that rolls back is never the last word of its
`try` for only some of them.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).parents[2] / "src" / "mechanical_librarian"

# Context managers that release what their block opened, whatever ends it.
_RELEASING_BLOCKS = {"_rollback_on_failure", "_held"}

# A transaction these open outlives the call; who releases it is named.
_HELD_PAST_THE_CALL = {
    ("transactions.py", "begin"): "the scope itself",
    ("catalogue.py", "acquire_refresh"): "RefreshCurrentCatalogue",
    ("review_preparation.py", "begin_review_pipeline_output"): (
        "the stage that asked for it, through rollback_review_pipeline_output"
    ),
    ("schema.py", "_create_schema"): "its caller, which closes the connection",
}


def _calls(nodes: list[ast.stmt]) -> Iterator[tuple[str, str]]:
    """Each method called in ``nodes``, with its first argument if constant."""
    for statement in nodes:
        for node in ast.walk(statement):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                first = node.args[0] if node.args else None
                value = first.value if isinstance(first, ast.Constant) else None
                yield node.func.attr, value if isinstance(value, str) else ""


def _releases(nodes: list[ast.stmt]) -> bool:
    return any(
        name in {"rollback", "_rollback", "close"}
        or (name == "execute" and sql == "ROLLBACK")
        for name, sql in _calls(nodes)
    )


def _always_releases(node: ast.Try) -> bool:
    return _releases(node.finalbody) or any(
        (
            handler.type is None
            or (
                isinstance(handler.type, ast.Name)
                and handler.type.id == "BaseException"
            )
        )
        and _releases(handler.body)
        for handler in node.handlers
    )


def _releasing_block(node: ast.AST) -> bool:
    return isinstance(node, ast.With) and any(
        isinstance(item.context_expr, ast.Call)
        and isinstance(item.context_expr.func, ast.Attribute)
        and item.context_expr.func.attr in _RELEASING_BLOCKS
        for item in node.items
    )


def _unreleased(source: str, name: str) -> list[str]:
    """Each line of ``source`` that may leave a transaction open."""
    tree = ast.parse(source)
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }

    def released_around(node: ast.AST) -> bool:
        """Whether an exception at ``node``, or in the `try` next after it,
        is released before it leaves the function."""
        while not isinstance(node, (ast.FunctionDef, ast.Module)):
            parent = parents[node]
            if _releasing_block(parent):
                return True
            if isinstance(parent, ast.Try) and node in parent.body:
                if _always_releases(parent):
                    return True
            following = getattr(parent, "body", None)
            if isinstance(following, list) and node in following[:-1]:
                after = following[following.index(node) + 1]
                if isinstance(after, ast.Try) and _always_releases(after):
                    return True
            node = parent
        return False

    def function(node: ast.AST) -> str:
        while not isinstance(node, (ast.FunctionDef, ast.Module)):
            node = parents[node]
        return node.name if isinstance(node, ast.FunctionDef) else ""

    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            opens = any(
                called == "begin" or (called == "execute" and sql.startswith("BEGIN"))
                for called, sql in _calls([node])
            )
            if (
                opens
                and (name, function(node)) not in _HELD_PAST_THE_CALL
                and not released_around(node)
            ):
                found.append(f"{name}:{node.lineno} opens a transaction")
        elif (
            isinstance(node, ast.Try)
            and any(
                called == "rollback" or called == "_rollback" or sql == "ROLLBACK"
                for handler in node.handlers
                for called, sql in _calls(handler.body)
            )
            and not _always_releases(node)
            and not released_around(node)
        ):
            found.append(f"{name}:{node.lineno} rolls back only named exceptions")
    return found


def test_every_transaction_is_released_whatever_ends_it() -> None:
    found = [
        line
        for path in sorted(_PACKAGE.rglob("*.py"))
        for line in _unreleased(path.read_text(encoding="utf-8"), path.name)
    ]

    assert found == []


_NARROW = """
def write(self):
    scope = self._transaction("write")
    try:
        scope.begin()
        scope.commit()
    except sqlite3.Error as error:
        scope.rollback()
        raise StoreError from error
"""


@pytest.mark.parametrize(
    ("source", "count"),
    (
        (_NARROW, 2),
        (_NARROW.replace("sqlite3.Error", "Exception"), 2),
        (_NARROW.replace("sqlite3.Error", "BaseException"), 0),
        (_NARROW + "    finally:\n        scope.rollback()\n", 0),
        ("def write(db):\n    db.execute('BEGIN IMMEDIATE')\n    db.execute('X')\n", 1),
        (
            "def write(self):\n    with self._rollback_on_failure():\n"
            "        self._db.execute('BEGIN IMMEDIATE')\n",
            0,
        ),
        # A `try` in a handler is not covered by the handlers beside it.
        (
            "def write(scope):\n    try:\n        scope.begin()\n"
            "    except Stale:\n        try:\n            scope.commit()\n"
            "        except StoreError:\n            scope.rollback()\n"
            "    except BaseException:\n        scope.rollback()\n        raise\n",
            1,
        ),
    ),
)
def test_the_check_tells_a_narrow_handler_from_a_complete_one(
    source: str, count: int
) -> None:
    assert len(_unreleased(source, "sample.py")) == count
