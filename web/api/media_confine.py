"""Unprivileged Linux confinement for processes that parse untrusted media.

Applied by a process to itself, so it needs no extra container privileges:

- rlimits: address space, CPU time, file size, open files, no core dumps.
- Landlock: only the listed paths can be opened. This also covers
  ``/proc/<pid>/environ`` of the API process, which runs as the same user.
- seccomp: no sockets (so no network), no new processes, no ptrace, no
  signals to other processes, and no leaving the process group (so killing the
  group reaches every child).

Standard library only: this is loaded in children that have a minimal setup.
"""

from __future__ import annotations

import ctypes
import os
import platform
import resource
import struct
import sys

_PR_SET_DUMPABLE = 4
_PR_SET_SECCOMP = 22
_PR_SET_NO_NEW_PRIVS = 38
_SECCOMP_MODE_FILTER = 2

_libc = ctypes.CDLL(None, use_errno=True) if sys.platform.startswith("linux") else None


def _check(result: int) -> int:
    if result < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return result


def _syscall(number: int, *args) -> int:
    converted = [ctypes.c_long(a) if isinstance(a, int) else a for a in args]
    return _check(_libc.syscall(ctypes.c_long(number), *converted))


def set_limits(memory_bytes: int, cpu_seconds: int, file_bytes: int, open_files: int) -> None:
    for which, value in (
        (resource.RLIMIT_AS, memory_bytes),
        (resource.RLIMIT_CPU, cpu_seconds),
        (resource.RLIMIT_FSIZE, file_bytes),
        (resource.RLIMIT_NOFILE, open_files),
        (resource.RLIMIT_CORE, 0),
    ):
        hard = resource.getrlimit(which)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(which, (value, value))


def set_undumpable() -> None:
    """Make this process's /proc entries unreadable by other processes of the same user."""
    _check(_libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0))


# --- Landlock ---

_LANDLOCK_CREATE_RULESET, _LANDLOCK_ADD_RULE, _LANDLOCK_RESTRICT_SELF = 444, 445, 446

_FS_EXECUTE = 1 << 0
_FS_WRITE_FILE = 1 << 1
_FS_READ_FILE = 1 << 2
_FS_READ_DIR = 1 << 3
_FS_MAKE_CHAR = 1 << 6
_FS_MAKE_SOCK = 1 << 9
_FS_MAKE_FIFO = 1 << 10
_FS_MAKE_BLOCK = 1 << 11
_FS_MAKE_SYM = 1 << 12
_FS_TRUNCATE = 1 << 14
_FS_IOCTL_DEV = 1 << 15
_FS_SPECIAL = _FS_MAKE_CHAR | _FS_MAKE_SOCK | _FS_MAKE_FIFO | _FS_MAKE_BLOCK
_FILE_RIGHTS = _FS_EXECUTE | _FS_WRITE_FILE | _FS_READ_FILE | _FS_TRUNCATE | _FS_IOCTL_DEV


def landlock_abi() -> int:
    """Landlock version offered by the kernel, or 0 when unavailable."""
    if _libc is None:
        return 0
    try:
        return _syscall(_LANDLOCK_CREATE_RULESET, ctypes.c_void_p(None), 0, 1)
    except OSError:
        return 0


