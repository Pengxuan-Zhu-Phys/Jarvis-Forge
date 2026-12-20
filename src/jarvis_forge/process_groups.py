"""Stop a process and the other members of its dedicated session."""
import os
import signal
import subprocess


def stop(process: subprocess.Popen, *, grace=1) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    # A child may have survived its parent, so always finish the owned group.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()
