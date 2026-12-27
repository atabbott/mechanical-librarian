#!/usr/bin/env python3
"""The upgrade rehearsal that release qualification asks for.

A workbench instrument, deliberately not part of the installed product. It
builds on ``backup_restore_drill.py`` (the synthetic library, the disposable
Audiobookshelf, the owner's session and the ledger census) and adds what that
drill does not see: what an upgrade sends to Audiobookshelf. A recorder stands
between the product and Audiobookshelf, passes every request on and notes each
one that would change something.

Two cases, each on fresh volumes. In both, the previous build is set up through
first run, the owner answers fields while writes are paused (a language and a
cover accepted, a second language accepted, a publisher kept and another
pinned) and grants write consent, so every write is planned and none is sent.
While the product is stopped, a language whose answer was not written yet is
changed in Audiobookshelf by hand, so that answer no longer fits its question.

``paused``. Writes and preparation are paused and the container is stopped
gracefully. The candidate must write nothing until the owner resumes writes,
also after it has prepared the library again.

``interrupted``. Writes run, and the container is killed while Audiobookshelf
has applied the first write but not answered it. The candidate must record that
write as written and never send it again.

Then, in both, the candidate starts on the volume with no command. It must
regenerate exactly once where ``DERIVED_VERSION`` or ``LEDGER_FORMAT_VERSION``
moved, and at most once otherwise (another Unicode version also regenerates),
which the verdict reports; keep both pauses, every write permission and the
pin; and, once it has read the library again, write each waiting answer once
with the owner's value, never the kept, the pinned or the outdated field, and
no field twice. Languages, publishers and covers in Audiobookshelf must then be
what was sent and otherwise what they were before. No ledger table but the
suspensions may end with fewer rows, and the recorded decisions and writes must
be the same rows where the ledger format did not move. What Automatic wrote to
other fields is counted, not judged. A second start must regenerate nothing, write nothing and leave the
ledger as it was.

The verdict is one JSON document (``upgrade-rehearsal-v1``) on stdout and, with
``--output``, in a new owner-only file: per case, the steps that passed, counts
and the first failure as a closed code. It never holds a title, path, token or
value. The exit status is 0 when every case passed and 1 otherwise.

Usage:
    uv run python scripts/upgrade_rehearsal.py --source-sha "$(git rev-parse HEAD)" \\
        --previous-source-sha SHA [--image TAG] [--previous-image TAG] \\
        [--output rehearsal.json]

``--image`` and ``--previous-image`` are as in ``backup_restore_drill.py``.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import http.client
import json
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Final

# Direct execution, by hand and in the recorder's container, puts scripts/ on
# sys.path; the tests import both through the package path.
if __package__:
    from scripts import backup_restore_drill as drill
else:
    import backup_restore_drill as drill  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

DrillError = drill.DrillError

REHEARSAL_SCHEMA: Final = "upgrade-rehearsal-v1"
RECORDER_ALIAS: Final = "recorder"
# How long the recorder keeps the first write's answer back: longer than the
# rehearsal needs to see it and kill the product.
HOLD_SECONDS: Final = 60
# A walk over field effects starts within seconds; this long without a new
# write means the waiting ones are done.
QUIET_SECONDS: Final = 15
# What the owner did, by (book, field): the books are the drill's.
ACCEPTED: Final = (("drill-one", "language"), ("drill-one", "cover"))
# Accepted too. The language changed by hand is this one, unless the
# interrupted write was this one: then it is the other book's.
SECOND_LANGUAGE: Final = ("drill-two", "language")
KEPT: Final = ("drill-one", "publisher")
PINNED: Final = ("drill-two", "publisher")
CHANGED_BY_HAND: Final = "Changed by hand"
# Ledger tables that only ever gain rows.
HISTORY_TABLES: Final = frozenset({"field_effect_events", "human_decision_events"})

Target = tuple[str, str]  # item id, field
Write = tuple[str, str, str]  # item id, field, digest of the value sent


# --- The recorder, inside its container ------------------------------------------


def write_fields(path: str, content_type: str, body: bytes) -> list[Write]:
    """The fields one mutating request to an item changes, value as a digest."""
    match = re.fullmatch(r"/api/items/([^/]+)/(media|cover)", path)
    if match is None:
        return [("", path, hashlib.sha256(body).hexdigest())]
    item, kind = match.groups()
    if kind == "cover":
        # Audiobookshelf stores the uploaded part's bytes as they are.
        boundary = re.search(r'boundary="?([^";]+)', content_type)
        picture = body
        if boundary is not None:
            part = body.split(b"--" + boundary[1].encode())[1]
            picture = part.split(b"\r\n\r\n", 1)[1].removesuffix(b"\r\n")
        return [(item, "cover", hashlib.sha256(picture).hexdigest())]
    media = json.loads(body)
    fields = {**media.pop("metadata", {}), **media}
    return [(item, name, value_digest(value)) for name, value in fields.items()]


def value_digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=True).encode("ascii")
    ).hexdigest()


def _record(service: str, hold_first: bool) -> None:
    """Serve on port 80: pass every request to ``service``, print each write.

    With ``hold_first`` the first write reaches Audiobookshelf and its answer
    is kept back, as when a container dies while a write is under way.
    """
    held = [hold_first]

    class Recorder(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            """Only the writes are printed."""

        def _pass_on(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            upstream = http.client.HTTPConnection(service, 80, timeout=60)
            upstream.request(
                self.command,
                self.path,
                body=body or None,
                headers={
                    name: value
                    for name, value in self.headers.items()
                    if name.lower() not in ("host", "connection")
                },
            )
            response = upstream.getresponse()
            answer = response.read()
            if self.command not in ("GET", "HEAD"):
                keep_back, held[0] = held[0], False
                path = self.path.partition("?")[0]
                fields = [("", path, "")]  # unless it can be read
                try:
                    fields = write_fields(
                        path, self.headers.get("Content-Type") or "", body
                    )
                finally:
                    for write in fields:
                        print(json.dumps([response.status, *write]), flush=True)
                if keep_back:
                    time.sleep(HOLD_SECONDS)
                    self.close_connection = True
                    return
            self.send_response(response.status)
            for name, value in response.getheaders():
                if name.lower() not in (
                    "connection",
                    "content-length",
                    "keep-alive",
                    "transfer-encoding",
                ):
                    self.send_header(name, value)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(answer)

        do_GET = do_HEAD = do_POST = do_PATCH = do_PUT = do_DELETE = _pass_on

    ThreadingHTTPServer(("0.0.0.0", 80), Recorder).serve_forever()  # noqa: S104


# --- What a finished upgrade must have done --------------------------------------


def write_failure(
    writes: Sequence[Write],
    expected: Mapping[Target, str],
    forbidden: frozenset[Target],
) -> str | None:
    """The first thing wrong with ``writes``, sent after the upgrade.

    ``expected`` is each waiting answer's (item, field) with the digest of the
    owner's value; ``forbidden`` the fields that must not be written.
    """
    if any(not item for item, _, _ in writes):
        return "unexpected_request"
    counts = Counter((item, name) for item, name, _ in writes)
    if any(count > 1 for count in counts.values()):
        return "field_written_twice"
    if forbidden & counts.keys():
        return "field_written_that_must_not_be"
    sent = {(item, name): digest for item, name, digest in writes}
    if any(key not in sent for key in expected):
        return "waiting_answer_not_written"
    if any(sent[key] != digest for key, digest in expected.items()):
        return "waiting_answer_written_with_another_value"
    return None


def lost_rows(
    before: dict[str, object], after: dict[str, object], same_format: bool
) -> list[str]:
    """The ledger tables that hold fewer rows, or lost a row of their history.

    An upgrade rewrites rows it carries on, so most tables are only counted;
    the owner's choices are checked through the API. ``HISTORY_TABLES`` compare
    by content too, unless a ledger migration may have added columns. A
    suspension is left out: one a lost connection made lifts by itself.
    """
    first, second = drill.ledger_summary(before), drill.ledger_summary(after)
    shrunk = {
        table
        for table, entry in first.items()
        if table != "field_effect_suspensions"
        and int(str(second.get(table, {}).get("rows", 0))) < int(str(entry["rows"]))
    }
    if same_format:
        shrunk |= HISTORY_TABLES.intersection(drill.ledger_kept(before, after))
    return sorted(shrunk)


def upgrade_events(events: Sequence[Mapping[str, object]]) -> list[str]:
    """The outcome of each regeneration or index update a start logged.

    `checking` is left out: a start logs it before it checks the database,
    ahead of either, and it changes nothing.
    """
    return [
        str(event.get("outcome"))
        for event in events
        if event.get("event") in ("derived_regeneration", "derived_index_update")
        and event.get("outcome") != "checking"
    ]


# --- One case ----------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _Planted:
    """The previous build's volume, stopped, and what the owner did on it."""

    paused: bool
    service: drill._Service
    recorder: str
    consented: list[str]
    accepted: dict[Target, str]
    interrupted: list[Write]
    outdated: Target
    kept: Target
    pinned: Target

    def waiting(self) -> dict[Target, str]:
        """The accepted answers the candidate still has to write."""
        done = {self.outdated, *((item, field) for item, field, _ in self.interrupted)}
        return {
            target: digest
            for target, digest in self.accepted.items()
            if target not in done
        }


