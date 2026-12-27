"""Copied-store fixtures for the cold-start and settled-library reports (#1238).

The configuration both reports read, a report copied to another item, a
current cover comparison, a bootstrap file, a store with saved settings and
one work, and the arguments each refusal case gives. Synthetic values only.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import cast

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    MediaMountConfiguration,
    ProviderConnectionConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.cover_evidence import CoverSourceKind
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetFacts,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.infrastructure.settings_authority import (
    MOUNT_VARIABLE_PREFIX,
    ORIGIN_VARIABLE,
    REVIEW_BOOTSTRAP_SCHEMA,
)
from tests.support.cover_producers import _qualified_cover_report
from tests.support.owner_settings_stores import seed_full_store
from tests.support.review_cases import _report as _plain_report

STORE_SECRETS = (
    "target-secret-1234",
    "provider-secret-1234",
    "$argon2id$synthetic",
    "owner@example.invalid",
    "https://library.example.invalid",
)


def cold_start_configuration() -> ApplicationConfiguration:
    return ApplicationConfiguration(
        connections=(
            TargetConnectionConfiguration(
                "primary", "https://primary.invalid", "/synthetic/primary.secret"
            ),
        ),
        libraries=(
            LibraryConfiguration(
                "ebooks", "primary", "library-a", "ebook", "books", ("hardcover-main",)
            ),
        ),
        mounts=(MediaMountConfiguration("books", "/media/books", "/library", True),),
        providers=(
            ProviderConnectionConfiguration("hardcover-main", False, False, None),
        ),
    )


def for_item(
    source: MetadataReport,
    item: str,
    identity: str,
    *,
    connection: str | None = None,
    library: str | None = None,
    readable_cover: bool = True,
) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts(
            connection or source.target.connection,
            library or source.target.library,
            item,
            source.target.fields,
        ),
        file=FileFacts(0, identity * 64, source.file.content_digest),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=tuple(
            value
            for value in source.cover_sources
            if readable_cover or value.kind is not CoverSourceKind.ABS
        ),
    )


def publish_current_cover_consideration(
    repository: SQLiteMetadataReportRepository,
    *,
    root: Path,
    connection: str,
    library: str,
    item: str,
    identity: str,
) -> str:
    report = cover_report(
        root, connection=connection, library=library, item=item, identity=identity
    )
    review_case_id = admit_report(repository, report)
    compare_cover(repository, root, review_case_id, report)
    return review_case_id


def cover_report(
    root: Path, *, connection: str, library: str, item: str, identity: str
) -> MetadataReport:
    """A report of `item` whose sources offer covers, with no readable
    current cover, so the work's cover asks (#1310)."""
    qualified, _proposal = _qualified_cover_report(root)
    return for_item(
        qualified,
        item,
        identity,
        connection=connection,
        library=library,
        readable_cover=False,
    )


def admit_report(
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    replaces: MetadataReport | None = None,
) -> str:
    """Publish `report`, in place of `replaces` when given, and admit its
    case; returns the case."""
    proposal = evaluate_report(report)
    if replaces is None:
        repository.publish(report, lambda: True)
    else:
        repository.publish(report, lambda: True, replaces.report_id)
    repository.publish_proposal(proposal)
    admission = json.loads(repository.admit_review_case(proposal))
    return cast("str", admission["review_case_id"])


def compare_cover(
    repository: SQLiteMetadataReportRepository,
    root: Path,
    review_case_id: str,
    report: MetadataReport,
    *,
    fetching: bool = False,
) -> CoverConsiderationService:
    """Compare the case's covers, as preparation does, while a source is
    still answering for the work when `fetching`; returns the service."""
    detail = InspectCurrentReviewCase(repository).run(review_case_id)
    cover_field = next(
        field
        for field in cast("list[dict[str, object]]", detail["fields"])
        if field["destination"] == "cover"
    )
    cover_result = next(
        dict(result)
        for result in cast(
            "list[dict[str, object]]", evaluate_report(report).to_data()["results"]
        )
        if result["destination"] == "cover"
    )
    cover_result["proposal_id"] = cover_field["proposal_id"]
    artifacts = CoverArtifactStore(root / "artifacts", create=False)
    preview_digests = {
        source.artifact.artifact_id: source.artifact.preview_digest
        for source in report.cover_sources
        if source.artifact is not None
    }
    service = CoverConsiderationService(
        repository,
        read_preview=lambda artifact, _variant: artifacts.read_preview_digest(
            preview_digests[artifact]
        ),
        read_preview_digest=artifacts.read_preview_digest,
        require_artifact=artifacts.require_artifact,
        clock=lambda: 1,
        provider_fetching=lambda _report: fetching,
    )
    repository.bind_cover_consideration_currentness(lambda *_identity: fetching)
    service.update_policy(service._policy)
    consideration = service.ensure(review_case_id, report.to_json(), cover_result)
    assert consideration["consideration_id"]
    return service


