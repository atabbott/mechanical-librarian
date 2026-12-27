"""Characterization of the isolated audio child and its parent protocol.

The probe binary is never required here: every case either drives the Python
child directly or hands the parent a recorded probe document, so the whole
protocol is proved without ffmpeg installed.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import resource
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import mechanical_librarian.bootstrap.audio_child as child
import mechanical_librarian.bootstrap.probe_shim as shim
from mechanical_librarian.adapters import child_confinement
from mechanical_librarian.adapters.evidence_extractors import process
from mechanical_librarian.adapters.evidence_extractors.process import (
    resolve_probe_path,
    run_audio_inspector_child,
    run_probe_child,
)
from mechanical_librarian.domain.audio_inspection import (
    MAX_CANONICAL_CHARACTERS,
    MAX_CHAPTER_TITLE_CHARACTERS,
    MAX_CHAPTERS,
    MAX_DESCRIPTION_CHARACTERS,
    MAX_FACTS,
    MAX_PUBLIC_REPORT_BYTES,
    AudioChapter,
    AudioEmbeddedCover,
    AudioEvidenceSurface,
    AudioInspection,
    AudioInspectionFact,
    AudioInspectionField,
    AudioInspectionLimits,
    AudioInspectionOutcome,
)
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion

_DIGEST = hashlib.sha256(b"audiobook").hexdigest()
_SOURCE = Fingerprint("sha256", SchemaVersion("local-file-v1"), _DIGEST)
_PROBE = json.dumps(
    {
        "format": {
            "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
            "duration": "4.000",
            "tags": {"CDEK": "B0CW1KL2QD", "narrator": "Recorded Narrator"},
        },
        "streams": [{"codec_type": "audio", "codec_name": "aac"}],
        "chapters": [{"start_time": "0.000", "end_time": "4.000"}],
    }
)


def _all_facts(report: AudioInspection) -> tuple[AudioInspectionFact, ...]:
    """The file's facts, then each sidecar reading's own."""
    return (
        *report.facts,
        *(fact for reading in report.sidecars for fact in reading.facts),
    )


def _context(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "capability": "audio",
        "child_seconds": 4.5,
        "expected_source": {
            "algorithm": "sha256",
            "digest": _DIGEST,
            "schema": "local-file-v1",
        },
        "limits": AudioInspectionLimits().to_data(),
        "path": {"file": "book.m4b", "folder": None},
        "probe": _PROBE,
        "sidecars": [],
    }
    value.update(overrides)
    return value


def _run(context: dict[str, object]) -> list[AudioInspection]:
    written: list[AudioInspection] = []
    with (
        patch.object(child, "_install_parent_guard"),
        patch.object(child, "_apply_limits"),
        patch.object(child, "confine_interpreter"),
        patch.object(child, "_read_context", return_value=context),
        patch.object(child, "_write_report", side_effect=written.append),
        patch.object(child.signal, "signal"),
        patch.object(child.signal, "setitimer"),
    ):
        assert child.main(["10", "123"]) == 0
    return written


def test_a_complete_context_produces_one_attributed_inspection() -> None:
    written = _run(_context())

    assert len(written) == 1
    report = written[0]
    assert report.outcome is AudioInspectionOutcome.SUCCESS
    assert report.source == _SOURCE
    assert {value.field for value in report.facts} == {
        AudioInspectionField.ASIN,
        AudioInspectionField.CONTRIBUTOR,
        AudioInspectionField.DURATION,
    }
    assert [value.ordinal for value in report.chapters] == [1]


def test_a_readable_container_without_evidence_still_carries_its_source() -> None:
    written = _run(
        _context(
            probe=json.dumps(
                {
                    "format": {"format_name": "mp3"},
                    "streams": [{"codec_type": "audio"}],
                    "chapters": [],
                }
            )
        )
    )

    assert written[0].outcome is AudioInspectionOutcome.NO_APPLICABLE_EVIDENCE
    assert written[0].source == _SOURCE


def test_an_unreadable_probe_retains_no_source_and_no_evidence() -> None:
    written = _run(_context(probe="not a document"))

    assert written[0].outcome is AudioInspectionOutcome.MALFORMED
    assert written[0].source is None
    assert written[0].facts == ()


@pytest.mark.parametrize(
    "overrides",
    (
        {"capability": "opening"},
        {"child_seconds": 0},
        {"child_seconds": 600.0},
        {"probe": 17},
        {"path": {"file": 3, "folder": None}},
        {"path": {"file": "book.m4b"}},
        {"expected_source": {"algorithm": "sha256", "digest": _DIGEST}},
        {"sidecars": "not-a-list"},
    ),
)
def test_a_context_outside_the_closed_protocol_is_an_internal_failure(
    overrides: dict[str, object],
) -> None:
    written = _run(_context(**overrides))

    assert written[0].outcome is AudioInspectionOutcome.INTERNAL_FAILURE
    assert written[0].source is None


def test_a_probe_larger_than_the_configured_ceiling_is_refused() -> None:
    limits = AudioInspectionLimits(probe_output_bytes=len(_PROBE) - 1)

    written = _run(_context(limits=limits.to_data()))

    assert written[0].outcome is AudioInspectionOutcome.INTERNAL_FAILURE


def test_a_limit_document_from_another_profile_is_refused() -> None:
    limits = dict(AudioInspectionLimits().to_data())
    limits["profile"] = "audio-inspection-limits-v2"

    written = _run(_context(limits=limits))

    assert written[0].outcome is AudioInspectionOutcome.INTERNAL_FAILURE


def test_exhausted_memory_is_a_resource_limit_terminal() -> None:
    written: list[AudioInspection] = []
    with (
        patch.object(child, "_install_parent_guard"),
        patch.object(child, "_apply_limits"),
        patch.object(child, "confine_interpreter"),
        patch.object(child, "_read_context", side_effect=MemoryError),
        patch.object(child, "_write_report", side_effect=written.append),
        patch.object(child.signal, "signal"),
    ):
        assert child.main(["10", "123"]) == 0

    assert [value.outcome for value in written] == [
        AudioInspectionOutcome.RESOURCE_LIMIT
    ]


def test_a_context_key_outside_the_closed_protocol_is_refused() -> None:
    """The child reads exactly eight keys; a ninth is a protocol violation.

    `logical_identity` was one such key until nothing bound it: the expected
    source already names the payload the report is stamped with.
    """
    payload = json.dumps(_context(logical_identity=_DIGEST)).encode("utf-8")
    stream = SimpleNamespace(buffer=SimpleNamespace(read=lambda maximum: payload))

    with patch.object(child.sys, "stdin", stream):
        with pytest.raises(ValueError):
            child._read_context()


def test_the_child_holds_its_own_deadline_over_the_interpretation() -> None:
    """The child names its own timeout rather than waiting to be killed."""
    armed: list[tuple[int, float]] = []

    def arm(which: int, seconds: float) -> None:
        armed.append((which, seconds))

    written: list[AudioInspection] = []
    with (
        patch.object(child, "_install_parent_guard"),
        patch.object(child, "_apply_limits"),
        patch.object(child, "confine_interpreter"),
        patch.object(child, "_read_context", return_value=_context()),
        patch.object(child, "_write_report", side_effect=written.append),
        patch.object(child, "interpret", side_effect=child._Expired),
        patch.object(child.signal, "signal"),
        patch.object(child.signal, "setitimer", side_effect=arm),
    ):
        assert child.main(["10", "123"]) == 0

    assert written[0].outcome is AudioInspectionOutcome.TIMEOUT
    assert written[0].source is None
    assert armed[0] == (child.signal.ITIMER_REAL, 4.5)
    # Disarmed on the way out, whatever the outcome was.
    assert armed[-1] == (child.signal.ITIMER_REAL, 0)


def test_the_deadline_is_lifted_before_a_complete_report_is_written() -> None:
    """An alarm during the write would turn a whole report into a failure."""
    events: list[str] = []
    written: list[AudioInspection] = []

    def record(value: AudioInspection) -> None:
        events.append("write")
        written.append(value)

    with (
        patch.object(child, "_install_parent_guard"),
        patch.object(child, "_apply_limits"),
        patch.object(child, "confine_interpreter"),
        patch.object(child, "_read_context", return_value=_context()),
        patch.object(child, "_write_report", side_effect=record),
        patch.object(child.signal, "signal"),
        patch.object(
            child.signal,
            "setitimer",
            side_effect=lambda _which, seconds: events.append(
                "arm" if seconds else "disarm"
            ),
        ),
    ):
        assert child.main(["10", "123"]) == 0

    assert written[0].outcome is AudioInspectionOutcome.SUCCESS
    assert events == ["arm", "disarm", "write", "disarm"]


def test_the_deadline_signal_raises_rather_than_ending_the_process() -> None:
    with pytest.raises(child._Expired):
        child._expire(child.signal.SIGALRM, None)


def test_a_context_larger_than_the_child_ceiling_is_refused_before_parsing() -> None:
    oversized = SimpleNamespace(
        buffer=SimpleNamespace(
            read=lambda maximum: (b"{}" + b" " * child._CONTEXT_LIMIT)[:maximum]
        )
    )

    with patch.object(child.sys, "stdin", oversized):
        with pytest.raises(ValueError):
            child._read_context()


def test_an_oversized_or_unreadable_sidecar_is_dropped_rather_than_truncated() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "book.nfo"
        path.write_text("Narrator: Recorded Narrator\n", encoding="utf-8")
        descriptor = os.open(path, os.O_RDONLY)
        try:
            assert child._sidecar_text(descriptor, 4) is None
            assert child._sidecar_text(descriptor, 1024) == (
                "Narrator: Recorded Narrator\n"
            )
        finally:
            os.close(descriptor)
        assert child._sidecar_text(descriptor, 1024) is None


def test_bytes_that_are_not_utf_8_drop_the_sidecar_rather_than_replacing_them() -> None:
    """A U+FFFD the owner's file never held is not evidence about their file."""
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "book.nfo"
        path.write_bytes(b"Narrator: Recorded \xff\xfe Narrator\n")
        descriptor = os.open(path, os.O_RDONLY)
        try:
            assert child._sidecar_text(descriptor, 1024) is None
        finally:
            os.close(descriptor)


