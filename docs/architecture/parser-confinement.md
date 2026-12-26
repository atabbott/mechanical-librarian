# Parser confinement

Four helpers parse untrusted bytes, each a short-lived process over passed
descriptors: the EPUB child, `ffprobe` (through `bootstrap/probe_shim.py`),
the audio child that reads `ffprobe`'s output and the sidecars, and the cover
image decoder. None runs in the server process. This page says what confines
them; what each parses, and the bounds on it, is in
[security](security.md#parsers-and-hostile-input).

Before reading any untrusted byte, each helper confines itself with
`adapters/child_confinement.py`, on top of its resource limits, minimal
environment and own session. The EPUB child's address space is capped at
384 MiB: room for one snapshot of the largest archive the settings allow
(256 MiB) and for the interpreter and the parse beside it.

## Files (Landlock)

- A helper can read the descriptors it was handed and read-only program code:
  the interpreter's import directories and the system library directories for
  the Python children; the one `ffprobe` binary, its dynamic loader and the
  library directories for the probe.
- The probe's media is allowed by a rule on the passed descriptor itself, so
  `/dev/fd/N` reopens that file and no other. The probe can execute nothing
  but its binary and loader. The shim refuses a binary that is not a 64-bit
  ELF and, with Landlock, a descriptor Landlock cannot name.
- A helper can create, write, rename or remove nothing by path, so `/data`,
  the media mounts and other processes' `/proc` entries are out of reach.
  Writes to the output pipes it was handed are unaffected.
- Where the kernel supports them, TCP bind and connect, abstract Unix sockets
  and signals to processes outside the helper are refused too (the filter
  refuses those signals on every kernel).
- A Landlock domain also stops the helper tracing, or reading the memory or
  descriptors of, the server.

## System calls (seccomp)

- The filter first checks the architecture: a call through another
  architecture's entry point (the 32-bit `int 0x80` path) or with the x32 bit
  kills the helper.
- It refuses `socket`, `socketpair`, io_uring, `ptrace`, `process_vm_readv`,
  `process_vm_writev`, `pidfd_open`, `pidfd_getfd`, `unshare`, `setns`, `bpf`,
  `perf_event_open`, `userfaultfd` and the kernel keyring calls.
- It refuses the changes Landlock does not cover, by path or descriptor:
  `truncate` and `ftruncate` (Landlock handles truncation only from ABI 3), and
  every permission, owner, timestamp and extended-attribute change (the
  `chmod`, `chown`, `utime` and `setxattr`/`removexattr` families).
- It refuses any new process: `fork`, `vfork` and `clone` without
  `CLONE_THREAD`. Threads still work; `clone3` answers "not implemented" so
  the C library falls back to `clone`.
- It refuses every open that could write, create or truncate (`open` and
  `openat` with write access, `O_CREAT` or `O_TRUNC`, and `creat`), so a
  helper writes nothing by path even without Landlock, including another
  process's `/proc` memory. `openat2` answers "not implemented", so the C
  library uses `openat`.
- It refuses signals to any other process: `kill`, `tkill`,
  `rt_sigqueueinfo`, `rt_tgsigqueueinfo` and `pidfd_send_signal`. `tgkill`
  is allowed only to the helper itself, which is how the C library raises a
  signal.
- The Python children may not `execve` at all. The probe shim's filter allows
  the one exec into `ffprobe`, and Landlock limits what can be executed.

## The spawning process

Before it starts a helper, the server (or any process that starts one) clears
its own dumpable flag with `protect_spawning_process`. Its `/proc` entries then
belong to root, so a helper running as the same user cannot open its memory,
environment or descriptors, with or without Landlock. Each helper clears its
own flag as it confines itself (the probe's exec into `ffprobe` sets it
again).

## Order

`no_new_privs`, then Landlock, then the filter, synchronised to every thread.
A Python child confines itself before it starts any thread, because Landlock
binds the calling thread and the threads it starts later, never one already
running. The shim confines itself last, just before it executes `ffprobe`;
both layers survive the exec.

## Hosts without Landlock

This behaviour is decided in
[ADR-0100](decisions/0100-confine-parser-helpers.md).

Landlock needs Linux 5.13 or newer with it enabled, and a container profile
that admits its three calls; the supported Compose profile and Docker Engine
25's default profile both do. Where it is missing, the helpers still run with
the system-call filter and their limits. Sockets, new processes, signals to
other processes, writing opens, truncation and metadata changes stay refused,
and so does exec for the Python children; the probe can then execute other
programs, which still run under the filter and limits. Reading files is then
guarded only by ordinary permissions: a compromised helper could read what the
container user can, including the environment and descriptors of another
same-user process that is still dumpable (the container's init, a health
check, a helper not yet confined) and, where the kernel has no Yama ptrace
scope, its memory; the server's own `/proc` entries stay closed to it. It
writes no file content, but it can still rename, link or remove what the
container user can, and create empty files, directories and links. Nothing in
the product reports this state.

Any Landlock failure after the kernel reports support stops the helper rather
than leaving it half confined. The filter itself is required: on an
unsupported architecture (anything but amd64 and arm64) or where seccomp is
refused, the helper exits before parsing. Other platforms are development-only
and run the helpers unconfined.
