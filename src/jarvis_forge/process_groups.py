"""Lifecycle of foreground work started with start_new_session=True.

Only the owning thread signals its child group. Signal handlers merely latch
cancellation, including during Popen and cleanup. Never target the caller's
group, detached services or a PID read from a saved job.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import os
import signal
import subprocess
import sys
import threading
import time


_standalone = ContextVar("standalone_process", default=False)
_current = ContextVar("foreground_cancellation", default=None)
_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Cancellation:
    def __init__(self, parent=None, external=None):
        self.requested = False
        self.parent = parent
        self.external = external

    def request(self, *_):
        # No locks, file operations or asynchronous exceptions in this handler.
        self.requested = True

    def is_set(self):
        return (self.requested or (self.parent is not None and self.parent.is_set())
                or (self.external is not None and self.external.is_set()))


def standalone(main):
    """A console process owns its handlers through final output and interpreter exit."""
    token = _standalone.set(True)
    try:
        return main()
    finally:
        _standalone.reset(token)


@contextmanager
def signals(external=None):
    """Bridge POSIX signals and caller cancellation for one foreground scope."""
    parent = _current.get()
    cancel = Cancellation(parent, external)
    token = _current.set(cancel)
    previous = {}
    try:
        if parent is None and threading.current_thread() is threading.main_thread():
            for sig in _SIGNALS:
                previous[sig] = signal.signal(sig, cancel.request)
        yield cancel
    finally:
        # A repeated signal after cancellation must not replace exit 130 with
        # a signal exit while the console is flushing its final JSON response.
        # Embedded callers always get their original handlers back.
        if not (cancel.requested and _standalone.get()):
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        _current.reset(token)


def cancellable(function):
    """Pass the combined token explicitly to schedulers and their workers."""
    @wraps(function)
    def invoke(*args, **kwargs):
        with signals(kwargs.get("cancel")) as cancel:
            return function(*args, **dict(kwargs, cancel=cancel))
    return invoke


def submit(pool, function, *args):
    """Share cancellation, not unrelated context such as lock ownership."""
    cancel = _current.get()

    def worker():
        token = _current.set(cancel)
        try:
            return function(*args)
        finally:
            _current.reset(token)

    return pool.submit(worker)


def check():
    cancel = _current.get()
    if cancel is not None and cancel.is_set():
        raise KeyboardInterrupt


def _group_disappeared(pgid):
    # Darwin can briefly return EPERM while the last member is being reaped.
    for delay in (0, 0.002, 0.008, 0.02, 0.05):
        if delay:
            time.sleep(delay)
        try:
            os.killpg(pgid, 0)
            return False
        except ProcessLookupError:
            return True
        except PermissionError:
            continue
    return False


def _only_zombies(pgid):
    # An orphan zombie may remain visible to killpg until PID 1 reaps it.
    # Never infer completion just from an empty or unreadable process listing.
    if sys.platform != "linux":
        return False
    found = False
    with os.scandir("/proc") as entries:
        for entry in entries:
            if not entry.name.isdecimal():
                continue
            try:
                with open(entry.path + "/stat", "rb") as stream:
                    state, _, group, *_ = stream.read().rsplit(b") ", 1)[1].split()
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if int(group) == pgid:
                if state not in (b"Z", b"X"):
                    return False
                found = True
    return found


def stop(process: subprocess.Popen, *, grace=0.5) -> None:
    """Terminate, escalate, reap the leader and wait for surviving writers."""
    if process.returncode is not None and _group_disappeared(process.pid):
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        process.wait()
        return
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        process.wait()
        return
    except PermissionError:
        if process.returncode is None or not _group_disappeared(process.pid):
            raise
        return
    process.wait()
    delay = 0.002
    while not _group_disappeared(process.pid):
        if delay >= 0.05 and _only_zombies(process.pid):
            return
        time.sleep(delay)
        delay = min(delay * 2, 0.1)


def finish(process):
    """A successful leader is not proof that a background writer exited."""
    stop(process)


def wait_for(process, timeout, cancel=None, *, grace=1.5, observe=None):
    deadline = None if timeout is None else time.monotonic() + timeout
    reason = None
    try:
        while True:
            if cancel is not None and cancel.is_set():
                reason = "cancelled"
                break
            if process.poll() is not None:
                break
            if deadline is not None and time.monotonic() >= deadline:
                reason = "interrupted"
                break
            if observe is not None:
                observe()
            delay = 0.1 if observe else 0.05
            if deadline is not None:
                delay = min(delay, max(0, deadline - time.monotonic()))
            try:
                process.wait(timeout=delay)
            except subprocess.TimeoutExpired:
                pass
    except BaseException:
        stop(process, grace=grace)
        raise
    if reason:
        stop(process, grace=grace)
    else:
        finish(process)
    return {"started": True, "returncode": process.returncode, "killed": reason}


def wait(process, timeout=None):
    """Exception-based interface for existing synchronous commands."""
    outcome = wait_for(process, timeout, _current.get(), grace=0.5)
    if outcome["killed"] == "cancelled":
        raise KeyboardInterrupt
    if outcome["killed"]:
        raise subprocess.TimeoutExpired(process.args, timeout)
    return outcome["returncode"]


@signals()
def capture(argv, *, cwd, env=None):
    """Collect combined text without waiting for descendants to close a pipe."""
    from tempfile import TemporaryFile

    check()
    with TemporaryFile(mode="w+") as output:
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                   stdout=output, stderr=subprocess.STDOUT, start_new_session=True)
        code = wait(process)
        output.seek(0)
        return subprocess.CompletedProcess(argv, code, output.read())