def test_a_replacement_character_the_source_really_holds_is_still_read() -> None:
    """Strict decoding drops undecodable bytes, not a legitimate character."""
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "book.nfo"
        path.write_text("Narrator: Recorded \ufffd Narrator\n", encoding="utf-8")
        descriptor = os.open(path, os.O_RDONLY)
        try:
            assert child._sidecar_text(descriptor, 1024) == (
                "Narrator: Recorded \ufffd Narrator\n"
            )
        finally:
            os.close(descriptor)


def test_one_undecodable_sidecar_never_stops_the_others() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        broken = Path(temporary) / "broken.nfo"
        broken.write_bytes(b"Series: \xff\xfe\n")
        sound = Path(temporary) / "book.nfo"
        sound.write_text("Series: Synthetic Series\n", encoding="utf-8")
        descriptors = [os.open(value, os.O_RDONLY) for value in (broken, sound)]
        try:
            written = _run(
                _context(
                    sidecars=[
                        {
                            "descriptor": descriptors[0],
                            "name": "broken.nfo",
                            "surface": AudioEvidenceSurface.SIDECAR_NFO.value,
                        },
                        {
                            "descriptor": descriptors[1],
                            "name": "book.nfo",
                            "surface": AudioEvidenceSurface.SIDECAR_NFO.value,
                        },
                    ]
                )
            )
        finally:
            for descriptor in descriptors:
                os.close(descriptor)

    # Each sidecar is read apart (#1481): the undecodable one is simply absent.
    assert [value.name for value in written[0].sidecars] == ["book.nfo"]
    assert {value.observed_value for value in _all_facts(written[0])} >= {
        "Synthetic Series"
    }
    assert not any("\ufffd" in value.observed_value for value in _all_facts(written[0]))