def _start_recorder(
    resources: drill._Resources,
    image: str,
    deployment: drill._Deployment,
    service: drill._Service,
    hold_first: bool,
) -> str:
    name = f"ml-drill-recorder-{deployment.suffix}"
    drill._run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            *resources.label(),
            "--network",
            deployment.network,
            "--network-alias",
            RECORDER_ALIAS,
            "--user",
            "0:0",
            # The image declares this volume; without a mount Docker would
            # leave an anonymous one behind.
            "--tmpfs",
            "/data",
            "--mount",
            f"type=bind,src={Path(__file__).resolve().parent},dst=/drill,readonly",
            "--entrypoint",
            drill.CONTAINER_PYTHON,
            image,
            "/drill/" + Path(__file__).name,
            "--record",
            service.container,
            *(["--hold-first"] if hold_first else []),
        ],
        "recorder_start_failed",
    )
    resources.containers.append(name)
    return name


def _writes(recorder: str) -> list[Write]:
    text = drill._run(["docker", "logs", recorder], "recorder_logs_failed")
    writes = []
    for status, item, name, digest in map(json.loads, text.splitlines()):
        if not 200 <= status < 300:
            raise DrillError("audiobookshelf_refused_a_write")
        writes.append((str(item), str(name), str(digest)))
    return writes


