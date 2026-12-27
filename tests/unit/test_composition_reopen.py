"""The composition seams the source-only workbench binds, and nothing else.

`reopen_*`, `create_proposal_set` and `run_metadata_report` are not CLI
subcommands; `bootstrap.composition.main` injects five runners and none of them
is here. Their only caller is `WorkbenchOperations.production_operations`, and
`tests/unit/test_runtime_workbench.py` proves the binding by identity while
substituting a fake for every operation, so no test in this suite executed a
line of them (#773). These are the two properties worth proving at that
altitude: a read never creates the database it was pointed at, and a seam whose
whole body is `load_configuration_file` plus a delegation delegates what it
loaded.
"""

from __future__ import annotations

import dataclasses
import ssl
import stat
import sys
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

import httpx
import pytest
import uvicorn
from argon2 import PasswordHasher

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    ReportLimits,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.review_pipeline import pipeline_scan_id
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
    SettingsView,
)
from mechanical_librarian.domain.setup_state import SetupClaimTokenError
from mechanical_librarian.infrastructure.first_boot import (
    FirstBootMode,
    select_first_boot_mode,
)
from mechanical_librarian.infrastructure.settings_authority import (
    REVIEW_BOOTSTRAP_SCHEMA,
    ReviewBootstrap,
)
from mechanical_librarian.interfaces.web.runtime_dispatch import (
    MutableRuntimeDispatcher,
    RuntimeGeneration,
)
from tests.support.preparation_pipeline import _pipeline_configuration
from tests.support.setup_server import real_setup_server


async def _runtime_app(scope: object, receive: object, send: object) -> None:
    return None


_PASSWORD = "synthetic owner password"
_VERIFIER = PasswordHasher().hash(_PASSWORD)


