from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any, cast
from unittest.mock import ANY, MagicMock, Mock, patch

import pytest

from mechanical_librarian.adapters.operational_evidence import (
    LocalTimingStore,
    SupportBundle,
)
from mechanical_librarian.adapters.persistence import ledger_migrations, schema
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.cover_downloads import (
    open_cover_download_store,
)
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerMigration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.provider_responses import (
    open_provider_response_store,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    open_reviewer_answer_store,
)
from mechanical_librarian.adapters.private_recovery import PrivateCoverRecoveryStore
from mechanical_librarian.application import operations
from mechanical_librarian.application.configuration import (
    ConfigurationError,
    ReviewBootstrapUnavailable,
)
from mechanical_librarian.application.metadata_report import (
    LedgerAltered,
    LedgerFromNewerBuild,
    LedgerRebuildRequired,
    MetadataReportError,
    PersistedStateRefusal,
    provider_observation,
)
from mechanical_librarian.application.operations import (
    MAX_INCIDENTS,
    MAX_SUPPORT_BYTES,
    MAX_TIMINGS,
    NEEDS_OWNER,
    OPERATIONAL_STATUS_SCHEMA,
    Incident,
    OperationalStatus,
    OperationsError,
    ProviderRecoveryUnavailable,
    StageTimer,
    StageTiming,
    aggregate_incidents,
    needs_owner,
    provider_recovery_incidents,
    support_preparation_incidents,
)
from mechanical_librarian.application.review_application import (
    provider_throttling_view,
)
from mechanical_librarian.bootstrap import container
from mechanical_librarian.domain.field_effect import (
    EffectAuthority,
    EffectConsent,
    FieldEffectPlan,
)
from mechanical_librarian.domain.setup_state import claim_token_digest
from mechanical_librarian.infrastructure.first_boot import FirstBootError, FirstBootMode
from mechanical_librarian.infrastructure.settings_authority import (
    INVALID_VARIABLE,
    MISSING_ORIGIN,
    ORIGIN_VARIABLE,
    REVIEW_BOOTSTRAP_PATH,
    VARIABLE_PREFIX,
)
from mechanical_librarian.interfaces.web.upgrade_waiting import ResetPending, Waiting
from tests.support.ledger_chain import chain
from tests.support.ledger_partition import rewrite
from tests.support.refused_identities import (
    PROVIDER,
    _candidate,
    _refused_lane,
    _report,
)
from tests.support.store_set_aside import BUILDERS as SET_ASIDE_BUILDERS
from tests.support.store_set_aside import PATHS as SET_ASIDE_PATHS
from tests.support.store_set_aside import _catalogue_earlier


def _plan() -> FieldEffectPlan:
    authority = EffectAuthority(
        "human_decision_" + "a" * 64,
        "review_case_" + "b" * 64,
        "c" * 64,
        "fake_service",
        "human",
        "candidate",
        None,
        None,
    )
    consent = EffectConsent.create(
        connection="connection",
        library="library",
        destination="cover",
        envelope_identity="a" * 64,
        granted_at=1,
    )
    return FieldEffectPlan.create(
        connection="connection",
        library="library",
        work_id="work",
        destination="cover",
        pre_value=None,
        desired_value="cover_" + "d" * 64,
        target_fingerprint="c" * 64,
        target_version="version",
        dependency_digests=("e" * 64,),
        authority=authority,
        consent=consent,
        capability_digest="a" * 64,
        created_at=1,
    )


def test_container_entrypoint_initializes_only_absent_exact_current_stores() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)

        def interrupt_before_kickoff(*_args: object, **_kwargs: object) -> None:
            repository = container.open_repository(root / "application.sqlite3")
            try:
                repository.setup_state_store().initialize(claim_token_digest("t" * 43))
            finally:
                repository.close()

        with (
            patch.object(container, "DATA", root),
            patch.object(container, "CONFIG", root / "config.json"),
            patch.object(container, "DATABASE", root / "application.sqlite3"),
            patch.object(container, "CATALOGUE", root / "catalogue.sqlite3"),
            patch.object(container, "ARTIFACTS", root / "artifacts"),
            patch.object(
                container, "ending_on_stop", side_effect=contextlib.nullcontext
            ) as ending_on_stop,
            patch.object(
                container,
                "run_review_server",
                side_effect=interrupt_before_kickoff,
            ) as serve,
        ):
            container.main([])
            serve.assert_called_once_with(
                root / "config.json",
                root / "application.sqlite3",
                root / "catalogue.sqlite3",
                root / "artifacts",
                "0.0.0.0",
                8443,
                first_boot_mode=FirstBootMode.INITIALIZE_SETUP,
                repository=None,
                start_page=None,
            )
            # No reviewer directory is made since Codex was removed (#2056).
            assert {value.name for value in root.iterdir()} == {
                "application.sqlite3",
            }
            serve.reset_mock(side_effect=True)
            container.main([])
            serve.assert_called_once_with(
                root / "config.json",
                root / "application.sqlite3",
                root / "catalogue.sqlite3",
                root / "artifacts",
                "0.0.0.0",
                8443,
                first_boot_mode=FirstBootMode.RESUME_SETUP,
                repository=None,
                start_page=None,
            )
            assert ending_on_stop.call_count == 2
        assert root.stat().st_mode & 0o777 == 0o700


def _patched_volume(root: Path) -> Any:
    return patch.multiple(
        container,
        DATA=root,
        CONFIG=root / "config.json",
        DATABASE=root / "application.sqlite3",
        CATALOGUE=root / "catalogue.sqlite3",
        ARTIFACTS=root / "artifacts",
    )


_LEDGERS = Path(__file__).parents[1] / "fixtures" / "ledger"
_PLAIN_ONLY = "DROP INDEX review_cases_report"
_CLAIM = claim_token_digest("t" * 43)


def _claimed(database: Path) -> None:
    repository = open_repository(database)
    try:
        repository.setup_state_store().initialize(_CLAIM)
    finally:
        repository.close()


def _sql(statement: str) -> Callable[[Path], None]:
    def change(database: Path) -> None:
        open_repository(database).close()
        connection = sqlite3.connect(database)
        try:
            connection.executescript(statement)
        finally:
            connection.close()

    return change


def _another_build(database: Path) -> None:
    open_repository(database).close()
    rewrite(
        database, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
    )


def _newer_ledger(database: Path) -> None:
    open_repository(database).close()
    rewrite(
        database,
        "UPDATE ledger_meta SET "
        f"ledger_format_version={schema.LEDGER_FORMAT_VERSION + 1}",
    )


def _earlier_ledger(version: int) -> Callable[[Path], None]:
    def copy(database: Path) -> None:
        shutil.copyfile(_LEDGERS / f"v{version}.sqlite3", database)
        database.chmod(0o600)

    return copy


def _claimed_of_another_build(database: Path) -> None:
    _claimed(database)
    rewrite(
        database, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
    )


def _claimed_plain_only(database: Path) -> None:
    _claimed(database)
    _sql(_PLAIN_ONLY)(database)


_SETUP = FirstBootMode.INITIALIZE_SETUP
_RESUME = FirstBootMode.RESUME_SETUP
# (case, the volume before the start, what the start does in store mode:
# a first-boot mode it serves in, a waiting reason, or the failure it raises)
_START_CASES: list[tuple[str, Callable[[Path], None] | None, object]] = [
    ("absent", None, _SETUP),
    ("exact", lambda database: open_repository(database).close(), _SETUP),
    ("plain_only", _sql(_PLAIN_ONLY), _SETUP),
    ("derived_of_another_build", _another_build, _SETUP),
    ("earlier_ledger_v3", _earlier_ledger(3), FirstBootMode.NORMAL),
    ("earlier_ledger_v4", _earlier_ledger(4), FirstBootMode.NORMAL),
    ("newer_ledger", _newer_ledger, Waiting.NEWER_BUILD),
    ("no_ledger_meta", _sql("DROP TABLE ledger_meta"), LedgerRebuildRequired),
    (
        "altered_ledger_object",
        _sql("DROP TRIGGER owner_authored_descriptions_no_update"),
        LedgerAltered,
    ),
    (
        "altered_derived_object",
        _sql("CREATE TABLE planted(value TEXT)"),
        _SETUP,
    ),
    ("setup_claimed_of_another_build", _claimed_of_another_build, _RESUME),
    ("setup_claimed", _claimed, _RESUME),
    ("setup_claimed_plain_only", _claimed_plain_only, _RESUME),
]


# The starts that regenerate and migrate before serving (#2155).
_REGENERATED = frozenset(
    {
        "derived_of_another_build",
        "earlier_ledger_v3",
        "earlier_ledger_v4",
        "altered_derived_object",
        "setup_claimed_of_another_build",
    }
)


