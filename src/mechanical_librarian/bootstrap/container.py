"""Fixed, least-authority entry point for the supported single container."""

from __future__ import annotations

import os
import stat
import sys
import time
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.adapters.persistence.store_set_aside import set_aside_stores
from mechanical_librarian.application.configuration import (
    ConfigurationFileInvalid,
    ReviewBootstrapUnavailable,
    StartupVariablesRefused,
)
from mechanical_librarian.application.metadata_report import (
    MetadataReportError,
    PersistedStateRefusal,
)
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.regenerate_derived import (
    rebuild_refused_on_start,
    regenerate_derived,
    start_rebuilding_refused,
    upgrade_on_start,
    wait_for_upgrade,
)
from mechanical_librarian.application.restore_point_lapse import (
    process_clock_stepped,
    sample_process_clock,
)
from mechanical_librarian.bootstrap.composition import (
    checking_page,
    run_review_server,
    serve_upgrade_waiting,
)
from mechanical_librarian.infrastructure.configuration import load_configuration_file
from mechanical_librarian.infrastructure.container_stop import ending_on_stop
from mechanical_librarian.infrastructure.first_boot import (
    FirstBootError,
    VolumeStore,
    VolumeUnrecognised,
    select_first_boot_mode,
)
from mechanical_librarian.infrastructure.memory_trim import returning_freed_memory
from mechanical_librarian.interfaces.cli.regenerate import (
    CONFIGURATION_UNREADABLE,
    SETUP_SETTINGS_UNREADABLE,
    VOLUME_UNRECOGNISED,
    VOLUME_UNUSABLE,
    parse_container_arguments,
    render,
)

DATA = Path("/data")
CONFIG = DATA / "config.json"
DATABASE = DATA / "application.sqlite3"
CATALOGUE = DATA / "catalogue.sqlite3"
ARTIFACTS = DATA / "artifacts"
# The in-container bind stays on every interface so a published port mapping
# reaches it. Which interfaces the port is published *on* is the host's choice,
# and `compose.yaml` makes it loopback by default.
HOST = "0.0.0.0"
PORT = 8443
# Compose's `stop_grace_period`: how long a start waits for another holder of
# /data to stop before it shows the waiting page.
STOP_GRACE_SECONDS = 610


class _VolumeUnusable(RuntimeError):
    """/data is missing, not a folder, owned by another user or read-only."""


def main(argv: Sequence[str] | None = None) -> None:
    # The argument vector is parsed before anything under /data is touched.
    retire_pending = parse_container_arguments(sys.argv[1:] if argv is None else argv)
    try:
        if retire_pending is None:
            with ending_on_stop():
                _serve()
            return
        _data_volume()
        outcome = regenerate_derived(
            SQLiteRegenerationStore(DATABASE, lambda: int(time.time())),
            retire_pending=retire_pending,
            configuration=lambda: load_configuration_file(CONFIG),
        )
        raise SystemExit(render(outcome, sys.stdout.write))
    except PersistedStateRefusal as refusal:
        # One line on stderr and exit status 1, the owner's guidance only.
        raise SystemExit(str(refusal)) from None
    except ConfigurationFileInvalid:
        raise SystemExit(CONFIGURATION_UNREADABLE) from None
    except StartupVariablesRefused as refusal:
        # Already the owner's one line: the variable to correct, no value.
        raise SystemExit(str(refusal)) from None
    except ReviewBootstrapUnavailable:
        raise SystemExit(SETUP_SETTINGS_UNREADABLE) from None
    except VolumeUnrecognised:
        raise SystemExit(VOLUME_UNRECOGNISED) from None
    except _VolumeUnusable:
        raise SystemExit(VOLUME_UNUSABLE.format(uid=os.geteuid())) from None


def _data_volume() -> None:
    try:
        information = DATA.lstat()
        if not stat.S_ISDIR(information.st_mode) or information.st_uid != os.geteuid():
            raise _VolumeUnusable("container data volume is unavailable")
        os.chmod(DATA, 0o700)
    except OSError:
        raise _VolumeUnusable("container data volume is unavailable") from None


def _serve() -> None:
    sample_process_clock()
    _data_volume()
    store = SQLiteRegenerationStore(DATABASE, lambda: int(time.time()))
    # A reset's page hands back the owner's confirmation for one more attempt.
    if not wait_for_upgrade(
        lambda confirmation: (
            upgrade_on_start(
                store,
                configuration=lambda: load_configuration_file(CONFIG),
                grace_seconds=STOP_GRACE_SECONDS,
                confirmation=confirmation,
            )
            or set_aside_stores(
                DATA,
                grace_seconds=STOP_GRACE_SECONDS,
                clock_stepped=process_clock_stepped,
            )
        ),
        partial(serve_upgrade_waiting, CONFIG, HOST, PORT),
    ):
        return
    start_rebuilding_refused(
        # Each start of the server, and no waiting page, runs inside the trim.
        returning_freed_memory()(_start_server),
        lambda: rebuild_refused_on_start(
            store, configuration=lambda: load_configuration_file(CONFIG)
        ),
        refused=store.open_refuses,
        refusals=(MetadataReportError, FirstBootError),
        serve_waiting=partial(serve_upgrade_waiting, CONFIG, HOST, PORT),
    )


def _start_server() -> None:
    # The whole content check runs once per start: the server uses the store
    # the check admitted, and /data stays locked in between. The page answers
    # meanwhile, and closes before a failure reaches the caller.
    with (
        checking_page(CONFIG, HOST, PORT) as page,
        VolumeStore(
            lambda: open_repository(DATABASE, create=False),
            checked=lambda: open_repository(
                DATABASE,
                create=False,
                cross_thread=True,
                admission=OperationAdmission(),
                recover_stale_bindings=True,
                activity_documents=ActivityDocuments(),
            ),
        ) as store,
    ):
        mode = select_first_boot_mode(
            DATA,
            complete_store=store.complete,
            resumable_setup=store.resumable_setup,
            uninitialized_setup=store.uninitialized_setup,
        )
        run_review_server(
            CONFIG,
            DATABASE,
            CATALOGUE,
            ARTIFACTS,
            HOST,
            PORT,
            first_boot_mode=mode,
            repository=store.repository,
            start_page=page,
        )


if __name__ == "__main__":
    main()