@pytest.mark.parametrize("activated", (False, True))
@pytest.mark.parametrize("failure", (None, "composition", "http"))
def test_store_runtime_wires_one_owner_reviewer_authority_to_http_and_cover(
    failure: str | None, activated: bool
) -> None:
    repository = Mock()
    settings = repository.owner_settings_store.return_value
    settings.activate_runtime.return_value = (
        SimpleNamespace(document=SimpleNamespace(pending_restart=())),
        {},
        _VERIFIER,
    )
    repository.has_first_boot_preparation.return_value = False
    session_store = Mock()
    reviewer_access = Mock()
    cover_considerations = Mock()
    cover_considerations.current_authority.return_value = ("policy", "replay")
    review_application = Mock()
    close_order: list[str] = []
    repository.close.side_effect = lambda: close_order.append("root")
    preparation = Mock()
    preparation.libraries = (
        ("primary", "fiction", "library-1"),
        ("primary", "history", "library-2"),
        ("primary", "existing", "library-3"),
    )
    preparation.progress.return_value = SimpleNamespace(state="completed")
    admission_events: list[str] = []
    preparation.request_library_addition.side_effect = lambda _connection, library: (
        admission_events.append(f"request:{library}")
    )
    review_application.admit.side_effect = lambda: admission_events.append("admit")
    review = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://library.invalid",
        owner_password_hash_file="/data/owner.hash",
    )
    # One configured library, so each generation composes its applier; the
    # failure cases check what closes, so they keep none.
    configuration = (
        dataclasses.replace(_pipeline_configuration(), review=review)
        if failure is None
        else ApplicationConfiguration((), (), (), (), review=review)
    )

    with (
        patch.object(
            composition, "compose_continuous_guarded_application"
        ) as compose_applier,
        patch.object(composition, "open_repository", return_value=repository),
        patch.object(
            composition, "_open_review_session_store", return_value=session_store
        ),
        patch.object(
            composition, "store_runtime_configuration", return_value=configuration
        ),
        patch.object(
            composition, "create_review_pipeline", return_value=preparation
        ) as create_pipeline,
        patch.object(
            composition.SQLiteProviderRecoveryStore, "open", return_value=Mock()
        ),
        patch.object(
            composition, "_compose_reviewer_access", return_value=reviewer_access
        ),
        patch.object(
            composition,
            "_compose_cover_considerations",
            return_value=cover_considerations,
        ) as compose_cover,
        patch.object(
            composition,
            "compose_review_application",
            return_value=review_application,
            side_effect=RuntimeError("activation failed")
            if failure == "composition"
            else None,
        ) as compose_application,
        patch.object(
            composition,
            "create_review_app",
            return_value=_runtime_app,
            side_effect=RuntimeError("activation failed")
            if failure == "http"
            else None,
        ),
    ):
        if failure is not None:
            with pytest.raises(RuntimeError, match="activation failed"):
                composition.compose_store_runtime_generation(
                    ReviewBootstrap(
                        schema_version=REVIEW_BOOTSTRAP_SCHEMA,
                        canonical_origin="https://library.invalid",
                        tls_certificate_file="/synthetic/certificate",
                        tls_private_key_file="/synthetic/private-key",
                    ),
                    Path("application.sqlite3"),
                    Path("catalogue.sqlite3"),
                    Path("artifacts"),
                    repository_authority=object(),
                    operation_admission=OperationAdmission(),
                )
            assert close_order == ["root"]
            return
        bootstrap = ReviewBootstrap(
            schema_version=REVIEW_BOOTSTRAP_SCHEMA,
            canonical_origin="https://library.invalid",
            tls_certificate_file="/synthetic/certificate",
            tls_private_key_file="/synthetic/private-key",
        )
        # A Settings cutover's generation reuses the process's validated
        # browse documents; a standalone one composes its own (#1226).
        activation = (
            composition._StoreRuntimeActivation(
                bootstrap,
                Path("application.sqlite3"),
                Path("catalogue.sqlite3"),
                Path("artifacts"),
                Mock(),
                object(),
                operation_admission=OperationAdmission(),
            )
            if activated
            else None
        )
        runtime, _configuration = composition.compose_store_runtime_generation(
            bootstrap,
            Path("application.sqlite3"),
            Path("catalogue.sqlite3"),
            Path("artifacts"),
            repository_authority=object(),
            operation_admission=OperationAdmission(),
            activation=activation,
        )
        owner_password = compose_application.call_args.kwargs["owner_password_change"]
        if activation is not None:
            # A later Settings snapshot reads the same live verifier and does
            # not reseed it from the verifier it carries.
            composition.compose_store_runtime_generation(
                bootstrap,
                Path("application.sqlite3"),
                Path("catalogue.sqlite3"),
                Path("artifacts"),
                repository_authority=object(),
                operation_admission=OperationAdmission(),
                authority_snapshot=(
                    cast(
                        "SettingsView",
                        SimpleNamespace(document=SimpleNamespace(pending_restart=())),
                    ),
                    {},
                    PasswordHasher().hash("a later snapshot's password"),
                ),
                activation=activation,
            )
            later = compose_application.call_args.kwargs
            assert owner_password is activation.owner_password
            assert later["owner_password_change"] is owner_password
            assert later["verify_password"] == owner_password.verify
            assert not owner_password.verify("a later snapshot's password")
            # Each generation builds its own owner search, on the process's one
            # set of hourly counts, so a Settings save resets no limit (#1477).
            first, second = (
                call.kwargs["owner_search"]
                for call in compose_application.call_args_list
            )
            assert first is not second
            assert first._limits is activation.owner_search_limits
            assert second._limits is activation.owner_search_limits

    # Every generation's session checks read the one live verifier it was
    # given, and a standalone generation gets one of its own.
    assert isinstance(owner_password, composition.StoreOwnerPassword)
    application_arguments = compose_application.call_args.kwargs
    assert application_arguments["verify_password"] == owner_password.verify
    assert application_arguments["session_digest"] == owner_password.session_digest
    assert application_arguments["client_digest"] == owner_password.client_digest
    assert owner_password.verify(_PASSWORD)
    # Only the Settings the process starts with bind a permission an earlier
    # build kept; a Settings cutover's candidate never does (#2418).
    assert [call.kwargs["startup"] for call in compose_applier.call_args_list] == (
        [True, False] if activated else [True]
    )
    # One bind per composed generation.
    assert repository.bind_library_catalogue.call_count == (2 if activated else 1)
    repository.bind_library_catalogue.assert_called_with(
        Path("catalogue.sqlite3"),
        composition.batch_catalogue_fingerprint(configuration),
    )
    assert create_pipeline.call_args.args[4] is reviewer_access
    assert compose_application.call_args.kwargs["library_store"] is repository
    assert compose_application.call_args.kwargs["browse_observation"] is repository
    assert compose_application.call_args.kwargs["validated_documents"] is (
        None if activation is None else activation.validated_documents
    )
    assert compose_cover.call_args.args[3] is reviewer_access
    # So does it reuse validated cover currentness facts (#1237).
    assert compose_cover.call_args.args[5] is (
        None if activation is None else activation.cover_currentness
    )
    assert compose_application.call_args.kwargs["reviewer_access"] is reviewer_access
    assert (
        compose_application.call_args.kwargs["cover_considerations"]
        is cover_considerations
    )
    runtime.start_dormant()
    runtime.admit()
    review_application.admit.assert_called_once_with()
    # The application aligns every case to the configured Book matching level
    # as it admits the generation (#1355, amendment 5).
    repository.align_book_matching.assert_not_called()
    compose_application.call_args.kwargs["align_book_matching"](1_700_000_000)
    repository.align_book_matching.assert_called_once_with(
        review.work_identity.value,
        1_700_000_000,
        # Only the configured libraries' cases (#2657).
        libraries=tuple(
            (library.connection, library.name) for library in configuration.libraries
        ),
    )
    preparation.request_library_addition.assert_not_called()
    preparation.request.assert_not_called()
    preparation.progress.assert_not_called()
    assert admission_events == ["admit"]
    runtime.admit()
    preparation.request_library_addition.assert_not_called()
    runtime.close()
    review_application.stop.assert_called_once_with()
    # Admission and closing hold no reviewer credential of their own (#2056).
    assert reviewer_access.method_calls == []


