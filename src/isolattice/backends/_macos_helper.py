"""Trusted launcher and supervisor for the native macOS Seatbelt backend.

Run as ``python -I -S _macos_helper.py CONFIG_FD STATUS_FD LIFELINE_FD`` by the
backend only. It uses the standard library alone because it runs before any
sandbox exists.

The launcher forks one child. Once the launcher has written the child's identity
(PID and start time) to STATUS_FD, the child changes to the working directory,
applies the Seatbelt profile with ``sandbox_init`` and execs the workload. The
profile denies ``process-fork``, so the child is the only process of the
execution. Setup errors are written to STATUS_FD, which is close-on-exec, so EOF
after the identity line tells the backend that exec succeeded.

The launcher then supervises the child with kqueue. It forwards SIGTERM, turns
SIGUSR1 into SIGKILL, and kills the child when LIFELINE_FD reaches EOF, which
happens when the calling process exits for any reason. It reaps the child and
exits with the same status, re-raising a terminating signal on itself.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import select
import signal
import socket
import sys
from typing import Any

if sys.platform == "darwin":
    _SETUP_FAILURE = 70
    _PROC_PIDTBSDINFO = 3
    _CONTROL_SIGNALS = (signal.SIGTERM, signal.SIGUSR1)
    _IGNORED_SIGNALS = (signal.SIGINT, signal.SIGHUP, signal.SIGQUIT, signal.SIGPIPE)
    _DENIED = (errno.EPERM, errno.EACCES)

    class _SetupError(Exception):
        pass

    class _BsdInfo(ctypes.Structure):
        _fields_ = (
            ("flags", ctypes.c_uint32),
            ("status", ctypes.c_uint32),
            ("xstatus", ctypes.c_uint32),
            ("pid", ctypes.c_uint32),
            ("ppid", ctypes.c_uint32),
            ("ids", ctypes.c_uint32 * 6),
            ("reserved", ctypes.c_uint32),
            ("comm", ctypes.c_char * 16),
            ("name", ctypes.c_char * 32),
            ("nfiles", ctypes.c_uint32),
            ("pgid", ctypes.c_uint32),
            ("pjobc", ctypes.c_uint32),
            ("tdev", ctypes.c_uint32),
            ("tpgid", ctypes.c_uint32),
            ("nice", ctypes.c_int32),
            ("start_seconds", ctypes.c_uint64),
            ("start_microseconds", ctypes.c_uint64),
        )

    _libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    _libc.sandbox_init.argtypes = (
        ctypes.c_char_p,
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_char_p),
    )
    _libc.sandbox_init.restype = ctypes.c_int
    _libc.sandbox_free_error.argtypes = (ctypes.c_char_p,)
    _libc.sandbox_free_error.restype = None
    _libc.proc_pidinfo.argtypes = (
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint64,
        ctypes.c_void_p,
        ctypes.c_int,
    )
    _libc.proc_pidinfo.restype = ctypes.c_int

    def _start_time(pid: int) -> str:
        info = _BsdInfo()
        size = _libc.proc_pidinfo(
            pid, _PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info)
        )
        if size != ctypes.sizeof(info) or info.pid != pid:
            raise _SetupError(f"proc_pidinfo failed: errno {ctypes.get_errno()}")
        return f"{info.start_seconds}.{info.start_microseconds:06d}"

    def _apply_profile(profile: str) -> None:
        failure = ctypes.c_char_p()
        if _libc.sandbox_init(profile.encode(), 0, ctypes.byref(failure)) != 0:
            detail = (failure.value or b"unknown error").decode("utf-8", "replace")
            _libc.sandbox_free_error(failure)
            raise _SetupError(f"sandbox_init rejected the profile: {detail}")

    def _expect_denied(name: str, operation: Any) -> str | None:
        try:
            operation()
        except OSError as error:
            if error.errno in _DENIED:
                return None
            return f"{name} failed with errno {error.errno} instead of a sandbox denial"
        return f"{name} was not denied"

    def _fork_once() -> None:
        pid = os.fork()
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)

    def _spawn_once() -> None:
        pid = os.posix_spawn("/usr/bin/true", ["true"], {})
        os.waitpid(pid, 0)

    def _connect_loopback() -> None:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as connection:
            connection.connect(("127.0.0.1", 9))

    def _write(path: str) -> None:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)

    def _probe(config: dict[str, Any]) -> None:
        checks = (
            ("fork", _fork_once),
            ("posix_spawn", _spawn_once),
            ("loopback connect", _connect_loopback),
            ("write outside the sandbox", lambda: _write(str(config["outside"]))),
            (
                "read of a denied file",
                lambda: os.close(os.open(str(config["secret"]), os.O_RDONLY)),
            ),
            (
                "hard link of a denied file",
                lambda: os.link(str(config["secret"]), str(config["link"])),
            ),
            ("signal to the launcher", lambda: os.kill(os.getppid(), 0)),
        )
        failures = [message for name, check in checks if (message := _expect_denied(name, check))]
        try:
            _write(str(config["inside"]))
        except OSError as error:
            failures.append(f"write inside the sandbox failed with errno {error.errno}")
        if failures:
            raise _SetupError("; ".join(failures))

    def _child(config: dict[str, Any], status: int, go: int) -> None:
        try:
            if os.read(go, 1) != b"1":
                raise _SetupError("the launcher did not release the workload")
            os.close(go)
            for number in (*_CONTROL_SIGNALS, *_IGNORED_SIGNALS):
                signal.signal(number, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_SETMASK, ())
            os.chdir(str(config["cwd"]))
            argv = [str(item) for item in config["argv"]]
            environment = {str(key): str(value) for key, value in config["environment"].items()}
            _apply_profile(str(config["profile"]))
            if config["probe"]:
                _probe(config)
                os._exit(0)
            os.execve(str(config["executable"]), argv, environment)
        except (_SetupError, OSError, ValueError, KeyError, TypeError) as error:
            _fail(status, f"sandbox setup failed: {error}")
        except BaseException as error:
            _fail(status, f"sandbox setup failed: {type(error).__name__}")
        os._exit(_SETUP_FAILURE)

    def _fail(status: int, message: str) -> None:
        try:
            os.write(status, message.encode("utf-8", "replace")[:4000])
        finally:
            os._exit(_SETUP_FAILURE)

    def _supervise(child: int, lifeline: int, queue: select.kqueue) -> int:
        try:
            queue.control(
                [
                    select.kevent(
                        child,
                        select.KQ_FILTER_PROC,
                        select.KQ_EV_ADD,
                        select.KQ_NOTE_EXIT,
                    ),
                    select.kevent(lifeline, select.KQ_FILTER_READ, select.KQ_EV_ADD),
                ],
                0,
            )
        except OSError as error:
            if error.errno != errno.ESRCH:
                raise
        else:
            watching = True
            while watching:
                for event in queue.control(None, 4):
                    if event.filter == select.KQ_FILTER_PROC:
                        watching = False
                    elif event.filter == select.KQ_FILTER_SIGNAL:
                        forced = event.ident == signal.SIGUSR1
                        os.kill(child, signal.SIGKILL if forced else signal.SIGTERM)
                    elif event.filter == select.KQ_FILTER_READ and not os.read(lifeline, 64):
                        os.kill(child, signal.SIGKILL)
                        queue.control(
                            [select.kevent(lifeline, select.KQ_FILTER_READ, select.KQ_EV_DELETE)],
                            0,
                        )
        while True:
            try:
                _, wait_status = os.waitpid(child, 0)
                return os.waitstatus_to_exitcode(wait_status)
            except InterruptedError:
                continue

    def _exit_like(code: int) -> None:
        if code < 0:
            number = -code
            if number not in (signal.SIGKILL, signal.SIGSTOP):
                signal.signal(number, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, (number,))
            os.kill(os.getpid(), number)
            os._exit(128 + number)
        os._exit(code)

    def main() -> None:
        config_fd, status, lifeline = (int(item) for item in sys.argv[1:4])
        for descriptor in (status, lifeline):
            os.set_inheritable(descriptor, False)
        try:
            with os.fdopen(config_fd, "rb", closefd=True) as handle:
                config = json.loads(handle.read(1024 * 1024))
            if os.getppid() != int(config["parent"]):
                raise _SetupError("the calling process exited before the launcher started")
            for number in (*_CONTROL_SIGNALS, *_IGNORED_SIGNALS):
                signal.signal(number, signal.SIG_IGN)
            queue = select.kqueue()
            queue.control(
                [
                    select.kevent(number, select.KQ_FILTER_SIGNAL, select.KQ_EV_ADD)
                    for number in _CONTROL_SIGNALS
                ],
                0,
            )
            go_read, go_write = os.pipe()
            child = os.fork()
        except (_SetupError, OSError, ValueError, KeyError) as error:
            _fail(status, f"launcher setup failed: {error}")
            return
        if child == 0:
            os.close(go_write)
            _child(config, status, go_read)
        os.close(go_read)
        code: int | None = None
        try:
            try:
                os.write(status, f"I {child} {_start_time(child)}\n".encode())
                os.write(go_write, b"1")
            except (_SetupError, OSError) as error:
                os.write(status, f"launcher setup failed: {error}".encode()[:4000])
                raise
            finally:
                os.close(go_write)
                os.close(status)
            null = os.open("/dev/null", os.O_RDWR)
            for descriptor in (0, 1, 2):
                os.dup2(null, descriptor)
            os.close(null)
            code = _supervise(child, lifeline, queue)
        finally:
            if code is None:
                try:
                    os.kill(child, signal.SIGKILL)
                    os.waitpid(child, 0)
                except (ChildProcessError, ProcessLookupError):
                    pass
        _exit_like(code)

    if __name__ == "__main__":
        main()
else:
    raise ImportError("the macOS launcher runs only on macOS")
