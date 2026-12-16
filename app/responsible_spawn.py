"""Run a program as its own macOS privacy (TCC) responsible process.

macOS decides whether a process may read protected data (Full Disk Access and
the like) by its *responsible* process, which a child normally inherits from
whoever started it. A channel skill's Reader is granted access as its own app,
so the service must not lend it the service's identity: started from the
launchd job, the Reader would be judged as the service's Python and refused,
while started from a terminal it would quietly borrow the terminal's grant.

``run`` has the ``subprocess.run`` shape the Reader uses (``capture_output``,
``text``, ``timeout``) and spawns with ``responsibility_spawnattrs_setdisclaim``,
the attribute Terminal and other launchers use, so the Reader answers for
itself. On other platforms there is no such concept and it is plain
``subprocess.run``.
"""

from __future__ import annotations

import ctypes
import errno
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Sequence

_POSIX_SPAWN_CLOEXEC_DEFAULT = 0x4000


def run(argv: Sequence[str], *, capture_output: bool = True, text: bool = True,
        timeout: float | None = None) -> subprocess.CompletedProcess:
    if sys.platform != "darwin":
        return subprocess.run(list(argv), capture_output=capture_output, text=text, timeout=timeout)
    if not capture_output or not text:
        raise ValueError("only captured text output is supported")
    argv = [os.fspath(item) for item in argv]
    pid, out_fd, err_fd = _spawn_disclaimed(argv)
    try:
        stdout, stderr = _drain(pid, out_fd, err_fd, argv, timeout)
    finally:
        os.close(out_fd)
        os.close(err_fd)
    _, status = os.waitpid(pid, 0)
    return subprocess.CompletedProcess(
        argv, os.waitstatus_to_exitcode(status),
        stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace"),
    )


def _spawn_disclaimed(argv: list[str]) -> tuple[int, int, int]:
    libc = ctypes.CDLL(None, use_errno=True)
    attr = ctypes.c_void_p()
    actions = ctypes.c_void_p()
    out_r, out_w = os.pipe()
    err_r, err_w = os.pipe()
    libc.posix_spawnattr_init(ctypes.byref(attr))
    libc.posix_spawn_file_actions_init(ctypes.byref(actions))
    try:
        _check(libc.posix_spawnattr_setflags(ctypes.byref(attr), ctypes.c_short(_POSIX_SPAWN_CLOEXEC_DEFAULT)))
        _check(libc.responsibility_spawnattrs_setdisclaim(ctypes.byref(attr), ctypes.c_int(1)))
        _check(libc.posix_spawn_file_actions_addopen(
            ctypes.byref(actions), 0, b"/dev/null", os.O_RDONLY, 0))
        _check(libc.posix_spawn_file_actions_adddup2(ctypes.byref(actions), out_w, 1))
        _check(libc.posix_spawn_file_actions_adddup2(ctypes.byref(actions), err_w, 2))
        c_argv = (ctypes.c_char_p * (len(argv) + 1))(*[os.fsencode(item) for item in argv], None)
        env = [os.fsencode(f"{key}={value}") for key, value in os.environ.items()]
        c_env = (ctypes.c_char_p * (len(env) + 1))(*env, None)
        pid = ctypes.c_int()
        rc = libc.posix_spawn(ctypes.byref(pid), os.fsencode(argv[0]), ctypes.byref(actions),
                              ctypes.byref(attr), c_argv, c_env)
    except BaseException:
        os.close(out_r)
        os.close(err_r)
        raise
    finally:
        os.close(out_w)
        os.close(err_w)
        libc.posix_spawn_file_actions_destroy(ctypes.byref(actions))
        libc.posix_spawnattr_destroy(ctypes.byref(attr))
    if rc != 0:
        os.close(out_r)
        os.close(err_r)
        if rc == errno.ENOENT:
            raise FileNotFoundError(rc, os.strerror(rc), argv[0])
        raise OSError(rc, os.strerror(rc), argv[0])
    return pid.value, out_r, err_r


def _check(rc: int) -> None:
    if rc != 0:
        raise OSError(rc, os.strerror(rc))


def _drain(pid: int, out_fd: int, err_fd: int, argv: list[str],
           timeout: float | None) -> tuple[bytes, bytes]:
    chunks = {out_fd: bytearray(), err_fd: bytearray()}
    deadline = None if timeout is None else time.monotonic() + timeout
    with selectors.DefaultSelector() as selector:
        for fd in chunks:
            selector.register(fd, selectors.EVENT_READ)
        while selector.get_map():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                raise subprocess.TimeoutExpired(argv, timeout, bytes(chunks[out_fd]), bytes(chunks[err_fd]))
            for key, _ in selector.select(remaining):
                data = os.read(key.fd, 65536)
                if data:
                    chunks[key.fd] += data
                else:
                    selector.unregister(key.fd)
    return bytes(chunks[out_fd]), bytes(chunks[err_fd])