def test_store_runtime_activation_reuses_outer_control_authority_for_successors() -> (
    None
):
    retained = SimpleNamespace(connection="primary", name="retained")
    added = SimpleNamespace(connection="primary", name="added")
    snapshot: tuple[SettingsView, dict[str, str], str] = (
        cast(
            SettingsView,
            SimpleNamespace(document=SimpleNamespace(libraries=(retained, added))),
        ),
        {},
        "verifier",
    )
    authority = object()
    predecessor = cast(
        SettingsView,
        SimpleNamespace(document=SimpleNamespace(libraries=(retained,))),
    )
    settings = SimpleNamespace(
        read=lambda: predecessor, activation_snapshot=lambda *_values: snapshot
    )
    activation = composition._StoreRuntimeActivation(
        ReviewBootstrap(
            schema_version=REVIEW_BOOTSTRAP_SCHEMA,
            canonical_origin="https://library.invalid",
            tls_certificate_file="/synthetic/certificate",
            tls_private_key_file="/synthetic/private-key",
        ),
        Path("application.sqlite3"),
        Path("catalogue.sqlite3"),
        Path("artifacts"),
        settings,
        authority,
        operation_admission=OperationAdmission(),
    )
    candidate = RuntimeGeneration(_runtime_app)
    with patch.object(
        composition,
        "compose_store_runtime_generation",
        return_value=(candidate, object()),
    ) as compose:
        assert activation.prepare(object(), 2, ()) is candidate
        with patch.object(activation, "_activate") as apply:
            activation.activate_setup(snapshot, lambda: None)
    assert compose.call_args_list[0].kwargs["repository_authority"] is authority
    assert "library_additions" not in compose.call_args_list[0].kwargs
    assert compose.call_args_list[1].kwargs["repository_authority"] is authority
    assert compose.call_args_list[1].kwargs["first_boot"] is True
    apply.assert_called_once()