def _settled(recorder: str, already: int) -> list[Write]:
    """The writes after the first ``already``, once no new one comes."""
    deadline = time.monotonic() + drill.WRITE_SECONDS
    seen, since = already, time.monotonic()
    while time.monotonic() - since < QUIET_SECONDS:
        if time.monotonic() > deadline:
            raise DrillError("writes_did_not_settle")
        time.sleep(1)
        count = len(_writes(recorder))
        if count != seen:
            seen, since = count, time.monotonic()
    return _writes(recorder)[already:]


def _post(owner: drill._Owner, path: str) -> None:
    status, _ = owner.post(path)
    if status not in (200, 204):
        raise DrillError("owner_control_failed")


def _scan(owner: drill._Owner) -> None:
    """Ask for a scan and wait for it; asking also resets the earlier one."""
    status, scan = owner.post(
        f"/api/v1/review-preparation/{drill.CONNECTION_NAME}/{drill.LIBRARY_NAME}/scan"
    )
    if status != 202:
        raise DrillError("rescan_failed")
    scan_id = drill._mapping(scan, "rescan_failed").get("scan_id")
    drill._prepared(owner, drill._text(scan_id, "rescan_failed"))


def _library_values(service: drill._Service) -> dict[Target, str]:
    """What Audiobookshelf holds in the fields the owner answered."""
    values: dict[Target, str] = {}
    for item in service.items.values():
        metadata = drill._abs_metadata(service, item)
        for field in ("language", "publisher"):
            values[item, field] = value_digest(metadata.get(field))
        values[item, "cover"] = drill._abs_cover(service, item)
    return values


