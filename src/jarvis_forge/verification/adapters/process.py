"""Wait for one local process and stop its session on cancel or timeout.

Adapters share this helper. The scheduler still does not name a capability.
"""

from __future__ import annotations

import subprocess
import time

from ...process_groups import stop


def wait_for(process: subprocess.Popen, timeout, cancel) -> dict:
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        code = process.poll()
        if code is not None:
            return {"started": True, "returncode": code, "killed": None}
        if cancel is not None and cancel.is_set():
            stop(process, grace=0.5)
            return {"started": True, "returncode": process.poll(), "killed": "cancelled"}
        if deadline is not None and time.monotonic() >= deadline:
            stop(process, grace=0.5)
            return {"started": True, "returncode": process.poll(), "killed": "interrupted"}
        time.sleep(0.02)