def test_settings_activation_keeps_addition_intent_out_of_candidate_closure() -> None:
    readded = SimpleNamespace(connection="primary", name="fiction")
    predecessor = cast(
        SettingsView, SimpleNamespace(document=SimpleNamespace(libraries=()))
    )
    successor = cast(
        SettingsView,
        SimpleNamespace(document=SimpleNamespace(libraries=(readded,))),
    )
    current = [predecessor]
    settings = SimpleNamespace(
        read=lambda: current[0],
        activation_snapshot=lambda *_values: (successor, {}, "verifier"),
    )
    activation = composition._StoreRuntimeActivation(
        ReviewBootstrap(
            schema_version=REVIEW_BOOTSTRAP_SCHEMA,
            canonical_origin="https://library.invalid",
            tls_certificate_file="/synthetic/certificate",
            tls_private_key_file="/synthetic/private-key",
        ),
        Path("application.sqlite3"),
        Path("catalogue.sqlite3"),
        Path("artifacts"),
        settings,
        object(),
        operation_admission=OperationAdmission(),
    )
    original = RuntimeGeneration(_runtime_app)
    dispatcher = MutableRuntimeDispatcher(original)
    dispatcher.start()
    activation.bind(dispatcher)
    events: list[object] = []

    def compose(*_arguments: object, **keywords: object) -> tuple[object, object]:
        candidate = RuntimeGeneration(
            _runtime_app,
            admit=lambda: events.append("admit"),
        )
        return candidate, object()

    with patch.object(
        composition, "compose_store_runtime_generation", side_effect=compose
    ):
        with pytest.raises(RuntimeError, match="commit refused"):
            activation.activate(
                object(),
                2,
                (),
                lambda: (_ for _ in ()).throw(RuntimeError("commit refused")),
            )
        assert events == []
        assert current[0] is predecessor

        def commit() -> None:
            events.append("commit")
            current[0] = successor

        activation.activate(object(), 2, (), commit)
        activation.activate(object(), 2, (), lambda: events.append("repeat-commit"))

    assert events == [
        "commit",
        "admit",
        "repeat-commit",
        "admit",
    ]


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux descriptor proof"
)
def test_setup_and_settings_successors_open_through_live_outer_control(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    control = composition.open_repository(database)
    predecessor = composition.open_repository(database, authority=control.authority)
    snapshot: tuple[SettingsView, dict[str, str], str] = (
        cast(SettingsView, SimpleNamespace(document=SimpleNamespace(libraries=()))),
        {},
        "verifier",
    )
    predecessor_settings = cast(
        SettingsView, SimpleNamespace(document=SimpleNamespace(libraries=()))
    )
    settings = SimpleNamespace(
        read=lambda: predecessor_settings, activation_snapshot=lambda *_values: snapshot
    )
    activation = composition._StoreRuntimeActivation(
        ReviewBootstrap(
            schema_version=REVIEW_BOOTSTRAP_SCHEMA,
            canonical_origin="https://library.invalid",
            tls_certificate_file="/synthetic/certificate",
            tls_private_key_file="/synthetic/private-key",
        ),
        database,
        tmp_path / "catalogue.sqlite3",
        tmp_path / "artifacts",
        settings,
        control.authority,
        operation_admission=OperationAdmission(),
    )

    class ReachedRuntimeComposition(RuntimeError):
        pass

    try:
        with patch.object(
            composition,
            "store_runtime_configuration",
            side_effect=ReachedRuntimeComposition,
        ):
            with pytest.raises(ReachedRuntimeComposition):
                activation.prepare(object(), 2, ())
            predecessor.close()
            with pytest.raises(ReachedRuntimeComposition):
                activation.activate_setup(snapshot, lambda: None)
    finally:
        control.close()


def test_outer_listener_uses_each_committed_shutdown_budget() -> None:
    initial = RuntimeGeneration(_runtime_app, shutdown_seconds=5)
    successor = RuntimeGeneration(_runtime_app, shutdown_seconds=17)
    dispatcher = MutableRuntimeDispatcher(initial)

    class Config:
        def __init__(
            self, application: object, *_address: object, shutdown_seconds: int
        ) -> None:
            self.application = application
            self.timeout_graceful_shutdown = shutdown_seconds

    class Server:
        def __init__(self, config: Config) -> None:
            self.config = config
            self.should_exit = False

        def serve_review(self, start_page: object, *, command: bool) -> None:
            assert start_page is None and command is False
            assert self.config.timeout_graceful_shutdown == 5
            dispatcher.prepare(successor)
            dispatcher.transition(initial, successor, lambda: None)
            assert self.config.timeout_graceful_shutdown == 17

    with (
        patch.object(composition, "review_listener_config", Config),
        patch.object(composition, "ReviewServer", Server),
    ):
        composition._serve_runtime_dispatcher(
            dispatcher, "127.0.0.1", 7443, "certificate", "private-key"
        )


@pytest.mark.parametrize(
    ("operation", "arguments"),
    (
        ("reopen_metadata_report", ("report_id",)),
        (
            "reopen_current_metadata_report",
            ("primary", "ebooks", "item-1", "c" * 64),
        ),
        ("reopen_proposal_set", ("proposal_set_id",)),
        ("reopen_review_case", ("review_case_id",)),
    ),
)
def test_a_read_seam_refuses_an_absent_database_rather_than_creating_one(
    tmp_path: Path, operation: str, arguments: tuple[str, ...]
) -> None:
    database = tmp_path / "application.sqlite3"

    with pytest.raises(MetadataReportError):
        getattr(composition, operation)(database, *arguments)

    assert not database.exists()
    assert [] == sorted(tmp_path.iterdir())


def test_reopening_a_preview_refuses_an_absent_database_before_the_store(
    tmp_path: Path,
) -> None:
    """The artifact store is never reached, so it is never created either."""

    database = tmp_path / "application.sqlite3"
    artifacts = tmp_path / "artifacts"

    with (
        patch.object(
            composition,
            "CoverArtifactStore",
            side_effect=AssertionError("artifact store opened"),
        ) as store,
        pytest.raises(MetadataReportError),
    ):
        composition.reopen_cover_preview(
            database, artifacts, "report_id", "artifact_id", "thumbnail"
        )

    store.assert_not_called()
    assert not database.exists()
    assert not artifacts.exists()


@pytest.mark.parametrize(
    ("operation", "delegate", "arguments"),
    (
        (
            "create_proposal_set",
            "create_proposal_set_loaded",
            ("report_id",),
        ),
        (
            "run_metadata_report",
            "run_metadata_report_loaded",
            ("primary", "ebooks", "item-1", 0, "d" * 64),
        ),
    ),
)
def test_a_configuration_loading_seam_delegates_what_it_loaded(
    operation: str, delegate: str, arguments: tuple[object, ...]
) -> None:
    configuration = object()
    paths = (Path("/database"), Path("/artifacts"))

    with (
        patch.object(
            composition, "load_configuration_file", return_value=configuration
        ) as load,
        patch.object(composition, delegate, return_value="delegated") as loaded,
    ):
        result = getattr(composition, operation)(
            Path("/config.json"), *paths, *arguments
        )

    assert "delegated" == result
    load.assert_called_once_with(Path("/config.json"))
    assert loaded.call_args.args[0] is configuration
    assert paths == loaded.call_args.args[1:3]
    assert arguments == loaded.call_args.args[3:]


def test_ordinary_server_releases_first_owner_state_for_interruption_and_resume(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "application.sqlite3"
    repository = composition.open_repository(database)
    bootstrap = ReviewBootstrap(
        schema_version=REVIEW_BOOTSTRAP_SCHEMA,
        tls_certificate_file="/synthetic/certificate",
        tls_private_key_file="/synthetic/private-key",
        canonical_origin="https://setup.invalid",
    )

    token_file = tmp_path / "private" / "setup-claim-token"

    def claim_before_shutdown(_server: object) -> None:
        _server.started = True
        state = repository.setup_state_store()
        document = state.read()
        state.claim_owner(
            expected_revision=document.revision,
            owner_verifier="$argon2id$v=19$m=65536,t=3,p=4$b3duZXI$hash",
            claim_token=token_file.read_text(encoding="ascii").strip(),
        )

    with (
        patch.object(
            composition,
            "open_review_tls_identity",
            return_value=nullcontext(
                SimpleNamespace(
                    certificate_file="certificate", private_key_file="private-key"
                )
            ),
        ),
        patch.object(composition, "open_repository", return_value=repository),
        patch.object(composition, "resolve_review_bootstrap", return_value=bootstrap),
        patch.object(repository, "close", wraps=repository.close) as close,
        patch.object(
            uvicorn.Server,
            "run",
            autospec=True,
            side_effect=claim_before_shutdown,
        ) as run,
    ):
        try:
            composition.run_review_server(
                tmp_path / "config.json",
                database,
                tmp_path / "catalogue.sqlite3",
                tmp_path / "artifacts",
                "127.0.0.1",
                18444,
                first_boot_mode=FirstBootMode.INITIALIZE_SETUP,
            )
            close.assert_called_once_with()
        finally:
            if not close.called:
                repository.close()

    run.assert_called_once()
    assert not tuple(tmp_path.glob(".metadata-report-binding-*.sqlite"))
    # The first start announced its token once, on standard output only.
    announced = capfd.readouterr()
    token = token_file.read_text(encoding="ascii").strip()
    assert announced.out.count("\n") == 1 and announced.out.count(token) == 1
    assert token not in announced.err

    def resumable_setup() -> bool:
        reopened = composition.open_repository(database, create=False)
        try:
            reopened.setup_state_store().read()
            return True
        finally:
            reopened.close()

    # The claim was settled outside the setup route, so its token file is still
    # present; first boot admits it and the claimed resume removes it.
    assert (
        select_first_boot_mode(
            tmp_path,
            complete_store=lambda: False,
            resumable_setup=resumable_setup,
        )
        is FirstBootMode.RESUME_SETUP
    )
    resumed = composition.open_repository(database)
    try:
        with (
            patch.object(composition, "_compose_reviewer_access", return_value=Mock()),
            patch.object(composition, "create_setup_app", return_value=Mock()),
        ):
            composition._compose_setup_runtime_generation(
                bootstrap,
                database,
                tmp_path / "catalogue.sqlite3",
                tmp_path / "artifacts",
                resumed,
                Mock(),
                initialize=False,
            )
    finally:
        resumed.close()
    assert not token_file.exists()
    assert capfd.readouterr().out == ""


def test_setup_start_rotates_the_claim_token_and_refuses_the_earlier_one(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "application.sqlite3"
    token_file = tmp_path / "private" / "setup-claim-token"
    bootstrap = ReviewBootstrap(
        schema_version=REVIEW_BOOTSTRAP_SCHEMA,
        tls_certificate_file="/synthetic/certificate",
        tls_private_key_file="/synthetic/private-key",
        canonical_origin="https://setup.invalid",
    )
    order: list[str] = []
    retirements: list[object] = []

    def start(initialize: bool) -> str:
        repository = composition.open_repository(database)
        state = repository.setup_state_store()
        commit = cast(
            Callable[..., object],
            state.initialize if initialize else state.rotate_claim_token,
        )

        def observed_commit(*args: object, **kwargs: object) -> object:
            # The digest commits before any file or announcement exists.
            order.append(f"commit:{token_file.exists()}:{capfd.readouterr().out == ''}")
            return commit(*args, **kwargs)

        try:
            with (
                patch.object(
                    composition, "_compose_reviewer_access", return_value=Mock()
                ),
                patch.object(
                    composition, "create_setup_app", return_value=Mock()
                ) as setup_app,
                patch.object(
                    state,
                    "initialize" if initialize else "rotate_claim_token",
                    side_effect=observed_commit,
                ),
                patch.object(repository, "setup_state_store", return_value=state),
            ):
                if not initialize:
                    token_file.unlink()
                composition._compose_setup_runtime_generation(
                    bootstrap,
                    database,
                    tmp_path / "catalogue.sqlite3",
                    tmp_path / "artifacts",
                    repository,
                    Mock(),
                    initialize=initialize,
                )
            retirements.append(setup_app.call_args.kwargs["retire_claim_token"])
        finally:
            repository.close()
        information = token_file.lstat()
        assert stat.S_ISREG(information.st_mode)
        assert stat.S_IMODE(information.st_mode) == 0o600
        token = token_file.read_text(encoding="ascii")
        assert token.endswith("\n") and token.count("\n") == 1
        token = token.strip()
        out = capfd.readouterr().out
        assert out.count("\n") == 1 and out.count(token) == 1
        assert "private/setup-claim-token" in out and "restart replaces it" in out
        return token

    first = start(initialize=True)
    second = start(initialize=False)

    assert order == ["commit:False:True", "commit:False:True"]
    assert first != second and len(first) == len(second) == 43
    repository = composition.open_repository(database)
    try:
        state = repository.setup_state_store()
        document = state.read()
        assert document.revision == 2
        ((encoded,),) = repository._connection.execute(
            "SELECT document FROM owner_settings"
        )
        assert first not in encoded and second not in encoded
        assert document.claim_token_digest in encoded
        with pytest.raises(SetupClaimTokenError):
            state.claim_owner(
                expected_revision=document.revision,
                owner_verifier="$argon2id$v=19$m=65536,t=3,p=4$b3duZXI$hash",
                claim_token=first,
            )
        claimed = state.claim_owner(
            expected_revision=document.revision,
            owner_verifier="$argon2id$v=19$m=65536,t=3,p=4$b3duZXI$hash",
            claim_token=second,
        )
        assert claimed.claim_token_digest is None
    finally:
        repository.close()
    # The route's retirement removes the file once the claim has committed.
    cast(Callable[[], None], retirements[-1])()
    assert not token_file.exists()


class _ConstructionFailure(RuntimeError):
    pass


@pytest.mark.parametrize(
    ("mode", "failing"),
    (
        (FirstBootMode.INITIALIZE_SETUP, "_compose_setup_runtime_generation"),
        (FirstBootMode.RESUME_SETUP, "_compose_setup_runtime_generation"),
        (None, "_StoreRuntimeActivation"),
        (None, "compose_store_runtime_generation"),
    ),
)
def test_store_server_construction_failure_surfaces_and_closes_what_opened(
    tmp_path: Path, mode: FirstBootMode | None, failing: str
) -> None:
    control = Mock()
    setup_store = Mock()
    activation = Mock()
    bootstrap = ReviewBootstrap(
        schema_version=REVIEW_BOOTSTRAP_SCHEMA,
        tls_certificate_file="/synthetic/certificate",
        tls_private_key_file="/synthetic/private-key",
        canonical_origin="https://setup.invalid",
    )
    with (
        patch.object(
            composition, "open_review_tls_identity", return_value=nullcontext(None)
        ),
        patch.object(composition, "resolve_review_bootstrap", return_value=bootstrap),
        patch.object(composition, "open_repository", return_value=control),
        patch.object(
            composition, "_open_review_session_store", return_value=setup_store
        ),
        patch.object(composition, "_StoreRuntimeActivation", return_value=activation),
        patch.object(
            composition,
            failing,
            side_effect=_ConstructionFailure(failing),
        ),
        pytest.raises(_ConstructionFailure),
    ):
        composition.run_review_server(
            tmp_path / "absent-config.json",
            tmp_path / "application.sqlite3",
            tmp_path / "catalogue.sqlite3",
            tmp_path / "artifacts",
            "127.0.0.1",
            18444,
            first_boot_mode=mode,
        )

    control.close.assert_called_once_with()
    if mode is None:
        setup_store.close.assert_not_called()
    else:
        setup_store.close.assert_called_once_with()


def test_file_server_construction_failure_releases_what_the_generation_opened(
    tmp_path: Path,
) -> None:
    """A failed file-mode start stops its preparation lane and closes its
    stores, as a failed store generation does (#1700)."""
    repository = Mock()
    session_store = Mock()
    preparation = Mock()
    downloads = Mock()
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
        )
    }
    stand_ins["load_owner_password_binding"] = Mock(
        return_value=(Mock(), Mock(), Mock())
    )
    with (
        patch.object(
            composition, "load_configuration_file", return_value=configuration
        ),
        patch.multiple(composition, **stand_ins),
        patch.object(composition, "open_repository", return_value=repository),
        patch.object(
            composition, "_open_review_session_store", return_value=session_store
        ),
        patch.object(composition, "open_cover_download_store", return_value=downloads),
        patch.object(composition, "create_review_pipeline", return_value=preparation),
        patch.object(
            composition,
            "compose_review_application",
            side_effect=_ConstructionFailure("review application"),
        ),
        pytest.raises(_ConstructionFailure),
    ):
        composition.run_review_server(
            tmp_path / "config.json",
            tmp_path / "application.sqlite3",
            tmp_path / "catalogue.sqlite3",
            tmp_path / "artifacts",
            "127.0.0.1",
            18444,
        )

    preparation.stop.assert_called_once_with()
    downloads.close.assert_called_once_with()
    session_store.close.assert_called_once_with()
    repository.close.assert_called_once_with()


def test_file_server_serving_failure_closes_the_generation_and_keeps_its_error(
    tmp_path: Path,
) -> None:
    """A serving failure closes the generation; a failing stop is a note on
    the serving error, and the stores still close (#1700)."""
    repository = Mock()
    session_store = Mock()
    preparation = Mock()
    downloads = Mock()
    application = Mock()
    application.stop.side_effect = RuntimeError("stop failed")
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
        )
    }
    stand_ins["load_owner_password_binding"] = Mock(
        return_value=(Mock(), Mock(), Mock())
    )
    with (
        patch.object(
            composition, "load_configuration_file", return_value=configuration
        ),
        patch.multiple(composition, **stand_ins),
        patch.object(composition, "open_repository", return_value=repository),
        patch.object(
            composition, "_open_review_session_store", return_value=session_store
        ),
        patch.object(composition, "open_cover_download_store", return_value=downloads),
        patch.object(composition, "create_review_pipeline", return_value=preparation),
        patch.object(
            composition, "compose_review_application", return_value=application
        ),
        patch.object(composition, "create_review_app", return_value=Mock()),
        patch.object(
            uvicorn.Server,
            "run",
            side_effect=_ConstructionFailure("listener"),
        ),
        pytest.raises(_ConstructionFailure) as raised,
    ):
        composition.run_review_server(
            tmp_path / "config.json",
            tmp_path / "application.sqlite3",
            tmp_path / "catalogue.sqlite3",
            tmp_path / "artifacts",
            "127.0.0.1",
            18444,
        )

    assert str(raised.value) == "listener"
    assert raised.value.__notes__ == [
        "further shutdown failure: RuntimeError('stop failed')"
    ]
    application.stop.assert_called_once_with()
    downloads.close.assert_called_once_with()
    session_store.close.assert_called_once_with()