@pytest.mark.parametrize("mode", ["file", "store"], ids=["file", "store"])
@pytest.mark.parametrize(
    ("case", "prepare", "expected"),
    _START_CASES,
    ids=[case for case, _, _ in _START_CASES],
)
def test_the_start_matrix(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    mode: str,
    case: str,
    prepare: Callable[[Path], None] | None,
    expected: object,
) -> None:
    """Every start runs the upgrade first, in file and store mode: plain
    indexes are updated and the server starts as before; a start that cannot
    go ahead serves the waiting page instead, with the database unchanged and
    no exit; a clean rebuild and an altered ledger object refuse with one line
    (#2163, #2379). A derived partition of another build and an earlier ledger are
    regenerated and migrated, then served (#2155). The fake server opens the database as the real one does."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    database = root / "application.sqlite3"
    if mode == "file":
        (root / "config.json").write_text("{}", encoding="utf-8")
    if prepare is not None:
        prepare(database)
    before = sorted(os.listdir(root))
    digest = database.read_bytes() if database.exists() else None
    waiting = expected if type(expected) is Waiting else None
    refusal = expected if isinstance(expected, type) else None
    served: object = FirstBootMode.FILE if mode == "file" else expected
    # A finished store-mode install is handed on open, as it was checked.
    handed = served is FirstBootMode.NORMAL

    def server(*_arguments: object, repository: object, **_keywords: object) -> None:
        if handed:
            assert type(repository) is SQLiteMetadataReportRepository
            repository.owner_settings_store().activate_runtime()
        else:
            assert repository is None
            open_repository(database, create=True, recover_stale_bindings=True).close()

    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server", side_effect=server) as serve,
        patch.object(container, "serve_upgrade_waiting") as page,
    ):
        if refusal in (LedgerRebuildRequired, LedgerAltered):
            with pytest.raises(SystemExit) as exited:
                container.main([])
            assert exited.value.code == str(cast(type[Exception], refusal)())
        else:
            container.main([])
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    if waiting is not None:
        page.assert_called_once_with(root / "config.json", "0.0.0.0", 8443, waiting)
        serve.assert_not_called()
        assert database.read_bytes() == digest
        assert sorted(os.listdir(root)) == before
        assert events == [{"event": "upgrade_waiting", "reason": waiting.value}]
        return
    page.assert_not_called()
    if refusal is not None:
        assert database.read_bytes() == digest
        return
    serve.assert_called_once_with(
        root / "config.json",
        database,
        root / "catalogue.sqlite3",
        root / "artifacts",
        "0.0.0.0",
        8443,
        first_boot_mode=served,
        repository=ANY if handed else None,
        start_page=None,
    )
    open_repository(database).close()
    updated = case.endswith("plain_only")
    regenerated = case in _REGENERATED
    assert sorted(os.listdir(root)) == sorted(
        {*before, "application.sqlite3"}
        | ({"regeneration-backup"} if updated or regenerated else set())
    )
    # An update and a regeneration log, after the line admission logs
    # before its check (#2574); a start that needs neither does not.
    checking = {"event": "derived_regeneration", "outcome": "checking"}
    assert events == (
        [checking, {"event": "derived_index_update", "outcome": "updated", "tables": 1}]
        if updated
        else [
            checking,
            {"event": "derived_regeneration", "outcome": "started"},
            {"event": "derived_regeneration", "outcome": "regenerated"},
        ]
        if regenerated
        else []
    )


@pytest.mark.parametrize("mode", ["file", "store"], ids=["file", "store"])
def test_a_start_sets_stores_of_another_schema_aside_before_serving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: str
) -> None:
    """Each store of an earlier schema is moved aside, logged once, and the
    server's real openers then create fresh ones (#2202). In store mode the
    catalogue never refused a start; Library was unavailable instead."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "private").mkdir(mode=0o700)
    database = root / "application.sqlite3"
    if mode == "file":
        (root / "config.json").write_text("{}", encoding="utf-8")
    open_repository(database).close()
    for store, path in SET_ASIDE_PATHS.items():
        SET_ASIDE_BUILDERS[store]["earlier"](root / path)
        (root / path).chmod(0o600)

    def server(*_arguments: object, **_keywords: object) -> None:
        open_repository(database, create=True, recover_stale_bindings=True).close()
        open_catalogue(root / "catalogue.sqlite3", create=True).close()
        SQLiteProviderRecoveryStore.open(
            root / "private" / "provider-recovery.sqlite"
        ).close()
        SQLiteReviewSessionRepository.open(
            root / "private" / "review-sessions.sqlite"
        ).close()
        # The kept answers' openers degrade instead of refusing (#2244).
        for opener, store in (
            (open_provider_response_store, "provider_responses"),
            (open_reviewer_answer_store, "reviewer_answers"),
            (open_cover_download_store, "cover_downloads"),
        ):
            opened = opener(root / SET_ASIDE_PATHS[store])
            assert opened is not None
            opened.close()

    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server", side_effect=server) as serve,
        patch.object(container, "serve_upgrade_waiting") as page,
    ):
        container.main([])
    page.assert_not_called()
    assert serve.call_args.kwargs == {
        "first_boot_mode": FirstBootMode.FILE if mode == "file" else _SETUP,
        "repository": None,
        "start_page": None,
    }
    folders = sorted(os.listdir(root / "set-aside"))
    assert [folder.rsplit("-", 3)[0] for folder in folders] == sorted(SET_ASIDE_PATHS)
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        {"event": "store_set_aside", "store": store} for store in SET_ASIDE_PATHS
    ]


def test_a_clean_rebuild_whose_kept_cover_store_is_set_aside_starts_setup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A clean rebuild that kept the reviewer's answers and a cover-download
    database of an earlier schema (#2244): the start moves the cover store
    aside, keeps the reviewer's, and first-run setup starts."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "private").mkdir(mode=0o700)
    for store, case in (("cover_downloads", "earlier"), ("reviewer_answers", "exact")):
        SET_ASIDE_BUILDERS[store][case](root / SET_ASIDE_PATHS[store])
        (root / SET_ASIDE_PATHS[store]).chmod(0o600)
    cover = (root / SET_ASIDE_PATHS["cover_downloads"]).read_bytes()
    reviewer = (root / SET_ASIDE_PATHS["reviewer_answers"]).read_bytes()

    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server") as serve,
        patch.object(container, "serve_upgrade_waiting") as page,
    ):
        container.main([])

    page.assert_not_called()
    assert serve.call_args.kwargs == {
        "first_boot_mode": _SETUP,
        "repository": None,
        "start_page": None,
    }
    assert sorted(os.listdir(root)) == ["private", "set-aside"]
    (folder,) = os.listdir(root / "set-aside")
    assert folder.startswith("cover_downloads-")
    assert (
        root / "set-aside" / folder / "cover-downloads.sqlite"
    ).read_bytes() == cover
    assert os.listdir(root / "private") == ["reviewer-answers.sqlite"]
    assert (root / SET_ASIDE_PATHS["reviewer_answers"]).read_bytes() == reviewer
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        {"event": "store_set_aside", "store": "cover_downloads"}
    ]


def test_the_set_aside_runs_after_the_upgrade_and_only_when_it_goes_ahead(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    calls = Mock()
    calls.upgrade_on_start.return_value = None
    calls.set_aside_stores.return_value = None
    calls.select_first_boot_mode.return_value = FirstBootMode.FILE
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "upgrade_on_start", calls.upgrade_on_start),
        patch.object(container, "set_aside_stores", calls.set_aside_stores),
        patch.object(container, "select_first_boot_mode", calls.select_first_boot_mode),
        patch.object(container, "run_review_server"),
        patch.object(container, "serve_upgrade_waiting") as page,
    ):
        container.main([])
        assert [name for name, *_ in calls.mock_calls] == [
            "upgrade_on_start",
            "set_aside_stores",
            "select_first_boot_mode",
        ]
        calls.set_aside_stores.assert_called_once_with(
            root,
            grace_seconds=container.STOP_GRACE_SECONDS,
            clock_stepped=container.process_clock_stepped,
        )
        calls.reset_mock()
        calls.upgrade_on_start.return_value = Waiting.NEWER_BUILD
        container.main([])
        assert [name for name, *_ in calls.mock_calls] == ["upgrade_on_start"]
        page.assert_called_once_with(
            root / "config.json", "0.0.0.0", 8443, Waiting.NEWER_BUILD
        )
        page.reset_mock()
        calls.reset_mock()
        calls.upgrade_on_start.return_value = None
        calls.set_aside_stores.return_value = Waiting.IN_USE
        container.main([])
        page.assert_called_once_with(
            root / "config.json", "0.0.0.0", 8443, Waiting.IN_USE
        )
        calls.select_first_boot_mode.assert_not_called()


