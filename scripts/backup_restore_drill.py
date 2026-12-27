#!/usr/bin/env python3
"""The backup and restore drill that release qualification asks for.

A workbench instrument, deliberately not part of the installed product. It runs
from a clean checkout of the release candidate against images built from exact
revisions, on a synthetic library served by a disposable Audiobookshelf
(pinned to the oldest supported release), all inside Docker. It needs no
credential, no network beyond pulling that image, and no private data; it
never reads the retained snapshots.

Two cases, each on fresh volumes:

``backup-restore`` (always). The candidate is set up through first run and
used: it prepares the library, the owner answers fields (a value and a cover
accepted, written to Audiobookshelf and read back, one field kept as it is and
one pinned), grants write consent, and pauses both writes and preparation.
Every file the build left in ``/data`` must be owner-only. The drill then
follows ``docs/operations/backups-and-recovery.md`` for the ``/data`` volume:
a graceful stop, a copy of the complete volume preserving ownership and modes,
and the copy verified as the page says (integrity and foreign-key checks, every
cover digest the page's query names present as a regular file whose SHA-256 is
its name, and each kept original in ``private/retained-covers`` named by its
own), and the volume of deploy-side files copied with it. It records a
census of the ledger (ADR-0108: every ledger table's row count and a digest of
its rows, never a value), destroys both volumes, restores both copies into
new ones, starts the candidate and checks, through the API, that every ledger row
came back, that the owner's password, both pauses, write permission and pin
hold, and that preparation, once resumed, scans the library again without
losing a report.

``upgrade-rollback`` (with ``--previous-source-sha``). The previous build is
set up and used the same way, then the candidate is started on its volume.
The drill requires the start to regenerate and keep a restore point in
``/data/regeneration-backup`` (ADR-0108, "Upgrade on start"), records an
answer the owner gives on the candidate, then goes back to the previous build
by the steps in ``docs/operations/upgrades.md`` ("The restore point"): move the
provider-recovery database out, put the copy in place of the database, remove
the copies' file lists, and start the previous build. Every ledger row from
before the upgrade must come back, and the answer given on the candidate must
be gone. An answer a start carries to a later case of the same field counts
as kept (``ANSWER_COLUMNS``), and the candidate's answer is found by the rows
an owner's answer records, not carried ones (``OWNER_RECORDED``). A start
must regenerate when the two revisions differ in ``DERIVED_VERSION`` or
``LEDGER_FORMAT_VERSION``. When it regenerates nothing, the case reports
``"restore_point": false``, going back is starting the previous build on the
same volume, and every row, the candidate's answer included, must be kept.

The verdict is one JSON document (``backup-restore-drill-v1``) on stdout and,
with ``--output``, in a new owner-only file: per case, the steps that passed,
ledger table counts and digests, artifact and derived-row counts, and the
first failure as a closed code. It never holds a title, path, token or value.
The exit status is 0 when every case passed and 1 otherwise.

Usage:
    uv run python scripts/backup_restore_drill.py --source-sha "$(git rev-parse HEAD)" \
        [--previous-source-sha SHA] [--image TAG] [--previous-image TAG] \
        [--output drill.json]

``--image`` and ``--previous-image`` use images already built from those
revisions (their ``org.opencontainers.image.revision`` label must name the
revision) instead of building them from ``git archive``.

The census runs inside each image, as the container user, with the volume
mounted read-only (``--inside census``), so it reads the ledger table list of
the build that owns the volume.
"""

from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
import zlib
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

DRILL_SCHEMA: Final = "backup-restore-drill-v1"
CENSUS_SCHEMA: Final = "backup-restore-census-v1"
# The oldest Audiobookshelf the product supports (docs/reference/compatibility.md),
# the same pin the field-effect qualifier writes against.
AUDIOBOOKSHELF_IMAGE: Final = (
    "ghcr.io/advplyr/audiobookshelf:2.26.0@sha256:"
    "16685fbba37a21d403f5390b907d286e15b3086d26527269b4ad785f71f571e5"
)
OWNERSHIP_LABEL: Final = "org.mechanical-librarian.qualification-run"
REVISION_LABEL: Final = "org.opencontainers.image.revision"
CONTAINER_USER: Final = "65532:65532"
CONTAINER_PYTHON: Final = "/opt/mechanical-librarian/bin/python"
OWNER_PASSWORD: Final = "synthetic drill owner password"
ORIGIN: Final = "http://review.test"
# compose.yaml's stop_grace_period: the documented stop waits this long.
STOP_GRACE_SECONDS: Final = 610
READY_SECONDS: Final = 180
PREPARATION_SECONDS: Final = 180
WRITE_SECONDS: Final = 120
LIBRARY_NAME: Final = "drill-books"
CONNECTION_NAME: Final = "primary"
# What the ADR-0108 ledger holds that the brief asks a restore to bring back,
# by the table that holds it. Each must have at least one row before backup.
REQUIRED_LEDGER_ROWS: Final = {
    "settings": ("owner_settings", "owner_setting_secrets"),
    "consents": ("field_effect_consents",),
    "pauses": ("field_effect_control", "review_preparation_owner_control"),
    "decisions": ("human_decisions", "human_decision_events", "owner_field_answers"),
    "holds": ("field_effect_hold_steps",),
    "written covers": ("owner_cover_selections", "owner_cover_pointers"),
    "writes": ("field_effects", "field_effect_events"),
}
# A started build may carry an owner's answer to a later case of the same
# field (a "human_decision_carried" event): the answer row is rewritten with a
# new id and ordinal and links back to the one it replaced. A later census
# therefore compares these tables by what the owner chose, by these columns,
# and every other ledger table by whole rows.
ANSWER_COLUMNS: Final = {
    "owner_field_answers": (
        "connection_name",
        "library_name",
        "item_id",
        "destination",
        "source",
        "outcome",
        "value_document",
        "pin_fingerprint",
        "cover_selection_id",
    ),
}
# Counters a start moves on: a later census needs a value at least as high.
COUNTER_COLUMNS: Final = {"owner_answer_ordinal": "ordinal"}
# Where an owner's decision is recorded, append-only: the rollback case looks
# here for the answer given on the candidate.
DECISION_TABLES: Final = ("human_decisions", "human_decision_events")
# The rows of those tables an owner's own answer records, as against a start
# carrying an earlier answer to a later case (``human_decision_carried``).
OWNER_RECORDED: Final = {
    "human_decisions": ("carried_from", "carried_from IS NULL"),
    "human_decision_events": ("kind", "kind = 'human_decision_recorded'"),
}
# Kept cover originals: `<sha256 of content>.retained` (backups page table).
RETAINED_SUFFIX: Final = ".retained"
# A synthetic, generated library: titles and people are invented.
BOOKS: Final = (
    ("drill-one", "Synthetic Drill One", "Ada Synthetic", "en"),
    ("drill-two", "Synthetic Drill Two", "Bram Synthetic", "fr"),
    ("drill-three", "Synthetic Drill Three", "Cleo Synthetic", "de"),
)


class DrillError(RuntimeError):
    """A closed failure code; never carries command output or a value."""

    def __init__(self, code: str) -> None:
        if re.fullmatch(r"[a-z0-9_]{1,80}", code) is None:
            raise ValueError("invalid drill failure code")
        self.code = code
        super().__init__(code)


# --- The census: run inside the image that owns the volume --------------------


def _canonical(value: object) -> object:
    if isinstance(value, bytes):
        return {"bytes_sha256": hashlib.sha256(value).hexdigest()}
    if isinstance(value, float):
        return {"real": repr(value)}
    return value