def test_exact_schema_only_kill_boundary_restarts_setup_without_generic_recovery(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    repository = composition.open_repository(database)
    repository.close()

    def uninitialized_setup() -> bool:
        reopened = composition.open_repository(database, create=False)
        try:
            return reopened.setup_state_store().is_exact_schema_only()
        finally:
            reopened.close()

    assert (
        select_first_boot_mode(
            tmp_path,
            complete_store=lambda: False,
            resumable_setup=lambda: False,
            uninitialized_setup=uninitialized_setup,
        )
        is FirstBootMode.INITIALIZE_SETUP
    )

    repository = composition.open_repository(database)
    try:
        repository.setup_state_store().initialize("0" * 64)
    finally:
        repository.close()

    assert (
        select_first_boot_mode(
            tmp_path,
            complete_store=lambda: False,
            resumable_setup=lambda: True,
            uninitialized_setup=uninitialized_setup,
        )
        is FirstBootMode.RESUME_SETUP
    )


def test_setup_mount_reachability_is_exact_bounded_and_directory_only(
    tmp_path: Path,
) -> None:
    readable = tmp_path / "books"
    readable.mkdir()
    regular = tmp_path / "not-a-directory"
    regular.write_text("synthetic", encoding="utf-8")
    bootstrap = ReviewBootstrap.model_validate(
        {
            "schema_version": REVIEW_BOOTSTRAP_SCHEMA,
            "tls_certificate_file": "/synthetic/certificate",
            "tls_private_key_file": "/synthetic/key",
            "canonical_origin": "https://review.invalid",
            "mounts": [
                {
                    "name": "books",
                    "container_path": str(readable),
                    "service_path": "/service/books",
                    "read_only": True,
                },
                {
                    "name": "file",
                    "container_path": str(regular),
                    "service_path": "/service/file",
                    "read_only": True,
                },
                {
                    "name": "missing",
                    "container_path": str(tmp_path / "missing"),
                    "service_path": "/service/missing",
                    "read_only": True,
                },
            ],
        }
    )
    assert composition._reachable_setup_mount_names(bootstrap, "/service/books") == (
        "books",
    )
    assert composition._reachable_setup_mount_names(bootstrap, "/service/file") == ()
    assert composition._reachable_setup_mount_names(bootstrap, "/service/missing") == ()


def test_first_preparation_marker_survives_settings_edit_and_repository_reopen(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    repository = composition.open_repository(database)
    settings = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [{"name": "primary", "endpoint": "https://library.invalid"}],
            "providers": [],
            "libraries": [
                {
                    "name": "books",
                    "connection": "primary",
                    "library_id": "books",
                    "media_kind": "ebook",
                    "provider_connections": [],
                    "mount": "books",
                }
            ],
        }
    )
    repository._connection.execute(  # noqa: SLF001 - composition persistence proof
        "INSERT INTO owner_settings VALUES(1,1,?)",
        (_canonical_json(settings.model_dump()),),
    )
    repository._connection.executemany(  # noqa: SLF001 - composition persistence proof
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        (
            ("connection.primary.key", "target-secret-1234"),
            ("owner.password.verifier", "$argon2id$synthetic"),
        ),
    )
    requested = repository.request_review_scan(
        "primary", "books", "books", "b" * 64, 1, first_boot=True
    )
    assert requested.scan_id == pipeline_scan_id("primary", "books", first_boot=True)
    repository.owner_settings_store().write(
        settings.model_copy(update={"revision": 2, "reduced_motion": "always_reduced"}),
        1,
        (),
    )
    repository.close()

    reopened = composition.open_repository(database, create=False)
    try:
        assert reopened.has_first_boot_preparation()
        assert reopened.owner_settings_store().read().document.revision == 2
        reopened._connection.execute(  # noqa: SLF001 - lifecycle persistence proof
            "UPDATE review_preparation_scans SET state='completed',total=1,"
            "updated_at=2 WHERE scan_id=?",
            (requested.scan_id,),
        )
        reopened._connection.execute(  # noqa: SLF001 - coherent lifecycle fixture
            "UPDATE review_preparation_presentation SET cycle_state='completed',"
            "updated_at=2 WHERE row_kind='enrollment' AND scan_id=?",
            (requested.scan_id,),
        )
        reopened._connection.execute(  # noqa: SLF001 - coherent lifecycle fixture
            "UPDATE review_preparation_presentation SET state='completed_clean',"
            "updated_at=2,completed_at=2 WHERE row_kind='run'"
        )
        assert reopened.has_first_boot_preparation()
        rescan = reopened.request_review_scan(
            "primary", "books", "books", "b" * 64, 3, first_boot=True
        )
        assert rescan.scan_id == pipeline_scan_id("primary", "books")
        assert reopened.has_first_boot_preparation()
        reopened.acknowledge_first_boot_preparation()
        assert not reopened.has_first_boot_preparation()
    finally:
        reopened.close()

    acknowledged = composition.open_repository(database, create=False)
    try:
        assert not acknowledged.has_first_boot_preparation()
        acknowledged.request_review_scan("primary", "books", "books", "b" * 64, 4)
        assert not acknowledged.has_first_boot_preparation()
    finally:
        acknowledged.close()