@pytest.mark.parametrize("ending", [None, SystemExit(0)], ids=["returns", "stopped"])
def test_the_server_runs_inside_the_freed_memory_trim(
    tmp_path: Path, ending: SystemExit | None
) -> None:
    """The trim starts before the server and stops after it, however it ends;
    the upgrade waiting page runs without one (#2255)."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    steps: list[str] = []

    @contextmanager
    def trimming() -> Iterator[None]:
        steps.append("trim")
        try:
            yield
        finally:
            steps.append("stop")

    def server(*_arguments: object, **_keywords: object) -> None:
        steps.append("serve")
        if ending is not None:
            raise ending

    with (
        _patched_volume(root),
        patch("signal.signal"),
        patch.object(container, "upgrade_on_start", return_value=None),
        patch.object(container, "set_aside_stores", return_value=None),
        patch.object(container, "select_first_boot_mode"),
        patch.object(container, "returning_freed_memory", trimming),
        patch.object(container, "run_review_server", side_effect=server),
        nullcontext() if ending is None else pytest.raises(SystemExit),
    ):
        container.main([])
    assert steps == ["trim", "serve", "stop"]
    steps.clear()
    with (
        _patched_volume(root),
        patch("signal.signal"),
        patch.object(container, "upgrade_on_start", return_value=Waiting.IN_USE),
        patch.object(container, "returning_freed_memory", trimming),
        patch.object(container, "serve_upgrade_waiting") as page,
    ):
        container.main([])
    page.assert_called_once()
    assert steps == []


def test_a_start_after_a_rebuild_has_its_own_trim(tmp_path: Path) -> None:
    """The start whose open refuses the database ends its trim before the
    rebuild; the start after the rebuild gets a new one (#2255)."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    steps: list[str] = []

    @contextmanager
    def trimming() -> Iterator[None]:
        steps.append("trim")
        try:
            yield
        finally:
            steps.append("stop")

    def server(*_arguments: object, **_keywords: object) -> None:
        steps.append("serve")
        if steps.count("serve") == 1:
            raise MetadataReportError("refused")

    def rebuild(*_arguments: object, **_keywords: object) -> bool:
        steps.append("rebuild")
        return True

    with (
        _patched_volume(root),
        patch("signal.signal"),
        patch.object(container, "upgrade_on_start", return_value=None),
        patch.object(container, "set_aside_stores", return_value=None),
        patch.object(container, "select_first_boot_mode"),
        patch.object(
            container.SQLiteRegenerationStore,
            "open_refuses",
            side_effect=[True, False],
        ),
        patch.object(container, "rebuild_refused_on_start", rebuild),
        patch.object(container, "returning_freed_memory", trimming),
        patch.object(container, "run_review_server", side_effect=server),
    ):
        container.main([])
    assert steps == ["trim", "serve", "stop", "rebuild", "trim", "serve", "stop"]


@pytest.mark.parametrize(
    "refusal",
    [LedgerRebuildRequired, LedgerFromNewerBuild],
    ids=["clean_rebuild", "newer_ledger"],
)
def test_container_file_mode_prints_one_refusal_line_and_exits_1(
    tmp_path: Path, refusal: type[PersistedStateRefusal]
) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "config.json").write_text("{}", encoding="utf-8")
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server", side_effect=refusal()),
        pytest.raises(SystemExit) as raised,
    ):
        container.main([])
    assert raised.value.code == str(refusal())


_LEDGER_ALTERED = (
    "The database's records do not match this build, so nothing was changed. "
    "Start the build that made it, or restore your backup of /data."
)


@pytest.mark.parametrize(
    "change",
    [
        "ALTER TABLE owner_links ADD COLUMN planted TEXT",
        "DROP TABLE owner_links",
        "DROP TRIGGER owner_links_validate_insert",
    ],
    ids=["altered_table", "dropped_table", "dropped_trigger"],
)
def test_container_start_on_an_altered_ledger_prints_one_line_and_changes_nothing(
    tmp_path: Path, change: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start on a database whose ledger was altered by hand stops with the
    line regenerate-derived prints for it, not a traceback (#2379), before
    a companion store of another schema is moved aside."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    database = root / "application.sqlite3"
    _claimed(database)
    connection = sqlite3.connect(database)
    try:
        connection.executescript(change)
    finally:
        connection.close()
    catalogue = root / "catalogue.sqlite3"
    _catalogue_earlier(catalogue)
    before = sorted(os.listdir(root)), database.read_bytes(), catalogue.read_bytes()
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server") as serve,
        patch.object(container, "serve_upgrade_waiting") as page,
        pytest.raises(SystemExit) as raised,
    ):
        container.main([])
    assert raised.value.code == _LEDGER_ALTERED
    assert raised.value.__suppress_context__
    serve.assert_not_called()
    page.assert_not_called()
    after = sorted(os.listdir(root)), database.read_bytes(), catalogue.read_bytes()
    assert after == before


def test_container_start_on_an_unreadable_configuration_file_prints_one_line(
    tmp_path: Path,
) -> None:
    """File mode whose /data/config.json is not valid settings (#2379's
    related case): one line, no traceback."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "config.json").write_text("{", encoding="utf-8")
    (root / "config.json").chmod(0o600)
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        pytest.raises(SystemExit) as raised,
    ):
        container.main([])
    assert raised.value.code == container.CONFIGURATION_UNREADABLE
    assert raised.value.__suppress_context__


def test_container_start_without_readable_setup_settings_prints_one_line(
    tmp_path: Path,
) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(
            container,
            "run_review_server",
            side_effect=ReviewBootstrapUnavailable("review bootstrap is unavailable"),
        ),
        pytest.raises(SystemExit) as raised,
    ):
        container.main([])
    assert raised.value.code == container.SETUP_SETTINGS_UNREADABLE
    assert raised.value.__suppress_context__


@pytest.mark.parametrize(
    ("origin", "expected"),
    [
        (None, MISSING_ORIGIN.format(variable=ORIGIN_VARIABLE)),
        ("ftp://secret.test", INVALID_VARIABLE.format(variable=ORIGIN_VARIABLE)),
    ],
    ids=["unset", "unusable"],
)
def test_container_start_on_refused_setup_variables_prints_their_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: str | None,
    expected: str,
) -> None:
    """With no bootstrap file, the refusal of the compose.yaml variables is
    the container's one line: the variable to correct, never its value
    (#2370 after #2379)."""
    assert not os.path.lexists(REVIEW_BOOTSTRAP_PATH)
    for name in list(os.environ):
        if name.startswith(VARIABLE_PREFIX):
            monkeypatch.delenv(name)
    if origin is not None:
        monkeypatch.setenv(ORIGIN_VARIABLE, origin)
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        pytest.raises(SystemExit) as raised,
    ):
        container.main([])
    assert raised.value.code == expected
    assert "secret" not in str(raised.value.code)
    assert raised.value.__suppress_context__


@pytest.mark.parametrize(
    "contents",
    ["stray_file", "reviewer_folder_mode"],
    ids=["stray_file", "reviewer_folder_mode"],
)
def test_container_start_on_an_unrecognised_volume_prints_one_line(
    tmp_path: Path, contents: str
) -> None:
    """A store-mode volume that is neither empty, a clean rebuild's kept
    stores, a complete install nor a setup in progress stops with one line,
    not a traceback (fuzz history question 1)."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    if contents == "stray_file":
        (root / "lost+found").mkdir()
    else:
        (root / "reviewer").mkdir(mode=0o755)
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server") as serve,
        pytest.raises(SystemExit) as raised,
    ):
        container.main([])
    assert raised.value.code == container.VOLUME_UNRECOGNISED
    assert raised.value.__suppress_context__
    serve.assert_not_called()


@pytest.mark.parametrize(
    "error",
    [PermissionError(13, "denied"), TypeError("a defect")],
    ids=["unreadable_database", "defect"],
)
def test_container_keeps_the_cause_when_checking_the_volume_fails(
    tmp_path: Path, error: Exception
) -> None:
    """A failure while opening the stores is not "what is in /data": the
    start does not tell the owner to empty /data, and the cause stays."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "application.sqlite3").write_bytes(b"")
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "upgrade_on_start", return_value=None),
        patch.object(container, "set_aside_stores", return_value=None),
        patch.object(container, "open_repository", side_effect=error),
        patch.object(container, "run_review_server") as serve,
        pytest.raises(Exception) as raised,
    ):
        container.main([])
    assert not isinstance(raised.value, SystemExit)
    assert raised.value.__cause__ is error
    serve.assert_not_called()


def _owner_settings_locked() -> Exception:
    # What activating a complete store raises on a busy database.
    from mechanical_librarian.domain.owner_settings import OwnerSettingsError

    wrapped = OwnerSettingsError("owner settings are unavailable")
    wrapped.__cause__ = sqlite3.OperationalError("database is locked")
    return wrapped


@pytest.mark.parametrize(
    "error",
    [_owner_settings_locked(), PermissionError(13, "denied"), TypeError("a defect")],
    ids=["busy_database", "unreadable", "defect"],
)
def test_a_volume_with_a_database_is_never_told_to_be_emptied(
    tmp_path: Path, error: Exception
) -> None:
    """When /data holds the application database, a start that cannot tell
    it is complete or in setup does not tell the owner to empty /data: the
    probes cannot say whether the database is foreign or only failed to
    read (second review of #2423)."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    for name in ("application.sqlite3", "catalogue.sqlite3"):
        (root / name).write_bytes(b"")
    (root / "private").mkdir(mode=0o700)
    (root / "private" / "provider-recovery.sqlite").write_bytes(b"")
    repository = MagicMock()
    repository.owner_settings_store.return_value.activate_runtime.side_effect = error
    repository.setup_state_store.return_value.read.side_effect = error
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "upgrade_on_start", return_value=None),
        patch.object(container, "set_aside_stores", return_value=None),
        patch.object(container, "open_repository", return_value=repository),
        patch.object(container, "run_review_server") as serve,
        pytest.raises(Exception) as raised,
    ):
        container.main([])
    assert not isinstance(raised.value, SystemExit)
    serve.assert_not_called()


def test_a_reviewer_folder_beside_a_database_is_not_an_unrecognised_volume(
    tmp_path: Path,
) -> None:
    """A wrong reviewer folder on a volume with a database keeps the
    traceback rather than the empty-/data line."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "application.sqlite3").write_bytes(b"")
    (root / "reviewer").mkdir(mode=0o755)
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "upgrade_on_start", return_value=None),
        patch.object(container, "set_aside_stores", return_value=None),
        patch.object(container, "run_review_server") as serve,
        pytest.raises(Exception) as raised,
    ):
        container.main([])
    assert not isinstance(raised.value, SystemExit)
    serve.assert_not_called()