def _row_digest(row: Sequence[object]) -> str:
    text = json.dumps(
        [_canonical(value) for value in row],
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _owner_only(path: Path) -> bool:
    information = path.lstat()
    return (
        information.st_uid == 65532
        and stat.S_IMODE(information.st_mode) & 0o077 == 0
        and not stat.S_ISLNK(information.st_mode)
    )


def census(data: Path, ledger_tables: frozenset[str]) -> dict[str, object]:
    """Counts and digests of one stopped ``/data``; never a value or a name.

    ``ledger_tables`` is the owning build's ``LEDGER_TABLES``. Each ledger
    table reports its row count, the digest of its rows in a stable order and
    each row's digest, so a later census can show which rows went missing.
    Every other table counts as derived and reports only its row total.
    """
    database = data / "application.sqlite3"
    hot = sorted(
        suffix
        for suffix in ("-journal", "-wal")
        if (data / f"application.sqlite3{suffix}").exists()
        and (data / f"application.sqlite3{suffix}").stat().st_size > 0
    )
    connection = sqlite3.connect(f"file:{database}?mode=ro&immutable=1", uri=True)
    try:
        tables = [
            name
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT GLOB 'sqlite_*' ORDER BY name"
            )
        ]
        ledger: dict[str, dict[str, object]] = {}
        derived_rows = 0
        derived_tables = 0
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            if table in ledger_tables:
                rows = sorted(
                    _row_digest(row)
                    for row in connection.execute(f"SELECT * FROM {quoted}")
                )
                ledger[table] = {
                    "rows": len(rows),
                    "digest": hashlib.sha256("".join(rows).encode()).hexdigest(),
                    "row_digests": rows,
                }
                if table in ANSWER_COLUMNS:
                    present = {
                        column
                        for (_, column, *_) in connection.execute(
                            f"PRAGMA table_info({quoted})"
                        )
                    }
                    if not set(ANSWER_COLUMNS[table]) <= present:
                        # A narrower comparison would pass unnoticed.
                        raise DrillError("census_invalid")
                    columns = ",".join(
                        '"' + column + '"' for column in ANSWER_COLUMNS[table]
                    )
                    ledger[table]["answer_digests"] = sorted(
                        _row_digest(row)
                        for row in connection.execute(f"SELECT {columns} FROM {quoted}")
                    )
                if table in OWNER_RECORDED:
                    column, condition = OWNER_RECORDED[table]
                    if column not in {
                        name
                        for (_, name, *_) in connection.execute(
                            f"PRAGMA table_info({quoted})"
                        )
                    }:
                        raise DrillError("census_invalid")
                    ledger[table]["recorded_digests"] = sorted(
                        _row_digest(row)
                        for row in connection.execute(
                            f"SELECT * FROM {quoted} WHERE {condition}"
                        )
                    )
                if table in COUNTER_COLUMNS:
                    counter = connection.execute(
                        f'SELECT max("{COUNTER_COLUMNS[table]}") FROM {quoted}'
                    ).fetchone()[0]
                    ledger[table]["counter"] = counter if type(counter) is int else 0
            else:
                derived_tables += 1
                derived_rows += connection.execute(
                    f"SELECT count(*) FROM {quoted}"
                ).fetchone()[0]
        reports = (
            connection.execute("SELECT count(*) FROM metadata_reports").fetchone()[0]
            if "metadata_reports" in tables
            else None
        )
    finally:
        connection.close()
    names, mismatched = _content_named(data / "artifacts", "")
    retained, retained_mismatched = _content_named(
        data / "private" / "retained-covers", RETAINED_SUFFIX
    )
    restore_point = data / "regeneration-backup"
    copies = (
        sorted(path.name for path in restore_point.glob("epoch-*.sqlite3"))
        if restore_point.is_dir()
        else []
    )
    stores = sorted(
        str(path.relative_to(data))
        for path in (*data.glob("*.sqlite3"), *data.glob("private/*.sqlite"))
    )
    entries = sorted(data.rglob("*"))
    not_owner_only = [path for path in entries if not _owner_only(path)]
    modes = hashlib.sha256(
        json.dumps(
            [
                [
                    str(path.relative_to(data)),
                    information.st_mode,
                    information.st_uid,
                    information.st_gid,
                ]
                for path in entries
                if (information := path.lstat())
            ]
        ).encode()
    ).hexdigest()
    return {
        "schema": CENSUS_SCHEMA,
        "hot_journals": hot,
        "ledger": ledger,
        "derived": {"tables": derived_tables, "rows": derived_rows},
        "reports": reports,
        "artifacts": {
            "files": len(names),
            "digest": hashlib.sha256("".join(names).encode()).hexdigest(),
            "mismatched": mismatched,
        },
        "retained_covers": {
            "files": len(retained),
            "digest": hashlib.sha256("".join(retained).encode()).hexdigest(),
            "mismatched": retained_mismatched,
        },
        "restore_point_copies": len(copies),
        "stores": stores,
        "not_owner_only": len(not_owner_only),
        "modes_digest": modes,
    }


# The query the backup page gives for the cover digests a backup must hold.
_COVER_REFERENCES_SQL: Final = """
SELECT substr(artifact_id, 7) FROM metadata_report_cover_references
 WHERE artifact_id IS NOT NULL AND source_id NOT LIKE 'retained_%'
UNION
SELECT preview_digest FROM metadata_report_cover_references
 WHERE preview_digest IS NOT NULL
"""


def _content_named(directory: Path, suffix: str) -> tuple[list[str], int]:
    """The file names in ``directory`` and how many are not named by the
    SHA-256 of their content plus ``suffix`` (a symlink or other non-file
    counts as not)."""
    names = sorted(os.listdir(directory)) if directory.is_dir() else []
    mismatched = 0
    for name in names:
        path = directory / name
        if not stat.S_ISREG(path.lstat().st_mode) or (
            hashlib.sha256(path.read_bytes()).hexdigest() + suffix != name
        ):
            mismatched += 1
    return names, mismatched


def verify_backup(data: Path) -> dict[str, object]:
    """Verify one copied ``/data`` exactly as the backup page says.

    ``PRAGMA integrity_check`` and ``PRAGMA foreign_key_check`` on the copied
    application database, and every cover digest it references present in the
    copied ``artifacts/`` as a regular file, not a symlink, whose SHA-256 is
    its name. The originals kept for Put back are in
    ``private/retained-covers``, which the page's query leaves out; each must
    be named by its content's SHA-256 plus ``.retained``, as the page's table
    says. File contents are hashed, never printed.
    """
    database = data / "application.sqlite3"
    connection = sqlite3.connect(f"file:{database}?mode=ro&immutable=1", uri=True)
    try:
        integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
        foreign = connection.execute("PRAGMA foreign_key_check").fetchall()
        has_references = (
            connection.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' "
                "AND name='metadata_report_cover_references'"
            ).fetchone()[0]
            == 1
        )
        referenced = (
            sorted(row[0] for row in connection.execute(_COVER_REFERENCES_SQL))
            if has_references
            else []
        )
    finally:
        connection.close()
    missing = 0
    for digest in referenced:
        path = data / "artifacts" / str(digest)
        try:
            information = path.lstat()
        except FileNotFoundError:
            missing += 1
            continue
        if (
            not stat.S_ISREG(information.st_mode)
            or hashlib.sha256(path.read_bytes()).hexdigest() != digest
        ):
            missing += 1
    return {
        "integrity_ok": integrity == ["ok"],
        "foreign_keys_ok": foreign == [],
        "cover_references": len(referenced),
        "cover_references_missing": missing,
        "retained_covers_mismatched": _content_named(
            data / "private" / "retained-covers", RETAINED_SUFFIX
        )[1],
    }


def _inside(arguments: Sequence[str]) -> int:
    """The in-image entry: ``--inside census|verify /data``."""
    if len(arguments) != 2 or arguments[0] not in ("census", "verify"):
        return 2
    data = Path(arguments[1])
    if arguments[0] == "verify":
        result = verify_backup(data)
    else:
        from mechanical_librarian.adapters.persistence.schema import LEDGER_TABLES

        result = census(data, frozenset(LEDGER_TABLES))
    sys.stdout.write(json.dumps(result, sort_keys=True, separators=(",", ":")) + "\n")
    return 0


# --- Comparing censuses ------------------------------------------------------


def _ledger(value: dict[str, object]) -> dict[str, dict[str, object]]:
    ledger = value.get("ledger")
    if type(ledger) is not dict:
        raise DrillError("census_invalid")
    return ledger


def ledger_summary(value: dict[str, object]) -> dict[str, dict[str, object]]:
    """Each ledger table's count and digest, without the row digests."""
    return {
        table: {"rows": entry["rows"], "digest": entry["digest"]}
        for table, entry in sorted(_ledger(value).items())
    }


def ledger_equal(before: dict[str, object], after: dict[str, object]) -> list[str]:
    """The ledger tables whose rows differ in any way."""
    first, second = ledger_summary(before), ledger_summary(after)
    return sorted(
        table
        for table in set(first) | set(second)
        if first.get(table) != second.get(table)
    )


def ledger_kept(before: dict[str, object], after: dict[str, object]) -> list[str]:
    """The ledger tables that lost or changed a row ``before`` held.

    Rows the later census added are allowed: a started build records new
    events. A row whose content changed counts as lost, since its old digest
    is gone. The tables in ``ANSWER_COLUMNS`` compare by the owner's choice
    instead, so an answer the build carried to a later case is kept, and the
    counters in ``COUNTER_COLUMNS`` only by never going back.
    """
    first, second = _ledger(before), _ledger(after)

    def went_back(entry: dict[str, object], later: object) -> bool:
        counter = entry["counter"]
        moved = later.get("counter") if type(later) is dict else None
        return type(moved) is not int or type(counter) is not int or moved < counter

    def rows(entry: object) -> Counter[str]:
        if type(entry) is not dict:
            return Counter()
        digests = entry.get("answer_digests", entry.get("row_digests"))
        return Counter(
            value
            for value in (digests if type(digests) is list else ())
            if type(value) is str
        )

    return sorted(
        table
        for table, entry in first.items()
        if (
            went_back(entry, second.get(table))
            if "counter" in entry
            else rows(entry) - rows(second.get(table))
        )
    )