def test_a_store_with_no_scan_yet_still_has_its_first_preparation_to_show(
    tmp_path: Path,
) -> None:
    """A stop between saving setup and recording its first scan leaves it so."""
    repository = composition.open_repository(tmp_path / "application.sqlite3")
    try:
        assert repository.has_first_boot_preparation()
        repository._connection.execute(  # noqa: SLF001 - a store regenerated since
            "INSERT INTO derived_regenerations(derived_epoch_before,"
            "derived_epoch_after,derived_version_before,derived_version_after,"
            "derived_schema_digest_before,derived_schema_digest_after,"
            "ledger_format_version_before,ledger_format_version_after,build_version,"
            "started_at,finished_at,backup_sha256,decision_ordinal_hwm,"
            "retire_pending,counts_document) "
            "VALUES(0,1,1,1,?,?,1,1,'test',1,1,?,0,0,'{}')",
            ("a" * 64, "b" * 64, "c" * 64),
        )
        assert not repository.has_first_boot_preparation()
    finally:
        repository.close()


def test_normal_store_scan_history_never_becomes_first_preparation(
    tmp_path: Path,
) -> None:
    repository = composition.open_repository(tmp_path / "application.sqlite3")
    try:
        requested = repository.request_review_scan(
            "primary", "books", "books", "b" * 64, 1
        )
        assert requested.scan_id == pipeline_scan_id("primary", "books")
        assert not repository.has_first_boot_preparation()
    finally:
        repository.close()