def _answer(owner: drill._Owner, service: drill._Service) -> dict[Target, str]:
    """Give the owner's answers; return the accepted fields and value digests."""
    accepted: dict[Target, str] = {}
    for key, destination in (*ACCEPTED, SECOND_LANGUAGE):
        item = service.items[key]
        value = drill._mapping(
            drill._decide(
                owner, drill._current_case(owner, item), destination, "accept"
            ),
            "case_invalid",
        ).get("value")
        # A cover artifact is named "cover_" plus the SHA-256 of its bytes.
        accepted[item, destination] = (
            str(value).removeprefix("cover_")
            if destination == "cover"
            else value_digest(value)
        )
    for (key, destination), outcome in ((KEPT, "keep_current"), (PINNED, "pin")):
        case_id = drill._current_case(owner, service.items[key])
        drill._decide(owner, case_id, destination, outcome)
    return accepted


def _activity(owner: drill._Owner) -> dict[str, object]:
    status, activity = owner.request("GET", "/api/v1/activity")
    if status != 200:
        raise DrillError("activity_unavailable")
    return drill._mapping(activity, "activity_unavailable")


def _held(owner: drill._Owner, planted: _Planted) -> dict[str, bool]:
    """What the owner set, read back through the API after the upgrade."""
    activity = _activity(owner)
    return {
        "preparation_pause": (drill._preparation(owner).get("paused") is True)
        == planted.paused,
        "writes_pause": (activity.get("paused") is True) == planted.paused,
        "write_permission": drill._consented(activity) == planted.consented,
    }


def _answers_shown(owner: drill._Owner, planted: _Planted) -> dict[str, bool]:
    """How the prepared works show the owner's answers after the upgrade."""

    def shown(target: Target) -> dict[str, object]:
        return drill._case_field(
            owner, drill._current_case(owner, target[0]), target[1]
        )

    outdated = shown(planted.outdated)
    actions = outdated.get("decision_actions")
    pin = shown(planted.pinned).get("pin")
    kept = shown(planted.kept).get("human_decision")
    return {
        "accepted_answers_kept": all(
            shown(target).get("classification") == "human_recorded"
            for target in planted.accepted
            if target != planted.outdated
        ),
        "kept_answer_kept": type(kept) is dict
        and kept.get("outcome") == "keep_current",
        "pin_in_force": type(pin) is dict and pin.get("state") == "in_force",
        "outdated_answer_asked_again": outdated.get("human_decision") is None
        and type(actions) is list
        and "accept" in actions,
    }


def _kill(resources: drill._Resources, name: str) -> None:
    drill._run(["docker", "kill", "--signal", "KILL", name], "product_kill_failed")
    drill._run(["docker", "rm", name], "product_remove_failed")
    resources.containers.remove(name)


def _require(case: drill._Case, fact: str, held: dict[str, bool], code: str) -> None:
    case.facts[fact] = held
    if not all(held.values()):
        raise DrillError(code)


