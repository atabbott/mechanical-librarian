"""Every reviewer question is sent from one place, which charges it.

ADR-0120 opens a question's charge just before it is sent and settles it
from the reply. That holds only if nothing else in the reviewer adapters can
send a request with a body: the only POST is `BoundedTransport.completion`,
which opens the charge before it calls `exchange`, and only
`BoundedTransport.exchange` hands any request to httpx. The local
qualifier's adapter is checked too, since it reuses the same transport.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REVIEWERS = ROOT / "src" / "mechanical_librarian" / "adapters" / "reviewers"
SOURCES = (*sorted(REVIEWERS.glob("*.py")), ROOT / "scripts" / "qualifier_local.py")
# httpx methods that send a request.
_SENDING = frozenset({"post", "put", "patch", "request", "send", "stream"})


def _places(source: str) -> tuple[set[str], set[str]]:
    """The functions, as Class.function, that pass POST to a call, and
    those that call a sending httpx method. A transport that only reads a
    request's method, or hands on one it was given, sends nothing itself."""
    posts: set[str] = set()
    sends: set[str] = set()

    def visit(node: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = owner
            if isinstance(child, ast.ClassDef):
                name = child.name
            elif isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = f"{owner}.{child.name}" if owner else child.name
            if isinstance(child, ast.Call):
                arguments = [*child.args, *(k.value for k in child.keywords)]
                if any(
                    isinstance(value, ast.Constant) and value.value == "POST"
                    for value in arguments
                ):
                    posts.add(owner)
                if (
                    isinstance(child.func, ast.Attribute)
                    and child.func.attr in _SENDING
                ):
                    sends.add(owner)
            visit(child, name)

    visit(ast.parse(source), "")
    return posts, sends


def _completion_order(source: str) -> list[str]:
    """The `charge.open` and `self.exchange` calls of
    `BoundedTransport.completion`, in source order."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == "BoundedTransport":
            [completion] = [
                child
                for child in node.body
                if isinstance(child, ast.FunctionDef) and child.name == "completion"
            ]
            calls = [
                (call.lineno, call.col_offset, f"{call.func.value.id}.{call.func.attr}")
                for call in ast.walk(completion)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name)
            ]
            return [
                name
                for _line, _column, name in sorted(calls)
                if name in {"charge.open", "self.exchange"}
            ]
    raise AssertionError("BoundedTransport is missing")


def test_the_only_post_is_the_charged_completion() -> None:
    posts: dict[str, set[str]] = {}
    sends: dict[str, set[str]] = {}
    for path in SOURCES:
        found_posts, found_sends = _places(path.read_text(encoding="utf-8"))
        if found_posts:
            posts[path.name] = found_posts
        if found_sends:
            sends[path.name] = found_sends
    assert posts == {"transport.py": {"BoundedTransport.completion"}}
    assert sends == {"transport.py": {"BoundedTransport.exchange"}}
    # The charge opens once, before the question can be sent.
    order = _completion_order((REVIEWERS / "transport.py").read_text(encoding="utf-8"))
    assert order == ["charge.open", "self.exchange"]


def test_a_second_place_that_posts_or_sends_is_found() -> None:
    """Negative control: a POST or a direct httpx call anywhere else is
    reported with the function it is in."""
    source = """
class Adapter:
    def ask(self, http):
        return http.exchange("POST", "/v1/x", 1, 2, list)

    def direct(self, client):
        return client.post("/v1/x")
"""
    assert _places(source) == ({"Adapter.ask"}, {"Adapter.direct"})


def test_a_completion_that_sends_before_it_charges_is_found() -> None:
    """Negative control: an exchange ahead of the charge is out of order."""
    source = """
class BoundedTransport:
    def completion(self, charge):
        response = self.exchange("POST", "/v1/x", 1, 2, list)
        charge.open(1)
        return response
"""
    assert _completion_order(source) == ["self.exchange", "charge.open"]
