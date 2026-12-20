"""Stop a process and the other members of its dedicated session."""
import os
import signal
import subprocess
import time


def _group_disappeared(pgid: int) -> bool:
    # On Darwin, a group whose last member is being reaped can briefly
    # return EPERM rather than ESRCH. Only probe existence, never signal
    # the group a second time after its leader has been reaped.
    for delay in (0, 0.002, 0.008, 0.02, 0.05):
        if delay:
            time.sleep(delay)
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            continue
    return False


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
    except PermissionError:
        if process.returncode is None or not _group_disappeared(process.pid):
            raise
    process.wait()