def test_completed_first_library_keeps_marker_until_initial_cohort_is_terminal(
    tmp_path: Path,
) -> None:
    repository = composition.open_repository(tmp_path / "application.sqlite3")
    try:
        first = repository.request_review_scan(
            "primary", "books", "books", "b" * 64, 1, first_boot=True
        )
        second = repository.request_review_scan(
            "primary", "history", "history", "b" * 64, 1, first_boot=True
        )
        repository._connection.execute(  # noqa: SLF001 - lifecycle persistence proof
            "UPDATE review_preparation_scans SET state='completed',total=1,"
            "updated_at=2 WHERE scan_id=?",
            (first.scan_id,),
        )

        held = repository.request_review_scan(
            "primary", "books", "books", "b" * 64, 3, first_boot=True
        )
        assert held.scan_id == first.scan_id
        assert held.state == "completed"
        assert repository.has_first_boot_preparation()

        repository._connection.execute(  # noqa: SLF001 - lifecycle persistence proof
            "UPDATE review_preparation_scans SET state='completed',total=1,"
            "updated_at=4 WHERE scan_id=?",
            (second.scan_id,),
        )
        ordinary = repository.request_review_scan(
            "primary", "books", "books", "b" * 64, 5, first_boot=True
        )
        assert ordinary.scan_id == pipeline_scan_id("primary", "books")
        assert repository.has_first_boot_preparation()
    finally:
        repository.close()