@pytest.mark.parametrize(
    ("vector", "kind"),
    [([], "file"), ([], "missing"), (["regenerate-derived"], "file")],
    ids=["start_on_a_file", "start_without_a_volume", "command_on_a_file"],
)
def test_container_on_an_unusable_data_volume_prints_one_line(
    tmp_path: Path, vector: list[str], kind: str
) -> None:
    """/data that is not a folder the container's user owns stops with one
    line naming that user, before anything is changed."""
    root = tmp_path / "data"
    if kind == "file":
        root.write_bytes(b"")
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server") as serve,
        pytest.raises(SystemExit) as raised,
    ):
        container.main(vector)
    assert raised.value.code == container.VOLUME_UNUSABLE.format(uid=os.geteuid())
    assert raised.value.__suppress_context__
    serve.assert_not_called()
    assert (root.read_bytes() == b"") if kind == "file" else not root.exists()


def test_container_on_a_read_only_data_volume_prints_the_same_line(
    tmp_path: Path,
) -> None:
    """Making /data private is the start's first change, so a volume mounted
    read-only is met there (#2285)."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(
            container.os, "chmod", side_effect=OSError(errno.EROFS, "read-only")
        ),
        pytest.raises(SystemExit) as raised,
    ):
        container.main([])
    assert raised.value.code == container.VOLUME_UNUSABLE.format(uid=os.geteuid())


def test_container_lets_another_configuration_failure_propagate(
    tmp_path: Path,
) -> None:
    """Only the two start-time reads have a line; a configuration failure
    raised later keeps its own report."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "config.json").write_text("{}", encoding="utf-8")
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(
            container,
            "run_review_server",
            side_effect=ConfigurationError("provider recovery store is unavailable"),
        ),
        pytest.raises(ConfigurationError),
    ):
        container.main([])


def test_container_lets_any_other_failure_propagate(tmp_path: Path) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    (root / "config.json").write_text("{}", encoding="utf-8")
    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(
            container,
            "run_review_server",
            side_effect=MetadataReportError("database is unavailable or incompatible"),
        ),
        pytest.raises(MetadataReportError),
    ):
        container.main([])


def test_image_and_compose_health_checks_allow_a_long_start_alike() -> None:
    """A start checks the whole database before it binds (#2492).

    The start period is what keeps a large library's start from being reported
    unhealthy, and the image and the Compose file each declare one: a container
    run either way must be given the same allowance.
    """

    root = Path(__file__).parents[2]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    compose = (root / "compose.yaml").read_text(encoding="utf-8")
    declared = dockerfile[dockerfile.index("\nHEALTHCHECK ") :]
    image = dict(re.findall(r"--([a-z-]+)=(\S+)", declared[: declared.index("CMD")]))
    block = compose[compose.index("    healthcheck:\n") :]
    composed = {
        name.replace("_", "-"): value
        for name, value in re.findall(
            r"^      ([a-z_]+): (\S+)$", block[: block.index("    #")], re.MULTILINE
        )
    }
    assert image == {
        "interval": "30s",
        "timeout": "10s",
        "start-period": "600s",
        "start-interval": "5s",
        "retries": "3",
    }
    assert composed == image


def test_container_definition_keeps_one_non_root_process_volume_and_port() -> None:
    root = Path(__file__).parents[2]
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    compose = (root / "compose.yaml").read_text(encoding="utf-8")
    assert "USER 65532:65532" in dockerfile
    assert (
        'ENTRYPOINT ["/opt/mechanical-librarian/bin/mechanical-librarian-container"]'
        in dockerfile
    )
    assert "uv sync --frozen --no-dev --no-editable" in dockerfile
    # The read-only, unprivileged container cannot write bytecode, so the
    # image carries it for the application and the standard library (#2324).
    assert dockerfile.count("-m compileall -q -f") == 2
    assert dockerfile.count("--invalidation-mode unchecked-hash") == 2
    assert "/opt/mechanical-librarian/lib" in dockerfile
    assert 'sysconfig.get_path("stdlib")' in dockerfile
    assert dockerfile.count("EXPOSE ") == 1
    # The server process uses at most two glibc arenas (#2255).
    assert "ENV MALLOC_ARENA_MAX=2\n" in dockerfile.rsplit("\nFROM ", 1)[1]
    assert "read_only: true" in compose
    assert "init: true" in compose
    assert "cap_drop:" in compose
    assert "mem_limit: 2g" in compose
    assert "memswap_limit: 2g" in compose
    assert "mem_limit: 1g" not in compose
    assert "memswap_limit: 1g" not in compose
    # The image carries no Codex or Bubblewrap, and Compose runs under
    # Docker's default seccomp profile (#2056).
    for removed in (
        "codex",
        "bwrap",
        "bubblewrap",
        "reviewer-build",
        "/opt/mechanical-librarian/reviewer",
    ):
        assert removed not in dockerfile.lower(), removed
        assert removed not in compose.lower(), removed
    assert "seccomp=" not in compose
    assert not (root / "config" / "seccomp").exists()
    assert compose.count("127.0.0.1:8080:8443") == 1
    assert compose.count("mechanical-librarian-data:/data") == 1
    # A compose-only install: the bootstrap is variables, not a mounted file.
    assert compose.count("ML_ORIGIN: http://localhost:8080") == 1
    assert "review-bootstrap.json" not in compose
    assert "/run/secrets" not in compose
    assert "stop_grace_period: 610s" in compose
    # A start waits as long for another holder of /data to stop (#2163).
    assert container.STOP_GRACE_SECONDS == 610


def test_container_lifecycle_qualifies_both_init_backed_application_runs() -> None:
    root = Path(__file__).parents[2]
    qualifier = (root / "scripts/qualify_container_lifecycle.py").read_text(
        encoding="utf-8"
    )
    assert qualifier.count('"--init",') == 2


def test_status_is_not_ready_until_exact_current_snapshot_opens_and_drains() -> None:
    calls = []
    timings = LocalTimingStore(Path("unused"), enabled=False)
    # `append` returns `None`, so the `or` always yields the snapshot dict; the
    # call is there to record that the snapshot was taken.
    service = OperationalStatus(
        snapshot=lambda: calls.append(True) or {"signals": []},  # type: ignore[func-returns-value]  # reason: the record-then-yield idiom is deliberate; the discarded None never reaches an assertion
        timings=timings,
    )
    assert not service.ready()
    service.start()
    assert service.ready()
    assert service.status()["summary"] == {
        "automatic_recovery": 0,
        "healthy": True,
        "needs_owner": False,
        "owner_action_required": 0,
    }
    service.begin_drain()
    assert not service.ready()
    assert service.status()["readiness"] == "draining"
    assert len(calls) >= 3


# Every (kind, cause) pair status can carry that is not work waiting on the
# owner (#2208): automatic recovery, the owner's own pause or suspension,
# ordinary review and the stops this unit leaves uncounted.
_NOT_OWNER_STOPS = (
    ("automatic_recovery", "preparation_failure"),
    ("automatic_recovery", "target_connection"),
    ("automatic_recovery", "write_connection"),
    ("automatic_recovery", "write_hold"),
    ("automatic_recovery", "write_field_unavailable"),
    ("field_suspended", "write_field_unavailable"),
    ("automatic_recovery", "in_progress"),
    ("automatic_recovery", "reconciliation"),
    ("field_suspended", "owner_pause"),
    ("field_suspended", "automatic_pause"),
    ("field_suspended", "owner_suspension"),
    ("category_suspended", "owner_suspension"),
    ("field_suspended", "authority_unavailable"),
    ("owner_action_required", "currentness_conflict"),
    ("authentication_failure", "provider_authentication"),
    ("healthy_activity", "planned"),
    ("backup_failure", "backup"),
    # A stopped write tried again by itself (#2245).
    ("automatic_recovery", "write_retry"),
    # A cleanup out of attempts, tried again once a day by itself (#2211).
    ("automatic_recovery", "cleanup_retry"),
    # A library check that can succeed the next time it runs (#2688).
    ("automatic_recovery", "response_unreadable"),
    ("automatic_recovery", "catalogue_unavailable"),
    ("automatic_recovery", "persistence"),
    ("automatic_recovery", "unknown"),
)


def _incident(kind: str, cause: str, index: int = 0) -> Incident:
    return Incident(f"incident:{kind}:{cause}:{index}", kind, cause, "runtime")


def test_needs_owner_names_each_owner_stop_and_nothing_else() -> None:
    assert NEEDS_OWNER == {
        ("owner_action_required", "preparation_restart_required"),
        ("authentication_failure", "target_connection"),
        ("owner_action_required", "preparation_failure"),
        ("authentication_failure", "provider_recovery"),
        ("owner_action_required", "provider_recovery"),
        ("field_suspended", "write_permission"),
        ("field_suspended", "automatic_suspension"),
        ("category_suspended", "automatic_suspension"),
        ("owner_action_required", "write_stopped"),
        ("owner_action_required", "library_too_large"),
        ("owner_action_required", "library_unavailable"),
        ("owner_action_required", "response_too_large"),
        ("owner_action_required", "write_failing"),
    }
    for kind, cause in NEEDS_OWNER:
        assert needs_owner([_incident(kind, cause)]), (kind, cause)
    for kind, cause in _NOT_OWNER_STOPS:
        assert not needs_owner([_incident(kind, cause)]), (kind, cause)
    assert not needs_owner([_incident(kind, cause) for kind, cause in _NOT_OWNER_STOPS])
    assert not needs_owner([])
    # Nothing produces a service incompatibility any more: a write it named
    # is tried again (#2245).
    with pytest.raises(OperationsError):
        _incident("service_incompatibility", "service_incompatibility")


