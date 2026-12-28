"""Each start settles the charges the last stop cut off, before anything can
send a question; a Settings cutover leaves the running process's charges
alone (ADR-0120)."""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
)
from mechanical_librarian.application.configuration import ReportLimits
from mechanical_librarian.application.reviewer_access import OpenedQuestion
from mechanical_librarian.bootstrap import composition
from tests.support.store_runtime import quiet_store_runtime


def _open_charge(store: ReviewerAccessStore, worst_case: int) -> None:
    opened = store.open_question(
        "cover_observation",
        "openrouter",
        "example/vision",
        1,
        50_000,
        100,
        worst_case,
        early=False,
    )
    assert isinstance(opened, OpenedQuestion)


def _ledger(database: Path) -> tuple[int, list[tuple[int, int, int]]]:
    """The open charges and each month's questions, unconfirmed questions
    and unconfirmed amount, read beside the running process."""
    check = sqlite3.connect(database)
    try:
        [(open_charges,)] = check.execute(
            "SELECT count(*) FROM reviewer_open_charges"
        ).fetchall()
        return open_charges, check.execute(
            "SELECT questions,unconfirmed_questions,unconfirmed FROM reviewer_spending"
        ).fetchall()
    finally:
        check.close()


def test_a_managed_start_settles_a_cut_off_charge_and_a_cutover_does_not() -> None:
    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
    ):
        _open_charge(runtime.control.reviewer_access_store(), 5_000)
        assert _ledger(runtime.database) == (1, [])
        seen = []
        built = composition.compose_review_application

        def check(**kwargs):
            # The application that sends questions is not built yet.
            seen.append(_ledger(runtime.database))
            return built(**kwargs)

        with patch.object(composition, "compose_review_application", side_effect=check):
            runtime.start()
        assert seen == [(0, [(1, 1, 5_000)])]

        # A question of the running process is in flight as Settings cut over.
        _open_charge(runtime.control.reviewer_access_store(), 7_000)
        assert runtime.activation is not None
        candidate, _review = composition.compose_store_runtime_generation(
            runtime.bootstrap,
            runtime.database,
            runtime.root / "catalogue.sqlite",
            runtime.root / "artifacts",
            repository_authority=runtime.control.authority,
            operation_admission=runtime.admission,
            authority_snapshot=runtime.control.owner_settings_store().activate_runtime(),
            activation=runtime.activation,
        )
        try:
            assert _ledger(runtime.database) == (1, [(1, 1, 5_000)])
        finally:
            candidate.close()


class _Stop(RuntimeError):
    pass


def test_a_file_mode_start_settles_a_cut_off_charge_first(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    ledger = composition.open_repository(database)
    _open_charge(ledger.reviewer_access_store(), 5_000)
    repository = Mock()
    repository.reviewer_access_store.return_value = ledger.reviewer_access_store()
    review = Mock(
        tls_certificate_file=None,
        tls_private_key_file=None,
        diagnostic_timings_enabled=False,
        owner_password_hash_file="/synthetic/owner.hash",
    )
    configuration = SimpleNamespace(
        review=review,
        connections=(),
        providers=(),
        libraries=(),
        mounts=(),
        limits=ReportLimits(),
    )
    (tmp_path / "private").mkdir(mode=0o700)
    stand_ins = {
        name: Mock()
        for name in (
            "CoverArtifactStore",
            "open_catalogue",
            "batch_catalogue_fingerprint",
            "_load_batch_credentials",
            "file_settings_projection",
            "FileOwnerSettingsRepository",
            "OwnerSettingsOperations",
            "SQLiteProviderRecoveryStore",
            "_compose_reviewer_access",
            "_provider_pacers",
            "_compose_cover_considerations",
            "_compose_cover_taste",
            "_provider_throttling_reader",
            "_compose_owner_search",
            "_open_review_session_store",
            "open_cover_download_store",
            "create_review_pipeline",
        )
    }
    stand_ins["load_owner_password_binding"] = Mock(
        return_value=(Mock(), Mock(), Mock())
    )
    seen = []

    def check(**_kwargs: object) -> None:
        # The application that sends questions is not built yet.
        seen.append(_ledger(database))
        raise _Stop

    try:
        with (
            patch.object(
                composition, "load_configuration_file", return_value=configuration
            ),
            patch.multiple(composition, **stand_ins),
            patch.object(composition, "open_repository", return_value=repository),
            patch.object(composition, "compose_review_application", side_effect=check),
            pytest.raises(_Stop),
        ):
            composition.run_review_server(
                tmp_path / "config.json",
                database,
                tmp_path / "catalogue.sqlite3",
                tmp_path / "artifacts",
                "127.0.0.1",
                18444,
            )
    finally:
        ledger.close()
    assert seen == [(0, [(1, 1, 5_000)])]