def rows_added(
    before: dict[str, object],
    after: dict[str, object],
    tables: Sequence[str],
    *,
    owner_recorded: bool = False,
) -> Counter[tuple[str, str]]:
    """The whole rows of ``tables`` that ``after`` holds and ``before`` does not.

    With ``owner_recorded``, only the rows an owner's own answer recorded
    (``OWNER_RECORDED``) count on the ``after`` side, not carried ones.
    """
    first, second = _ledger(before), _ledger(after)

    def rows(entry: object, key: str = "row_digests") -> Counter[str]:
        digests = entry.get(key) if type(entry) is dict else None
        return Counter(
            value
            for value in (digests if type(digests) is list else ())
            if type(value) is str
        )

    return Counter(
        {
            (table, digest): count
            for table in tables
            for digest, count in (
                rows(
                    second.get(table),
                    "recorded_digests" if owner_recorded else "row_digests",
                )
                - rows(first.get(table))
            ).items()
        }
    )


def missing_required(value: dict[str, object]) -> list[str]:
    """The brief's ledger items with no row in ``value``."""
    ledger = _ledger(value)
    return sorted(
        item
        for item, tables in REQUIRED_LEDGER_ROWS.items()
        if any(
            type(ledger.get(table)) is not dict or ledger[table]["rows"] == 0
            for table in tables
        )
    )


# --- Docker ------------------------------------------------------------------


ROOT = Path(__file__).resolve().parents[1]


def _run(
    arguments: Sequence[str],
    code: str,
    *,
    stdin: bytes | None = None,
    timeout: int = 900,
) -> str:
    try:
        result = subprocess.run(
            list(arguments),
            cwd=ROOT,
            check=False,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DrillError(code) from error
    if result.returncode != 0:
        raise DrillError(code)
    return result.stdout.decode("utf-8", "replace").strip()


@dataclass
class _Resources:
    """Everything one run creates, labelled with its id and removed at the end."""

    run_id: str
    containers: list[str] = field(default_factory=list)
    volumes: list[str] = field(default_factory=list)
    networks: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)

    def label(self) -> list[str]:
        return ["--label", f"{OWNERSHIP_LABEL}={self.run_id}"]

    def owned(self, kind: str, name: str) -> bool:
        template = (
            "{{ index .Labels " + json.dumps(OWNERSHIP_LABEL) + " }}"
            if kind in ("volume", "network")
            else "{{ index .Config.Labels " + json.dumps(OWNERSHIP_LABEL) + " }}"
        )
        command = (
            ["docker", kind, "inspect", name, "--format", template]
            if kind in ("volume", "network", "image")
            else ["docker", "inspect", name, "--format", template]
        )
        result = subprocess.run(
            command, check=False, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        return result.returncode == 0 and result.stdout.decode().strip() == self.run_id

    def volume(self, name: str) -> str:
        _run(["docker", "volume", "create", *self.label(), name], "volume_failed")
        self.volumes.append(name)
        return name

    def remove_volume(self, name: str) -> None:
        if not self.owned("volume", name):
            raise DrillError("volume_ownership_failed")
        _run(["docker", "volume", "rm", name], "volume_remove_failed")
        self.volumes.remove(name)

    def cleanup(self) -> None:
        for kind, names, command in (
            ("container", self.containers, ["docker", "rm", "-f"]),
            ("volume", self.volumes, ["docker", "volume", "rm"]),
            ("network", self.networks, ["docker", "network", "rm"]),
            ("image", self.images, ["docker", "image", "rm"]),
        ):
            for name in reversed(names):
                if self.owned(kind, name):
                    subprocess.run(
                        [*command, name],
                        check=False,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            names.clear()


def _git(*arguments: str) -> str:
    return _run(["git", *arguments], "source_unavailable")


def _build_image(resources: _Resources, source_sha: str) -> str:
    tag = f"mechanical-librarian-drill:{source_sha[:12]}-{resources.run_id[:12]}"
    archive = subprocess.run(
        ["git", "archive", "--format=tar", source_sha],
        cwd=ROOT,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if archive.returncode != 0:
        raise DrillError("source_snapshot_failed")
    with tempfile.TemporaryDirectory(prefix="ml-drill-source-") as temporary:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout), mode="r:") as contents:
            contents.extractall(temporary, filter="data")
        _run(
            [
                "docker",
                "build",
                "--pull=false",
                "--label",
                f"{REVISION_LABEL}={source_sha}",
                *resources.label(),
                "-t",
                tag,
                temporary,
            ],
            "image_build_failed",
            timeout=3600,
        )
    resources.images.append(tag)
    return tag


def _checked_image(image: str, source_sha: str) -> str:
    revision = _run(
        [
            "docker",
            "image",
            "inspect",
            image,
            "--format",
            "{{ index .Config.Labels " + json.dumps(REVISION_LABEL) + " }}",
        ],
        "image_unavailable",
    )
    if revision != source_sha:
        raise DrillError("image_revision_mismatch")
    return image


def _in_image(image: str, code: str) -> str:
    """Run Python source in ``image`` as the container user, offline."""
    return _run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            CONTAINER_USER,
            "--read-only",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--entrypoint",
            CONTAINER_PYTHON,
            image,
            "-I",
            "-c",
            code,
        ],
        "image_probe_failed",
    )


def _image_versions(image: str) -> dict[str, object]:
    """The bootstrap schema and the derived and ledger versions ``image`` ships."""
    text = _in_image(
        image,
        "import json\n"
        "from mechanical_librarian.adapters.persistence import schema\n"
        "from mechanical_librarian.infrastructure.settings_authority import "
        "REVIEW_BOOTSTRAP_SCHEMA\n"
        "print(json.dumps({'bootstrap': REVIEW_BOOTSTRAP_SCHEMA, "
        "'derived': schema.DERIVED_VERSION, "
        "'ledger': schema.LEDGER_FORMAT_VERSION}))",
    )
    value = json.loads(text)
    if type(value) is not dict:
        raise DrillError("image_probe_failed")
    return value


def _inside_volume(image: str, volume: str, action: str) -> dict[str, object]:
    """Run this script's census or verification in ``image`` over ``volume``."""
    text = _run(
        [
            "docker",
            "run",
            "--rm",
            "--user",
            CONTAINER_USER,
            "--read-only",
            "--network",
            "none",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--mount",
            f"type=volume,src={volume},dst=/data,readonly",
            "--mount",
            f"type=bind,src={Path(__file__).resolve().parent},dst=/drill,readonly",
            "--entrypoint",
            CONTAINER_PYTHON,
            image,
            "-I",
            "/drill/" + Path(__file__).name,
            "--inside",
            action,
            "/data",
        ],
        f"{action}_failed",
    )
    value = json.loads(text)
    if type(value) is not dict:
        raise DrillError(f"{action}_failed")
    return value


def _as_root(image: str, mounts: Sequence[str], script: str, code: str) -> None:
    """One shell step as root over volumes, as the owner does on the host."""
    arguments = ["docker", "run", "--rm", "--user", "0:0", "--network", "none"]
    for mount in mounts:
        arguments += ["--mount", mount]
    _run(
        [*arguments, "--entrypoint", "/bin/sh", image, "-c", script],
        code,
        timeout=1800,
    )


# --- The synthetic library -----------------------------------------------------


def _png(width: int, height: int, colour: tuple[int, int, int]) -> bytes:
    """One flat-coloured RGB PNG, built with the standard library."""

    def chunk(kind: bytes, payload: bytes) -> bytes:
        body = kind + payload
        return (
            struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))
        )

    row = b"\x00" + bytes(colour) * width
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * height, 9))
        + chunk(b"IEND", b"")
    )


