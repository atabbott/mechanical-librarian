"""The container's argument vectors and start lines, and `regenerate-derived`'s
words.

The entrypoint accepts exactly three argument vectors (ADR-0108): none (the
server), `regenerate-derived` and `regenerate-derived --retire-pending`.
Every string the command prints is here, so the owner's choice among the
drafts is a change in one place. Items are named only by connection,
library, work item id and the field's label, never by a title, author, path
or value.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence

from mechanical_librarian.application.regenerate_derived import (
    BlockingItem,
    Cause,
    LibraryReport,
    Outcome,
    Reason,
    Refusal,
    WorkField,
)
from mechanical_librarian.domain.readable_activity import destination_label

USAGE = (
    "Usage: regenerate-derived [--retire-pending]. "
    "With no arguments the container starts the server."
)
COMMAND = "regenerate-derived"
RETIRE_PENDING = "--retire-pending"

REFUSALS = {
    Refusal.IN_USE: (
        "The server is still running on this volume. Stop it with docker "
        "compose down, then run regenerate-derived again."
    ),
    Refusal.NO_DATABASE: (
        "/data has no application database. Start the server to set one up."
    ),
    Refusal.INTEGRITY: (
        "The database failed SQLite's integrity check, so nothing was changed. "
        "Restore your backup of /data."
    ),
    Refusal.BACKUP_UNSAFE: (
        "/data/regeneration-backup is not a private folder Mechanical Librarian "
        "made. Move it out of /data, then run regenerate-derived again."
    ),
    Refusal.BACKUP_MISMATCH: (
        "The restore point did not match the database, so nothing was changed. "
        "Run regenerate-derived again."
    ),
    Refusal.ROLLED_BACK: (
        "Regeneration stopped and was rolled back, so the database is unchanged. "
        "Run regenerate-derived again."
    ),
    Refusal.LEDGER_ALTERED: (
        "The database's records do not match this build, so nothing was "
        "changed. Start the build that made it, or restore your backup of /data."
    ),
    Refusal.NO_ACCESS: (
        "User {uid} cannot use the database in /data, so nothing was changed. Do "
        "not restore a backup. Make that user the owner of everything in /data "
        "and set application.sqlite3 to mode 600, then run regenerate-derived "
        "again."
    ),
}
# The lines a start prints instead of a traceback (#2379). The reason stays
# out of them, as for every other startup refusal. Settings it cannot read:
CONFIGURATION_UNREADABLE = (
    "Mechanical Librarian could not read its settings from /data/config.json "
    "and did not start. Correct the file, then restart Mechanical Librarian."
)
SETUP_SETTINGS_UNREADABLE = (
    "Mechanical Librarian could not read the settings it needs to start and "
    "did not start. Check the file mounted at /run/secrets/review-bootstrap.json, "
    "then restart Mechanical Librarian."
)
# A store-mode volume that is no install, setup or clean rebuild first boot
# knows, and a /data that is not a folder the container's user owns and can
# change:
VOLUME_UNRECOGNISED = (
    "Mechanical Librarian could not use what is in /data and did not start. "
    "Restore your backup of /data, or on a new install empty /data, then "
    "restart Mechanical Librarian."
)
VOLUME_UNUSABLE = (
    "Mechanical Librarian did not start and changed nothing, because /data is "
    "not a folder that user {uid} owns and can change. Give that user the "
    "folder mounted at /data, mounted read-write, then restart Mechanical "
    "Librarian."
)
# Any other stop with nothing changed; nothing internal is ever printed.
FAILED = (
    "Regeneration could not continue, so nothing was changed. Run "
    "regenerate-derived again; if this repeats, restore your backup of /data."
)
NO_SPACE = (
    "The /data volume has {free} free and regenerate-derived needs {needed}. "
    "Free some space and run it again."
)
NO_SPACE_HELD = "Deleting /data/regeneration-backup frees the earlier restore point."
NOTHING_TO_DO = "Nothing to regenerate: this database already matches this build."

# Without the flag, what `--retire-pending` would close, before the report.
STILL_WAITING = (
    "Nothing was changed. These are still waiting. Let them finish on the "
    "previous build, or retire them with regenerate-derived --retire-pending "
    "after reading the report below:"
)
REASONS = {
    Reason.RESUME: "Resume automatic handling is waiting for its scan.",
    Reason.POLICY: "A policy change is still checking works.",
}
CAUSES = {
    Cause.WRITES_PAUSED: "Writes are paused.",
    Cause.FIELD_SUSPENDED: "Writes to this field are suspended.",
    Cause.CONNECTION_SUSPENDED: "This connection is suspended.",
    Cause.PREPARATION_PAUSED: "Preparation is paused.",
    Cause.LIBRARY_NOT_CONFIGURED: "This library is no longer in the settings.",
}
# The one thing to do ends every group line.
ADD_LIBRARY_BACK = "Add the library back in Settings on the previous build."
READ_ACTIVITY = "Start the previous build and read Activity."

# The report; a list whose count is 0 is left out.
UNWRITTEN = (
    "Answers not yet written: {n}. Each is kept if a new reading asks the same "
    "question, and asked again otherwise."
)
WRITTEN = "Answers already written: {n}."
AUTHORED = (
    "Descriptions you chose that are not yet in Audiobookshelf: {n}. Each is "
    "kept if a new reading asks the same question, and asked again otherwise."
)
AUTHORED_EARLIER = (
    "Descriptions you chose before 0.40.0 that are not yet in "
    "Audiobookshelf: {n}. Each is asked again, and Automatic stays off the "
    "description."
)
COVERS = (
    "Cover choices not yet written: {n}. Each is kept if the same cover is "
    "offered again, and asked again otherwise."
)
COVERS_ASKED = (
    "Originals you put back and larger copies of the current cover, not yet "
    "written: {n}. Each is asked again."
)
STOPPED = (
    "Writes stopped for your decision: {n}. Activity no longer counts them as "
    "needing you."
)
# A count only: each such write is read back when the server starts, and it
# stops nothing (#2200).
READBACK = (
    "Writes Audiobookshelf may have received: {n}. Each is checked in "
    "Audiobookshelf when the server starts and recorded as written or not. "
    "None is sent again."
)
UPPER_LIMITS = (
    "Counts can include answers from earlier readings, so they are upper limits."
)
REPLACES = "The restore point already in /data/regeneration-backup will be replaced."
REPLACED = "The earlier restore point in /data/regeneration-backup was replaced."
GO_AHEAD = "Nothing was changed. To go ahead, run regenerate-derived --retire-pending."
# Success (owner's choice, option B): with no report printed, and after a
# printed report, whose lists say which answers are kept.
REGENERATED = (
    "Regenerated. Your answers, settings and write history are kept. Start the "
    "server to read every library again. Delete the restore point in Settings "
    "once you are satisfied. Otherwise it is deleted after 30 days."
)
REGENERATED_AS_LISTED = (
    "Regenerated. Your settings and write history are kept, and your answers as "
    "listed above. Start the server to read every library again. Delete the "
    "restore point in Settings once you are satisfied. Otherwise it is deleted "
    "after 30 days."
)
# Only plain indexes differed, so they were updated in place (#2149); the
# update deleted its own copy and kept any earlier restore point (#2187).
INDEXES_UPDATED = (
    "Updated in place. Your answers, settings, write history and prepared work "
    "are kept, and no library will be read again. Start the server."
)
# A pending migration resets what it cannot keep (#2156): the command names
# what, and the owner finishes the upgrade on the waiting page.
RESETS = "Nothing was changed. This upgrade resets what it cannot keep:"
RESET_KEEPS = "Your settings, write permissions, API keys and owner password are kept."
RESET_FINISH = (
    "Start the container, then finish the upgrade on its page with the owner "
    "password. To keep everything as it is, start the previous build."
)
# After a saved run's own line, when it could not release the database: the
# server's open recovers what is left (#2180).
NOT_CLOSED = (
    "regenerate-derived could not finish closing the database. Starting the "
    "server finishes it."
)


def parse_container_arguments(arguments: Sequence[str]) -> bool | None:
    """None for the server, False or True for `regenerate-derived` without or
    with `--retire-pending`; any other vector raises `SystemExit(2)` after one
    usage line, before anything is opened."""
    vector = list(arguments)
    if not vector:
        return None
    if vector == [COMMAND]:
        return False
    if vector == [COMMAND, RETIRE_PENDING]:
        return True
    sys.stderr.write(USAGE + "\n")
    raise SystemExit(2)


def _size(value: int) -> str:
    if value < 1024:
        return f"{value} bytes"
    scaled = float(value)
    for unit in ("KiB", "MiB", "GiB"):
        scaled /= 1024
        if scaled < 1024 or unit == "GiB":
            break
    return f"{scaled:.1f} {unit}"


def _work(entry: WorkField) -> str:
    return f"    work {entry.item_id}, {destination_label(entry.destination)}"


def _action(causes: tuple[Cause, ...]) -> str:
    """The one thing to do: a library no longer configured can never finish
    until it is added back, whatever the item waits for."""
    if Cause.LIBRARY_NOT_CONFIGURED in causes:
        return ADD_LIBRARY_BACK
    return READ_ACTIVITY


def _waiting_lines(items: tuple[BlockingItem, ...]) -> list[str]:
    """One line per reason and its causes, ending with what to do, then the
    items it names, in the order they were found."""
    groups: dict[tuple[Reason, tuple[Cause, ...]], list[BlockingItem]] = {}
    for item in items:
        groups.setdefault((item.reason, item.causes), []).append(item)
    lines: list[str] = []
    for (reason, causes), grouped in groups.items():
        sentences = [REASONS[reason], *(CAUSES[cause] for cause in causes)]
        lines.append(" ".join([*sentences, _action(causes)]))
        for item in grouped:
            if item.connection is None:
                continue
            assert item.destination is not None
            lines.append(
                f"  {item.connection}/{item.library}, work {item.item_id}, "
                f"{destination_label(item.destination)}"
            )
    return lines


def _report_lines(report: LibraryReport) -> list[str]:
    """One library's lists, each left out at 0."""
    lines = [f"{report.connection}/{report.library}"]
    if report.unwritten:
        lines.append("  " + UNWRITTEN.format(n=len(report.unwritten)))
    if report.written:
        lines.append("  " + WRITTEN.format(n=report.written))
    for heading, entries in (
        (AUTHORED, report.authored),
        (AUTHORED_EARLIER, report.authored_earlier),
        (COVERS, report.covers),
        (COVERS_ASKED, report.covers_asked),
    ):
        if entries:
            lines.append("  " + heading.format(n=len(entries)))
            lines.extend(_work(e) for e in entries)
    if report.stopped:
        lines.append("  " + STOPPED.format(n=len(report.stopped)))
        lines.extend(_work(e) for e in report.stopped)
    if report.readback:
        lines.append("  " + READBACK.format(n=report.readback))
    return lines


