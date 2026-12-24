"""Write permission is given for one Audiobookshelf library (ADR-0039).

The owner grants write permission for a library the product reads from one
Audiobookshelf library. Pointing that library at another Audiobookshelf
library, on the same server or another one, leaves the permission behind: no
write reaches the new library until the owner gives permission again.
Reaching the same library at a new address keeps it.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest

from mechanical_librarian.adapters.field_effect_fakes import (
    FakeCapabilityObserver,
    FakeTargetService,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.bootstrap import composition
from tests.support.preparation_pipeline import _pipeline_configuration

CONNECTION = "primary"
LIBRARY = "ebooks"
DESTINATIONS = ("title",)


@pytest.fixture
def environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, SQLiteMetadataReportRepository]]:
    monkeypatch.setattr(
        composition,
        "compose_audiobookshelf_field_effect_target",
        lambda *_args, **_kwargs: FakeTargetService(),
    )
    monkeypatch.setattr(
        composition,
        "compose_audiobookshelf_field_effect_capabilities",
        lambda *_args, **_kwargs: FakeCapabilityObserver(frozenset(DESTINATIONS)),
    )
    (tmp_path / "private").mkdir(mode=0o700)
    repository = open_repository(tmp_path / "reports.sqlite")
    try:
        yield tmp_path, repository
    finally:
        repository.close()


def _compose(
    root: Path,
    repository: SQLiteMetadataReportRepository,
    configuration: ApplicationConfiguration,
) -> ContinuousGuardedApplication:
    recovery = composition.SQLiteProviderRecoveryStore.open(
        root / "guarded-provider-recovery.sqlite"
    )
    try:
        return composition.compose_continuous_guarded_application(
            configuration,
            repository,
            root / "reports.sqlite",
            root / "guarded-artifacts",
            Mock(),
            private_root=root / "private",
            provider_recovery=recovery,
        )
    finally:
        recovery.close()


def _pointed(
    configuration: ApplicationConfiguration,
    *,
    library_id: str | None = None,
    endpoint: str | None = None,
) -> ApplicationConfiguration:
    connections = tuple(
        dataclasses.replace(value, endpoint=endpoint or value.endpoint)
        for value in configuration.connections
    )
    libraries = tuple(
        dataclasses.replace(value, library_id=library_id or value.library_id)
        for value in configuration.libraries
    )
    return dataclasses.replace(
        configuration, connections=connections, libraries=libraries
    )


def test_permission_stays_behind_when_the_library_points_elsewhere(
    environment: tuple[Path, SQLiteMetadataReportRepository],
) -> None:
    root, repository = environment
    configuration = _pipeline_configuration()
    granted = _compose(root, repository, configuration)
    repository.grant_field_effect_consents(CONNECTION, (LIBRARY,), DESTINATIONS, 10)
    assert granted.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)

    elsewhere = _compose(
        root,
        repository,
        _pointed(
            configuration,
            library_id="library-on-another-server",
            endpoint="https://another.example.invalid",
        ),
    )

    assert not elsewhere.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)
