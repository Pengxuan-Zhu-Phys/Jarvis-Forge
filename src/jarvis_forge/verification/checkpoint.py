"""Bind each execution attempt to its request and the files it committed."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
from pathlib import Path

from .adapters.protocol import read_json, write_json
from .errors import Diagnostic, Location, VerificationError
from .identity import digest_matches, file_digest, seal, strict_loads
from .paths import relative_parts


def refuse(code, reason, path):
    raise VerificationError([Diagnostic(code, reason, Location(str(path), 1, 1))])


@contextmanager
def exclusive_run(root):
    # Use the directory itself. A crashed controller cannot leave a stale lock.
    import os

    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            refuse("resume.busy", "Another controller is running this record.", root)
        yield
    finally:
        os.close(fd)


def checked_file(root, name):
    parts = relative_parts(name)
    if not parts:
        raise ValueError(f"Invalid evidence path {name!r}.")
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Unexpected symlink in {name}.")
    if not path.is_file():
        raise ValueError(f"Missing evidence file {name}.")
    return path


def save_outcome(directory, request, outcome):
    """Write only after the adapter has stopped and flushed its files."""
    directory.mkdir(exist_ok=True, parents=True)
    files = {}
    for name in ("request.json", "response.json", "stdout.log", "stderr.log"):
        if (directory / name).is_file():
            files[name] = file_digest(checked_file(directory, name))
    for name, digest in outcome.get("artifacts", {}).items():
        if file_digest(checked_file(directory, name)) != digest:
            refuse("evidence.invalid", f"Declared output {name!r} changed.", directory)
        files[name] = digest
    header = {key: outcome[key] for key in ("started", "returncode", "killed", "diagnostics") if key in outcome}
    write_json(directory / "outcome.json", seal({
        "schema": "jforge.outcome/1", "request_digest": request["request_digest"],
        "process": header, "files": files,
    }))


def load_outcome(directory: Path, request):
    if not (directory / "outcome.json").is_file():
        refuse("resume.uncertain", "No confirmed outcome. Check the command's effects before starting a new run.", directory)
    receipt = strict_loads(checked_file(directory, "outcome.json").read_text(encoding="utf-8"))
    if (not digest_matches(receipt) or receipt.get("schema") != "jforge.outcome/1"
            or receipt.get("request_digest") != request["request_digest"]):
        raise ValueError("Attempt does not match the frozen request.")
    for name, expected in receipt["files"].items():
        if file_digest(checked_file(directory, name)) != expected:
            raise ValueError(f"Attempt file {name!r} changed.")
    process = receipt["process"]
    if process.get("started") and not {"request.json", "stdout.log", "stderr.log"} <= receipt["files"].keys():
        raise ValueError("Incomplete attempt files.")
    if "request.json" in receipt["files"] and read_json(directory / "request.json") != request:
        raise ValueError("Saved request changed.")
    response = read_json(directory / "response.json") if "response.json" in receipt["files"] else None
    return {**process, "response": response}


def files_for_attempt(directory):
    receipt = strict_loads(checked_file(directory, "outcome.json").read_text(encoding="utf-8"))
    return ["outcome.json", *sorted(receipt["files"])]
