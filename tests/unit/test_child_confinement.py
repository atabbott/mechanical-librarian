"""Parser children read only what they were handed and reach nothing else."""

from __future__ import annotations

import ast
import ctypes
import errno
import json
import os
import platform
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters import child_confinement

_INSTRUCTION = struct.Struct("<HBBI")
_ALLOW = 0x7FFF0000
_KILL = 0x80000000
_EPERM = 0x00050000 | errno.EPERM
_ENOSYS = 0x00050000 | errno.ENOSYS
_MACHINES = {
    # machine: (arch, socket, execve, clone, clone3, getpid, ptrace, socketpair)
    "x86_64": (0xC000003E, 41, 59, 56, 435, 39, 101, 53),
    "aarch64": (0xC00000B7, 198, 221, 220, 435, 172, 117, 199),
}
_PID = 4242
# machine: (kill, tkill, rt_sigqueueinfo, rt_tgsigqueueinfo, pidfd_send_signal), tgkill
_SIGNALS = {
    "x86_64": ((62, 200, 129, 297, 424), 234),
    "aarch64": ((129, 130, 138, 240, 424), 131),
}
_LINUX = sys.platform.startswith("linux") and platform.machine() in _MACHINES
linux_only = pytest.mark.skipif(not _LINUX, reason="Linux parser confinement")
_SOURCE = str(Path(child_confinement.__file__).parents[2])


def _evaluate(
    program: bytes,
    *,
    arch: int,
    syscall: int,
    argument_0: int = 0,
    arguments: tuple[int, ...] = (),
) -> int:
    words = {
        16 + 8 * index: value for index, value in enumerate(arguments or (argument_0,))
    }
    instructions = tuple(
        _INSTRUCTION.unpack_from(program, offset)
        for offset in range(0, len(program), _INSTRUCTION.size)
    )
    accumulator = 0
    position = 0
    while position < len(instructions):
        code, jump_true, jump_false, value = instructions[position]
        if code == 0x20:
            accumulator = {0: syscall, 4: arch, **words}.get(value, 0)
            position += 1
        elif code == 0x15:
            position += 1 + (jump_true if accumulator == value else jump_false)
        elif code == 0x35:
            position += 1 + (jump_true if accumulator >= value else jump_false)
        elif code == 0x54:
            accumulator &= value
            position += 1
        elif code == 0x06:
            return value
        else:
            raise AssertionError(f"unexpected BPF instruction {code:#x}")
    raise AssertionError("seccomp program did not return")


@pytest.mark.parametrize("machine", tuple(_MACHINES))
def test_the_filter_checks_the_architecture_before_any_number(machine: str) -> None:
    arch, socket_call, _execve, _clone, _clone3, getpid, _ptrace, _pair = _MACHINES[
        machine
    ]
    program = child_confinement.filter_program(machine, allow_exec=False, own_pid=_PID)
    for foreign in (0, 0x40000003, 0xC000003E ^ 0xC00000B7 ^ arch):
        for syscall in (socket_call, getpid, 102, 359):
            assert _evaluate(program, arch=foreign, syscall=syscall) == _KILL
    assert _evaluate(program, arch=arch, syscall=getpid) == _ALLOW


def test_the_filter_kills_x32_numbers_that_share_the_x86_64_arch() -> None:
    program = child_confinement.filter_program("x86_64", allow_exec=False, own_pid=_PID)
    for syscall in (0x40000000 | 41, 0x40000000 | 39, 0x40000000, 0x7FFFFFFF):
        assert _evaluate(program, arch=0xC000003E, syscall=syscall) == _KILL