def test_sidecar_bytes_reach_the_interpretation_through_passed_descriptors() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "book.nfo"
        path.write_text("Narrator: Sidecar Narrator\n", encoding="utf-8")
        descriptor = os.open(path, os.O_RDONLY)
        try:
            written = _run(
                _context(
                    sidecars=[
                        {
                            "descriptor": descriptor,
                            "name": "book.nfo",
                            "surface": AudioEvidenceSurface.SIDECAR_NFO.value,
                        }
                    ]
                )
            )
        finally:
            os.close(descriptor)

    assert ("sidecar_nfo", "Sidecar Narrator") in {
        (value.surface.value, value.observed_value) for value in _all_facts(written[0])
    }


def test_the_probe_child_keeps_no_process_cap_so_a_threaded_probe_can_run() -> None:
    applied: list[int] = []
    with (
        patch.object(
            shim.resource,
            "getrlimit",
            return_value=(resource.RLIM_INFINITY, resource.RLIM_INFINITY),
        ),
        patch.object(
            shim.resource,
            "setrlimit",
            side_effect=lambda limit, value: applied.append(limit),
        ),
    ):
        shim.apply_limits()

    assert resource.RLIMIT_NPROC not in applied
    assert {
        resource.RLIMIT_CORE,
        resource.RLIMIT_CPU,
        resource.RLIMIT_FSIZE,
        resource.RLIMIT_NOFILE,
    } <= set(applied)


