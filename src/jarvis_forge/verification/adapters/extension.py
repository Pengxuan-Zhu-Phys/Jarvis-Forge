"""Execution helpers for installed providers. YAML never imports Python code."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import time

from ...storage import ForgeError
from ..binding import _content_identity
from ..checkpoint import checked_file
from ..identity import file_digest, digest_text
from ..paths import contained
from .command_run import CommandRun
from .process import wait_for
from .protocol import request_document, result_document, write_json


class CommandFailed(ValueError):
    """A nonzero subprocess exit can be retried under an explicit step policy."""


class Execution:
    def __init__(self, call):
        self.call = call
        self.directory = Path(call["directory"])
        self.work = self.directory / "work"
        self.work.mkdir(parents=True)
        self.artifacts = {}
        self.deadline = time.monotonic() + call["timeout"]
        self.killed = None
        for log in ("stdout.log", "stderr.log"):
            (self.directory / log).touch()

    def source(self, item):
        if item["uri"].startswith("input://"):
            path, error = contained(Path(self.call["project"]), item["path"])
            if error or not path:
                raise ValueError("Invalid project artifact.")
        elif item["uri"] == "artifact://" + item["path"] and item["kind"] == "file":
            path = checked_file(Path(self.call["run_dir"]), item["path"])
        else:
            raise ValueError("Unknown artifact origin.")
        if _content_identity(path, item["kind"]) != (item["sha256"], item["size"]):
            raise ValueError(f"Artifact changed after binding: {path.name}.")
        return path

    def publish(self, name, media="application/json"):
        path = checked_file(self.work, name)
        relative = path.relative_to(self.call["run_dir"]).as_posix()
        digest = self.artifacts["work/" + name] = file_digest(path)
        return {"path": relative, "uri": "artifact://" + relative, "kind": "file",
                "media_type": media, "sha256": digest, "size": path.stat().st_size}

    def invoke(self, args, *, env=None, cwd=None, accepted=(0,)):
        call = self.call
        if time.monotonic() >= self.deadline or (call.get("cancel") and call["cancel"].is_set()):
            self.killed = "interrupted" if time.monotonic() >= self.deadline else "cancelled"
            raise ValueError("The invocation stopped before starting another process.")
        base = call.get("process") or os.environ
        command = [call["program"], *args]
        with (self.directory / "stdout.log").open("ab") as log, (self.directory / "stderr.log").open("ab") as err:
            process = subprocess.Popen(command, cwd=cwd or self.work, start_new_session=True,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=err,
                                       env={**base, **call["variables"], **(env or {})})
            result = wait_for(process, max(0, self.deadline - time.monotonic()), call.get("cancel"))
        self.killed = result["killed"]
        if self.killed or result["returncode"] not in accepted:
            raise CommandFailed(f"{Path(command[0]).name} exited {result['returncode']}. See stderr.log.")
        return result["returncode"]


class Extension:
    """One installed function per capability. Keep the controller protocol uniform."""
    def __init__(self, handler):
        self.handler = handler

    def implementation(self, node, bindings):
        sources = [Path(__file__), Path(self.handler.__code__.co_filename)]
        modules = {"suite.step": ("suite.py", "recipe_values.py", "environment.py"),
                   "bench.step": ("bench.py", "bench_cards.py", "numeric.py", "bench_project.py", "recipe_values.py"),
                   "checker.run": ("testing.py", "testing_run.py", "testing_evidence.py", "test_metadata.py")}
        sources.extend(Path(__file__).parents[2] / name for name in modules.get(node["capability"], ()))
        if node["provider"] == "forge" and node["capability"] == "performance.run":
            sources.append(Path(__file__).with_name("measure.py"))
        return {"id": node["provider"] + "." + node["capability"], "protocol": "jforge.module.request/1",
                "digest": digest_text("".join(map(file_digest, sources)))}

    def reject(self, call):
        return None

    def bind_runtime(self, uses, bindings):
        runtime = CommandRun().bind_runtime(uses, bindings) if uses else {}
        if uses:
            runtime["prefix"] = bindings[uses[0]["tool"]].get("prefix")
        return runtime

    def execute(self, call):
        ctx = Execution(call)
        request = request_document(call)
        write_json(ctx.directory / "request.json", request)
        try:
            outputs = self.handler(ctx, **call["inputs"])
            response = result_document(request, "succeeded", outputs, [])
        except (ForgeError, ValueError, KeyError, OSError, EOFError, TypeError, ArithmeticError, IndexError, UnicodeError) as exc:
            code = "command.exit" if isinstance(exc, CommandFailed) else "module.invalid"
            response = result_document(request, "failed", {}, [
                {"code": code, "message": f"{call['instance']} failed. {exc}"}])
        write_json(ctx.directory / "response.json", response)
        return {"started": True, "returncode": 0, "killed": ctx.killed,
                "response": response, "artifacts": ctx.artifacts}