def _cover(index: int, width: int) -> bytes:
    """Book ``index``'s cover picture at ``width`` pixels wide (2:3)."""
    return _png(width, width * 3 // 2, (40 + 60 * index, 90, 160 - 40 * index))


def _upload_cover(base: str, token: str, item: str, picture: bytes) -> None:
    boundary = uuid.uuid4().hex
    body = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="cover"; '
            f'filename="cover.png"\r\nContent-Type: image/png\r\n\r\n'
        ).encode()
        + picture
        + f"\r\n--{boundary}--\r\n".encode()
    )
    request = urllib.request.Request(
        f"{base}/api/items/{item}/cover",
        data=body,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            if response.status != 200:
                raise DrillError("audiobookshelf_cover_failed")
    except urllib.error.HTTPError as error:
        raise DrillError("audiobookshelf_cover_failed") from error


def _epub(path: Path, title: str, author: str, language: str, cover: bytes) -> None:
    """A minimal valid EPUB 3 package with invented metadata and a cover."""
    package = (
        "<?xml version='1.0'?><package xmlns='http://www.idpf.org/2007/opf' "
        "xmlns:opf='http://www.idpf.org/2007/opf' version='3.0' "
        "unique-identifier='book'><metadata "
        "xmlns:dc='http://purl.org/dc/elements/1.1/'>"
        f"<dc:identifier id='book'>urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, title)}"
        f"</dc:identifier><dc:title>{title}</dc:title>"
        f"<dc:creator opf:role='aut'>{author}</dc:creator>"
        f"<dc:language>{language}</dc:language>"
        "<dc:publisher>Drill Press</dc:publisher><dc:date>2024-05-06</dc:date>"
        "<meta property='dcterms:modified'>2026-01-01T00:00:00Z</meta>"
        "<meta name='cover' content='cover'/>"
        "</metadata><manifest><item id='cover' href='cover.png' "
        "media-type='image/png' properties='cover-image'/>"
        "<item id='nav' href='nav.xhtml' "
        "media-type='application/xhtml+xml' properties='nav'/>"
        "<item id='chapter' href='chapter.xhtml' "
        "media-type='application/xhtml+xml'/></manifest>"
        "<spine><itemref idref='chapter'/></spine></package>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED
        )
        archive.writestr(
            "META-INF/container.xml",
            "<?xml version='1.0'?><container version='1.0' "
            "xmlns='urn:oasis:names:tc:opendocument:xmlns:container'><rootfiles>"
            "<rootfile full-path='OEBPS/content.opf' "
            "media-type='application/oebps-package+xml'/></rootfiles></container>",
        )
        archive.writestr("OEBPS/content.opf", package)
        archive.writestr("OEBPS/cover.png", cover)
        archive.writestr(
            "OEBPS/nav.xhtml",
            "<?xml version='1.0'?><html xmlns='http://www.w3.org/1999/xhtml'>"
            "<head><title>Contents</title></head><body><nav epub:type='toc' "
            "xmlns:epub='http://www.idpf.org/2007/ops'><ol><li>"
            "<a href='chapter.xhtml'>Chapter</a></li></ol></nav></body></html>",
        )
        archive.writestr(
            "OEBPS/chapter.xhtml",
            "<?xml version='1.0'?><html xmlns='http://www.w3.org/1999/xhtml'>"
            "<head><title>Chapter</title></head><body><p>Synthetic drill text."
            "</p></body></html>",
        )


def _http_json(
    method: str,
    url: str,
    *,
    token: str | None = None,
    payload: object | None = None,
    timeout: float = 20,
) -> tuple[int, object]:
    headers = {"Accept": "application/json"}
    body = None
    if payload is not None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            status, raw = response.status, response.read(4_194_305)
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read(4_194_305)
    if len(raw) > 4_194_304:
        raise DrillError("response_oversize")
    try:
        return status, (json.loads(raw.decode("utf-8")) if raw else None)
    except (UnicodeError, json.JSONDecodeError):
        return status, None


def _mapping(value: object, code: str) -> dict[str, object]:
    if type(value) is not dict:
        raise DrillError(code)
    return value


def _text(value: object, code: str) -> str:
    if type(value) is not str or not value:
        raise DrillError(code)
    return value


def _port(container: str, internal: str) -> int:
    published = _run(["docker", "port", container, internal], "port_unavailable")
    return int(published.splitlines()[0].rsplit(":", 1)[1])


@dataclass(frozen=True)
class _Service:
    """The disposable Audiobookshelf and the synthetic library it serves."""

    container: str
    host_url: str
    network_url: str
    root_token: str
    writer_key: str
    library_id: str
    items: dict[str, str]  # book key -> item id


def _start_audiobookshelf(
    resources: _Resources, network: str, media: str, suffix: str
) -> _Service:
    """Start Audiobookshelf, create its library and a writer key, and scan."""
    container = f"ml-drill-abs-{suffix}"
    config, metadata = (
        resources.volume(f"ml-drill-abs-config-{suffix}"),
        resources.volume(f"ml-drill-abs-metadata-{suffix}"),
    )
    _run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container,
            *resources.label(),
            "--network",
            network,
            "-p",
            "127.0.0.1::80",
            "--mount",
            f"type=volume,src={config},dst=/config",
            "--mount",
            f"type=volume,src={metadata},dst=/metadata",
            "--mount",
            f"type=volume,src={media},dst=/library,readonly",
            AUDIOBOOKSHELF_IMAGE,
        ],
        "audiobookshelf_start_failed",
        timeout=1800,
    )
    resources.containers.append(container)
    base = f"http://127.0.0.1:{_port(container, '80/tcp')}"
    deadline = time.monotonic() + 120
    while True:
        try:
            status, value = _http_json("GET", base + "/status", timeout=3)
            if status == 200 and type(value) is dict and value.get("app"):
                break
        except (OSError, urllib.error.URLError):
            pass
        if time.monotonic() > deadline:
            raise DrillError("audiobookshelf_not_ready")
        time.sleep(1)
    password = secrets.token_urlsafe(24)
    _http_json(
        "POST",
        base + "/init",
        payload={"newRoot": {"username": "drill", "password": password}},
    )
    _, login = _http_json(
        "POST", base + "/login", payload={"username": "drill", "password": password}
    )
    root = _text(
        _mapping(
            _mapping(login, "abs_login_failed").get("user"), "abs_login_failed"
        ).get("token"),
        "abs_login_failed",
    )
    _, created = _http_json(
        "POST",
        base + "/api/libraries",
        token=root,
        payload={
            "name": "Drill books",
            "folders": [{"fullPath": "/library/books"}],
            "mediaType": "book",
            "provider": "openlibrary",
            "settings": {"disableWatcher": True},
        },
    )
    library_id = _text(
        _mapping(created, "abs_library_failed").get("id"), "abs_library_failed"
    )
    _, user = _http_json(
        "POST",
        base + "/api/users",
        token=root,
        payload={
            "username": "writer",
            "password": password,
            "type": "user",
            "isActive": True,
            "permissions": {
                "update": True,
                "upload": True,
                "delete": False,
                "download": False,
                "createEreader": False,
                "accessAllLibraries": False,
                "accessAllTags": True,
                "accessExplicitContent": True,
                "selectedTagsNotAccessible": False,
            },
            "librariesAccessible": [library_id],
        },
    )
    user_id = _text(
        _mapping(_mapping(user, "abs_user_failed").get("user"), "abs_user_failed").get(
            "id"
        ),
        "abs_user_failed",
    )
    _, key = _http_json(
        "POST",
        base + "/api/api-keys",
        token=root,
        payload={"name": "drill", "userId": user_id, "isActive": True},
    )
    writer = _text(
        _mapping(_mapping(key, "abs_key_failed").get("apiKey"), "abs_key_failed").get(
            "apiKey"
        ),
        "abs_key_failed",
    )
    _http_json("POST", f"{base}/api/libraries/{library_id}/scan?force=1", token=root)
    items: dict[str, str] = {}
    deadline = time.monotonic() + 120
    while len(items) < len(BOOKS):
        if time.monotonic() > deadline:
            raise DrillError("audiobookshelf_scan_failed")
        time.sleep(1)
        _, listing = _http_json(
            "GET",
            f"{base}/api/libraries/{library_id}/items?limit=50&page=0",
            token=root,
        )
        results = listing.get("results") if type(listing) is dict else None
        for result in results if type(results) is list else []:
            media_value = result.get("media") if type(result) is dict else None
            meta = media_value.get("metadata") if type(media_value) is dict else None
            title = meta.get("title") if type(meta) is dict else None
            for key_name, book_title, _, _ in BOOKS:
                if title == book_title and type(result.get("id")) is str:
                    items[key_name] = result["id"]
    # The service's own record then differs from each file, as a library
    # tagged by hand does, so preparation has fields to ask about: a smaller
    # copy of each cover, and no language or another publisher.
    for index, (key_name, _, _, _) in enumerate(BOOKS):
        _upload_cover(base, root, items[key_name], _cover(index, 300))
    for item in items.values():
        status, _ = _http_json(
            "PATCH",
            f"{base}/api/items/{item}/media",
            token=root,
            payload={"metadata": {"language": None, "publisher": "Drill Imprint"}},
        )
        if status != 200:
            raise DrillError("audiobookshelf_tagging_failed")
    return _Service(
        container,
        base,
        f"http://{container}",
        root,
        writer,
        library_id,
        items,
    )


def _abs_metadata(service: _Service, item: str) -> dict[str, object]:
    _, detail = _http_json(
        "GET", f"{service.host_url}/api/items/{item}", token=service.writer_key
    )
    media = _mapping(
        _mapping(detail, "abs_item_failed").get("media"), "abs_item_failed"
    )
    return _mapping(media.get("metadata"), "abs_item_failed")