@pytest.mark.parametrize("machine", tuple(_MACHINES))
def test_the_filter_refuses_network_processes_and_exec(machine: str) -> None:
    arch, socket_call, execve, clone, clone3, getpid, ptrace, pair = _MACHINES[machine]
    program = child_confinement.filter_program(machine, allow_exec=False, own_pid=_PID)
    for syscall in (socket_call, pair, execve, ptrace, 425, 434, 438):
        assert _evaluate(program, arch=arch, syscall=syscall) == _EPERM
    assert _evaluate(program, arch=arch, syscall=clone) == _EPERM
    assert _evaluate(program, arch=arch, syscall=clone, argument_0=0x3D0F00) == _ALLOW
    assert _evaluate(program, arch=arch, syscall=clone3) == _ENOSYS
    assert _evaluate(program, arch=arch, syscall=getpid) == _ALLOW
    probe = child_confinement.filter_program(machine, allow_exec=True, own_pid=_PID)
    assert _evaluate(probe, arch=arch, syscall=execve) == _ALLOW
    assert _evaluate(probe, arch=arch, syscall=socket_call) == _EPERM


@pytest.mark.parametrize(
    ("machine", "arch", "changes"),
    (
        # truncate, ftruncate, chmod, fchmod, fchmodat, fchmodat2, chown, fchownat,
        # utimensat, setxattr, fsetxattr, setxattrat, removexattr, removexattrat
        ("x86_64", 0xC000003E, (76, 77, 90, 91, 268, 452, 92, 260, 280, 188, 190, 463)),
        ("aarch64", 0xC00000B7, (45, 46, 52, 53, 452, 55, 54, 88, 5, 7, 463, 14, 466)),
    ),
)
def test_the_filter_refuses_changes_landlock_does_not_cover(
    machine: str, arch: int, changes: tuple[int, ...]
) -> None:
    for allow_exec in (False, True):
        program = child_confinement.filter_program(
            machine, allow_exec=allow_exec, own_pid=_PID
        )
        for syscall in changes:
            assert _evaluate(program, arch=arch, syscall=syscall) == _EPERM


@pytest.mark.parametrize("machine", tuple(_MACHINES))
def test_the_filter_refuses_signals_to_any_other_process(machine: str) -> None:
    arch = _MACHINES[machine][0]
    refused, tgkill = _SIGNALS[machine]
    for allow_exec in (False, True):
        program = child_confinement.filter_program(
            machine, allow_exec=allow_exec, own_pid=_PID
        )
        for syscall in refused:
            assert _evaluate(program, arch=arch, syscall=syscall) == _EPERM
        # tgkill reaches only this process: how the C library raises a signal.
        for target in (1, _PID - 1, _PID + 1, 0):
            assert (
                _evaluate(program, arch=arch, syscall=tgkill, argument_0=target)
                == _EPERM
            )
        assert _evaluate(program, arch=arch, syscall=tgkill, argument_0=_PID) == _ALLOW


# machine: ((number, flags argument index) per open call, creat or None)
_OPENS = {"x86_64": (((257, 2), (2, 1)), 85), "aarch64": (((56, 2),), None)}


@pytest.mark.parametrize("machine", tuple(_MACHINES))
def test_the_filter_refuses_every_open_that_could_write(machine: str) -> None:
    arch = _MACHINES[machine][0]
    opens, creat = _OPENS[machine]
    o_rdonly, o_wronly, o_rdwr, o_creat, o_trunc = 0, 0o1, 0o2, 0o100, 0o1000
    o_cloexec, o_directory, o_nofollow = 0o2000000, 0o200000, 0o400000
    for allow_exec in (False, True):
        program = child_confinement.filter_program(
            machine, allow_exec=allow_exec, own_pid=_PID
        )
        for number, flags_index in opens:
            for flags, outcome in (
                (o_rdonly, _ALLOW),
                (o_rdonly | o_cloexec | o_directory | o_nofollow, _ALLOW),
                (o_wronly, _EPERM),
                (o_rdwr, _EPERM),
                (o_rdonly | o_creat, _EPERM),
                (o_rdonly | o_trunc, _EPERM),
                (o_wronly | o_creat | o_trunc | o_cloexec, _EPERM),
            ):
                arguments = [0, 0, 0]
                arguments[flags_index] = flags
                assert (
                    _evaluate(
                        program, arch=arch, syscall=number, arguments=tuple(arguments)
                    )
                    == outcome
                ), (number, oct(flags))
        assert _evaluate(program, arch=arch, syscall=437) == _ENOSYS  # openat2
        if creat is not None:
            assert _evaluate(program, arch=arch, syscall=creat) == _EPERM


