"""Fixed, least-authority entry point for the supported single container."""

from __future__ import annotations

import os
import signal
import stat
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.adapters.persistence.store_set_aside import set_aside_stores
from mechanical_librarian.application.configuration import (
    ConfigurationFileInvalid,
    ReviewBootstrapUnavailable,
)
from mechanical_librarian.application.metadata_report import PersistedStateRefusal
from mechanical_librarian.application.regenerate_derived import (
    regenerate_derived,
    upgrade_on_start,
)
from mechanical_librarian.bootstrap.composition import (
    run_review_server,
    serve_upgrade_waiting,
)
from mechanical_librarian.infrastructure.configuration import load_configuration_file
from mechanical_librarian.infrastructure.first_boot import select_first_boot_mode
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
# The line a start prints when it cannot read its settings (#2379); the
# reason stays out of it, as for every other startup refusal.
CONFIGURATION_UNREADABLE = (
    "Mechanical Librarian could not read its settings from /data/config.json "
    "and did not start. Correct the file, then restart Mechanical Librarian."
)
SETUP_SETTINGS_UNREADABLE = (
    "Mechanical Librarian could not read the settings it needs to start and "
    "did not start. Check the file mounted at /run/secrets/review-bootstrap.json, "
    "then restart Mechanical Librarian."
)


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
    except ConfigurationFileInvalid:
        raise SystemExit(CONFIGURATION_UNREADABLE) from None
    except ReviewBootstrapUnavailable:
        raise SystemExit(SETUP_SETTINGS_UNREADABLE) from None


def _data_volume() -> None:
    information = DATA.lstat()
    if not stat.S_ISDIR(information.st_mode) or information.st_uid != os.geteuid():
        raise RuntimeError("container data volume is unavailable")
    os.chmod(DATA, 0o700)


def _serve() -> None:
    signal.signal(signal.SIGTERM, _exit_on_container_stop)
    _data_volume()
    waiting = upgrade_on_start(
        SQLiteRegenerationStore(DATABASE, lambda: int(time.time())),
        configuration=lambda: load_configuration_file(CONFIG),
        grace_seconds=STOP_GRACE_SECONDS,
    ) or set_aside_stores(DATA, grace_seconds=STOP_GRACE_SECONDS)
    if waiting is not None:
        serve_upgrade_waiting(CONFIG, HOST, PORT, waiting)
        return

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