def test_the_probe_address_space_limit_fails_closed_away_from_darwin() -> None:
    """Darwin's carve-out is a development convenience, never a production one."""

    def refuse(limit: int, _value: tuple[int, int]) -> None:
        if limit == resource.RLIMIT_AS:
            raise ValueError("address space limit refused")

    with (
        patch.object(shim.sys, "platform", "linux"),
        patch.object(
            shim.resource,
            "getrlimit",
            return_value=(resource.RLIM_INFINITY, resource.RLIM_INFINITY),
        ),
        patch.object(shim.resource, "setrlimit", side_effect=refuse),
        pytest.raises(ValueError),
    ):
        shim.apply_limits()


def test_the_probe_is_never_bounded_between_a_fork_and_an_exec() -> None:
    """`preexec_fn` runs Python in a forked child holding a threaded parent's
    locks, and the probe is spawned from a threaded supervisor. The shim is
    what makes the bounded step an ordinary process instead."""
    source = Path(process.__file__).read_text(encoding="utf-8")

    assert "preexec_fn=" not in source
    assert "mechanical_librarian.bootstrap.probe_shim" in source


def test_the_shim_bounds_itself_and_then_becomes_the_binary_it_was_given() -> None:
    # A real ELF binary, because the shim confines the exec to one and its
    # loader, and a regular file as the media, as the parent always passes;
    # the shell's builtins report the limits it inherited.
    with tempfile.NamedTemporaryFile() as media:
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-m",
                "mechanical_librarian.bootstrap.probe_shim",
                str(media.fileno()),
                "/bin/sh",
                "-c",
                'ulimit -c; ulimit -n; ulimit -t; echo "argv:$*"',
                "sh",
                "-of",
                "json",
            ],
            pass_fds=(media.fileno(),),
            capture_output=True,
            text=True,
            timeout=30,
        )

    assert completed.returncode == 0
    assert completed.stdout.splitlines() == ["0", "64", "30", "argv:-of json"]


def test_the_shim_refuses_to_become_anything_but_an_elf_binary() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        binary = Path(temporary) / "stub"
        binary.write_text('#!/bin/sh\necho "ran"\n', encoding="utf-8")
        binary.chmod(0o755)
        read, write = os.pipe()
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-m",
                    "mechanical_librarian.bootstrap.probe_shim",
                    str(read),
                    str(binary),
                ],
                pass_fds=(read,),
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.close(read)
            os.close(write)

    assert sys.platform != "linux" or completed.returncode == 71
    assert sys.platform != "linux" or completed.stdout == ""


def test_the_shim_that_cannot_become_a_probe_exits_non_zero() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-m",
            "mechanical_librarian.bootstrap.probe_shim",
            "0",
            "/nonexistent/ffprobe",
        ],
        capture_output=True,
        timeout=30,
    )

    assert completed.returncode != 0


def test_the_descriptor_the_parent_passed_survives_the_shim_exec() -> None:
    # Read through `/dev/fd/N`, exactly as the probe opens its input.
    with tempfile.TemporaryDirectory() as temporary:
        media = Path(temporary) / "book.m4b"
        media.write_text("recorded bytes\n", encoding="utf-8")
        descriptor = os.open(media, os.O_RDONLY)
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    "-m",
                    "mechanical_librarian.bootstrap.probe_shim",
                    str(descriptor),
                    "/bin/sh",
                    "-c",
                    'IFS= read -r line < "/dev/fd/$1"; printf %s "$line"',
                    "sh",
                    str(descriptor),
                ],
                pass_fds=(descriptor,),
                capture_output=True,
                text=True,
                timeout=30,
            )
        finally:
            os.close(descriptor)

    assert completed.stdout == "recorded bytes"