def test_an_unknown_machine_is_refused_rather_than_left_open() -> None:
    with pytest.raises(child_confinement.ConfinementError):
        child_confinement.filter_program("riscv64", allow_exec=False, own_pid=_PID)


def test_a_root_of_the_whole_filesystem_is_never_made_readable() -> None:
    with pytest.raises(child_confinement.ConfinementError):
        child_confinement._readable_roots(["/usr/lib/../.."])


class _FakeLibc:
    def __init__(self, failure: int) -> None:
        self.failure = failure

    def syscall(self, *_arguments: object) -> int:
        ctypes.set_errno(self.failure)
        return -1


@pytest.mark.parametrize(
    "failure",
    (errno.ENOSYS, errno.EOPNOTSUPP, errno.EPERM),
    ids=("not_built", "disabled_at_boot", "refused_by_profile"),
)
def test_a_kernel_without_landlock_reads_as_abi_zero(failure: int) -> None:
    with (
        patch.object(child_confinement.sys, "platform", "linux"),
        patch.object(child_confinement.platform, "machine", return_value="x86_64"),
        patch.object(child_confinement, "_libc", return_value=_FakeLibc(failure)),
    ):
        assert child_confinement.landlock_abi() == 0


def test_any_other_landlock_failure_is_raised() -> None:
    with (
        patch.object(child_confinement.sys, "platform", "linux"),
        patch.object(child_confinement.platform, "machine", return_value="x86_64"),
        patch.object(child_confinement, "_libc", return_value=_FakeLibc(errno.EINVAL)),
        pytest.raises(child_confinement.ConfinementError),
    ):
        child_confinement.landlock_abi()


@pytest.fixture
def secret() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "application.sqlite3"
        path.write_text("stand-in credential", encoding="utf-8")
        path.chmod(0o600)
        yield path


@pytest.fixture
def listener() -> Iterator[tuple[int, list[bytes]]]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    server.settimeout(5)
    received: list[bytes] = []

    def accept() -> None:
        try:
            connection, _address = server.accept()
            received.append(connection.recv(100))
            connection.close()
        except OSError:
            pass

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield server.getsockname()[1], received
    server.close()


_PROBES = """
import json, os, signal, socket, sys, threading
def attempt(action):
    try:
        action()
        return "allowed"
    except Exception as error:
        return error.__class__.__name__
def connect():
    connection = socket.create_connection(("127.0.0.1", PORT), timeout=3)
    connection.sendall(b"leak")
    connection.close()
def thread():
    worker = threading.Thread(target=lambda: None)
    worker.start()
    worker.join()
def raise_own_signal():
    raised = []
    signal.signal(signal.SIGUSR1, lambda *_arguments: raised.append(True))
    signal.raise_signal(signal.SIGUSR1)
    if not raised:
        raise RuntimeError("signal not delivered")
def report(extra=None):
    result = {
        "read_other": attempt(lambda: open(SECRET, "rb").read()),
        "append_other": attempt(lambda: open(SECRET, "ab").close()),
        "truncate_other": attempt(lambda: os.truncate(SECRET, 0)),
        "chmod_other": attempt(lambda: os.chmod(SECRET, 0o600)),
        "utime_other": attempt(lambda: os.utime(SECRET)),
        "create": attempt(lambda: open(SECRET + ".new", "wb").close()),
        "connect": attempt(connect),
        "socketpair": attempt(socket.socketpair),
        "fork": attempt(os.fork),
        "exec": attempt(lambda: os.execv("/bin/true", ["true"])),
        "proc_of_parent": attempt(
            lambda: open(f"/proc/{os.getppid()}/environ", "rb").read()
        ),
        "signal_parent": attempt(lambda: os.kill(os.getppid(), 0)),
        "signal_self": attempt(raise_own_signal),
        "lazy_import": attempt(lambda: __import__("encodings.cp1252")),
        "thread": attempt(thread),
    }
    result.update(extra or {})
    os.write(2, json.dumps(result).encode() + b"\\n")
"""


