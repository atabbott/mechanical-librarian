from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).parents[2] / "src" / "mechanical_librarian"
WORKBENCH_ROOT = (
    Path(__file__).parents[2] / "workbench" / "mechanical_librarian_workbench"
)
LAYERS = {
    "interfaces",
    "application",
    "domain",
    "adapters",
    "infrastructure",
    "bootstrap",
}
ALLOWED = {
    "domain": {"domain"},
    "application": {"application", "domain"},
    "adapters": {"adapters", "application", "domain"},
    "infrastructure": {"infrastructure", "application", "domain"},
    "interfaces": {"interfaces", "application", "domain"},
    "bootstrap": LAYERS,
}


def _module(path: Path) -> str:
    parts = list(path.relative_to(PACKAGE_ROOT).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(("mechanical_librarian", *parts))


def _imports(path: Path, *, with_names: bool = False) -> list[str]:
    """Every module `path` imports. With `with_names`, a from-import also
    yields `module.name` for each imported name, so importing a package's
    submodule by name (`from ..adapters import providers`) is seen."""
    origin = _module(path).split(".")
    is_package = path.name == "__init__.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    result: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            result.extend(value.name for value in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package = origin if is_package else origin[:-1]
                base = package[: len(package) - node.level + 1]
                target = ".".join((*base, *(node.module or "").split(".")))
            else:
                target = node.module or ""
            target = target.rstrip(".")
            result.append(target)
            if with_names:
                result.extend(f"{target}.{value.name}" for value in node.names)
    return result


def _layer(module: str) -> str | None:
    parts = module.split(".")
    return (
        parts[1]
        if len(parts) > 1 and parts[0] == "mechanical_librarian" and parts[1] in LAYERS
        else None
    )


def test_production_source_obeys_dependency_direction() -> None:
    violations: list[str] = []
    for path in sorted(PACKAGE_ROOT.rglob("*.py")):
        origin = _module(path)
        origin_layer = _layer(origin)
        for target in _imports(path):
            target_layer = _layer(target)
            if target.startswith("tests") or (
                origin_layer
                and target_layer
                and target_layer not in ALLOWED[origin_layer]
            ):
                violations.append(f"{origin} imports {target}")
    assert violations == []


ADAPTERS_ROOT = PACKAGE_ROOT / "adapters"
# ADR-0006: adapter families do not import one another. These nine imports
# of a shared helper across families predate the test (#2387); the list may
# only shrink. A new crossing moves the helper or is added here in the PR
# that needs it, with its reason.
ALLOWED_CROSS_FAMILY_IMPORTS = {
    # Visible-text normalisation shared by every family that reads text.
    ("evidence_extractors.audio_local", "providers.visible_text"),
    ("evidence_extractors.epub_local", "providers.visible_text"),
    # The Kindle header reader keeps a description as the EPUB reader does (#751).
    ("evidence_extractors.isolated_kindle", "providers.visible_text"),
    ("library_services.audiobookshelf_field_effect", "providers.visible_text"),
    ("library_services.audiobookshelf_item", "providers.visible_text"),
    ("persistence.description_advice", "providers.visible_text"),
    ("persistence.field_effect_validation", "providers.visible_text"),
    # A type annotation only, under TYPE_CHECKING.
    ("evidence_extractors.isolated_epub", "persistence.cover_artifacts"),
    # The downloaded-cover store keeps the remote-cover reader's media types
    # and size limit, so a stored cover meets the same bounds.
    ("persistence.cover_downloads", "providers.remote_cover"),
    # Provider response reuse reads and writes the kept responses store.
    ("providers.response_reuse", "persistence.provider_responses"),
}


def _adapter_families() -> set[str]:
    return {
        path.name
        for path in ADAPTERS_ROOT.iterdir()
        if path.is_dir() and (path / "__init__.py").exists()
    }


def _cross_family_imports() -> set[tuple[str, str]]:
    families = _adapter_families()
    found: set[tuple[str, str]] = set()
    for path in sorted(ADAPTERS_ROOT.rglob("*.py")):
        origin = _module(path).split(".")[2:]
        if not origin or origin[0] not in families:
            continue
        for target in _imports(path, with_names=True):
            parts = target.split(".")
            if (
                parts[:2] == ["mechanical_librarian", "adapters"]
                and len(parts) > 2
                and parts[2] in families
                and parts[2] != origin[0]
            ):
                found.add((".".join(origin), ".".join(parts[2:4])))
    return found


def test_adapter_families_do_not_import_one_another() -> None:
    """ADR-0006: a crossing not on the allowed list fails, and so does an
    allowed one that is gone, so the list stays exact."""
    found = _cross_family_imports()
    assert sorted(found - ALLOWED_CROSS_FAMILY_IMPORTS) == []
    assert sorted(ALLOWED_CROSS_FAMILY_IMPORTS - found) == []


def test_source_only_workbench_does_not_import_production_adapters() -> None:
    violations: list[str] = []
    for path in sorted(WORKBENCH_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                targets = [value.name for value in node.names]
            elif isinstance(node, ast.ImportFrom):
                targets = [node.module or ""]
            else:
                continue
            if any(
                target == "mechanical_librarian.adapters"
                or target.startswith("mechanical_librarian.adapters.")
                for target in targets
            ):
                violations.append(str(path.relative_to(WORKBENCH_ROOT)))
    assert violations == []


def test_epub_child_keeps_one_private_archive_session() -> None:
    child = (PACKAGE_ROOT / "bootstrap" / "epub_child.py").read_text(encoding="utf-8")
    assert child.count("zipfile.ZipFile(") == 1
    assert "EpubPackageExtractor().extract(package_request, archive)" in child
    assert "EpubOpeningExtractor().extract_with_selection(" in child
    assert "_candidate_graph(" not in child
    assert "package_report.to_json" not in child


def test_superseded_runtime_and_central_ports_are_absent() -> None:
    absent = (
        "application/ports.py",
        "application/live_title_proposals.py",
        "application/hardcover_identity.py",
        "application/inventory_polling.py",
        "application/job_heartbeat.py",
        "application/contained_reviewer.py",
        "application/shadow_reviews.py",
        "adapters/reviewers/codex_shadow.py",
        # The Codex reviewer and its sandbox (#2056).
        "adapters/reviewers/codex_auth_lease.py",
        "adapters/reviewers/codex_device_auth.py",
        "adapters/reviewers/contained_reviewer.py",
        "adapters/reviewers/process_group.py",
        "adapters/reviewers/resource_budget.py",
        "adapters/reviewers/resource_exec.py",
        "adapters/reviewers/seccomp_exec.py",
        "application/reviewer_host.py",
        "bootstrap/contained_reviewer.py",
        "adapters/persistence/jobs.py",
        "adapters/persistence/title_proposals.py",
        "infrastructure/persistence/sqlite.py",
        "infrastructure/local_media.py",
        "domain/inventory.py",
        "domain/review.py",
        "domain/workflow.py",
    )
    assert [value for value in absent if (PACKAGE_ROOT / value).exists()] == []


@pytest.mark.parametrize("child", ("epub_child", "audio_child", "cover_child"))
def test_child_entry_points_load_no_parent_side_modules(child: str) -> None:
    program = f"""
import json
import sys
import mechanical_librarian.bootstrap.{child}
forbidden = (
    "httpx",
    "pydantic",
    "sqlite3",
    "mechanical_librarian.adapters.library_services",
    "mechanical_librarian.adapters.persistence",
    "mechanical_librarian.adapters.cover_evidence_observer",
    "mechanical_librarian.adapters.evidence_extractors.isolated_",
    "mechanical_librarian.adapters.evidence_extractors.local_media",
    "mechanical_librarian.infrastructure.security.target_secrets",
)
print(json.dumps(sorted(name for name in sys.modules if name.startswith(forbidden))))
"""
    completed = subprocess.run(
        [sys.executable, "-B", "-c", program],
        cwd="/",
        env={"PYTHONPATH": str(PACKAGE_ROOT.parent), "PYTHONDONTWRITEBYTECODE": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=10,
    )
    assert completed.returncode == 0, completed.stderr.decode()
    assert json.loads(completed.stdout) == []


def test_http_interface_receives_only_composed_review_application() -> None:
    interface = (PACKAGE_ROOT / "interfaces" / "web" / "app.py").read_text(
        encoding="utf-8"
    )
    application = (PACKAGE_ROOT / "application" / "review_application.py").read_text(
        encoding="utf-8"
    )
    review_services = (PACKAGE_ROOT / "application" / "review_web.py").read_text(
        encoding="utf-8"
    )

    assert "ReviewWebRepository" not in interface
    assert "_SerializedReviewRepository" not in interface
    assert "repository." not in interface
    assert "application: ReviewApplication" in interface
    assert "class ReviewApplication" in application
    assert "class ReviewWebRepository" not in review_services


def _registered_commands(path: Path) -> list[str]:
    """Every command name passed to `add_parser`, read from the syntax tree.

    A text search for `add_parser("name"` finds a registration only while it
    stays on one physical line, so it silently stops finding one the moment a
    formatter wraps the call -- which is how a command could be re-added
    without this proof noticing. The names are read as literals instead, so the
    proof holds whatever shape the source takes.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_parser"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    ]


def test_runtime_has_only_the_closed_installed_command_set() -> None:
    commands = _registered_commands(PACKAGE_ROOT / "interfaces" / "cli" / "__init__.py")
    assert sorted(commands) == sorted(
        (
            "review-serve",
            "policy-preview",
            "cover-review",
            "review-activity",
            "provider-recovery",
        )
    )
    for unsupported in (
        "metadata-report",
        "proposal-set",
        "review-case",
        "catalogue",
        "batch",
        "shadow-review",
        "reviewer-auth",
    ):
        assert not [name for name in commands if name.startswith(unsupported)]
    source = "\n".join(
        path.read_text(encoding="utf-8") for path in PACKAGE_ROOT.rglob("*.py")
    )
    assert "DELETE FROM metadata_reports" not in source
    assert "UPDATE metadata_reports" not in source


def test_learning_and_policy_code_never_reads_owner_entered_values() -> None:
    """An owner-typed or previous value is never evidence (#1285, ADR-0085).

    Policy, shadow, qualification, provider, automatic-decision and proposal
    modules may neither name the outcome or the previous-value read, in code
    or in SQL text, nor import the owner-value vocabulary that carries them.
    """
    import re

    learning = re.compile(r"polic|shadow|qualif|provider|automatic_decision|proposal")
    owner = re.compile(
        r"\b(owner_entered|previous_field_values|previous_values|"
        r"owner_value_\w+|owner_text|list_union|UNREVERSIBLE_DESTINATIONS)\b"
    )
    modules = [
        path
        for path in PACKAGE_ROOT.rglob("*.py")
        if learning.search(str(path.relative_to(PACKAGE_ROOT)))
    ]
    assert len(modules) >= 30
    found = []
    for path in modules:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [node.value]
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                else [node.id]
                if isinstance(node, ast.Name)
                else [node.attr]
                if isinstance(node, ast.Attribute)
                else [node.name]
                if isinstance(node, ast.alias)
                else []
            )
            found += [
                f"{path.relative_to(PACKAGE_ROOT)}:{node.lineno}"
                for name in names
                if owner.search(name)
            ]
    assert found == []
