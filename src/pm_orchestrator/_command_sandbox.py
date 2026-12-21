"""Minimal Linux command launcher. Run isolated (-I -S) before importing any project code."""

import ctypes
import errno
import json
import os
from pathlib import Path
import sys


class PathRule(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("access", ctypes.c_uint64), ("parent", ctypes.c_int)]


def _check(result):
    if result < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return result


def restrict(read_paths, work, scratch):
    # Landlock syscalls have the same numbers on Linux arm64 and x86_64.
    if os.uname().machine not in {"x86_64", "aarch64", "riscv64"}:
        raise RuntimeError("unsupported architecture")
    libc = ctypes.CDLL(None, use_errno=True)
    seccomp = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    create, add_rule, restrict_self = 444, 445, 446
    abi = _check(libc.syscall(create, 0, 0, 1))
    if abi < 3:
        raise RuntimeError("Landlock ABI 3 or later required")
    # Never grant creation of devices. The first fifteen bits cover through TRUNCATE.
    handled = ctypes.c_uint64((1 << 15) - 1)
    read = (1 << 0) | (1 << 2) | (1 << 3)
    write = handled.value & ~((1 << 6) | (1 << 11))
    rules = _check(libc.syscall(create, ctypes.byref(handled), ctypes.sizeof(handled), 0))
    try:
        def allow(path, access):
            if not path.exists():
                return
            if not path.is_dir():
                access &= (1 << 0) | (1 << 1) | (1 << 2) | (1 << 14)
            fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            try:
                rule = PathRule(access, fd)
                _check(libc.syscall(add_rule, rules, 1, ctypes.byref(rule), 0))
            finally:
                os.close(fd)

        for path in read_paths:
            allow(Path(path), read)
        allow(Path('/dev/null'), (1 << 1) | (1 << 2))
        allow(Path(work), write)
        allow(Path(scratch), write)
        _check(libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        _check(libc.syscall(restrict_self, rules, 0))
    finally:
        os.close(rules)

    # Path rules do not cover sockets, process-group escape or metadata changes.
    seccomp.seccomp_init.restype = ctypes.c_void_p
    ctx = ctypes.c_void_p(seccomp.seccomp_init(0x7FFF0000))  # SCMP_ACT_ALLOW
    if not ctx:
        raise RuntimeError("seccomp initialization failed")
    try:
        denied = ("socket", "connect", "bind", "listen", "accept", "accept4", "ptrace", "process_vm_readv",
                  "process_vm_writev", "pidfd_getfd", "pidfd_send_signal", "kill", "tkill", "tgkill", "setsid",
                  "setpgid", "unshare", "setns", "mount", "io_uring_setup", "chmod", "fchmodat", "fchmodat2",
                  "fchmod", "chown", "lchown", "fchown", "fchownat", "utime", "utimes", "utimensat", "futimesat",
                  "setxattr", "lsetxattr", "fsetxattr", "removexattr", "lremovexattr", "fremovexattr", "link", "linkat",
                  "open_by_handle_at", "bpf", "keyctl", "request_key", "add_key", "perf_event_open", "userfaultfd",
                  "shmget", "msgget", "semget", "mq_open", "mq_unlink", "mount_setattr", "move_mount", "pivot_root")
        for name in denied:
            number = seccomp.seccomp_syscall_resolve_name(name.encode())
            if number >= 0 and seccomp.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, number, 0):
                raise RuntimeError("seccomp rule unavailable")
        if seccomp.seccomp_load(ctx):
            raise RuntimeError("seccomp unavailable")
    finally:
        seccomp.seccomp_release(ctx)


if __name__ == "__main__":
    try:
        restrict(json.loads(sys.argv[1]), os.getcwd(), os.environ["TMPDIR"])
        os.execv(sys.argv[2], sys.argv[2:])
    except Exception as exc:
        print(f"PM sandbox: {exc}", file=sys.stderr)
        sys.exit(126)