def test_the_interpretation_child_caps_its_own_process_count_on_linux() -> None:
    applied: list[tuple[int, tuple[int, int]]] = []
    with (
        patch.object(child.sys, "platform", "linux"),
        patch.object(
            resource,
            "getrlimit",
            return_value=(resource.RLIM_INFINITY, resource.RLIM_INFINITY),
        ),
        patch.object(
            resource,
            "setrlimit",
            side_effect=lambda limit, value: applied.append((limit, value)),
        ),
    ):
        child._apply_limits(child._ADDRESS_SPACE)

    assert (resource.RLIMIT_NPROC, (1, 1)) in applied


def test_the_interpretation_childs_cpu_limit_leaves_room_to_answer_it() -> None:
    """The kernel signals at the soft limit and kills at the hard one.

    At one value only the kill is delivered, the child's own exit code is never
    written, and the parent reads a breach as a child failure.
    """
    applied: list[tuple[int, tuple[int, int]]] = []
    with (
        patch.object(
            resource,
            "getrlimit",
            return_value=(resource.RLIM_INFINITY, resource.RLIM_INFINITY),
        ),
        patch.object(
            resource,
            "setrlimit",
            side_effect=lambda limit, value: applied.append((limit, value)),
        ),
    ):
        child._apply_limits(child._ADDRESS_SPACE)

    [(soft, hard)] = [value for limit, value in applied if limit == resource.RLIMIT_CPU]
    assert soft == child_confinement._CPU_SECONDS
    assert hard > soft


def test_a_child_past_its_cpu_limit_exits_with_the_resource_code() -> None:
    """The real entry point, its limit lowered to one second, never answering."""
    program = (
        "import sys\n"
        "from mechanical_librarian.adapters import child_confinement\n"
        "from mechanical_librarian.bootstrap import audio_child\n"
        "child_confinement._CPU_SECONDS = 1\n"
        "def busy(*_arguments):\n"
        "    while True:\n"
        "        pass\n"
        "audio_child.interpret = busy\n"
        "raise SystemExit(audio_child.main(sys.argv[1:]))\n"
    )
    control_read, control_write = os.pipe()
    try:
        completed = subprocess.run(
            [sys.executable, "-B", "-c", program, str(control_read), str(os.getpid())],
            input=json.dumps(_context()).encode(),
            pass_fds=(control_read,),
            capture_output=True,
            env={"PYTHONPATH": str(Path(child.__file__).parents[2])},
            cwd="/",
            timeout=30,
        )
    finally:
        os.close(control_read)
        os.close(control_write)

    assert sys.platform != "linux" or completed.returncode == 71
    assert completed.stdout == b""


def test_a_missing_probe_binary_is_a_configuration_outcome() -> None:
    with patch.object(process, "resolve_probe_path", return_value=None):
        payload, outcome = run_probe_child(0, AudioInspectionLimits())

    assert payload is None
    assert outcome is AudioInspectionOutcome.INVALID_CONFIGURATION


def test_the_probe_binary_is_resolved_from_a_closed_list_not_from_path() -> None:
    with patch.object(process.os.path, "isfile", return_value=False):
        assert resolve_probe_path() is None
    assert all(value.startswith("/") for value in process._PROBE_PATHS)


def test_limits_of_the_wrong_type_never_start_a_child() -> None:
    with patch.object(process, "run_probe_child") as probe:
        report = run_audio_inspector_child(0, _SOURCE, object())  # type: ignore[arg-type]

    probe.assert_not_called()
    assert report.outcome is AudioInspectionOutcome.INTERNAL_FAILURE