def _reports(outcome: Outcome, *, done: bool) -> list[str]:
    """The report, before the run (`done` false) or after it."""
    reports = [report for report in outcome.reports if not report.empty]
    lines = [line for report in reports for line in _report_lines(report)]
    if reports:
        lines.append(UPPER_LIMITS)
    if outcome.backup_held:
        lines.append(REPLACED if done else REPLACES)
    return lines


def _regenerated(outcome: Outcome) -> list[str]:
    lines = _reports(outcome, done=True)
    printed = any(not report.empty for report in outcome.reports)
    return [*lines, REGENERATED_AS_LISTED if printed else REGENERATED]


def render(outcome: Outcome, write: Callable[[str], object]) -> int:
    """Print what happened, one line per call, and return the exit status:
    0 regenerated, updated in place or nothing to do, 1 a refusal, a report
    or a pending reset. A saved run that could not release the database adds one line
    and is still 0 (#2180)."""
    lines: list[str]
    if outcome.kind == "refused":
        assert outcome.refusal is not None
        lines = [REFUSALS[outcome.refusal].replace("{uid}", str(os.geteuid()))]
    elif outcome.kind == "startup":
        assert outcome.message is not None
        lines = [outcome.message]
    elif outcome.kind == "failed":
        lines = [FAILED]
    elif outcome.kind == "nothing_to_do":
        lines = [NOTHING_TO_DO]
    elif outcome.kind == "no_space":
        message = NO_SPACE.format(
            free=_size(outcome.free), needed=_size(outcome.needed)
        )
        lines = [message + (" " + NO_SPACE_HELD if outcome.backup_held else "")]
    elif outcome.kind == "report":
        waiting = (
            [STILL_WAITING, *_waiting_lines(outcome.items)] if outcome.items else []
        )
        lines = [*waiting, *_reports(outcome, done=False), GO_AHEAD]
    elif outcome.kind == "reset":
        assert outcome.reset is not None
        words = [f"  {word}" for word in outcome.reset.words]
        lines = [RESETS, *words, RESET_KEEPS, RESET_FINISH]
    elif outcome.kind == "indexes_updated":
        lines = [INDEXES_UPDATED]
    else:
        lines = _regenerated(outcome)
    if not outcome.closed:
        lines.append(NOT_CLOSED)
    for line in lines:
        write(line + "\n")
    return (
        0 if outcome.kind in {"regenerated", "indexes_updated", "nothing_to_do"} else 1
    )


__all__ = ["USAGE", "parse_container_arguments", "render"]