def restrict_filesystem(read: list[str], write: list[str], execute: list[str], links: list[str] | None = None) -> bool:
    """Limit this process to the given paths. Returns False if the kernel cannot.

    ``read`` entries may be files or directories, ``write`` entries are
    directories the process may create and modify files in, and ``execute``
    entries may also be executed. Symlinks may only be created below ``links``:
    the unconfined API follows links it finds next to user media.
    """
    abi = landlock_abi()
    if abi < 1:
        return False
    handled = (1 << 13) - 1  # ABI 1
    if abi >= 2:
        handled |= 1 << 13
    if abi >= 3:
        handled |= _FS_TRUNCATE
    if abi >= 5:
        handled |= _FS_IOCTL_DEV
    attr = [handled]
    if abi >= 4:
        attr.append(0)  # network is blocked by seccomp
    if abi >= 6:
        attr.append(0b11)  # no signals or abstract sockets outside this domain
    ruleset_attr = ctypes.create_string_buffer(struct.pack(f"{len(attr)}Q", *attr))
    ruleset = _syscall(_LANDLOCK_CREATE_RULESET, ruleset_attr, 8 * len(attr), 0)
    try:
        for paths, rights in (
            (read, _FS_READ_FILE | _FS_READ_DIR),
            (execute, _FS_READ_FILE | _FS_READ_DIR | _FS_EXECUTE),
            (write, handled & ~(_FS_EXECUTE | _FS_SPECIAL | _FS_MAKE_SYM)),
            (links or [], handled & ~(_FS_EXECUTE | _FS_SPECIAL)),
        ):
            for path in paths:
                try:
                    fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
                except FileNotFoundError:
                    continue
                try:
                    allowed = rights & handled
                    if not os.path.isdir(path):
                        allowed &= _FILE_RIGHTS
                    rule = ctypes.create_string_buffer(struct.pack("=Qi", allowed, fd), 12)
                    _syscall(_LANDLOCK_ADD_RULE, ruleset, 1, rule, 0)
                finally:
                    os.close(fd)
        _check(_libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
        _syscall(_LANDLOCK_RESTRICT_SELF, ruleset, 0)
    finally:
        os.close(ruleset)
    return True


# --- seccomp ---

_DENIED_COMMON = {"pidfd_send_signal": 424, "io_uring_setup": 425, "pidfd_open": 434, "pidfd_getfd": 438}

_ARCHES = {
    "x86_64": {
        "audit": 0xC000003E,
        "clone": 56,
        "clone3": 435,
        "exec": (59, 322),
        "prlimit64": 302,
        "own_pid_only": (62, 234),  # kill, tgkill
        "denied": {
            "socket": 41,
            "connect": 42,
            "socketpair": 53,
            "fork": 57,
            "vfork": 58,
            "ptrace": 101,
            "setpgid": 109,
            "setsid": 112,
            "rt_sigqueueinfo": 129,
            "mount": 165,
            "umount2": 166,
            "tkill": 200,
            "add_key": 248,
            "request_key": 249,
            "keyctl": 250,
            "unshare": 272,
            "rt_tgsigqueueinfo": 297,
            "perf_event_open": 298,
            "setns": 308,
            "process_vm_readv": 310,
            "process_vm_writev": 311,
            "bpf": 321,
            "userfaultfd": 323,
        },
    },
    "aarch64": {
        "audit": 0xC00000B7,
        "clone": 220,
        "clone3": 435,
        "exec": (221, 281),
        "prlimit64": 261,
        "own_pid_only": (129, 131),
        "denied": {
            "umount2": 39,
            "mount": 40,
            "unshare": 97,
            "ptrace": 117,
            "setpgid": 154,
            "setsid": 157,
            "tkill": 130,
            "rt_sigqueueinfo": 138,
            "socket": 198,
            "socketpair": 199,
            "connect": 203,
            "add_key": 217,
            "request_key": 218,
            "keyctl": 219,
            "rt_tgsigqueueinfo": 240,
            "perf_event_open": 241,
            "setns": 268,
            "process_vm_readv": 270,
            "process_vm_writev": 271,
            "bpf": 280,
            "userfaultfd": 282,
        },
    },
}

_LD_ABS, _JEQ, _JGE, _JSET, _AND, _RET = 0x20, 0x15, 0x35, 0x45, 0x54, 0x06
_ALLOW, _KILL, _ERRNO = 0x7FFF0000, 0x80000000, 0x00050000
_EPERM, _ENOSYS = 1, 38
_CLONE_THREAD = 0x00010000
_CLONE_NEW_NAMESPACES = 0x7E020000
_AF_UNIX = 1
_SOCK_STREAM, _SOCK_SEQPACKET = 1, 5
_NR, _ARCH, _ARG0, _ARG1 = 0, 4, 16, 24


def block_syscalls(*, allow_exec: bool, allow_processes: bool = False, allow_unix_sockets: bool = False) -> None:
    """Deny sockets, new processes and cross-process access. Raises if impossible.

    ``allow_processes`` permits child processes (not new namespaces) and
    socket pairs, for a worker that has to run ffmpeg. ``allow_unix_sockets``
    permits creating ``AF_UNIX`` stream and seqpacket sockets (for CUDA), never
    connecting them; every other family and socket type stays denied.
    """
    arch = _ARCHES.get(platform.machine())
    if arch is None or _libc is None:
        raise OSError(f"No syscall filter for this platform ({platform.machine()})")
    pid = os.getpid()
    deny = (_RET, 0, 0, _ERRNO | _EPERM)
    allow = (_RET, 0, 0, _ALLOW)
    program = [
        (_LD_ABS, 0, 0, _ARCH),
        (_JEQ, 1, 0, arch["audit"]),
        (_RET, 0, 0, _KILL),
        (_LD_ABS, 0, 0, _NR),
    ]
    if platform.machine() == "x86_64":
        program += [(_JGE, 0, 1, 0x40000000), deny]  # x32 aliases
    skipped = set()
    if allow_processes:
        skipped = {"fork", "vfork", "socketpair"}
    if allow_unix_sockets:
        skipped.add("socket")
    denied = [n for name, n in arch["denied"].items() if name not in skipped] + list(_DENIED_COMMON.values())
    if not allow_exec:
        denied += arch["exec"]
    for number in denied:
        program += [(_JEQ, 0, 1, number), deny]
    # clone3 hides its flags in memory; ENOSYS makes libc fall back to clone.
    program += [(_JEQ, 0, 1, arch["clone3"]), (_RET, 0, 0, _ERRNO | _ENOSYS)]
    if allow_unix_sockets:
        # Mask off SOCK_CLOEXEC/SOCK_NONBLOCK and allow only stream/seqpacket:
        # Linux turns AF_UNIX + SOCK_RAW into a datagram socket.
        checked = ("socket", "socketpair") if allow_processes else ("socket",)
        for name in checked:
            number = arch["denied"][name]
            program += [
                (_JEQ, 0, 8, number),
                (_LD_ABS, 0, 0, _ARG0),
                (_JEQ, 0, 5, _AF_UNIX),
                (_LD_ABS, 0, 0, _ARG1),
                (_AND, 0, 0, 0xF),
                (_JEQ, 1, 0, _SOCK_STREAM),
                (_JEQ, 0, 1, _SOCK_SEQPACKET),
                allow,
                deny,
            ]
    if allow_processes:
        # Anything but a new namespace.
        program += [
            (_JEQ, 0, 4, arch["clone"]),
            (_LD_ABS, 0, 0, _ARG0),
            (_JSET, 0, 1, _CLONE_NEW_NAMESPACES),
            deny,
            allow,
        ]
    else:
        # clone: threads only.
        program += [(_JEQ, 0, 4, arch["clone"]), (_LD_ABS, 0, 0, _ARG0), (_JSET, 0, 1, _CLONE_THREAD), allow, deny]
    # With child processes, Landlock ABI 6 already confines signals to this
    # process tree, and the worker must be able to stop its own ffmpeg.
    if not (allow_processes and landlock_abi() >= 6):
        for number in arch["own_pid_only"]:
            program += [(_JEQ, 0, 4, number), (_LD_ABS, 0, 0, _ARG0), (_JEQ, 0, 1, pid), allow, deny]
    program += [
        (_JEQ, 0, 5, arch["prlimit64"]),
        (_LD_ABS, 0, 0, _ARG0),
        (_JEQ, 1, 0, 0),
        (_JEQ, 0, 1, pid),
        allow,
        deny,
    ]
    program.append(allow)

    code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *ins) for ins in program))

    class SockFprog(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("filter", ctypes.c_void_p)]

    fprog = SockFprog(len(program), ctypes.cast(code, ctypes.c_void_p))
    _check(_libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
    _check(_libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(fprog), 0, 0))


def runtime_paths() -> list[str]:
    """Paths an interpreter or system binary needs to read. Never includes /proc/<pid>."""
    return [
        "/usr",
        "/lib",
        "/lib64",
        "/bin",
        "/etc/ld.so.cache",
        "/etc/localtime",
        "/etc/alternatives",
        "/dev/urandom",
        "/dev/zero",
        "/proc/cpuinfo",
        "/proc/meminfo",
        "/proc/stat",
        "/proc/sys/vm/overcommit_memory",
        "/sys/devices/system/cpu",
    ]
