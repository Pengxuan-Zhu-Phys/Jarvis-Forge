"""Execute ordered argv arrays and retain bounded diagnostics plus raw per-command logs."""

from contextlib import ExitStack
from datetime import datetime, timezone
import os
import shutil
import subprocess
import time

from ..adapters.process import wait_for
from ..adapters.protocol import write_json
from .artifacts import local


def now():
    return datetime.now(timezone.utc).isoformat()


class CommandExit(ValueError):
    """The executable returned an unaccepted process status."""


class Halt(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def remaining(call, deadline):
    if call.get("cancel") is not None and call["cancel"].is_set():
        raise Halt("cancelled")
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise Halt("interrupted")
    return left


def _tail(path):
    if not path or path.is_symlink() or not path.is_file():
        return ""
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - 2048))
        return stream.read(2048).decode("utf-8", errors="replace").strip()


def run_command(call, command, index, workspace, deadline):
    key = command.get("id", f"command-{index}")
    root = workspace.work
    directory = workspace.directory
    logs = directory / "commands" / f"{index:04}"
    logs.mkdir(parents=True)
    program = call["programs"][command["tool"]]
    args = [program, *command.get("argv", [])]
    overrides = command.get("env", {})
    start = time.monotonic()
    record = {
        "instance": call["instance"],
        "attempt": call["attempt"],
        "index": index,
        "id": key,
        "argv": args,
        "cwd": command["cwd"],
        "env": sorted(overrides),
        "start": now(),
        "status": "failed",
        "exit": None,
        "stdin": None,
    }
    paths = {}
    try:
        cwd = local(root, command["cwd"])
        if not cwd.is_dir():
            raise ValueError(f"Missing command directory: {command['cwd']}")
        env = {**(call.get("process") or os.environ), **call.get("variables", {})}
        for name, value in overrides.items():
            env[name] = str(local(root, value["path"])) if isinstance(value, dict) else value
        with ExitStack() as streams:
            if "stdin" in command:
                path = local(cwd, command["stdin"])
                if not path.is_file():
                    raise ValueError("Expected a regular stdin file")
                record["stdin"] = path.relative_to(directory).as_posix()
                paths["stdin"] = path
            for side in ("stdout", "stderr"):
                path = local(cwd, command[side]) if side in command else logs / f"{side}.log"
                paths[side] = path
                record[side] = path.relative_to(directory).as_posix()
            handles = {
                side: streams.enter_context(p.open("rb" if side == "stdin" else "xb"))
                for side, p in paths.items()
            }
            limit = remaining(call, deadline)
            if "timeout_seconds" in command:
                limit = min(limit if limit is not None else float("inf"), command["timeout_seconds"])
            record["timeout_seconds"] = limit
            handles.setdefault("stdin", subprocess.DEVNULL)
            proc = subprocess.Popen(args, cwd=cwd, env=env, start_new_session=True, **handles)
            outcome = wait_for(proc, limit, call.get("cancel"))
        record["exit"] = outcome["returncode"]
        # Redirections remain available to later commands, which may edit or
        # delete them. Keep a separate copy for the original command receipt.
        for side in ("stdout", "stderr"):
            if side in command:
                redirected = local(cwd, command[side])
                if not redirected.is_file():
                    raise ValueError(f"Missing redirected {side}")
                shutil.copyfile(redirected, logs / f"{side}.log")
        if outcome["killed"]:
            record["status"] = outcome["killed"]
            raise Halt(outcome["killed"])
        if record["exit"] < 0 or record["exit"] not in command.get("exit_codes", [0]):
            tail = _tail(paths["stderr"]) or _tail(paths["stdout"])
            raise CommandExit(f"exit {record['exit']}: {tail}")
        record["status"] = "succeeded"
    finally:
        record.update(end=now(), seconds=time.monotonic() - start)
        write_json(logs / "command.json", record)
        with (directory / "stdout.log").open("a", encoding="utf-8") as log:
            print(
                f"{index} {key} {record['status']} exit={record['exit']} cwd={command['cwd']} "
                f"{record['seconds']:.3f}s commands/{index:04}/command.json",
                file=log,
            )