def test_real_setup_server_claims_only_with_the_deployment_claim_token(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """The browser suite's claim flow, over the same real server, by HTTP alone."""
    password = "correct horse battery staple"
    with real_setup_server(tmp_path) as (origin, token_file, certificate):
        announced = capfd.readouterr().out
        token = token_file.read_text(encoding="ascii").strip()
        assert stat.S_IMODE(token_file.lstat().st_mode) == 0o600
        assert announced.count("\n") == 1 and announced.count(token) == 1
        exposed: list[str] = []
        with httpx.Client(
            base_url=origin, verify=ssl.create_default_context(cafile=certificate)
        ) as client:

            def claim(claim_token: str | None) -> httpx.Response:
                nonce = client.get("/api/setup/claim")
                assert nonce.status_code == 200 and nonce.json()["claimed"] is False
                exposed.append(nonce.text)
                response = client.post(
                    "/api/setup/session",
                    json={
                        "password": password,
                        "confirmation": password,
                        "expected_revision": nonce.json()["revision"],
                        **({} if claim_token is None else {"claim_token": claim_token}),
                    },
                    headers={"origin": origin, "x-setup-nonce": nonce.json()["nonce"]},
                )
                exposed.append(response.text + repr(dict(response.headers)))
                return response

            for refused in (claim(None), claim(token[::-1])):
                assert refused.status_code == 403
                assert refused.json() == {"detail": {"error": "claim_token"}}
            assert token_file.exists()

            claimed = claim(token)

            assert claimed.status_code == 200
            assert "ml_session" in client.cookies
            assert not token_file.exists()
            state = client.get("/api/setup/state")
            exposed.append(state.text)
            assert state.json()["next_step"] == "connect"
            # Activity facts are written only once setup commits: a facts file
            # beside the session store now would make the next boot refuse to
            # resume this setup (ADR-0117).
            private = {
                entry.name for entry in (tmp_path / "data" / "private").iterdir()
            }
            assert "activity-facts.sqlite" not in private
            assert private <= {
                "review-sessions.sqlite",
                "review-sessions.sqlite-journal",
            }
            # A replayed token claims nothing: the claimed branch is ordinary
            # sign in, so a different password is simply not the owner's.
            client.cookies.clear()
            replay = client.post(
                "/api/setup/session",
                json={
                    "password": "attacker password",
                    "confirmation": "attacker password",
                    "expected_revision": 1,
                    "claim_token": token,
                },
                headers={"origin": origin},
            )
            exposed.append(replay.text)
            assert replay.status_code == 401
            assert (
                client.post(
                    "/api/setup/session",
                    json={"password": password},
                    headers={"origin": origin},
                ).status_code
                == 200
            )
        assert all(token not in text for text in exposed)
    assert token not in capfd.readouterr().out


def test_real_server_throttles_one_client_without_blocking_another(
    tmp_path: Path,
) -> None:
    """#1384 over real TLS, uvicorn and the session database it opens.

    The test client is the trusted proxy, so each request's appended
    ``X-Forwarded-For`` address is the client the server throttles.
    """
    password = "correct horse battery staple"
    with real_setup_server(tmp_path, ("127.0.0.1",)) as (
        origin,
        token_file,
        certificate,
    ):
        token = token_file.read_text(encoding="ascii").strip()
        with httpx.Client(
            base_url=origin, verify=ssl.create_default_context(cafile=certificate)
        ) as client:
            nonce = client.get("/api/setup/claim").json()
            assert (
                client.post(
                    "/api/setup/session",
                    json={
                        "password": password,
                        "confirmation": password,
                        "expected_revision": nonce["revision"],
                        "claim_token": token,
                    },
                    headers={"origin": origin, "x-setup-nonce": nonce["nonce"]},
                ).status_code
                == 200
            )
            client.cookies.clear()

            def sign_in(forwarded: str, attempt: str) -> int:
                return client.post(
                    "/api/setup/session",
                    json={"password": attempt},
                    headers={"origin": origin, "x-forwarded-for": forwarded},
                ).status_code

            assert [sign_in("192.0.2.66", "wrong") for _ in range(5)] == [401] * 5
            assert sign_in("192.0.2.66", password) == 429
            assert sign_in("192.0.2.7", password) == 200
            assert sign_in("192.0.2.66", password) == 429
        stored = (tmp_path / "data" / "private" / "review-sessions.sqlite").read_bytes()
        assert b"192.0.2.66" not in stored and b"192.0.2.7" not in stored
