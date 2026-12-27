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
        lambda *_args, **_kwargs: FakeCapabilityObserver("c" * 64),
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
    *,
    startup: bool = False,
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
            startup=startup,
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
    activity = repository.field_effect_activity_data(1, include_events=False)
    assert [] == activity["consented_libraries"]
    assert [
        {"connection": CONNECTION, "library": LIBRARY, "reason": "library_changed"}
    ] == activity["lapsed_consents"]


def test_a_new_address_for_the_same_library_keeps_permission(
    environment: tuple[Path, SQLiteMetadataReportRepository],
) -> None:
    root, repository = environment
    configuration = _pipeline_configuration()
    _compose(root, repository, configuration)
    repository.grant_field_effect_consents(CONNECTION, (LIBRARY,), DESTINATIONS, 10)

    moved = _compose(
        root,
        repository,
        _pointed(configuration, endpoint="https://nas.example.invalid"),
    )

    assert moved.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)
    activity = repository.field_effect_activity_data(1, include_events=False)
    assert [] == activity["lapsed_consents"]


def test_permission_given_again_binds_the_new_library_and_retires_the_old(
    environment: tuple[Path, SQLiteMetadataReportRepository],
) -> None:
    root, repository = environment
    configuration = _pipeline_configuration()
    _compose(root, repository, configuration)
    (before,) = repository.grant_field_effect_consents(
        CONNECTION, (LIBRARY,), DESTINATIONS, 10
    )
    elsewhere = _pointed(configuration, library_id="library-2")
    application = _compose(root, repository, elsewhere)

    (after,) = repository.grant_field_effect_consents(
        CONNECTION, (LIBRARY,), DESTINATIONS, 20
    )

    assert after.consent_id != before.consent_id
    assert not repository.field_effect_consent_is_current(before)
    assert repository.field_effect_consent_is_current(after)
    assert application.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)
    assert [(CONNECTION, LIBRARY, "library-2", 20)] == repository._connection.execute(
        "SELECT connection_name,library_name,library_id,bound_at "
        "FROM field_effect_consent_libraries"
    ).fetchall()
    # Pointing back at the first library now needs permission again too.
    back = _compose(root, repository, configuration)
    assert not back.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)


def test_pointing_back_before_any_new_grant_finds_the_permission_again(
    environment: tuple[Path, SQLiteMetadataReportRepository],
) -> None:
    """The permission was given for the first library, so it applies there
    again: nothing was withdrawn, only read against another library."""
    root, repository = environment
    configuration = _pipeline_configuration()
    _compose(root, repository, configuration)
    repository.grant_field_effect_consents(CONNECTION, (LIBRARY,), DESTINATIONS, 10)
    _compose(root, repository, _pointed(configuration, library_id="library-2"))

    back = _compose(root, repository, configuration)

    assert back.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)


def test_an_upgrade_keeps_permission_and_binds_it_to_the_library_it_ran_with(
    environment: tuple[Path, SQLiteMetadataReportRepository],
) -> None:
    """A permission an earlier build kept has no binding. The first start of
    this build binds it, so it keeps writing, and a later change to another
    library lapses it even though nothing was written in between."""
    root, repository = environment
    configuration = _pipeline_configuration()
    repository.grant_field_effect_consents(CONNECTION, (LIBRARY,), DESTINATIONS, 10)
    repository._connection.execute("DELETE FROM field_effect_consent_libraries")

    started = _compose(root, repository, configuration, startup=True)

    assert started.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)
    elsewhere = _compose(
        root, repository, _pointed(configuration, library_id="library-2")
    )
    assert not elsewhere.destinations_consented(CONNECTION, LIBRARY, DESTINATIONS)
    activity = repository.field_effect_activity_data(1, include_events=False)
    assert [
        {"connection": CONNECTION, "library": LIBRARY, "reason": "library_changed"}
    ] == activity["lapsed_consents"]