def _run(body: str, secret: Path, port: int, **kwargs: object) -> tuple[int, dict]:
    program = (
        f"SECRET = {str(secret)!r}\nPORT = {port}\n" + _PROBES + textwrap.dedent(body)
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", program],
        capture_output=True,
        cwd="/",
        env={"PYTHONPATH": _SOURCE, "LC_ALL": "C.UTF-8"},
        timeout=30,
        check=False,
        **kwargs,  # type: ignore[call-overload]  # reason: pass_fds and stdin only
    )
    lines = completed.stderr.decode().strip().splitlines()
    return completed.returncode, json.loads(lines[-1]) if lines else {}


_CONFINED = {
    "read_other": "PermissionError",
    "append_other": "PermissionError",
    "truncate_other": "PermissionError",
    "chmod_other": "PermissionError",
    "utime_other": "PermissionError",
    "create": "PermissionError",
    "connect": "PermissionError",
    "socketpair": "PermissionError",
    "fork": "PermissionError",
    "exec": "PermissionError",
    "proc_of_parent": "PermissionError",
    "signal_parent": "PermissionError",
    "signal_self": "allowed",
    "lazy_import": "allowed",
    "thread": "allowed",
}


@linux_only
def test_a_confined_interpreter_reads_only_its_descriptor_and_code(
    secret: Path, listener: tuple[int, list[bytes]]
) -> None:
    port, received = listener
    with secret.open("rb") as handed:
        code, result = _run(
            f"""
            from mechanical_librarian.adapters.child_confinement import (
                confine_interpreter,
            )
            abi = confine_interpreter()
            report({{"abi": abi, "handed": os.pread({handed.fileno()}, 8, 0).decode()}})
            """,
            secret,
            port,
            pass_fds=(handed.fileno(),),
        )
    assert code == 0
    if result.pop("abi") == 0:
        pytest.skip("this kernel has no Landlock; the degraded test covers it")
    assert result == {**_CONFINED, "handed": "stand-in"}
    assert received == []
    assert secret.read_text(encoding="utf-8") == "stand-in credential"


@linux_only
def test_without_landlock_the_filter_and_limits_still_hold(
    secret: Path, listener: tuple[int, list[bytes]]
) -> None:
    """The stated degraded state: sockets, processes, exec, signals and every
    open that could write stay refused; reading by path is then down to file
    permissions."""
    port, received = listener
    code, result = _run(
        """
        from mechanical_librarian.adapters import child_confinement
        child_confinement.landlock_abi = lambda: 0
        report({"abi": child_confinement.confine_interpreter()})
        """,
        secret,
        port,
    )
    assert code == 0
    # Whether this test process's `/proc` is open to its child depends on
    # whether an earlier test here started a parser child (which clears the
    # dumpable flag); the protected-parent test below pins that case.
    result.pop("proc_of_parent")
    expected = {
        key: value for key, value in _CONFINED.items() if key != "proc_of_parent"
    }
    assert result == {
        **expected,
        "abi": 0,
        "read_other": "allowed",
    }
    assert received == []


_PARENT = """
import os, subprocess, sys
from mechanical_librarian.adapters import child_confinement
if sys.argv[1] == "protected":
    child_confinement.protect_spawning_process()
completed = subprocess.run(
    [sys.executable, "-I", "-B", "-c", sys.stdin.read()],
    capture_output=True,
    check=False,
)
os.write(2, completed.stderr)
"""
_READ_PARENT = """
import json, os
from mechanical_librarian.adapters import child_confinement
child_confinement.landlock_abi = lambda: 0
child_confinement.confine_interpreter()
result = {}
for name, flags in (
    ("mem", os.O_RDONLY),
    ("mem_write", os.O_RDWR),
    ("environ", os.O_RDONLY),
    ("fd", os.O_RDONLY),
):
    try:
        os.close(os.open(f"/proc/{os.getppid()}/{name.removesuffix('_write')}", flags))
        result[name] = "allowed"
    except OSError as error:
        result[name] = error.__class__.__name__
os.write(2, json.dumps(result).encode() + b"\\n")
"""