def write_bootstrap(path: Path, mounts: list[dict[str, object]] | None = None) -> Path:
    path.write_text(
        json.dumps(
            {
                "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
                "canonical_origin": "http://localhost:8080",
                "mounts": (
                    [
                        {
                            "name": "books",
                            "container_path": "/media/books",
                            "service_path": "/library/books",
                            "read_only": True,
                        }
                    ]
                    if mounts is None
                    else mounts
                ),
            }
        ),
        encoding="utf-8",
    )
    return path


def write_environment(path: Path, *lines: str) -> Path:
    """The container's variables as ``docker inspect`` prints them: the
    image's own beside the bootstrap's, and a trailing empty line."""
    path.write_text(
        "\n".join(
            [
                "PATH=/usr/local/sbin:/usr/local/bin:/usr/bin",
                *(
                    lines
                    or (
                        f"{ORIGIN_VARIABLE}=http://localhost:8080",
                        f"{MOUNT_VARIABLE_PREFIX}BOOKS=/library/books:/media/books",
                    )
                ),
                "HOME=/nonexistent",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def seed_store_with_one_work(database: Path) -> None:
    repository, _ = seed_full_store(database)
    store = cast(SQLiteMetadataReportRepository, repository)
    work = _plain_report("Runner work", "5", "6", actionable=False)
    store.publish(work, lambda: True)
    proposal = evaluate_report(work)
    store.publish_proposal(proposal)
    store.admit_review_case(proposal)
    store.close()


def refusal_arguments(case: str, root: Path) -> list[str]:
    database = root / "application.sqlite3"
    catalogue = ["--catalogue", str(root / "catalogue.sqlite3")]
    if case in {"C8", "C9", "C10"}:
        if case == "C8":
            open_repository(database).close()
        else:
            repository, _ = seed_full_store(database)
            cast(SQLiteMetadataReportRepository, repository).close()
        mounts = {
            "C8": None,
            "C9": [],
            "C10": [
                {
                    "name": "books",
                    "container_path": "media/books",
                    "service_path": "/library/books",
                    "read_only": True,
                }
            ],
        }[case]
        bootstrap = write_bootstrap(root / "review-bootstrap.json", mounts)
        return ["--bootstrap", str(bootstrap), "--database", str(database), *catalogue]
    if case != "C3":
        database.write_bytes(b"")
    config = root / "config.json"
    bootstrap_path = root / "review-bootstrap.json"
    environment = root / "environment.txt"
    if case in {"C5", "C7"}:
        config.write_text("{", encoding="utf-8")
        bootstrap_path.write_text("{", encoding="utf-8")
    if case == "C12":
        write_environment(environment, f"{ORIGIN_VARIABLE}=http://secret.test/path")
    if case == "C13":
        environment.write_bytes(b"\xff")
    if case == "C15":
        write_environment(
            environment,
            f"{ORIGIN_VARIABLE}=http://localhost:8080",
            "secret second line",
        )
    if case == "C16":
        write_environment(
            environment,
            f"{ORIGIN_VARIABLE}=http://secret.test",
            f"{ORIGIN_VARIABLE}=http://localhost:8080",
        )
    settings = {
        "C1": ["--config", str(config), "--bootstrap", str(bootstrap_path)],
        "C11": ["--environment", str(environment)],
        "C12": ["--environment", str(environment)],
        "C13": ["--environment", str(environment)],
        "C14": ["--environment", str(environment), "--bootstrap", str(bootstrap_path)],
        "C15": ["--environment", str(environment)],
        "C16": ["--environment", str(environment)],
        "C2": [],
        "C3": ["--config", str(config)],
        "C4": ["--config", str(config)],
        "C5": ["--config", str(config)],
        "C6": ["--bootstrap", str(bootstrap_path)],
        "C7": ["--bootstrap", str(bootstrap_path)],
    }[case]
    return [*settings, "--database", str(database), *catalogue]