def _abs_cover(service: _Service, item: str) -> str:
    """The SHA-256 of the cover Audiobookshelf serves for ``item``."""
    request = urllib.request.Request(
        f"{service.host_url}/api/items/{item}/cover?raw=1",
        headers={"Authorization": "Bearer " + service.writer_key},
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return hashlib.sha256(response.read(8_388_609)).hexdigest()
    except urllib.error.HTTPError as error:
        raise DrillError("abs_cover_failed") from error


def _seed_library(resources: _Resources, image: str, media: str) -> None:
    with tempfile.TemporaryDirectory(prefix="ml-drill-media-") as temporary:
        source = Path(temporary)
        for index, (key, title, author, language) in enumerate(BOOKS):
            _epub(source / f"{key}.epub", title, author, language, _cover(index, 600))
        os.chmod(source, 0o755)
        for path in source.iterdir():
            os.chmod(path, 0o644)
        _as_root(
            image,
            [
                f"type=volume,src={media},dst=/media",
                f"type=bind,src={source},dst=/seed,readonly",
            ],
            "mkdir -p /media/books && cp /seed/*.epub /media/books/ && "
            "chown -R 65532:65532 /media && chmod 0755 /media /media/books && "
            "chmod 0644 /media/books/*.epub",
            "library_seed_failed",
        )


# --- The candidate's container and its owner -----------------------------------


@dataclass(frozen=True)
class _Deployment:
    """One deployment's volumes and network, kept across its containers."""

    suffix: str
    network: str
    data: str
    secrets: str
    media: str


def _write_bootstrap(
    resources: _Resources, image: str, deployment: _Deployment
) -> None:
    schema = _image_versions(image)["bootstrap"]
    document = {
        "schema_version": schema,
        "canonical_origin": ORIGIN,
        "tls_certificate_file": None,
        "tls_private_key_file": None,
        "trusted_proxy_ips": [],
        "mounts": [
            {
                "name": "books",
                "container_path": "/media/books",
                "service_path": "/library/books",
                "read_only": True,
            }
        ],
    }
    with tempfile.TemporaryDirectory(prefix="ml-drill-bootstrap-") as temporary:
        path = Path(temporary) / "review-bootstrap.json"
        path.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")
        os.chmod(temporary, 0o755)
        os.chmod(path, 0o644)
        _as_root(
            image,
            [
                f"type=volume,src={deployment.secrets},dst=/secrets",
                f"type=bind,src={temporary},dst=/seed,readonly",
            ],
            "cp /seed/review-bootstrap.json /secrets/ && "
            "chown -R 65532:65532 /secrets && chmod 0700 /secrets && "
            "chmod 0600 /secrets/review-bootstrap.json",
            "bootstrap_seed_failed",
        )


def _start_product(
    resources: _Resources, image: str, deployment: _Deployment, name: str
) -> tuple[str, int]:
    """Start one container of ``image`` on the deployment, as compose.yaml does."""
    _run(
        [
            "docker",
            "run",
            "-d",
            "--init",
            "--name",
            name,
            *resources.label(),
            "--user",
            CONTAINER_USER,
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--memory",
            "2g",
            "--memory-swap",
            "2g",
            "--pids-limit",
            "128",
            "--network",
            deployment.network,
            "-p",
            "127.0.0.1::8443",
            "--mount",
            f"type=volume,src={deployment.data},dst=/data",
            "--mount",
            f"type=volume,src={deployment.secrets},dst=/run/secrets,readonly",
            "--mount",
            f"type=volume,src={deployment.media},dst=/media,readonly",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=0700,uid=65532,gid=65532",
            image,
        ],
        "product_start_failed",
    )
    resources.containers.append(name)
    port = _port(name, "8443/tcp")
    deadline = time.monotonic() + READY_SECONDS
    while True:
        try:
            status, _ = _http_json(
                "GET", f"http://127.0.0.1:{port}/health/ready", timeout=2
            )
            if status == 200:
                return name, port
        except (OSError, urllib.error.URLError):
            pass
        state = _run(
            ["docker", "inspect", name, "--format", "{{.State.Running}}"],
            "product_inspect_failed",
        )
        if state != "true":
            raise DrillError("product_exited")
        if time.monotonic() > deadline:
            raise DrillError("product_not_ready")
        time.sleep(1)


def _stop_product(resources: _Resources, name: str) -> None:
    """The documented graceful stop: the container exits 0 within its grace."""
    _run(
        ["docker", "stop", "--time", str(STOP_GRACE_SECONDS), name],
        "product_stop_failed",
        timeout=STOP_GRACE_SECONDS + 60,
    )
    state = json.loads(
        _run(
            ["docker", "inspect", name, "--format", "{{json .State}}"],
            "product_inspect_failed",
        )
    )
    if state.get("ExitCode") != 0 or state.get("OOMKilled") is not False:
        raise DrillError("product_unclean_stop")
    _run(["docker", "rm", name], "product_remove_failed")
    resources.containers.remove(name)


def _events(name: str) -> list[dict[str, object]]:
    """The container's operational events: value-free JSON lines on stderr."""
    try:
        result = subprocess.run(
            ["docker", "logs", name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        raise DrillError("product_logs_failed") from None
    if result.returncode != 0:
        raise DrillError("product_logs_failed")
    events = []
    for line in result.stderr.decode("utf-8", "replace").splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if type(value) is dict and type(value.get("event")) is str:
            events.append(value)
    return events


def _walked(name: str) -> None:
    """Wait for the start's first pass over field effects to finish."""
    deadline = time.monotonic() + READY_SECONDS
    while not any(
        event.get("event") == "field_application_walk" and event.get("cause") == "start"
        for event in _events(name)
    ):
        if time.monotonic() > deadline:
            raise DrillError("start_walk_did_not_finish")
        time.sleep(1)


class _Owner:
    """The owner's browser session against one running container."""

    def __init__(self, port: int) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        self.csrf = ""
        self.build = ""
        self.counter = 0

    def request(
        self,
        method: str,
        path: str,
        payload: object | None = None,
        *,
        headers: dict[str, str] | None = None,
        mutation: bool = False,
    ) -> tuple[int, object]:
        sent = {"Host": "review.test", "Origin": ORIGIN, **(headers or {})}
        body = None
        if payload is not None:
            body = json.dumps(payload, separators=(",", ":")).encode()
            sent["Content-Type"] = "application/json"
        if mutation:
            self.counter += 1
            sent.update(
                {
                    "X-CSRF-Token": self.csrf,
                    "X-ML-Build-Identity": self.build,
                    "Idempotency-Key": f"drill-{self.counter:04d}-{uuid.uuid4().hex}",
                }
            )
        request = urllib.request.Request(
            self.base + path, data=body, headers=sent, method=method
        )
        try:
            with self.opener.open(request, timeout=20) as response:
                status, raw = response.status, response.read(4_194_305)
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read(4_194_305)
        if len(raw) > 4_194_304:
            raise DrillError("response_oversize")
        try:
            return status, (json.loads(raw.decode("utf-8")) if raw else None)
        except (UnicodeError, json.JSONDecodeError):
            return status, raw.decode("utf-8", "replace")

    def load_shell(self) -> None:
        status, page = self.request("GET", "/library")
        if status != 200 or type(page) is not str:
            raise DrillError("shell_unavailable")
        csrf = re.search(r'data-csrf-token="([A-Za-z0-9_-]{32,128})"', page)
        build = re.search(r'data-build-identity="([0-9a-f]{64})"', page)
        if csrf is None or build is None:
            raise DrillError("shell_identity_unavailable")
        self.csrf, self.build = csrf[1], build[1]

    def login(self) -> None:
        status, _ = self.request(
            "POST", "/api/v1/session/login", {"password": OWNER_PASSWORD}
        )
        if status != 200:
            raise DrillError("owner_login_failed")
        self.load_shell()

    def post(self, path: str, payload: object | None = None) -> tuple[int, object]:
        return self.request("POST", path, payload, mutation=True)


def _first_run(owner: _Owner, container: str, service: _Service) -> None:
    """Claim, connect, choose the library, skip providers and the reviewer."""

    def setup(path: str, payload: dict[str, object], headers: dict[str, str]) -> object:
        status, value = owner.request("POST", path, payload, headers=headers)
        if status not in (200, 202):
            raise DrillError("first_run_step_failed")
        return value

    status, claim = owner.request("GET", "/api/setup/claim")
    claim = _mapping(claim, "first_run_claim_failed")
    if status != 200 or claim.get("claimed") is not False:
        raise DrillError("first_run_claim_failed")
    token = _run(
        ["docker", "exec", container, "cat", "/data/private/setup-claim-token"],
        "first_run_claim_token_unavailable",
    )
    session = _mapping(
        setup(
            "/api/setup/session",
            {
                "password": OWNER_PASSWORD,
                "confirmation": OWNER_PASSWORD,
                "expected_revision": claim["revision"],
                "claim_token": token,
            },
            {"X-Setup-Nonce": str(claim["nonce"])},
        ),
        "first_run_session_failed",
    )
    del token
    headers = {"X-CSRF-Token": _text(session.get("csrf_token"), "first_run_failed")}
    revision = 2
    setup(
        "/api/setup/connect",
        {
            "expected_revision": revision,
            "name": CONNECTION_NAME,
            "endpoint": service.network_url,
            "key": service.writer_key,
        },
        headers,
    )
    revision += 1
    setup(
        "/api/setup/libraries",
        {
            "expected_revision": revision,
            "libraries": [
                {
                    "name": LIBRARY_NAME,
                    "library_id": service.library_id,
                    "media_kind": "ebook",
                }
            ],
        },
        headers,
    )
    revision += 1
    setup(
        "/api/setup/providers",
        {"expected_revision": revision, "providers": []},
        headers,
    )
    revision += 1
    setup(
        "/api/setup/reviewer",
        {"expected_revision": revision, "outcome": "skipped"},
        headers,
    )
    revision += 1
    setup("/api/setup/kick-off", {"expected_revision": revision}, headers)
    owner.load_shell()


def _preparation(owner: _Owner) -> dict[str, object]:
    status, value = owner.request("GET", "/api/v1/review-preparation")
    if status != 200:
        raise DrillError("preparation_unavailable")
    return _mapping(value, "preparation_unavailable")


def _prepared(owner: _Owner, scan_id: str | None = None) -> None:
    """Wait until a scan (``scan_id`` if given) completes with every item checked.

    ``checked`` counts a work that could not finish too (``blocked``), so a
    completed scan with any blocked work fails rather than passing.
    """
    deadline = time.monotonic() + PREPARATION_SECONDS
    while time.monotonic() < deadline:
        libraries = _preparation(owner).get("libraries")
        for value in libraries if type(libraries) is list else []:
            if (
                type(value) is dict
                and value.get("state") == "completed"
                and value.get("total") == len(BOOKS)
                and value.get("checked") == len(BOOKS)
                and (scan_id is None or value.get("scan_id") == scan_id)
            ):
                if value.get("blocked") != 0:
                    raise DrillError("preparation_blocked")
                return
        time.sleep(1)
    raise DrillError("preparation_did_not_finish")


def _answerable(owner: _Owner) -> list[tuple[str, str, dict[str, object]]]:
    """Every (case, item, field) with a proposed value and no answer yet."""
    status, value = owner.request("GET", "/api/v1/library?lens=all")
    items = _mapping(value, "library_unavailable").get("items")
    if status != 200 or type(items) is not list:
        raise DrillError("library_unavailable")
    found = []
    for item in items:
        if type(item) is not dict or type(item.get("review_case_id")) is not str:
            continue
        status, case = owner.request(
            "GET", f"/api/v1/review-cases/{item['review_case_id']}"
        )
        fields = _mapping(case, "case_unavailable").get("fields")
        if status != 200 or type(fields) is not list:
            raise DrillError("case_unavailable")
        for entry in fields:
            actions = entry.get("decision_actions") if type(entry) is dict else None
            if (
                type(actions) is list
                and "accept" in actions
                and "keep_current" in actions
                and entry.get("human_decision") is None
                and entry.get("proposed_values")
                and entry.get("destination") in ("cover", "language", "publisher")
            ):
                found.append((item["review_case_id"], str(item.get("item")), entry))
    return sorted(found, key=lambda value: (value[0], str(value[2]["destination"])))


def _current_case(owner: _Owner, item: str) -> str:
    """The review case Library shows now for ``item``: a re-read replaces it."""
    status, value = owner.request("GET", "/api/v1/library?lens=all")
    items = _mapping(value, "library_unavailable").get("items")
    if status != 200 or type(items) is not list:
        raise DrillError("library_unavailable")
    for entry in items:
        if type(entry) is dict and entry.get("item") == item:
            return _text(entry.get("review_case_id"), "library_unavailable")
    raise DrillError("item_missing_from_library")


def _case_field(owner: _Owner, case_id: str, destination: str) -> dict[str, object]:
    status, value = owner.request("GET", f"/api/v1/review-cases/{case_id}")
    fields = _mapping(value, "case_unavailable").get("fields")
    if status != 200 or type(fields) is not list:
        raise DrillError("case_unavailable")
    for item in fields:
        if type(item) is dict and item.get("destination") == destination:
            return item
    raise DrillError("case_field_missing")


def _rescanned(owner: _Owner) -> None:
    """Ask for a scan and wait for that one, not one the volume already holds."""
    status, scan = owner.post(
        f"/api/v1/review-preparation/{CONNECTION_NAME}/{LIBRARY_NAME}/scan"
    )
    if status != 202:
        raise DrillError("rescan_failed")
    _prepared(
        owner, _text(_mapping(scan, "rescan_failed").get("scan_id"), "rescan_failed")
    )


def _decide(
    owner: _Owner,
    case_id: str,
    destination: str,
    outcome: str,
    selected: object | None = None,
) -> object:
    """Record one answer as the browser does; return the value it selected."""
    field_value = _case_field(owner, case_id, destination)
    if outcome == "accept" and selected is None:
        proposed = field_value.get("proposed_values")
        if type(proposed) is not list or not proposed:
            raise DrillError("case_field_has_no_proposal")
        selected = proposed[0]
    payload: dict[str, object] = {
        "destination": destination,
        "outcome": outcome,
        "proposal_id": field_value.get("proposal_id"),
        "selected_value": selected,
        "target_fingerprint": field_value.get("target_fingerprint"),
        "offered_alternatives_digest": field_value.get("offer_digest"),
    }
    if destination == "cover":
        # A cover answer names the prepared consideration and confirms the
        # current selection, as the browser sends it; only an accepted
        # picture whose match is unconfirmed needs that confirmed too.
        consideration = _mapping(
            field_value.get("cover_consideration"), "cover_invalid"
        )
        unconfirmed = False
        if outcome == "accept":
            candidates = consideration.get("candidates")
            chosen = next(
                (
                    candidate
                    for candidate in (candidates if type(candidates) is list else [])
                    if type(candidate) is dict
                    and type(selected) is dict
                    and candidate.get("artifact_id") == selected.get("value")
                ),
                None,
            )
            if chosen is None:
                raise DrillError("cover_candidate_missing")
            unconfirmed = chosen.get("match_state") == "match_not_confirmed"
        payload["consideration_id"] = consideration.get("consideration_id")
        payload["cover_confirmation"] = {
            "expected_selection_id": field_value.get("current_cover_selection_id"),
            "confirm_unverified_match": unconfirmed,
        }
    status, value = owner.post(f"/api/v1/review-cases/{case_id}/decisions", payload)
    if status != 200:
        raise DrillError(f"decision_{outcome}_failed")
    _text(_mapping(value, "decision_failed").get("decision_id"), "decision_failed")
    return selected


def _grant_consent(owner: _Owner) -> list[str]:
    status, activity = owner.request("GET", "/api/v1/activity")
    capabilities = _mapping(activity, "activity_unavailable").get("capabilities")
    if status != 200 or type(capabilities) is not list:
        raise DrillError("activity_unavailable")
    grants = []
    for capability in capabilities:
        if type(capability) is not dict or type(capability.get("library")) is not str:
            continue
        destinations = capability.get("destinations")
        allowed = [
            value["destination"]
            for value in (destinations if type(destinations) is list else [])
            if type(value) is dict and value.get("state") == "allowed"
        ]
        if allowed:
            grants.append({"library": capability["library"], "destinations": allowed})
    if not grants:
        raise DrillError("consent_not_offered")
    status, _ = owner.post("/api/v1/activity/consent", {"grants": grants})
    if status != 200:
        raise DrillError("consent_failed")
    return sorted(d for grant in grants for d in grant["destinations"])


@dataclass
class _Use:
    """What the owner did, to check after a restore."""

    written_item: str = ""
    written_destination: str = ""
    written_value: object = None
    pinned: tuple[str, str] = ("", "")
    cover_item: str = ""
    cover_digest: str = ""
    consented: list[str] = field(default_factory=list)


def _use(owner: _Owner, service: _Service) -> _Use:
    """Answer, write, pin and pause as an owner would.

    The owner takes a proposed value on one field, keeps the current value on
    a second and pins a third, grants write consent for every destination
    the readiness check allows, resumes writes and waits until Audiobookshelf
    holds the answer, then pauses writes and preparation.
    """
    use = _Use()
    fields = _answerable(owner)
    covers = [value for value in fields if value[2].get("destination") == "cover"]
    texts = [value for value in fields if value[2].get("destination") != "cover"]
    if not covers or len(texts) < 3:
        raise DrillError("too_few_fields_to_answer")
    (
        (written_case, written_item, written),
        (kept_case, _, kept),
        (
            pinned_case,
            pinned_item,
            pinned,
        ),
    ) = texts[0], texts[1], texts[2]
    cover_case, cover_item, _ = covers[0]
    destination = _text(written.get("destination"), "case_invalid")
    expected_value = _mapping(
        _decide(owner, written_case, destination, "accept"), "case_invalid"
    ).get("value")
    chosen_cover = _text(
        _mapping(_decide(owner, cover_case, "cover", "accept"), "case_invalid").get(
            "value"
        ),
        "case_invalid",
    )
    # A cover artifact is named "cover_" plus the SHA-256 of its bytes.
    if re.fullmatch(r"cover_[0-9a-f]{64}", chosen_cover) is None:
        raise DrillError("cover_candidate_missing")
    expected_cover = chosen_cover.removeprefix("cover_")
    _decide(
        owner, kept_case, _text(kept.get("destination"), "case_invalid"), "keep_current"
    )
    use.pinned = (pinned_item, _text(pinned.get("destination"), "case_invalid"))
    _decide(owner, pinned_case, use.pinned[1], "pin")
    use.consented = _grant_consent(owner)
    status, _ = owner.post("/api/v1/field-effects/resume")
    if status != 204:
        raise DrillError("writes_resume_failed")
    use.written_item, use.written_destination = written_item, destination
    use.cover_item = cover_item
    deadline = time.monotonic() + WRITE_SECONDS
    # Audiobookshelf must hold exactly the accepted value and picture.
    while (
        _abs_metadata(service, written_item).get(destination) != expected_value
        or _abs_cover(service, cover_item) != expected_cover
    ):
        if time.monotonic() > deadline:
            raise DrillError("write_did_not_land")
        time.sleep(1)
    use.written_value, use.cover_digest = expected_value, expected_cover
    for path, expected in (
        ("/api/v1/field-effects/pause", 204),
        ("/api/v1/review-preparation/pause", 200),
    ):
        status, _ = owner.post(path)
        if status != expected:
            raise DrillError("pause_failed")
    return use


def _consented(activity: dict[str, object]) -> list[str]:
    capabilities = activity.get("capabilities")
    return sorted(
        str(destination.get("destination"))
        for capability in (capabilities if type(capabilities) is list else [])
        if type(capability) is dict and type(capability.get("destinations")) is list
        for destination in capability["destinations"]
        if type(destination) is dict and destination.get("consented") is True
    )


def _held_after_restore(owner: _Owner, use: _Use) -> dict[str, bool]:
    """The owner's state after a restore, read back through the product's API.

    Audiobookshelf is not read here: a restore never changes it, so it could
    not show whether the restore worked.

    Pausing preparation stops new scans, not one already running, which goes on
    after the restore and replaces each case. While it does, Library can still
    name the replaced case, which no longer shows the pin, so the reads wait
    until that scan is complete.
    """
    _prepared(owner)
    preparation = _preparation(owner)
    status, activity = owner.request("GET", "/api/v1/activity")
    activity = _mapping(activity, "activity_unavailable")
    if status != 200:
        raise DrillError("activity_unavailable")
    pinned = _case_field(owner, _current_case(owner, use.pinned[0]), use.pinned[1])
    pin = pinned.get("pin")
    return {
        "preparation_paused": preparation.get("paused") is True,
        "writes_paused": activity.get("paused") is True,
        "write_permission_kept": _consented(activity) == sorted(use.consented),
        "pin_in_force": type(pin) is dict and pin.get("state") == "in_force",
    }


# --- The cases -----------------------------------------------------------------


@dataclass
class _Case:
    name: str
    steps: list[str] = field(default_factory=list)
    facts: dict[str, object] = field(default_factory=dict)
    failure: str | None = None

    def passed(self, step: str) -> None:
        self.steps.append(step)

    def verdict(self) -> dict[str, object]:
        return {
            "passed": self.failure is None,
            "steps": self.steps,
            "failure": self.failure,
            **self.facts,
        }


def _deployment(resources: _Resources, image: str, label: str) -> _Deployment:
    suffix = f"{label}-{resources.run_id[:12]}"
    network = f"ml-drill-net-{suffix}"
    _run(["docker", "network", "create", *resources.label(), network], "network_failed")
    resources.networks.append(network)
    deployment = _Deployment(
        suffix,
        network,
        resources.volume(f"ml-drill-data-{suffix}"),
        resources.volume(f"ml-drill-secrets-{suffix}"),
        resources.volume(f"ml-drill-media-{suffix}"),
    )
    _seed_library(resources, image, deployment.media)
    _write_bootstrap(resources, image, deployment)
    return deployment


def _set_up_and_use(
    resources: _Resources, image: str, deployment: _Deployment, case: _Case
) -> tuple[_Service, _Use]:
    service = _start_audiobookshelf(
        resources, deployment.network, deployment.media, deployment.suffix
    )
    case.passed("audiobookshelf_started")
    name, port = _start_product(
        resources, image, deployment, f"ml-drill-{deployment.suffix}"
    )
    owner = _Owner(port)
    _first_run(owner, name, service)
    case.passed("first_run")
    _prepared(owner)
    case.passed("prepared")
    use = _use(owner, service)
    case.passed("owner_answered_wrote_pinned_paused")
    _stop_product(resources, name)
    # One more start and stop first, so the census is of a volume a start has
    # already settled: restart recovery may record what the first run left
    # open, and the comparison after the restore is then of the restore alone.
    name, _ = _start_product(resources, image, deployment, f"{name}-settled")
    _walked(name)
    _stop_product(resources, name)
    case.passed("stopped_gracefully")
    return service, use


def _copy_volume(image: str, source: str, target: str, code: str) -> None:
    """Copy one stopped volume whole into another, keeping owners and modes."""
    _as_root(
        image,
        [
            f"type=volume,src={source},dst=/source,readonly",
            f"type=volume,src={target},dst=/target",
        ],
        "cp -a /source/. /target/",
        code,
    )


def _backup(image: str, deployment: _Deployment, data: str, files: str) -> None:
    """Step 2 of "Taking a backup": the ``/data`` volume and, with it, the
    deploy-side files (here the volume that holds ``review-bootstrap.json``)."""
    _copy_volume(image, deployment.data, data, "backup_copy_failed")
    _copy_volume(image, deployment.secrets, files, "backup_copy_failed")


def _restore(image: str, data: str, files: str, deployment: _Deployment) -> None:
    """ "Restoring", steps 2 and 3: the whole volume and the matching
    deploy-side files, each from the same backup, into fresh volumes."""
    _copy_volume(image, data, deployment.data, "restore_copy_failed")
    _copy_volume(image, files, deployment.secrets, "restore_copy_failed")


def _backup_restore(resources: _Resources, image: str) -> dict[str, object]:
    case = _Case("backup-restore")
    try:
        deployment = _deployment(resources, image, "restore")
        service, use = _set_up_and_use(resources, image, deployment, case)
        before = _inside_volume(image, deployment.data, "census")
        if before["hot_journals"]:
            raise DrillError("hot_journal_after_stop")
        missing = missing_required(before)
        case.facts["ledger_items_missing_before_backup"] = missing
        if missing:
            raise DrillError("ledger_items_missing_before_backup")
        # "Startup refuses files with the wrong owner or mode": the volume a
        # build leaves must already be owner-only for a copy to keep it so.
        case.facts["files_not_owner_only"] = before["not_owner_only"]
        if before["not_owner_only"]:
            raise DrillError("data_not_owner_only")
        case.passed("ledger_recorded")
        backup = resources.volume(f"ml-drill-backup-{deployment.suffix}")
        files_backup = resources.volume(f"ml-drill-files-backup-{deployment.suffix}")
        _backup(image, deployment, backup, files_backup)
        verified = _inside_volume(image, backup, "verify")
        case.facts["backup_verification"] = verified
        if not (
            verified["integrity_ok"]
            and verified["foreign_keys_ok"]
            and verified["cover_references_missing"] == 0
            and verified["retained_covers_mismatched"] == 0
        ):
            raise DrillError("backup_verification_failed")
        copied = _inside_volume(image, backup, "census")
        if (
            ledger_equal(before, copied)
            or copied["modes_digest"] != before["modes_digest"]
            or copied["artifacts"] != before["artifacts"]
            or copied["retained_covers"] != before["retained_covers"]
        ):
            raise DrillError("backup_differs_from_volume")
        case.passed("backup_taken_and_verified")
        # Both originals go, so the restored start can use neither.
        resources.remove_volume(deployment.data)
        resources.remove_volume(deployment.secrets)
        case.passed("data_volume_destroyed")
        restored_volume = resources.volume(deployment.data)
        resources.volume(deployment.secrets)
        _restore(image, backup, files_backup, deployment)
        restored = _inside_volume(image, restored_volume, "census")
        if (
            ledger_equal(before, restored)
            or restored["artifacts"] != before["artifacts"]
            or restored["retained_covers"] != before["retained_covers"]
            or restored["modes_digest"] != before["modes_digest"]
        ):
            raise DrillError("restore_differs_from_backup")
        case.passed("restored")
        name, port = _start_product(
            resources, image, deployment, f"ml-drill-{deployment.suffix}-restored"
        )
        _walked(name)
        case.passed("restored_ready")
        owner = _Owner(port)
        owner.login()
        case.passed("backup_password_signs_in")
        held = _held_after_restore(owner, use)
        case.facts["owner_state_after_restore"] = held
        if not all(held.values()):
            raise DrillError("owner_state_lost")
        _stop_product(resources, name)
        started = _inside_volume(image, restored_volume, "census")
        lost = ledger_kept(before, started)
        case.facts["ledger_tables_lost_after_start"] = lost
        if lost:
            raise DrillError("ledger_rows_lost_after_start")
        case.passed("every_ledger_row_kept")
        # The owner then resumes preparation, which reads the library again.
        name, port = _start_product(
            resources, image, deployment, f"ml-drill-{deployment.suffix}-resumed"
        )
        owner = _Owner(port)
        owner.login()
        status, _ = owner.post("/api/v1/review-preparation/resume")
        if status != 200:
            raise DrillError("preparation_resume_failed")
        _rescanned(owner)
        case.passed("prepared_again")
        _stop_product(resources, name)
        after = _inside_volume(image, restored_volume, "census")
        # Preparing again must not lose a report the backup held.
        held_reports, reports_now = before["reports"], after["reports"]
        if (
            type(held_reports) is not int
            or type(reports_now) is not int
            or reports_now < held_reports
        ):
            raise DrillError("reports_lost_after_restore")
        case.facts.update(
            {
                "ledger": ledger_summary(before),
                "derived_rows": {
                    "backup": before["derived"],
                    "after": after["derived"],
                },
                "reports": {"backup": before["reports"], "after": after["reports"]},
                "artifacts": before["artifacts"],
                "consented_destinations": use.consented,
            }
        )
    except DrillError as error:
        case.failure = error.code
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        # A refused connection, an unreadable answer or a missing key: still
        # one closed code, so the verdict is written and the steps show where.
        case.failure = "unexpected_failure"
    return case.verdict()


def _rollback(
    resources: _Resources, previous: str, candidate: str
) -> dict[str, object]:
    case = _Case("upgrade-rollback")
    try:
        versions = {
            "previous": _image_versions(previous),
            "candidate": _image_versions(candidate),
        }
        case.facts["versions"] = versions
        deployment = _deployment(resources, previous, "rollback")
        service, use = _set_up_and_use(resources, previous, deployment, case)
        before = _inside_volume(previous, deployment.data, "census")
        missing = missing_required(before)
        if missing:
            case.facts["ledger_items_missing_before_upgrade"] = missing
            raise DrillError("ledger_items_missing_before_upgrade")
        case.passed("ledger_recorded")
        _write_bootstrap(resources, candidate, deployment)
        name, port = _start_product(
            resources, candidate, deployment, f"ml-drill-{deployment.suffix}-upgraded"
        )
        # A start that regenerates keeps a restore point. It must when either
        # version moved, and may otherwise (another Unicode version). Without
        # one, going back is starting the previous build on the same volume,
        # and nothing may be lost by it.
        restore_point = {
            "event": "derived_regeneration",
            "outcome": "regenerated",
        } in _events(name)
        case.facts["restore_point"] = restore_point
        if not restore_point and any(
            versions["previous"][moved] != versions["candidate"][moved]
            for moved in ("derived", "ledger")
        ):
            raise DrillError("upgrade_did_not_regenerate")
        case.passed("upgrade_regenerated" if restore_point else "upgrade_started")
        owner = _Owner(port)
        owner.login()
        status, _ = owner.post("/api/v1/review-preparation/resume")
        if status != 200:
            raise DrillError("preparation_resume_failed")
        if restore_point:
            _prepared(owner)
        else:
            _rescanned(owner)
        case.passed("candidate_prepared_again")
        later = next(
            (
                (case_id, entry)
                for case_id, item, entry in _answerable(owner)
                if (item, entry.get("destination")) != use.pinned
            ),
            None,
        )
        if later is None:
            raise DrillError("no_field_to_answer_after_upgrade")
        _decide(
            owner,
            later[0],
            _text(later[1].get("destination"), "case_invalid"),
            "keep_current",
        )
        if not restore_point:
            # No copy brings the owner's pause back, so the owner sets it again.
            status, _ = owner.post("/api/v1/review-preparation/pause")
            if status != 200:
                raise DrillError("pause_failed")
        case.passed("answered_on_candidate")
        _stop_product(resources, name)
        upgraded = _inside_volume(candidate, deployment.data, "census")
        if upgraded["restore_point_copies"] != int(restore_point):
            raise DrillError(
                "restore_point_missing" if restore_point else "restore_point_unexpected"
            )
        if upgraded["hot_journals"]:
            # The steps put back only the database; a journal left beside it
            # would be rolled into the copy.
            raise DrillError("hot_journal_after_stop")
        if restore_point:
            case.passed("restore_point_kept")
            # "To go back to the build before the regeneration", steps 2 to 4.
            _as_root(
                previous,
                [f"type=volume,src={deployment.data},dst=/data"],
                "set -e; cd /data; mkdir -p /tmp/moved; "
                "mv private/provider-recovery.sqlite /tmp/moved/; "
                "set -- regeneration-backup/epoch-*.sqlite3; "
                'install -m 0600 -o 65532 -g 65532 "$1" application.sqlite3; '
                "rm -f regeneration-backup/epoch-*.files",
                "rollback_steps_failed",
            )
            case.passed("restore_point_put_back")
        _write_bootstrap(resources, previous, deployment)
        name, port = _start_product(
            resources, previous, deployment, f"ml-drill-{deployment.suffix}-rolled-back"
        )
        case.passed("previous_build_ready")
        owner = _Owner(port)
        owner.login()
        held = _held_after_restore(owner, use)
        case.facts["owner_state_after_rollback"] = held
        if not all(held.values()):
            raise DrillError("owner_state_lost")
        _stop_product(resources, name)
        after = _inside_volume(previous, deployment.data, "census")
        lost = ledger_kept(before, after)
        if not restore_point:
            lost = sorted({*lost, *ledger_kept(upgraded, after)})
        case.facts["ledger_tables_lost_after_rollback"] = lost
        if lost:
            raise DrillError("ledger_rows_lost_after_rollback")
        case.passed("every_ledger_row_kept")
        added = rows_added(before, upgraded, DECISION_TABLES, owner_recorded=True)
        if not added:
            raise DrillError("candidate_answer_not_recorded")
        # Without a restore point, the candidate's rows were compared above.
        if restore_point:
            if rows_added(before, after, DECISION_TABLES) & added:
                raise DrillError("candidate_answer_survived_rollback")
            case.passed("candidate_answer_gone")
        else:
            case.passed("candidate_answer_kept")
        # What going back undid or, with nothing undone, what the candidate
        # changed of the rows it was given.
        candidate_only = (
            ledger_kept(upgraded, after)
            if restore_point
            else ledger_kept(before, upgraded)
        )
        case.facts.update(
            {
                "ledger": ledger_summary(before),
                "ledger_tables_changed_by_candidate": candidate_only,
                "derived_rows": {
                    "before_upgrade": before["derived"],
                    "upgraded": upgraded["derived"],
                    "rolled_back": after["derived"],
                },
            }
        )
    except DrillError as error:
        case.failure = error.code
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        # A refused connection, an unreadable answer or a missing key: still
        # one closed code, so the verdict is written and the steps show where.
        case.failure = "unexpected_failure"
    return case.verdict()


def _source(sha: str) -> str:
    resolved = _git("rev-parse", "--verify", f"{sha}^{{commit}}")
    if resolved != sha or len(sha) != 40:
        raise DrillError("source_sha_must_be_full")
    return resolved


def require_clean_checkout(source_sha: str) -> None:
    if _git("rev-parse", "HEAD") != _source(source_sha):
        raise DrillError("source_head_mismatch")
    if _git("status", "--porcelain"):
        raise DrillError("source_not_clean")
    if shutil.which("docker") is None:
        raise DrillError("docker_unavailable")


def image_for(resources: _Resources, source_sha: str, image: str | None) -> str:
    """The given image, checked to be ``source_sha``'s, or one built from it."""
    if image is not None:
        return _checked_image(image, source_sha)
    return _build_image(resources, source_sha)


def drill(
    source_sha: str,
    previous_sha: str | None,
    image: str | None,
    previous_image: str | None,
) -> dict[str, object]:
    require_clean_checkout(source_sha)
    resources = _Resources(uuid.uuid4().hex)
    started = time.monotonic()
    try:
        candidate = image_for(resources, source_sha, image)
        cases = [_backup_restore(resources, candidate)]
        if previous_sha is not None:
            previous_sha = _source(previous_sha)
            previous = image_for(resources, previous_sha, previous_image)
            cases.append(_rollback(resources, previous, candidate))
    finally:
        resources.cleanup()
    return {
        "schema": DRILL_SCHEMA,
        "source_sha": source_sha,
        "previous_source_sha": previous_sha,
        "audiobookshelf_image": AUDIOBOOKSHELF_IMAGE,
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "elapsed_seconds": int(time.monotonic() - started),
        "passed": all(case["passed"] for case in cases),
        "cases": {
            str(case_name): case
            for case_name, case in zip(
                ("backup-restore", "upgrade-rollback"), cases, strict=False
            )
        },
    }


def report_verdict(verdict: dict[str, object], path: Path | None) -> int:
    """Print the verdict, write it to a new owner-only file, return the status."""
    text = json.dumps(verdict, indent=2, sort_keys=True) + "\n"
    if path is not None:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(text)
    sys.stdout.write(text)
    return 0 if verdict["passed"] else 1


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--inside"]:
        return _inside(arguments[1:])
    parser = argparse.ArgumentParser(prog="backup_restore_drill.py")
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--previous-source-sha")
    parser.add_argument("--image")
    parser.add_argument("--previous-image")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(arguments)
    if options.previous_image is not None and options.previous_source_sha is None:
        parser.error("--previous-image needs --previous-source-sha")
    if options.output is not None and options.output.exists():
        parser.error("--output already exists")
    try:
        verdict = drill(
            options.source_sha,
            options.previous_source_sha,
            options.image,
            options.previous_image,
        )
    except DrillError as error:
        verdict = {"schema": DRILL_SCHEMA, "passed": False, "failure": error.code}
    return report_verdict(verdict, options.output)


if __name__ == "__main__":
    raise SystemExit(main())