def test_the_parent_runs_the_real_child_over_a_recorded_probe_document() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        media = Path(temporary) / "book.m4b"
        media.write_bytes(b"unused: the probe document is supplied")
        sidecar = Path(temporary) / "book.nfo"
        sidecar.write_text("Series: Synthetic Series\n", encoding="utf-8")
        media_descriptor = os.open(media, os.O_RDONLY)
        sidecar_descriptor = os.open(sidecar, os.O_RDONLY)
        try:
            with patch.object(
                process,
                "run_probe_child",
                return_value=(_PROBE.encode(), AudioInspectionOutcome.SUCCESS),
            ):
                report = run_audio_inspector_child(
                    media_descriptor,
                    _SOURCE,
                    AudioInspectionLimits(),
                    sidecars=(
                        (
                            AudioEvidenceSurface.SIDECAR_NFO.value,
                            "book.nfo",
                            sidecar_descriptor,
                        ),
                    ),
                    path_file="book [B0CW1KL2QD].m4b",
                )
        finally:
            os.close(media_descriptor)
            os.close(sidecar_descriptor)

    assert report.outcome is AudioInspectionOutcome.SUCCESS
    assert report.source == _SOURCE
    assert {
        (value.field.value, value.surface.value, value.observed_value)
        for value in _all_facts(report)
    } >= {
        ("asin", "mp4_ilst", "B0CW1KL2QD"),
        ("asin", "path_file", "B0CW1KL2QD"),
        ("series", "sidecar_nfo", "Synthetic Series"),
        ("duration", "container_format", "4.000"),
    }


def _recorded(document: bytes, *, path_file: str = "book.m4b") -> AudioInspection:
    """The real child over one supplied probe document."""
    with (
        tempfile.NamedTemporaryFile() as media,
        patch.object(
            process,
            "run_probe_child",
            return_value=(document, AudioInspectionOutcome.SUCCESS),
        ),
    ):
        return run_audio_inspector_child(
            media.fileno(), _SOURCE, AudioInspectionLimits(), path_file=path_file
        )


