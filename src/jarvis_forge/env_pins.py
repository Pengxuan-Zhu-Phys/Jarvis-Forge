"""Runs that use an environment right now. Their packages and apps stay in place until they end.

An installed environment already protects what it is bound to. A pin also covers
the time after someone removes or updates that environment, or changes `default`,
while a process still works with the old files. A pin lives as long as the
process that took it: the file lock goes away with the process, so a killed run
never blocks anything.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os

from .package_operations import _inside
from .paths import sequence
from .storage import ForgeError, now, read_json


def _folder(profile):
    return _inside(profile, profile.root / "locks/runs")


@contextmanager
def registering(run, profile):
    """Keep a lifecycle lease through the run, excluding writers only while taking its snapshot."""
    from . import build_apps
    from .scope_locks import lease

    run.enter_context(lease(profile))
    with build_apps.reading(profile):
        yield


@contextmanager
def hold(profile, record, owner):
    """Keep the software of one record. The caller excludes writers while this starts."""
    folder = _folder(profile)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / (sequence(folder, "run") + ".json")
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        json.dump({"schema_version": 1, "kind": "environment-run", "owner": owner, "environment": record["name"],
                   "pid": os.getpid(), "started_at": now(), "resolved": record["resolved"]}, stream)
        stream.flush()
        try:
            yield path
        finally:
            path.unlink(missing_ok=True)


def _held(path):
    """Tell whether the process that wrote a pin still runs. A file that cannot be opened proves nothing, so it counts."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    with os.fdopen(descriptor) as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def active(profile):
    """Every run of this profile in progress, as a record that names the run first."""
    rows = []
    for path in sorted((profile.root / "locks/runs").glob("*-run.json")):
        if not _held(path):
            continue
        try:
            value = read_json(path)
            rows.append({"name": value["owner"], "environment": value["environment"], "resolved": value["resolved"]})
        except (ForgeError, KeyError) as exc:
            if not _held(path):
                continue  # The run ended between the two looks.
            raise ForgeError(f"The record of a run in progress cannot be read: {path}", code=1) from exc
    return rows


def clean(profile):
    """Delete the records of runs that ended without doing so. The caller holds the app lock."""
    for path in (profile.root / "locks/runs").glob("*-run.json"):
        if not _held(path):
            path.unlink(missing_ok=True)