def _plant(
    resources: drill._Resources,
    previous: str,
    deployment: drill._Deployment,
    case: drill._Case,
    paused: bool,
) -> _Planted:
    """Set up and use the previous build, stop it, and change one field by hand."""
    service = drill._start_audiobookshelf(
        resources, deployment.network, deployment.media, deployment.suffix
    )
    recorder = _start_recorder(resources, previous, deployment, service, not paused)
    name, port = drill._start_product(
        resources, previous, deployment, f"ml-drill-{deployment.suffix}"
    )
    owner = drill._Owner(port)
    drill._first_run(
        owner,
        name,
        dataclasses.replace(service, network_url=f"http://{RECORDER_ALIAS}"),
    )
    drill._prepared(owner)
    case.passed("previous_build_prepared")
    _post(owner, "/api/v1/field-effects/pause")
    accepted = _answer(owner, service)
    drill._grant_consent(owner)
    consented = drill._consented(_activity(owner))
    if _writes(recorder):
        raise DrillError("previous_build_wrote_while_paused")
    case.passed("answered_and_planned")
    if paused:
        _post(owner, "/api/v1/review-preparation/pause")
        drill._stop_product(resources, name)
    else:
        _post(owner, "/api/v1/field-effects/resume")
        deadline = time.monotonic() + HOLD_SECONDS
        while not _writes(recorder):
            if time.monotonic() > deadline:
                raise DrillError("no_write_to_interrupt")
            time.sleep(0.2)
        _kill(resources, name)
        case.passed("killed_during_a_write")
    interrupted = _writes(recorder)
    outdated, other = (
        (service.items[key], field) for key, field in (SECOND_LANGUAGE, ACCEPTED[0])
    )
    if outdated in {(item, field) for item, field, _ in interrupted}:
        outdated = other
    status, _ = drill._http_json(
        "PATCH",
        f"{service.host_url}/api/items/{outdated[0]}/media",
        token=service.root_token,
        payload={"metadata": {outdated[1]: CHANGED_BY_HAND}},
    )
    if status != 200:
        raise DrillError("audiobookshelf_change_failed")
    return _Planted(
        paused,
        service,
        recorder,
        consented,
        accepted,
        interrupted,
        outdated,
        kept=(service.items[KEPT[0]], KEPT[1]),
        pinned=(service.items[PINNED[0]], PINNED[1]),
    )


def _check_writes(
    case: drill._Case,
    owner: drill._Owner,
    planted: _Planted,
    library_before: dict[Target, str],
) -> None:
    """What the candidate sent, once it is allowed to write and has settled."""
    writes = _settled(planted.recorder, len(planted.interrupted))
    landed = {(item, field) for item, field, _ in planted.interrupted}
    failure = write_failure(
        writes,
        planted.waiting(),
        frozenset({planted.outdated, planted.kept, planted.pinned} | landed),
    )
    counts = _activity(owner).get("counts")
    written = counts.get("verified") if type(counts) is dict else None
    case.facts["writes"] = {
        "interrupted": len(planted.interrupted),
        "after": len(writes),
        "beside_the_answers": len(writes) - len(planted.waiting()),
        "recorded_as_written": written,
    }
    if failure is not None:
        raise DrillError(failure)
    # The interrupted write counts too, though the candidate never sent it.
    if written != len(writes) + len(planted.interrupted):
        raise DrillError("write_not_recorded_as_written")
    # Automatic may have written other books' fields; the recorder saw those.
    sent = {
        (item, field): digest
        for item, field, digest in writes
        if (item, field) in library_before
    }
    if _library_values(planted.service) != {**library_before, **sent}:
        raise DrillError("audiobookshelf_holds_another_value")
    case.passed("each_waiting_answer_written_once")


def _check_second_start(
    resources: drill._Resources,
    candidate: str,
    deployment: drill._Deployment,
    case: drill._Case,
    recorder: str,
    after: dict[str, object],
) -> None:
    written = len(_writes(recorder))
    name, _ = drill._start_product(
        resources, candidate, deployment, f"ml-drill-{deployment.suffix}-again"
    )
    drill._walked(name)
    if _settled(recorder, written) or upgrade_events(drill._events(name)):
        raise DrillError("second_start_not_quiet")
    drill._stop_product(resources, name)
    changed = drill.ledger_equal(
        after, drill._inside_volume(candidate, deployment.data, "census")
    )
    case.facts["ledger_tables_changed_by_second_start"] = changed
    if changed:
        raise DrillError("second_start_changed_the_ledger")
    case.passed("second_start_quiet")


