"""Run one argv array in an isolated work directory. There is no shell."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess

from ..identity import digest_bytes, file_digest, strict_loads
from ..paths import contained, relative_parts
from .process import wait_for
from .protocol import request_document, result_document, write_json


class CommandRun:
    capability = "command.run"

    def implementation(self, node, bindings) -> dict:
        del node, bindings
        return {
            "id": f"forge.{self.capability}",
            "protocol": "jforge.module.request/1",
            "digest": file_digest(Path(__file__)),
        }

    def outputs(self, work: Path, call: dict):
        files, error = _collect(work, call["inputs"].get("artifacts") or [])
        return {"files": files}, error

    def reject(self, call: dict) -> dict | None:
        return _artifact_problem(call["inputs"].get("artifacts") or [])

    def bind_runtime(self, uses, bindings) -> dict:
        for use in uses:
            if use.get("capability") != "command":
                continue
            binding = bindings.get(use["tool"]) or {}
            if binding.get("status") == "verified" and binding.get("executable"):
                if file_digest(Path(binding["executable"])) != binding["digest"]:
                    return {"diagnostic": {"code": "module.changed", "message": "The command changed after binding."}}
                return {"program": binding["executable"]}
            return {"diagnostic": {
                "code": binding.get("code", "software.missing"),
                "message": binding.get("message", "command.run has no bound program."),
            }}
        return {"diagnostic": {
            "code": "software.missing",
            "message": "command.run has no bound program.",
        }}

    def execute(self, call: dict) -> dict:
        problem = self.reject(call)
        if problem is not None:
            return {"started": False, "returncode": None, "response": None, "diagnostics": [problem]}
        directory = Path(call["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        request = request_document(call)
        write_json(directory / "request.json", request)
        stdout_path = directory / "stdout.log"
        stderr_path = directory / "stderr.log"
        work = directory / "work"
        work.mkdir(exist_ok=True)
        argv = call["inputs"].get("argv") or []
        command = [call["program"], *argv]
        with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
            process = subprocess.Popen(
                command,
                cwd=work,
                env={**(call.get("process") or os.environ), **(call.get("variables") or {})},
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            outcome = wait_for(process, call.get("timeout"), call.get("cancel"))
        if outcome.get("killed"):
            outcome["response"] = None
            return outcome
        stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace")
        exit_code = outcome.get("returncode")
        accepted = call["inputs"].get("exit_codes")
        if not isinstance(accepted, list) or exit_code not in accepted:
            response = result_document(request, "failed", {}, [{
                "code": "command.exit",
                "message": f"Command exited {exit_code}, which is not a declared status.",
                "actual": exit_code,
                "expected": accepted,
            }])
        else:
            outputs, missing = self.outputs(work, call)
            if missing is not None:
                response = result_document(request, "failed", {}, [missing])
            else:
                response = result_document(request, "succeeded", {
                    "exit": exit_code,
                    "stdout": stdout_text,
                    "stderr": stderr_text,
                    **outputs,
                }, [])
        write_json(directory / "response.json", response)
        # The adapter process itself finished. The command status is in the response,
        # so a declared non-zero exit is not reported as a worker crash.
        declared = response["outputs"].get("files", {})
        return {"started": True, "returncode": 0, "killed": None, "response": response,
                "artifacts": {f"work/{name}": item["sha256"] for name, item in declared.items()}}


def _artifact_problem(names) -> dict | None:
    if not isinstance(names, list):
        return {"code": "module.port", "message": "artifacts must be an array of relative paths.", "port": "artifacts"}
    for name in names:
        if relative_parts(name) is None:
            return {
                "code": "module.port",
                "message": f"Artifact {name!r} must stay inside the work directory.",
                "port": "artifacts",
            }
    return None


def _collect(work: Path, names: list) -> tuple[dict, dict | None]:
    files = {}
    for name in names:
        path, code = contained(work, name)
        if code is not None or path is None or not path.is_file() or path.is_symlink():
            return {}, {
                "code": "command.missing",
                "message": f"Declared output {name!r} was not written in the work directory.",
                "port": "artifacts",
                "actual": name,
            }
        files[name] = {"sha256": file_digest(path), "size": path.stat().st_size}
    return files, None


class CommandJson(CommandRun):
    """Publish one named output as a run-relative file, never as a host path."""

    capability = "command.json"

    def reject(self, call):
        return _artifact_problem([call["inputs"]["output"]])

    def outputs(self, work, call):
        name = call["inputs"]["output"]
        files, error = _collect(work, [name])
        if error:
            return {}, error
        try:
            data = (work / name).read_bytes()
            if digest_bytes(data) != files[name]["sha256"]:
                raise ValueError("Output changed during publication.")
            strict_loads(data.decode("utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            return {}, {"code": "json.parse", "message": f"Cannot publish {name!r}: {exc}", "port": "document"}
        path = (work / name).relative_to(call["run_dir"]).as_posix()
        return {"files": files, "document": {
            "kind": "file", "media_type": "application/json", "uri": f"artifact://{path}",
            "path": path, **files[name],
        }}, None