def test_status_counts_an_owner_stop_past_the_incident_cut() -> None:
    """Healthy incidents sort before an owner stop; the summary still says it."""
    signals: list[dict[str, object]] = [
        {
            "kind": "healthy_activity",
            "cause": "planned",
            "scope": "field",
            "connection": "primary",
            "library": "books",
            "field": f"field-{index:03}",
        }
        for index in range(MAX_INCIDENTS + 6)
    ]
    signals.append(
        {
            "kind": "owner_action_required",
            "cause": "preparation_failure",
            "scope": "work",
            "diagnostic_reference": "prep-0123456789abcdef",
            "stage": "extraction",
            "code": "configuration",
            "attempt": 1,
        }
    )
    service = OperationalStatus(
        snapshot=lambda: {"signals": signals},
        timings=LocalTimingStore(Path("unused"), enabled=False),
    )
    service.start()
    status = service.status()
    assert status["schema_version"] == OPERATIONAL_STATUS_SCHEMA
    assert len(cast("list[object]", status["incidents"])) == MAX_INCIDENTS
    assert all(
        item["kind"] == "healthy_activity"
        for item in cast("list[dict[str, object]]", status["incidents"])
    )
    assert status["summary"] == {
        "automatic_recovery": 0,
        "healthy": False,
        "needs_owner": True,
        "owner_action_required": 1,
    }


def _rows(*rows: dict[str, object]) -> tuple[dict[str, object], ...]:
    """Provider recovery store rows, one per instance, library and source."""
    return tuple(
        {
            "connection": "hardcover-main",
            "adapter": "hardcover",
            "scope": "fiction",
            "state": "waiting",
            "next_eligible_at": 100,
            "reason": None,
            "deferred": 1,
            "waiting_since": None,
            **row,
        }
        for row in rows
    )


def test_provider_recovery_waits_on_the_owner_only_when_nothing_retries() -> None:
    dormant = provider_recovery_incidents(
        _rows({"state": "dormant", "reason": "authentication"})
    )
    assert [
        (item.kind, item.cause, item.scope, item.connection, item.library)
        for item in dormant
    ] == [
        (
            "authentication_failure",
            "provider_recovery",
            "library",
            "hardcover",
            "fiction",
        )
    ]
    assert needs_owner(dormant)
    exhausted = provider_recovery_incidents(
        _rows({"state": "exhausted", "reason": "unavailable", "deferred": 3})
    )
    assert [(item.kind, item.cause) for item in exhausted] == [
        ("owner_action_required", "provider_recovery")
    ]
    assert needs_owner(exhausted)
    # Nothing deferred, a long wait and an instance still retrying by
    # itself say nothing to the monitor.
    quiet: tuple[dict[str, object], ...] = (
        {"state": "exhausted", "deferred": 0, "reason": "rate_limited"},
        {"state": "dormant", "deferred": 0, "reason": "authentication"},
        {"state": "dormant", "deferred": 0, "reason": "rate_limited"},
        {"state": "waiting", "reason": "rate_limited"},
        {"state": "waiting", "waiting_since": 0, "reason": "unavailable"},
        {"state": "checking"},
        {"state": "fanout"},
    )
    for row in quiet:
        assert provider_recovery_incidents(_rows(row)) == (), row
    assert provider_recovery_incidents(()) == ()
    malformed: tuple[object, ...] = (
        (1,),
        ({"state": "dormant"},),
        _rows({"deferred": "1"}),
        _rows({"adapter": None}),
        _rows({"scope": 3}),
    )
    for rows in malformed:
        with pytest.raises(OperationsError):
            provider_recovery_incidents(cast("tuple[dict[str, object], ...]", rows))


def test_each_provider_instance_is_counted_before_the_view_groups_it() -> None:
    """Two instances of one source in one library are one Activity entry,
    which shows the one still retrying; the instance that waits on the owner
    still counts (#2208)."""
    mixed = provider_recovery_incidents(
        _rows(
            {"connection": "hardcover-main", "state": "waiting"},
            {
                "connection": "hardcover-spare",
                "state": "dormant",
                "reason": "authorization",
            },
        )
    )
    assert [(item.kind, item.connection, item.count) for item in mixed] == [
        ("authentication_failure", "hardcover", 1)
    ]
    assert needs_owner(mixed)
    # Only instances still retrying by themselves: nothing counts.
    assert (
        provider_recovery_incidents(
            _rows(
                {"connection": "hardcover-main", "state": "waiting"},
                {"connection": "hardcover-spare", "state": "checking"},
            )
        )
        == ()
    )


def test_a_removed_librarys_provider_rows_are_not_counted() -> None:
    """The store keeps a removed library's rows, dormant until a Retry now
    that would retry nothing the owner still has (#2208)."""
    rows = _rows(
        {"scope": "removed", "state": "dormant", "reason": "authentication"},
        {"scope": "fiction", "state": "waiting"},
    )
    assert needs_owner(provider_recovery_incidents(rows))
    assert provider_recovery_incidents(rows, {"fiction"}) == ()
    kept = provider_recovery_incidents(
        _rows({"scope": "fiction", "state": "exhausted", "deferred": 1}), {"fiction"}
    )
    assert [(item.kind, item.library) for item in kept] == [
        ("owner_action_required", "fiction")
    ]


def test_a_provider_stop_past_the_views_256_entries_still_counts() -> None:
    """The Activity view keeps 256 library and source entries; the stop that
    sorts after them is still counted (#2208)."""
    waiting: list[dict[str, object]] = [
        {"scope": f"library-{index:03d}", "state": "waiting"} for index in range(300)
    ]
    rows = _rows(
        *waiting,
        {"scope": "zzz-last", "state": "exhausted", "deferred": 2},
    )
    view = provider_throttling_view(rows, {}, 1, "available")
    assert len(cast("list[object]", view["entries"])) == 256
    incidents = provider_recovery_incidents(rows)
    assert [(item.kind, item.library) for item in incidents] == [
        ("owner_action_required", "zzz-last")
    ]


def test_status_carries_provider_recovery_incidents() -> None:
    service = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=LocalTimingStore(Path("unused"), enabled=False),
        provider_incidents=lambda: provider_recovery_incidents(
            _rows({"state": "dormant", "reason": "authorization"})
        ),
    )
    service.start()
    status = service.status()
    assert cast("dict[str, object]", status["summary"])["needs_owner"] is True
    assert [
        (item["kind"], item["cause"])
        for item in cast("list[dict[str, object]]", status["incidents"])
    ] == [("authentication_failure", "provider_recovery")]


class _OwnerStops:
    """Owner-stop reads the refresh makes, and what each answers."""

    def __init__(self) -> None:
        self.calls = 0
        self.signals: list[dict[str, object]] = []
        self.failure: Exception | None = None

    def __call__(self) -> dict[str, object]:
        self.calls += 1
        if self.failure is not None:
            raise self.failure
        return {"signals": list(self.signals)}


_A3 = {
    "kind": "owner_action_required",
    "cause": "preparation_failure",
    "scope": "work",
    "diagnostic_reference": "prep-0123456789abcdef",
    "stage": "extraction",
    "code": "authentication",
    "attempt": 1,
}


def test_owner_word_is_read_from_the_cache_and_ages_into_needs_owner() -> None:
    now = [1_000.0]
    stops = _OwnerStops()
    snapshots = []
    service = OperationalStatus(
        snapshot=lambda: snapshots.append(True) or {"signals": []},  # type: ignore[func-returns-value]  # reason: record-then-yield, as above
        timings=LocalTimingStore(Path("unused"), enabled=False),
        owner_stops=stops,
        monotonic=lambda: now[0],
    )
    # Before the start nothing is ready: the readiness word.
    assert service.owner_word() == "draining"
    service.start()
    assert (stops.calls, len(snapshots)) == (1, 1)
    # Any number of requests read the cached word and nothing else.
    for _ in range(500):
        assert service.owner_word() == "ok"
    assert (stops.calls, len(snapshots)) == (1, 1)
    stops.signals = [_A3]
    assert service.owner_word() == "ok"
    service.refresh_owner_word()
    assert service.owner_word() == "needs_owner"
    stops.signals = []
    service.refresh_owner_word()
    assert service.owner_word() == "ok"
    # A failed refresh keeps the last word for five minutes, then the word
    # says the owner is needed.
    stops.failure = OperationsError("invalid_status")
    now[0] += 240
    service.refresh_owner_word()
    assert service.owner_word() == "ok"
    now[0] += operations.OWNER_WORD_STALE_SECONDS - 240
    assert service.owner_word() == "ok"
    now[0] += 1
    assert service.owner_word() == "needs_owner"
    stops.failure = None
    service.refresh_owner_word()
    assert service.owner_word() == "ok"
    service.begin_drain()
    assert service.owner_word() == "draining"