def _rehearse(
    resources: drill._Resources, previous: str, candidate: str, label: str
) -> dict[str, object]:
    case = drill._Case(label)
    try:
        old, new = (drill._image_versions(image) for image in (previous, candidate))
        case.facts["versions"] = {"previous": old, "candidate": new}
        moved = any(old[name] != new[name] for name in ("derived", "ledger"))
        deployment = drill._deployment(resources, previous, label)
        planted = _plant(resources, previous, deployment, case, label == "paused")
        library_before = _library_values(planted.service)
        # The candidate's build reads both censuses: its ledger tables are
        # the ones that must come through.
        before = drill._inside_volume(candidate, deployment.data, "census")

        drill._write_bootstrap(resources, candidate, deployment)
        name, port = drill._start_product(
            resources, candidate, deployment, f"ml-drill-{deployment.suffix}-upgraded"
        )
        events = upgrade_events(drill._events(name))
        case.facts["upgrade_events"] = events
        regenerated = events == ["started", "regenerated"]
        if not regenerated and (moved or events not in ([], ["updated"])):
            raise DrillError("unexpected_regeneration")
        case.passed("started_without_a_command")
        owner = drill._Owner(port)
        owner.login()
        _require(
            case, "owner_controls_kept", _held(owner, planted), "owner_controls_lost"
        )
        if planted.paused:
            _post(owner, "/api/v1/review-preparation/resume")
        _scan(owner)
        case.passed("prepared_again")
        if planted.paused:
            if _settled(planted.recorder, 0):
                raise DrillError("written_while_paused")
            case.passed("nothing_written_while_paused")
            _post(owner, "/api/v1/field-effects/resume")
        _check_writes(case, owner, planted, library_before)
        _require(case, "answers", _answers_shown(owner, planted), "owner_answers_lost")

        drill._stop_product(resources, name)
        after = drill._inside_volume(candidate, deployment.data, "census")
        lost = lost_rows(before, after, old["ledger"] == new["ledger"])
        case.facts["ledger_tables_that_lost_rows"] = lost
        if lost:
            raise DrillError("ledger_rows_lost")
        if after["restore_point_copies"] != int(regenerated):
            raise DrillError("restore_point_unexpected")
        case.passed("ledger_history_kept")
        _check_second_start(
            resources, candidate, deployment, case, planted.recorder, after
        )
    except DrillError as error:
        case.failure = error.code
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError):
        # As in the drill: one closed code, and the steps show where.
        case.failure = "unexpected_failure"
    return case.verdict()


def rehearse(
    source_sha: str, previous_sha: str, image: str | None, previous_image: str | None
) -> dict[str, object]:
    drill.require_clean_checkout(source_sha)
    resources = drill._Resources(uuid.uuid4().hex)
    started = time.monotonic()
    try:
        candidate = drill.image_for(resources, source_sha, image)
        previous = drill.image_for(
            resources, drill._source(previous_sha), previous_image
        )
        cases = {
            label: _rehearse(resources, previous, candidate, label)
            for label in ("paused", "interrupted")
        }
    finally:
        resources.cleanup()
    return {
        "schema": REHEARSAL_SCHEMA,
        "source_sha": source_sha,
        "previous_source_sha": previous_sha,
        "audiobookshelf_image": drill.AUDIOBOOKSHELF_IMAGE,
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "elapsed_seconds": int(time.monotonic() - started),
        "passed": all(case["passed"] for case in cases.values()),
        "cases": cases,
    }


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["--record"]:
        _record(arguments[1], "--hold-first" in arguments)
        return 0
    parser = argparse.ArgumentParser(prog="upgrade_rehearsal.py")
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--previous-source-sha", required=True)
    parser.add_argument("--image")
    parser.add_argument("--previous-image")
    parser.add_argument("--output", type=Path)
    options = parser.parse_args(arguments)
    if options.output is not None and options.output.exists():
        parser.error("--output already exists")
    try:
        verdict = rehearse(
            options.source_sha,
            options.previous_source_sha,
            options.image,
            options.previous_image,
        )
    except DrillError as error:
        verdict = {"schema": REHEARSAL_SCHEMA, "passed": False, "failure": error.code}
    return drill.report_verdict(verdict, options.output)


if __name__ == "__main__":
    raise SystemExit(main())