def test_a_probe_document_inside_its_ceiling_fits_the_context_in_any_script() -> None:
    """The context ceiling has to hold a probe document its own ceiling admits."""
    title = "\u0436" * 250
    document = json.dumps(
        {
            "format": {"format_name": "mp3", "duration": "11000.000"},
            "streams": [{"codec_type": "audio", "codec_name": "mp3"}],
            "chapters": [
                {
                    "start_time": f"{index}.000",
                    "end_time": f"{index + 1}.000",
                    "tags": {"title": title},
                }
                for index in range(11_000)
            ],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    assert 6_000_000 < len(document) <= AudioInspectionLimits().probe_output_bytes

    report = _recorded(document)

    assert report.outcome is AudioInspectionOutcome.SUCCESS
    assert len(report.chapters) == MAX_CHAPTERS
    assert report.chapters[0].title == title


def test_a_file_name_utf8_cannot_carry_still_reaches_the_child() -> None:
    report = _recorded(_PROBE.encode(), path_file="book [B0CW1KL2QD]\udcff.m4b")

    assert report.outcome is AudioInspectionOutcome.SUCCESS
    assert ("asin", "path_file", "B0CW1KL2QD") in {
        (value.field.value, value.surface.value, value.observed_value)
        for value in _all_facts(report)
    }


@pytest.mark.parametrize(
    ("stopped_by", "outcome"),
    (
        (signal.SIGKILL, AudioInspectionOutcome.CHILD_FAILURE),
        (signal.SIGTERM, AudioInspectionOutcome.CHILD_FAILURE),
        (signal.SIGSEGV, AudioInspectionOutcome.PROBE_FAILURE),
        (signal.SIGXCPU, AudioInspectionOutcome.PROBE_FAILURE),
    ),
    ids=("killed", "terminated", "crashed", "out of cpu"),
)
def test_a_probe_the_machine_stopped_is_not_the_files_failure(
    tmp_path: Path, stopped_by: signal.Signals, outcome: AudioInspectionOutcome
) -> None:
    """The kernel stops a probe when memory runs out, and replacing the file
    does not help; a crash or the probe's own CPU ceiling is the file's
    (#2573)."""
    media = tmp_path / "book.m4b"
    media.write_bytes(b"synthetic")
    spawn = subprocess.Popen

    def stopped(_command: list[str], **options: Any) -> subprocess.Popen[bytes]:
        kill = f"import os; os.kill(os.getpid(), {int(stopped_by)})"
        return spawn([sys.executable, "-c", kill], **options)

    descriptor = os.open(media, os.O_RDONLY)
    try:
        with (
            patch.object(process, "resolve_probe_path", return_value=sys.executable),
            patch.object(process.subprocess, "Popen", stopped),
        ):
            document, ended = process.run_probe_child(
                descriptor, AudioInspectionLimits()
            )
    finally:
        os.close(descriptor)

    assert document is None
    assert ended is outcome


def test_the_probe_meets_its_cpu_ceiling_before_the_kernel_kills_it() -> None:
    limits = (
        "import resource; from mechanical_librarian.bootstrap import probe_shim;"
        "probe_shim.apply_limits(); print(resource.getrlimit(resource.RLIMIT_CPU))"
    )
    applied = subprocess.run(
        [sys.executable, "-c", limits], capture_output=True, check=True, text=True
    )
    assert applied.stdout.strip() == "(30, 31)"


def test_a_probe_failure_stops_the_capability_before_the_second_child() -> None:
    with patch.object(
        process,
        "run_probe_child",
        return_value=(None, AudioInspectionOutcome.PROBE_FAILURE),
    ):
        report = run_audio_inspector_child(0, _SOURCE, AudioInspectionLimits())

    assert report.outcome is AudioInspectionOutcome.PROBE_FAILURE
    assert report.source is None
    assert report.facts == ()


def test_the_parent_guard_exits_a_child_that_was_already_reparented() -> None:
    with (
        patch.object(child.sys, "platform", "linux"),
        patch.object(child.os, "getppid", return_value=1),
        patch.object(child.os, "_exit", side_effect=SystemExit(70)) as exit_process,
    ):
        with pytest.raises(SystemExit):
            child._install_parent_guard(10, threading.Event(), 999)

    exit_process.assert_called_once_with(70)


def test_a_maximal_legal_inspection_survives_its_own_protocol() -> None:
    """The ceiling has to hold the largest report this vocabulary admits.

    A file may legally carry 1,024 chapters, each titled to the full width, in
    characters that cost four bytes each.  At 512 KB the protocol refused its
    own output, and the whole inspection was lost to a child failure.
    """
    wide = "\U0001d11e"
    chapters = tuple(
        AudioChapter(index + 1, index, index + 1, wide * MAX_CHAPTER_TITLE_CHARACTERS)
        for index in range(MAX_CHAPTERS)
    )
    report = AudioInspection(
        AudioInspectionOutcome.SUCCESS,
        _SOURCE,
        (),
        chapters,
        AudioEmbeddedCover(True, AudioEvidenceSurface.CONTAINER_STREAM),
        True,
    )
    serialized = report.to_json()

    assert len(serialized.encode("utf-8")) > 1_048_576
    assert len(serialized.encode("utf-8")) <= MAX_PUBLIC_REPORT_BYTES
    assert AudioInspection.from_json(serialized) == report
    # And the child may write exactly what the protocol accepts.
    assert len((serialized + "\n").encode("utf-8")) <= child._STDOUT_LIMIT


def test_a_maximal_inspection_with_every_fact_is_written_trimmed(
    capfd: pytest.CaptureFixture[str],
) -> None:
    """1,024 maximal chapters and 256 maximal facts: the last facts give way.

    Every character costs four bytes.  The whole answer is past the bound, so
    the child writes the longest prefix of its facts that fits rather than
    failing the item (#1798).
    """
    wide = "\U0001d11e"
    facts = tuple(
        AudioInspectionFact(
            AudioInspectionField.DESCRIPTION,
            _SOURCE,
            f"{index:03d}{wide * (MAX_DESCRIPTION_CHARACTERS - 3)}",
            f"{index:03d}{wide * (MAX_CANONICAL_CHARACTERS - 3)}",
            f"{index:03d}{wide * (MAX_DESCRIPTION_CHARACTERS - 3)}",
            AudioEvidenceSurface.MP4_FREEFORM,
        )
        for index in range(MAX_FACTS)
    )
    report = AudioInspection(
        AudioInspectionOutcome.SUCCESS,
        _SOURCE,
        facts,
        tuple(
            AudioChapter(
                index + 1, index, index + 1, wide * MAX_CHAPTER_TITLE_CHARACTERS
            )
            for index in range(MAX_CHAPTERS)
        ),
        AudioEmbeddedCover(True, AudioEvidenceSurface.CONTAINER_STREAM),
        True,
    )
    assert len(report.to_json().encode("utf-8")) > MAX_PUBLIC_REPORT_BYTES

    child._write_report(report)

    written = capfd.readouterr().out.encode("utf-8")
    assert len(written) <= child._STDOUT_LIMIT
    assert written.endswith(b"\n")
    answer = AudioInspection.from_json(written[:-1].decode("utf-8"))
    assert 0 < len(answer.facts) < MAX_FACTS
    assert answer == dataclasses.replace(report, facts=facts[: len(answer.facts)])
    longer = dataclasses.replace(report, facts=facts[: len(answer.facts) + 1])
    assert len(longer.to_json().encode("utf-8")) > MAX_PUBLIC_REPORT_BYTES


@pytest.mark.parametrize("value", (None, 0, 1, "false"))
def test_child_protocol_requires_exact_bool_chapter_omission(value) -> None:
    document = json.loads(
        AudioInspection(AudioInspectionOutcome.SUCCESS, _SOURCE).to_json()
    )
    document["chapter_rows_omitted"] = value
    with pytest.raises(ValueError, match="protocol"):
        AudioInspection.from_json(
            json.dumps(document, sort_keys=True, separators=(",", ":"))
        )


def test_child_protocol_refuses_an_answer_nested_past_the_decoder() -> None:
    with pytest.raises(ValueError, match="protocol"):
        AudioInspection.from_json("[" * 100_000)


def test_an_answer_nested_past_the_decoder_is_a_child_failure(tmp_path: Path) -> None:
    """A child that answers one deeply nested line has not answered the protocol."""
    stand_in = tmp_path / "child"
    stand_in.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "sys.stdin.buffer.read()\n"
        "sys.stdout.write('[' * 100_000 + '\\n')\n"
    )
    stand_in.chmod(0o755)
    with (
        patch.object(
            process,
            "run_probe_child",
            return_value=(_PROBE.encode(), AudioInspectionOutcome.SUCCESS),
        ),
        patch.object(process.sys, "executable", str(stand_in)),
    ):
        report = run_audio_inspector_child(0, _SOURCE, AudioInspectionLimits())

    assert report.outcome is AudioInspectionOutcome.CHILD_FAILURE
    assert report.source is None


def test_child_protocol_refuses_missing_omission_and_actual_v3_producer() -> None:
    document = json.loads(
        AudioInspection(AudioInspectionOutcome.SUCCESS, _SOURCE).to_json()
    )
    del document["chapter_rows_omitted"]
    with pytest.raises(ValueError, match="protocol"):
        AudioInspection.from_json(json.dumps(document))
    old = (
        Path(__file__).parents[1]
        / "support/audio_prior_producer/audio-inspection-v3.json"
    )
    with pytest.raises(ValueError, match="protocol"):
        AudioInspection.from_json(old.read_text())


def test_failed_child_cannot_carry_omission_evidence() -> None:
    with pytest.raises(ValueError, match="failed audio inspection"):
        AudioInspection(
            AudioInspectionOutcome.MALFORMED, None, chapter_rows_omitted=True
        )


def _long_description_report() -> AudioInspection:
    probe = json.loads(_PROBE)
    probe["format"]["tags"]["comment"] = "C" * 600
    [report] = _run(_context(probe=json.dumps(probe)))
    return report


def test_the_parent_reads_an_oversized_description_prefix_back() -> None:
    report = _long_description_report()

    parsed = AudioInspection.from_json(report.to_json())

    assert parsed == report
    assert [
        (value.observed_value, value.canonical_value, value.state)
        for value in parsed.facts
        if value.field is AudioInspectionField.DESCRIPTION
    ] == [("C" * 512, None, "oversized")]


@pytest.mark.parametrize(
    ("field", "observed", "state", "canonical"),
    (
        ("asin", "B0CW1KL2QD", "oversized", None),
        ("contributor", "Recorded Narrator", "oversized", None),
        ("language", "und", "valid", "und"),
        ("language", "XXX", "malformed", None),
    ),
)
def test_a_forged_child_fact_fails_closed_in_the_parent(
    field: str, observed: str, state: str, canonical: str | None
) -> None:
    """The parent refuses what the child would never have emitted (#1250)."""
    document = json.loads(_long_description_report().to_json())
    document["facts"].append(
        {
            "canonical": canonical,
            "field": field,
            "observed": observed,
            "role": "narrator" if field == "contributor" else None,
            "state": state,
            "support": observed,
            "surface": "mp4_ilst",
        }
    )

    with pytest.raises(ValueError, match="protocol"):
        AudioInspection.from_json(
            json.dumps(document, sort_keys=True, separators=(",", ":"))
        )