@linux_only
@pytest.mark.parametrize("parent", ("protected", "unprotected"))
def test_without_landlock_only_an_unprotected_parent_is_open_to_a_child(
    parent: str,
) -> None:
    """Without Landlock, file permissions alone guard `/proc`. The server is
    not dumpable before it starts a child, so a child running as the same
    user cannot read the server's memory, environment or descriptors; the
    filter refuses any open of another process's memory for writing."""
    if os.geteuid() == 0:
        pytest.skip("root opens any /proc entry; the container runs as 65532")
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _PARENT, parent],
        input=_READ_PARENT.encode(),
        capture_output=True,
        cwd="/",
        env={"PYTHONPATH": _SOURCE, "LC_ALL": "C.UTF-8"},
        timeout=30,
        check=False,
    )
    result = json.loads(completed.stderr.decode().strip().splitlines()[-1])
    assert result.pop("mem_write") == "PermissionError"
    if parent == "protected":
        assert result == {
            "mem": "PermissionError",
            "environ": "PermissionError",
            "fd": "PermissionError",
        }
    else:
        # The baseline: same-user `/proc` entries are open to the child. A
        # kernel with Yama's ptrace scope refuses the memory read anyway.
        result.pop("mem")
        assert result == {"environ": "allowed", "fd": "allowed"}


def test_every_parser_spawn_protects_the_spawning_process() -> None:
    """Each function that starts a child also clears its own dumpable flag."""
    root = Path(_SOURCE) / "mechanical_librarian"
    spawning: list[str] = []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in ast.walk(tree):
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            calls = {
                ast.unparse(node.func)
                for node in ast.walk(function)
                if isinstance(node, ast.Call)
            }
            if calls & {"subprocess.Popen", "subprocess.run", "os.fork"}:
                spawning.append(f"{path.name}:{function.name}")
                assert "protect_spawning_process" in calls, spawning[-1]
    assert len(spawning) == 6, spawning


# socket(AF_INET, SOCK_STREAM, 0) as i386 system call 359 via int 0x80.
_I386_SOCKET_CALL = """
import ctypes, mmap
machine_code = bytes.fromhex("53b867010000bb02000000b901000000ba00000000cd805bc3")
page = mmap.mmap(-1, 4096, prot=mmap.PROT_READ | mmap.PROT_WRITE | mmap.PROT_EXEC)
page.write(machine_code)
address = ctypes.addressof(ctypes.c_char.from_buffer(page))
ctypes.CFUNCTYPE(ctypes.c_int)(address)()
"""


def _i386_entry_available() -> bool:
    """A kernel without i386 emulation (or with it disabled at boot) faults
    the call before seccomp sees it, so the live check means nothing there."""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", _I386_SOCKET_CALL],
        capture_output=True,
        timeout=30,
        check=False,
    )
    return completed.returncode == 0


@linux_only
@pytest.mark.skipif(platform.machine() != "x86_64", reason="i386 entry is x86 only")
def test_the_32_bit_entry_point_kills_the_child(secret: Path) -> None:
    if not _i386_entry_available():
        pytest.skip("this kernel offers no i386 entry point")
    code, _result = _run(
        "from mechanical_librarian.adapters.child_confinement import"
        " confine_interpreter\n"
        "confine_interpreter()\n" + _I386_SOCKET_CALL + "report()\n",
        secret,
        0,
    )
    assert code == -signal.SIGSYS


