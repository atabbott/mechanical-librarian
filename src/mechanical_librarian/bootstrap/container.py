"""Fixed, least-authority entry point for the supported single container."""

from __future__ import annotations

import os
import signal
import stat
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import DatabaseInUse
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.adapters.persistence.store_set_aside import set_aside_stores
from mechanical_librarian.application.metadata_report import (
    MetadataReportError,
    PersistedStateRefusal,
)
from mechanical_librarian.application.regenerate_derived import (
    rebuild_refused_on_start,
    regenerate_derived,
    upgrade_on_start,
    wait_for_upgrade,
)
from mechanical_librarian.bootstrap.composition import (
    run_review_server,
    serve_upgrade_waiting,
)
from mechanical_librarian.infrastructure.configuration import load_configuration_file
from mechanical_librarian.infrastructure.first_boot import (
    FirstBootError,
    select_first_boot_mode,
)
from mechanical_librarian.interfaces.cli.regenerate import (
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


def _exit_on_container_stop(_signal_number: int, _frame: object) -> None:
    """Turn Uvicorn's post-shutdown SIGTERM replay into a clean container exit."""
    raise SystemExit(0)


def main(argv: Sequence[str] | None = None) -> None:
    # The argument vector is parsed before anything under /data is touched.
    retire_pending = parse_container_arguments(sys.argv[1:] if argv is None else argv)
    try:
        if retire_pending is None:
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


def _data_volume() -> None:
    information = DATA.lstat()
    if not stat.S_ISDIR(information.st_mode) or information.st_uid != os.geteuid():
        raise RuntimeError("container data volume is unavailable")
    os.chmod(DATA, 0o700)


def _serve() -> None:
    signal.signal(signal.SIGTERM, _exit_on_container_stop)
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
            or set_aside_stores(DATA, grace_seconds=STOP_GRACE_SECONDS)
        ),
        lambda waiting: serve_upgrade_waiting(CONFIG, HOST, PORT, waiting),
    ):
        return
    try:
        _start_server()
    except (MetadataReportError, FirstBootError) as error:
        # A database this build made whose derived state the open refuses
        # is regenerated once, then started again (ADR-0108, #2462). Any
        # other failure, and a refusal the command's own admission shares,
        # stops the start as before.
        if isinstance(error, PersistedStateRefusal) or not _derived_refused():
            raise
        rebuilt = rebuild_refused_on_start(
            SQLiteRegenerationStore(DATABASE, lambda: int(time.time())),
            configuration=lambda: load_configuration_file(CONFIG),
        )
        if rebuilt is False:
            raise
        if rebuilt is not True:
            serve_upgrade_waiting(CONFIG, HOST, PORT, rebuilt)
            return
        if _derived_refused():
            # Regenerated and still refused: the open's refusal stands, and
            # the next start waits, as its rebuild would leave the same.
            raise
        _start_server()


def _derived_refused() -> bool:
    """Whether the server's open refuses the database for its content."""
    try:
        if not DATABASE.exists():
            return False
        repository = open_repository(
            DATABASE, create=False, recover_stale_bindings=True
        )
    except (PersistedStateRefusal, DatabaseInUse, OSError):
        return False
    except MetadataReportError:
        return True
    repository.close()
    return False


def _start_server() -> None:
    def complete_store() -> bool:
        repository = open_repository(
            DATABASE, create=False, recover_stale_bindings=True
        )
        try:
            repository.owner_settings_store().activate_runtime()
            return True
        except Exception:
            return False
        finally:
            repository.close()

    def resumable_setup() -> bool:
        repository = open_repository(DATABASE, create=False)
        try:
            repository.setup_state_store().read()
            return True
        except Exception:
            return False
        finally:
            repository.close()

    def uninitialized_setup() -> bool:
        repository = open_repository(DATABASE, create=False)
        try:
            return repository.setup_state_store().is_exact_schema_only()
        finally:
            repository.close()

    mode = select_first_boot_mode(
        DATA,
        complete_store=complete_store,
        resumable_setup=resumable_setup,
        uninitialized_setup=uninitialized_setup,
    )
    run_review_server(
        CONFIG,
        DATABASE,
        CATALOGUE,
        ARTIFACTS,
        HOST,
        PORT,
        first_boot_mode=mode,
    )


if __name__ == "__main__":
    main()
