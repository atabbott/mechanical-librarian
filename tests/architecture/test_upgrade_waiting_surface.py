"""The upgrade waiting page composes nothing but its page (#2163, AC5).

While a container start waits, its listener answers without a session. These
checks pin that surface to six routes, and a reset's page (#2156) to those
and its one form, the page module to the few imports that build it, and the
composition root's server for it to the listener and the page; the composition root names no regeneration and no set-aside at
all, so the server process never drops, migrates, regenerates or moves a store
aside.
"""

from __future__ import annotations

import ast
from pathlib import Path

from starlette.routing import Route

from mechanical_librarian.interfaces.web.upgrade_waiting import (
    FinishUpdate,
    ResetPending,
    Waiting,
    create_upgrade_waiting_app,
)

PACKAGE_ROOT = Path(__file__).parents[2] / "src" / "mechanical_librarian"
PAGE = PACKAGE_ROOT / "interfaces" / "web" / "upgrade_waiting.py"
COMPOSITION = PACKAGE_ROOT / "bootstrap" / "composition.py"
_READ = {"GET", "HEAD"}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def test_the_page_app_has_exactly_six_read_only_routes() -> None:
    application = create_upgrade_waiting_app(
        Waiting.NEWER_BUILD,
        canonical_origin="https://library.example",
        trusted_proxy_ips=(),
        require_forwarding=False,
    )
    routes = application.routes
    assert all(type(route) is Route for route in routes)
    assert [
        (route.path, route.methods) for route in routes if type(route) is Route
    ] == [
        ("/health/live", _READ),
        ("/health/ready", _READ),
        ("/health/owner", _READ),
        ("/assets/waiting.css", _READ),
        ("/assets/theme.js", _READ),
        ("/{path:path}", _READ),
    ]


def test_a_resets_page_adds_only_its_one_form() -> None:
    application = create_upgrade_waiting_app(
        FinishUpdate(
            ResetPending(("Links to sources",), "d" * 64),
            lambda _password: False,
            None,
            stop=lambda: None,
        ),
        canonical_origin="https://library.example",
        trusted_proxy_ips=(),
        require_forwarding=False,
    )
    assert [
        (route.path, route.methods)
        for route in application.routes
        if type(route) is Route
    ] == [
        ("/health/live", _READ),
        ("/health/ready", _READ),
        ("/health/owner", _READ),
        ("/assets/waiting.css", _READ),
        ("/assets/theme.js", _READ),
        ("/finish-update", {"POST"}),
        ("/{path:path}", _READ),
    ]


# Module -> the names the page may take from it; None allows the module whole.
_PAGE_IMPORTS: dict[str, frozenset[str] | None] = {
    "__future__": frozenset({"annotations"}),
    "html": None,
    # A reset's confirmation (#2156): its token and digest comparison, its
    # throttle's clock and window, the hash file and the form's parsing.
    "hmac": None,
    "secrets": None,
    "time": None,
    "collections": frozenset({"deque"}),
    "pathlib": frozenset({"Path"}),
    "urllib.parse": frozenset({"parse_qsl"}),
    "collections.abc": frozenset({"Awaitable", "Callable"}),
    # The user the page names as unable to use the database (#2285).
    "os": frozenset({"geteuid"}),
    # The guide link, as the running version has it (#2904).
    "mechanical_librarian._version": frozenset({"guide_url"}),
    "mechanical_librarian.interfaces.web": frozenset({"review_frontend"}),
    "mechanical_librarian.interfaces.web.app": frozenset(
        {
            "_request_matches_origin",
            "_secured_error",
            "_set_security_headers",
            # The sign-in's own client, verifier loading and refusal.
            "client_identity",
            "load_owner_password_verifier",
            "owner_password_verifier",
        }
    ),
    "mechanical_librarian.application.regenerate_derived": frozenset(
        {"ResetPending", "Waiting"}
    ),
    "mechanical_librarian.application.review_web": frozenset({"ReviewWebError"}),
    "mechanical_librarian.application.metadata_report": frozenset(
        {"LedgerFromNewerBuild"}
    ),
}


def test_the_page_module_imports_only_what_builds_the_page() -> None:
    refused: list[str] = []
    for node in ast.walk(_tree(PAGE)):
        if isinstance(node, ast.Import):
            refused.extend(
                alias.name for alias in node.names if alias.name not in _PAGE_IMPORTS
            )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module.split(".")[0] in {"starlette", "fastapi"}:
                continue
            allowed = _PAGE_IMPORTS.get(module, frozenset())
            refused.extend(
                f"{module}.{alias.name}"
                for alias in node.names
                if allowed is not None and alias.name not in allowed
            )
    assert refused == []