def test_the_owner_word_is_as_old_as_the_reads_it_comes_from() -> None:
    """A read slower than the word's life cannot pass old evidence off as
    fresh; a prompt refresh still replaces an aged word (#2208)."""
    now = [1_000.0]
    stops = _OwnerStops()
    slow = [0.0]

    def owner_stops() -> dict[str, object]:
        answer = stops()
        now[0] += slow[0]
        return answer

    service = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=LocalTimingStore(Path("unused"), enabled=False),
        owner_stops=owner_stops,
        monotonic=lambda: now[0],
    )
    service.start()
    assert service.owner_word() == "ok"
    slow[0] = operations.OWNER_WORD_STALE_SECONDS + 100
    service.refresh_owner_word()
    assert service.owner_word() == "needs_owner"
    slow[0] = 0.0
    service.refresh_owner_word()
    assert service.owner_word() == "ok"


def test_unreadable_provider_recovery_is_no_answer_rather_than_no_stops() -> None:
    """Status fails the read; the owner word keeps its last value for five
    minutes, as for any failed read, then needs the owner (#2208)."""
    now = [1_000.0]
    failure: list[Exception] = []

    def provider() -> tuple[Incident, ...]:
        if failure:
            raise failure[0]
        return ()

    service = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=LocalTimingStore(Path("unused"), enabled=False),
        provider_incidents=provider,
        owner_stops=lambda: {"signals": []},
        monotonic=lambda: now[0],
    )
    service.start()
    assert service.owner_word() == "ok"
    failure.append(ProviderRecoveryUnavailable("provider recovery is unavailable"))
    with pytest.raises(OperationsError) as raised:
        service.status()
    assert raised.value.code == "provider_recovery_unavailable"
    now[0] += 60
    service.refresh_owner_word()
    assert service.owner_word() == "ok"
    now[0] += operations.OWNER_WORD_STALE_SECONDS
    service.refresh_owner_word()
    assert service.owner_word() == "needs_owner"
    failure.clear()
    service.refresh_owner_word()
    assert service.owner_word() == "ok"
    # A programming error is not passed off as an unreadable store.
    failure.append(TypeError("not a store failure"))
    with pytest.raises(TypeError):
        service.status()


def test_a_read_begun_earlier_never_replaces_a_newer_word() -> None:
    """Two refreshes overlap: the one that began first finishes last, and the
    newer word stands (#2208)."""
    now = [1_000.0]
    answers: list[dict[str, object]] = []
    inner: list[Callable[[], None]] = []

    def owner_stops() -> dict[str, object]:
        answer = answers.pop(0)
        if inner:
            # While the first read is still going, a later read begins and
            # finishes.
            now[0] += 10
            inner.pop()()
        return answer

    service = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=LocalTimingStore(Path("unused"), enabled=False),
        owner_stops=owner_stops,
        monotonic=lambda: now[0],
    )
    answers.append({"signals": []})
    service.start()
    assert service.owner_word() == "ok"
    # The older read sees a refused book; the newer one, read after the
    # owner fixed it, sees nothing.
    answers.extend([{"signals": [_A3]}, {"signals": []}])
    inner.append(service.refresh_owner_word)
    service.refresh_owner_word()
    assert answers == [] and inner == []
    assert service.owner_word() == "ok"
    # The other way round, the newer word is needs_owner and stands.
    answers.extend([{"signals": []}, {"signals": [_A3]}])
    inner.append(service.refresh_owner_word)
    service.refresh_owner_word()
    assert service.owner_word() == "needs_owner"


def test_owner_word_counts_runtime_and_provider_stops_and_needs_a_first_value() -> None:
    timings = LocalTimingStore(Path("unused"), enabled=False)
    restart = operations.preparation_restart_incident(
        "prep-0123456789abcdef", "extraction", "unknown", 1, settlement_failed=False
    )
    runtime = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=timings,
        runtime_incidents=lambda: (restart,),
        owner_stops=lambda: {"signals": []},
    )
    runtime.start()
    assert runtime.owner_word() == "needs_owner"
    provider = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=timings,
        provider_incidents=lambda: provider_recovery_incidents(
            _rows({"state": "exhausted", "deferred": 2})
        ),
        owner_stops=lambda: {"signals": []},
    )
    provider.start()
    assert provider.owner_word() == "needs_owner"
    # A start whose first refresh fails has no word to keep.
    stops = _OwnerStops()
    stops.failure = RuntimeError("store")
    failed = OperationalStatus(
        snapshot=lambda: {"signals": []}, timings=timings, owner_stops=stops
    )
    failed.start()
    assert failed.ready()
    assert failed.owner_word() == "needs_owner"


def test_writes_that_keep_failing_need_the_owner_in_the_word_and_status() -> None:
    """The write worker's runtime incident reaches both, with no read (#2711)."""
    failing = [True]
    service = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=LocalTimingStore(Path("unused"), enabled=False),
        runtime_incidents=lambda: (
            (operations.WRITES_FAILING_INCIDENT,) if failing[0] else ()
        ),
        owner_stops=lambda: {"signals": []},
    )
    service.start()
    assert service.owner_word() == "needs_owner"
    status = service.status()
    assert [
        (value["kind"], value["cause"], value["scope"])
        for value in cast("list[dict[str, object]]", status["incidents"])
    ] == [("owner_action_required", "write_failing", "runtime")]
    assert cast("dict[str, object]", status["summary"])["needs_owner"] is True
    failing[0] = False
    service.refresh_owner_word()
    assert service.owner_word() == "ok"
    assert (
        cast("dict[str, object]", service.status()["summary"])["needs_owner"] is False
    )


def test_owner_refresh_runs_in_the_background_and_stops_on_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(operations, "OWNER_WORD_REFRESH_SECONDS", 0.01)
    stops = _OwnerStops()
    service = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=LocalTimingStore(Path("unused"), enabled=False),
        owner_stops=stops,
    )
    service.start()
    service.start_owner_refresh()
    service.start_owner_refresh()
    stops.signals = [_A3]
    deadline = time.monotonic() + 10
    while service.owner_word() != "needs_owner" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service.owner_word() == "needs_owner"
    service.begin_drain()
    thread = service._thread
    assert thread is not None
    thread.join(10)
    assert not thread.is_alive()
    calls = stops.calls
    time.sleep(0.05)
    assert stops.calls == calls
    # A start after the drain began does nothing.
    service.start_owner_refresh()
    assert service._thread is thread


def test_common_root_causes_aggregate_but_currentness_remains_work_local() -> None:
    signals = [
        {
            "kind": "authentication_failure",
            "cause": "authentication",
            "scope": "connection",
            "connection": "primary",
            "library": None,
            "category": None,
            "work_id": "one",
            "field": None,
        },
        {
            "kind": "authentication_failure",
            "cause": "authentication",
            "scope": "connection",
            "connection": "primary",
            "library": None,
            "category": None,
            "work_id": "two",
            "field": None,
        },
        {
            "kind": "owner_action_required",
            "cause": "currentness_conflict",
            "scope": "field",
            "connection": "primary",
            "library": "books",
            "category": None,
            "work_id": "one",
            "field": "title",
        },
        {
            "kind": "owner_action_required",
            "cause": "currentness_conflict",
            "scope": "field",
            "connection": "primary",
            "library": "books",
            "category": None,
            "work_id": "two",
            "field": "title",
        },
    ]
    incidents = aggregate_incidents(signals)
    assert [value.count for value in incidents] == [2, 1, 1]
    assert {value.work_id for value in incidents} == {None, "one", "two"}


def test_long_shared_provider_prefixes_have_distinct_stable_incident_ids() -> None:
    shared = "provider-" + "a" * 54
    signals = [
        {
            "kind": "authentication_failure",
            "cause": "provider_authentication",
            "scope": "connection",
            "connection": shared + suffix,
            "library": None,
            "category": None,
            "work_id": None,
            "field": None,
        }
        for suffix in ("b", "c")
    ]
    first = aggregate_incidents(signals)
    replay = aggregate_incidents(signals)
    assert tuple(value.incident_id for value in first) == tuple(
        value.incident_id for value in replay
    )
    assert len({value.incident_id for value in first}) == 2
    assert all(
        value.incident_id.startswith("incident:authentication_failure:")
        and len(value.incident_id) == 96
        for value in first
    )


def test_opt_in_timings_are_bounded_private_and_survive_reopen() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "private" / "timings.json"
        disabled = LocalTimingStore(path)
        disabled.append(StageTiming("apply", 12, "target", 1))
        assert not path.exists()
        store = LocalTimingStore(path, enabled=True)
        for index in range(MAX_TIMINGS + 5):
            store.append(StageTiming("verification", index, "none", index))
        values = LocalTimingStore(path, enabled=True).list()
        assert len(values) == MAX_TIMINGS
        assert values[0].duration_ms == 5
        assert path.stat().st_mode & 0o777 == 0o600
        assert "pre_value" not in path.read_text()
        path.with_suffix(".tmp").write_text("incomplete", encoding="utf-8")
        os.chmod(path.with_suffix(".tmp"), 0o600)
        store.append(StageTiming("apply", 1, "target", MAX_TIMINGS + 6))
        assert not path.with_suffix(".tmp").exists()