@linux_only
def test_the_probe_reads_only_its_media_and_runs_only_its_binary(
    secret: Path, listener: tuple[int, list[bytes]]
) -> None:
    port, received = listener
    with tempfile.NamedTemporaryFile() as media:
        media.write(b"media bytes\n")
        media.flush()
        descriptor = media.fileno()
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
                'IFS= read -r line < "/dev/fd/$1" && printf "%s;" "$line";'
                ' if read -r other < "$2"; then printf "read;"; else printf "denied;"; fi;'
                ' if printf "" >> "$2"; then printf "wrote;"; else printf "denied;"; fi;'
                " exec /bin/true",
                "sh",
                str(descriptor),
                str(secret),
            ],
            pass_fds=(descriptor,),
            capture_output=True,
            cwd="/",
            env={"PYTHONPATH": _SOURCE, "LC_ALL": "C.UTF-8"},
            timeout=30,
            check=False,
        )
    if child_confinement.landlock_abi() == 0:
        pytest.skip("this kernel has no Landlock")
    assert completed.stdout.decode() == "media bytes;denied;denied;"
    # Executing anything but the probe binary is refused (the shell exits).
    assert completed.returncode != 0
    assert b"Permission denied" in completed.stderr
    assert received == []


@linux_only
def test_a_landlock_failure_after_a_good_version_query_is_raised() -> None:
    if child_confinement.landlock_abi() == 0:
        pytest.skip("this kernel has no Landlock")
    code, result = _run(
        """
        from mechanical_librarian.adapters import child_confinement
        read, write = os.pipe()
        try:
            child_confinement.confine_probe("/bin/sh", read)
            outcome = "confined"
        except child_confinement.ConfinementError:
            outcome = "raised"
        os.write(2, json.dumps({"outcome": outcome}).encode())
        """,
        Path("/nonexistent"),
        0,
    )
    assert code == 0
    assert result["outcome"] == "raised"


@linux_only
def test_a_probe_handed_anything_but_a_file_is_never_started() -> None:
    if child_confinement.landlock_abi() == 0:
        pytest.skip("this kernel has no Landlock")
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
                "/bin/sh",
                "-c",
                "echo started",
            ],
            pass_fds=(read,),
            capture_output=True,
            env={"PYTHONPATH": _SOURCE},
            timeout=30,
            check=False,
        )
    finally:
        os.close(read)
        os.close(write)
    assert (completed.returncode, completed.stdout) == (71, b"")


_CHILD_ENTRIES = {
    # Each child's first step after confinement, replaced by the probes.
    "epub_child": (
        "_read_context",
        "main([str(media), str(control), str(os.getppid())])",
    ),
    "audio_child": ("_read_context", "main([str(control), str(os.getppid())])"),
    "cover_child": ("_decode", "main()"),
}


@linux_only
@pytest.mark.parametrize("child", tuple(_CHILD_ENTRIES))
def test_each_parser_child_is_confined_before_it_reads_untrusted_bytes(
    child: str, secret: Path, listener: tuple[int, list[bytes]]
) -> None:
    port, received = listener
    replaced, call = _CHILD_ENTRIES[child]
    control_read, control_write = os.pipe()
    try:
        with secret.open("rb") as media:
            _code, result = _run(
                f"""
                from mechanical_librarian.bootstrap import {child} as child
                media, control = {media.fileno()}, {control_read}
                def probe(*_arguments):
                    report()
                    raise ValueError("probed")
                child.{replaced} = probe
                child.{call}
                """,
                secret,
                port,
                pass_fds=(media.fileno(), control_read),
                input=b"\x89PNG",
            )
    finally:
        os.close(control_read)
        os.close(control_write)
    if child_confinement.landlock_abi() == 0:
        pytest.skip("this kernel has no Landlock")
    # The child's own process cap already applies here, so a thread may be
    # refused by it rather than by the filter.
    result.pop("thread")
    expected = {key: value for key, value in _CONFINED.items() if key != "thread"}
    if child == "cover_child":
        # Its Python-level socket stub answers first, with a plain OSError.
        expected["connect"] = "OSError"
    assert result == expected
    assert received == []