def _called(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            target = call.func
            if isinstance(target, ast.Name):
                names.add(target.id)
            elif isinstance(target, ast.Attribute):
                names.add(target.attr)
    return names


def _function(name: str) -> ast.FunctionDef:
    (function,) = (
        node
        for node in _tree(COMPOSITION).body
        if isinstance(node, ast.FunctionDef) and node.name == name
    )
    return function


def test_the_waiting_server_composes_only_the_listener_and_the_page() -> None:
    """Both levels the waiting process runs: the server, and the listener
    loading it shares with the review server."""
    assert _called(_function("_review_listener")) <= {
        "load_configuration_file",
        "ReviewCaseError",
        "resolve_review_bootstrap",
        "open_review_tls_identity",
        "nullcontext",
    }
    assert _called(_function("serve_upgrade_waiting")) <= {
        "_review_listener",
        "_serve_runtime_dispatcher",
        "MutableRuntimeDispatcher",
        "RuntimeGeneration",
        "create_upgrade_waiting_app",
        "tuple",
        "sorted",
        # The review app's own test of the canonical scheme.
        "startswith",
        # A reset's confirmation (#2156): the owner password of the file's
        # listener or the store's, and the stop its success asks for.
        "finish_update",
        "isinstance",
        "Path",
        "request_shutdown",
    }


def _named(path: Path) -> set[str]:
    """Every name, attribute and imported module part in `path`."""
    named: set[str] = set()
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Name):
            named.add(node.id)
        elif isinstance(node, ast.Attribute):
            named.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            named.update((node.module or "").split("."))
            named.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                named.update(alias.name.split("."))
    return named


_REGENERATION = {
    "SQLiteRegenerationStore",
    "regenerate_derived",
    "upgrade_on_start",
    "update_indexes",
    "regeneration",
}


def test_the_composition_root_names_no_regeneration() -> None:
    """The negative control for "the server process never regenerates": the
    only place the server is built never reaches the regeneration store."""
    assert _named(COMPOSITION) & _REGENERATION == set()


_SET_ASIDE = {"store_set_aside", "set_aside_stores", "other_schema", "SET_ASIDE"}


def test_the_composition_root_names_no_set_aside() -> None:
    """Only the container entry point moves a store aside (#2202): the
    server's own open of each store keeps refusing another schema."""
    assert _named(COMPOSITION) & _SET_ASIDE == set()


_INFRASTRUCTURE = PACKAGE_ROOT / "infrastructure"


def test_the_start_page_is_given_no_store_and_no_credential() -> None:
    """The page answers anyone while the database is unchecked (#2852), so
    neither it nor what opens it names the data volume, a store, a credential
    or a worker: its modules import the listener's settings and TLS identity
    and nothing else of the product, and take no path but the settings'."""
    allowed = {
        "start_page.py": {
            "mechanical_librarian.infrastructure.security.review_protocol",
        },
        "review_server.py": {
            "mechanical_librarian.application.configuration",
            "mechanical_librarian.infrastructure.security.review_protocol",
            "mechanical_librarian.infrastructure.security.review_tls",
            "mechanical_librarian.infrastructure.settings_authority",
            "mechanical_librarian.infrastructure.start_page",
        },
    }
    for name, modules in allowed.items():
        path = _INFRASTRUCTURE / name
        imported = {
            node.module or ""
            for node in ast.walk(_tree(path))
            if isinstance(node, ast.ImportFrom)
        }
        assert {m for m in imported if m.startswith("mechanical")} == modules
        assert not {
            part
            for part in _named(path)
            if any(
                word in part.lower()
                for word in (
                    "database",
                    "catalogue",
                    "artifact",
                    "repository",
                    "sqlite",
                )
            )
        }
    (opener,) = (
        node
        for node in _tree(_INFRASTRUCTURE / "review_server.py").body
        if isinstance(node, ast.FunctionDef) and node.name == "open_start_page"
    )
    assert [argument.arg for argument in opener.args.args] == [
        "listener",
        "application",
        "config_path",
        "host",
        "port",
    ]
    assert opener.args.kwonlyargs == []


def test_the_container_gives_the_start_page_its_settings_and_address_only() -> None:
    container = _tree(PACKAGE_ROOT / "bootstrap" / "container.py")
    (call,) = (
        node
        for node in ast.walk(container)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "checking_page"
    )
    assert [ast.unparse(argument) for argument in call.args] == [
        "CONFIG",
        "HOST",
        "PORT",
    ]
    assert call.keywords == []
    (bound,) = (
        node.value
        for node in _tree(COMPOSITION).body
        if isinstance(node, ast.Assign)
        and ast.unparse(node.targets[0]) == "checking_page"
    )
    assert ast.unparse(bound) == (
        "partial(open_start_page, _review_listener, create_checking_app)"
    )