def test_split_preparation_stages_keep_the_timing_file_and_its_bound() -> None:
    """Cover, proposal and persistence widen the vocabulary only (#1258)."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "private" / "timings.json"
        store = LocalTimingStore(path, enabled=True)
        split = (
            StageTiming("cover", 3, "target", 1),
            StageTiming("cover", 4, "provider", 2),
            StageTiming("proposal", 5, "none", 3),
            StageTiming("persistence", 6, "none", 4),
        )
        for value in split:
            store.append(value)
        assert split == LocalTimingStore(path, enabled=True).list()
        assert json.loads(path.read_text())["schema_version"] == "stage-timings-v1"
    assert 256 == MAX_TIMINGS
    for stage in ("covers", "proposals", "policy", "write"):
        with pytest.raises(OperationsError, match="invalid_timing"):
            StageTiming(stage, 1, "none", 1)


def test_timing_failure_cannot_change_measured_authority_and_private_roots_reject_links() -> (
    None
):
    class FailingTimings:
        def append(self, timing) -> None:
            raise OSError("synthetic disk failure")

        def list(self):
            return ()

    completed = []
    with StageTimer(
        FailingTimings(),
        monotonic_ns=iter((0, 2_000_000)).__next__,
        clock=lambda: 1,
    ).measure("apply", "target"):
        completed.append("durable")
    assert completed == ["durable"]

    with pytest.raises(RuntimeError, match="authority failure"):
        with StageTimer(
            None, monotonic_ns=iter((0, 1_000_000)).__next__, clock=lambda: 1
        ).measure("verification", "target"):
            raise RuntimeError("authority failure")

    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        real = root / "real"
        real.mkdir(mode=0o700)
        linked = root / "private"
        linked.symlink_to(real, target_is_directory=True)
        with pytest.raises(OperationsError):
            LocalTimingStore(linked / "timings.json", enabled=True).list()
        with pytest.raises(ValueError):
            PrivateCoverRecoveryStore(linked, lambda _: b"cover")


def test_support_preview_and_export_are_bounded_and_redacted_again() -> None:
    state = {
        "status": "ready",
        "secret": "do-not-export",
        "nested": {"private_path": "/owner/books", "code": "ok"},
    }
    bundle = SupportBundle((("runtime", lambda: state),))
    preview = bundle.preview()
    assert cast(int, preview["bytes"]) <= MAX_SUPPORT_BYTES
    assert preview["payload"]["sections"] == {
        "runtime": {"nested": {"code": "ok"}, "status": "ready"}
    }
    state["status"] = "/new/private/path"
    exported = bundle.export()
    assert b"do-not-export" not in exported
    assert b"/new/private/path" not in exported
    assert json.loads(exported)["sections"]["runtime"]["status"] == "[redacted]"


def test_support_export_retains_only_a_browse_storage_exception_class(
    tmp_path: Path,
) -> None:
    repository = open_repository(tmp_path / "application.sqlite3")
    try:
        repository._connection.execute("DROP TABLE review_cases")
        with pytest.raises(MetadataReportError, match="review library is unavailable"):
            repository.list_current_review_case_documents(None, 1, 0, None)
        exported = json.loads(
            SupportBundle(
                (
                    (
                        "browse_failures",
                        lambda: {
                            "exception_classes": repository.browse_unavailable_exception_classes()
                        },
                    ),
                )
            ).export()
        )
    finally:
        repository.close()
    assert exported["sections"] == {
        "browse_failures": {"exception_classes": ["OperationalError"]}
    }


def test_support_export_keeps_out_retained_refused_answers(tmp_path: Path) -> None:
    """A stored report's refused WORK answers never reach a bundle (#1355)."""
    report = _report(
        provider_observation(
            PROVIDER, (_refused_lane(_candidate("private-refused-volume")),)
        )
    )
    (refused,) = report.providers[0].identity_refused_candidates
    repository = open_repository(tmp_path / "application.sqlite3")
    try:
        repository.publish(report, lambda: True)
        bundle = SupportBundle(
            (
                (
                    "runtime",
                    lambda: {
                        "deployment": "single_container",
                        "schema_state": "exact_current",
                        "timing_records": 0,
                    },
                ),
                (
                    "operational_incidents",
                    lambda: support_preparation_incidents(
                        repository.operational_snapshot()
                    ),
                ),
                (
                    "browse_failures",
                    lambda: {
                        "exception_classes": repository.browse_unavailable_exception_classes()
                    },
                ),
            )
        )
        exported = bundle.export().decode("utf-8")
        previewed = json.dumps(bundle.preview())
    finally:
        repository.close()
    for private in (
        refused.identity,
        *(str(claim.value) for claim in refused.claims),
    ):
        assert private not in exported
        assert private not in previewed


def test_target_refusals_reach_status_and_support_until_recovery(
    tmp_path: Path,
) -> None:
    repository = open_repository(tmp_path / "state.sqlite")
    try:
        bundle = SupportBundle(
            (
                (
                    "operational_incidents",
                    lambda: support_preparation_incidents(
                        repository.operational_snapshot()
                    ),
                ),
            )
        )
        for name, code in (
            ("private-key", "authentication"),
            ("private-access", "authorization"),
            ("private-tls", "tls"),
            ("private-other", "tls"),
            ("private-away", "unavailable"),
        ):
            repository.hold_target_connection(name, code, 1)
        incidents = aggregate_incidents(repository.operational_snapshot()["signals"])
        assert {item.connection: item.category for item in incidents} == {
            "private-key": "authentication",
            "private-access": "authorization",
            "private-tls": "tls",
            "private-other": "tls",
            "private-away": None,
        }
        assert needs_owner(incidents)
        preview = bundle.preview()["payload"]
        assert preview == json.loads(bundle.export())
        assert preview["sections"]["operational_incidents"]["target_refusals"] == [
            "authentication",
            "authorization",
            "tls",
        ]
        assert b"private-" not in bundle.export()
        for item in incidents:
            if item.category is not None:
                assert item.connection is not None
                check = repository.begin_target_connection_check(item.connection, 2)
                assert check is not None
                assert repository.finish_target_connection_check(
                    item.connection, check.epoch, None, 3
                )
        assert not needs_owner(
            aggregate_incidents(repository.operational_snapshot()["signals"])
        )
        assert b"target_refusals" not in bundle.export()
    finally:
        repository.close()


def test_support_only_names_closed_target_refusals() -> None:
    signal = {
        "scope": "connection",
        "cause": "target_connection",
        "kind": "authentication_failure",
        "category": "/private/refusal",
    }
    signals = [
        signal,
        {**signal, "cause": "provider_recovery", "category": "authentication"},
        {**signal, "scope": "field", "category": "authorization"},
        {**signal, "kind": "automatic_recovery", "category": "tls"},
    ]
    assert "target_refusals" not in support_preparation_incidents({"signals": signals})


def test_support_preparation_incidents_match_status_and_exclude_private_values() -> (
    None
):
    snapshot: dict[str, object] = {
        "signals": [
            {
                "attempt": 2,
                "code": "parser_refused",
                "diagnostic_reference": "prep-0123456789abcdef",
                "kind": "owner_action_required",
                "cause": "preparation_failure",
                "scope": "work",
                "stage": "extraction",
                "work_id": "private-item-id",
                "provider": "private-provider",
                "path": "/private/media/book.epub",
            },
            {
                "kind": "automatic_recovery",
                "cause": "in_progress",
                "scope": "work",
                "work_id": "retrying-private-item",
            },
        ]
    }
    timings = Mock()
    timings.list.return_value = ()
    status = OperationalStatus(snapshot=lambda: snapshot, timings=timings).status()
    bundle = SupportBundle(
        (("operational_incidents", lambda: support_preparation_incidents(snapshot)),)
    )

    preview = bundle.preview()
    exported = json.loads(bundle.export())
    status_incident = next(
        incident
        for incident in cast(list[dict[str, object]], status["incidents"])
        if incident["diagnostic_reference"] is not None
    )
    support_incident = preview["payload"]["sections"]["operational_incidents"][
        "incidents"
    ][0]
    assert support_incident == {
        key: status_incident[key]
        for key in ("attempt", "code", "diagnostic_reference", "stage")
    }
    assert (
        exported["sections"]["operational_incidents"]
        == preview["payload"]["sections"]["operational_incidents"]
    )
    encoded = json.dumps(exported)
    for private in ("private-item-id", "private-provider", "/private/media/book.epub"):
        assert private not in encoded


def test_support_keeps_preparation_failures_past_the_incident_limit() -> None:
    """Conflicts count one per work, so they fill the shared limit first (#2540)."""
    conflicts: list[dict[str, object]] = [
        {
            "kind": "owner_action_required",
            "cause": "currentness_conflict",
            "scope": "field",
            "connection": "primary",
            "library": "books",
            "work_id": f"work-{index}",
            "field": "title",
        }
        for index in range(MAX_INCIDENTS * 3)
    ]
    failures: list[dict[str, object]] = [
        {
            "kind": "owner_action_required",
            "cause": "preparation_failure",
            "scope": "work",
            "diagnostic_reference": f"prep-{index:016x}",
            "stage": "extraction",
            "code": "unreadable_media",
            "attempt": 3,
        }
        for index in range(MAX_INCIDENTS + 1)
    ]

    def references(signals: list[dict[str, object]]) -> list[str]:
        bundle = support_preparation_incidents({"signals": signals})
        incidents = cast("list[dict[str, object]]", bundle["incidents"])
        return sorted(str(item["diagnostic_reference"]) for item in incidents)

    assert references(conflicts + failures[:3]) == [
        "prep-0000000000000000",
        "prep-0000000000000001",
        "prep-0000000000000002",
    ]
    # The section itself stays bounded.
    assert len(references(conflicts + failures)) == MAX_INCIDENTS


