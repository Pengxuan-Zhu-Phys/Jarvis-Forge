"""Wait for one local process and stop its session on cancel or timeout.

Adapters share this helper. The scheduler still does not name a capability.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time


def wait_for(process: subprocess.Popen, timeout, cancel) -> dict:
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        code = process.poll()
        if code is not None:
            return {"started": True, "returncode": code, "killed": None}
        if cancel is not None and cancel.is_set():
            stop(process)
            return {"started": True, "returncode": process.poll(), "killed": "cancelled"}
        if deadline is not None and time.monotonic() >= deadline:
            stop(process)
            return {"started": True, "returncode": process.poll(), "killed": "interrupted"}
        time.sleep(0.02)


def stop(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except (OSError, ProcessLookupError):
        return
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            return
        process.wait(timeout=1)