def test_support_rejects_oversize_and_depth() -> None:
    bundle = SupportBundle(
        (("runtime", lambda: {"safe": "x" * (MAX_SUPPORT_BYTES + 1)}),)
    )
    # Long strings redact before bounding.
    assert bundle.preview()["payload"]["sections"]["runtime"]["safe"] == "[redacted]"
    nested = value = cast(dict[str, Any], {})
    for _ in range(15):
        value["safe"] = {}
        value = value["safe"]
    with pytest.raises(OperationsError, match="support_too_deep"):
        SupportBundle((("runtime", lambda: nested),)).preview()


def test_cover_recovery_survives_reopen_and_cleanup_without_exporting_bytes() -> None:
    plan = _plan()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "recovery"
        first = PrivateCoverRecoveryStore(root, lambda _: b"private-cover")
        first.capture(plan)
        assert first.exists(plan.plan_id)
        second = PrivateCoverRecoveryStore(root, lambda _: b"changed")
        second.capture(plan)
        files = list(root.glob("*.recovery"))
        assert len(files) == 1
        assert files[0].read_bytes() == b"private-cover"
        assert files[0].stat().st_mode & 0o777 == 0o600
        second.remove(plan.plan_id)
        assert not second.exists(plan.plan_id)


def test_cover_recovery_contains_permission_capacity_and_write_failures() -> None:
    plan = _plan()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "recovery"
        store = PrivateCoverRecoveryStore(root, lambda _: b"x", maximum_entries=1)
        store.capture(plan)
        other = FieldEffectPlan.create(
            connection=plan.connection,
            library=plan.library,
            work_id="other-work",
            destination=plan.destination,
            pre_value=plan.pre_value,
            desired_value=plan.desired_value,
            target_fingerprint=plan.target_fingerprint,
            target_version=plan.target_version,
            dependency_digests=plan.dependency_digests,
            authority=plan.authority,
            consent=plan.consent,
            capability_digest=plan.capability_digest,
            created_at=plan.created_at,
        )
        with pytest.raises(ValueError, match="full"):
            store.capture(other)
        os.chmod(next(root.glob("*.recovery")), 0o644)
        with pytest.raises(ValueError, match="unavailable"):
            store.capture(plan)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "recovery"
        store = PrivateCoverRecoveryStore(root, lambda _: b"xx", maximum_bytes=1)
        with pytest.raises(ValueError, match="unavailable"):
            store.capture(plan)
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / "recovery"
        store = PrivateCoverRecoveryStore(root, lambda _: b"x")
        with patch(
            "mechanical_librarian.adapters.private_recovery.os.write",
            side_effect=OSError("synthetic disk full"),
        ):
            with pytest.raises(OSError):
                store.capture(plan)
        store.capture(plan)
        assert store.exists(plan.plan_id)
        os.chmod(root, 0o755)
        with pytest.raises(ValueError, match="unavailable"):
            store.exists(plan.plan_id)


def test_runtime_preparation_stop_is_closed_and_shared_with_support() -> None:
    from mechanical_librarian.application.operations import preparation_restart_incident

    incident = preparation_restart_incident(
        "prep-0123456789abcdef",
        "discovery",
        "parser_refused",
        2,
        settlement_failed=True,
    )
    timings = Mock()
    timings.list.return_value = ()
    status = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=timings,
        runtime_incidents=lambda: (incident,),
    ).status()
    assert status["summary"] == {
        "automatic_recovery": 0,
        "healthy": False,
        "needs_owner": True,
        "owner_action_required": 1,
    }
    bundle = support_preparation_incidents({"signals": []}, (incident,))
    assert bundle["incidents"] == [
        {
            "attempt": 2,
            "code": "parser_refused",
            "diagnostic_reference": "prep-0123456789abcdef",
            "stage": "discovery",
            "cause": "preparation_restart_required",
            "scope": "runtime",
            "settlement_code": "persistence",
        }
    ]
    invalid = preparation_restart_incident(
        "prep-0123456789abcdef",
        "private stage",
        "private SQL",
        True,
        settlement_failed=False,
    )
    assert (invalid.stage, invalid.code, invalid.attempt) == ("discovery", "unknown", 1)
    assert "private" not in json.dumps(invalid.to_data())


@pytest.mark.parametrize(
    "credential,resumable", [(False, False), (True, False), (True, True)]
)
def test_container_entrypoint_preserves_retained_reviewer_authority(
    tmp_path: Path, credential: bool, resumable: bool
) -> None:
    repository = container.open_repository(tmp_path / "application.sqlite3")
    if resumable:
        repository.setup_state_store().initialize(claim_token_digest("t" * 43))
    repository.close()
    auth = tmp_path / "reviewer" / "auth"
    auth.parent.mkdir(mode=0o700)
    auth.mkdir(mode=0o700)
    retained = auth / "auth.json"
    if credential:
        retained.write_bytes(b'{"synthetic":true}')
        retained.chmod(0o600)
    with (
        patch.object(container, "DATA", tmp_path),
        patch.object(container, "CONFIG", tmp_path / "config.json"),
        patch.object(container, "DATABASE", tmp_path / "application.sqlite3"),
        patch.object(container, "CATALOGUE", tmp_path / "catalogue.sqlite3"),
        patch.object(container, "ARTIFACTS", tmp_path / "artifacts"),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server") as serve,
    ):
        for _ in range(2):
            if credential and not resumable:
                # A database is present, so this is no unrecognised volume.
                with pytest.raises(FirstBootError) as refused:
                    container.main([])
                assert type(refused.value) is FirstBootError
                serve.assert_not_called()
                assert not (auth.parent / "jobs").exists()
            else:
                container.main([])
                assert serve.call_args.kwargs["first_boot_mode"] is (
                    FirstBootMode.RESUME_SETUP
                    if resumable
                    else FirstBootMode.INITIALIZE_SETUP
                )
            if credential:
                assert retained.read_bytes() == b'{"synthetic":true}'
                assert retained.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "code", ("item_no_media", "item_unreadable", "item_oversized", "not_a_code")
)
def test_an_unread_item_incident_carries_its_closed_code(code: str) -> None:
    """A work discovery could not read is an incident with its own code (#2013)."""
    from mechanical_librarian.application.operations import Incident

    def incident() -> Incident:
        return Incident(
            "incident-1",
            "owner_action_required",
            "preparation_failed",
            "work",
            connection="primary",
            library="fiction",
            work_id="review_work_" + "a" * 64,
            diagnostic_reference="prep-" + "0" * 16,
            stage="extraction",
            code=code,
            attempt=0,
        )

    if code == "not_a_code":
        with pytest.raises(OperationsError, match="invalid_incident"):
            incident()
    else:
        assert incident().to_data()["code"] == code


_COVER_TASTE = ("cover_taste_profile_versions", "cover_taste_builds")


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "left"])
def test_a_start_waits_for_a_reset_and_runs_it_once_confirmed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    confirmed: bool,
) -> None:
    """A pending reset serves its page (#2156). The digest the page hands
    back buys one more attempt, which resets, migrates and serves; a page
    that stops without one ends the start with nothing changed."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    database = root / "application.sqlite3"
    shutil.copyfile(_LEDGERS / f"v{schema.LEDGER_FORMAT_VERSION}.sqlite3", database)
    database.chmod(0o600)
    digest = database.read_bytes()
    current = schema.LEDGER_FORMAT_VERSION
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        LedgerMigration(
            current,
            lambda _connection: None,
            resets=_COVER_TASTE,
            reset_words=("the test shelf and its labels",),
        ),
        current=current + 1,
    )
    pages: list[object] = []

    def page(*arguments: object) -> str | None:
        (waiting,) = arguments[3:]
        pages.append(waiting)
        assert type(waiting) is ResetPending
        return waiting.digest if confirmed else None

    def server(*_arguments: object, repository: object, **_keywords: object) -> None:
        assert type(repository) is SQLiteMetadataReportRepository

    with (
        _patched_volume(root),
        patch.object(container, "ending_on_stop", contextlib.nullcontext),
        patch.object(container, "run_review_server", side_effect=server) as serve,
        patch.object(container, "serve_upgrade_waiting", side_effect=page),
    ):
        container.main([])
    (pending,) = pages
    assert type(pending) is ResetPending
    assert pending.words == ("the test shelf and its labels",)
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    waiting = {"event": "upgrade_waiting", "reason": "reset"}
    checking = {"event": "derived_regeneration", "outcome": "checking"}
    if not confirmed:
        serve.assert_not_called()
        assert database.read_bytes() == digest
        assert events == [checking, waiting]
        return
    assert serve.call_args.kwargs == {
        "first_boot_mode": FirstBootMode.NORMAL,
        "repository": ANY,
        "start_page": None,
    }
    open_repository(database).close()
    assert events == [
        checking,
        waiting,
        checking,
        {"event": "derived_regeneration", "outcome": "started"},
        {"event": "derived_regeneration", "outcome": "regenerated"},
    ]
    connection = sqlite3.connect(database)
    try:
        assert connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchone() == (current + 1,)
        for table in _COVER_TASTE:
            assert connection.execute(f"SELECT count(*) FROM {table}").fetchone() == (
                0,
            )
    finally:
        connection.close()
