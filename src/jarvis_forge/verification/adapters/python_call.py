"""Call one public function in the bound interpreter.

The controller never imports the target function. A name that is not a
dotted public attribute is rejected before the process starts.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess

from ..identity import file_digest
from .process import wait_for
from .protocol import read_json, request_document, write_json


_FUNCTION = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)+$")


def worker_path() -> Path:
    return Path(__file__).resolve().parent.parent / "worker_main.py"


def _digest(path: Path) -> str:
    return file_digest(path)


class PythonCall:
    capability = "python.call"

    def implementation(self, node, bindings) -> dict:
        function = next((item.get("value") for item in node["inputs"] if item["port"] == "function"), "")
        module = function.rpartition(".")[0] if isinstance(function, str) else ""
        target = {}
        for use in node["uses"]:
            if use["capability"] == "python-interpreter":
                binding = bindings.get(use["tool"], {})
                if module in binding.get("unavailable", {}):
                    target = {"problem": {"code": "software.missing", "message": binding["unavailable"][module]}}
                elif module in binding.get("sources", {}):
                    target = {"source": binding["sources"][module],
                              "interpreter_digest": binding["interpreter_digest"]}
        return {
            "id": "forge.python.call",
            "protocol": "jforge.module.request/1",
            "digest": _digest(worker_path()),
            **target,
        }

    def reject(self, call: dict) -> dict | None:
        return _function_problem(call["inputs"].get("function"))

    def bind_runtime(self, uses, bindings) -> dict:
        for use in uses:
            if use.get("capability") != "python-interpreter":
                continue
            binding = bindings.get(use["tool"]) or {}
            if binding.get("status") == "verified" and binding.get("executable"):
                return {"interpreter": binding["executable"]}
            return {"diagnostic": {
                "code": binding.get("code", "software.missing"),
                "message": binding.get("message", "python.call has no bound interpreter."),
            }}
        return {"diagnostic": {
            "code": "software.missing",
            "message": "python.call has no bound interpreter.",
        }}

    def execute(self, call: dict) -> dict:
        problem = _function_problem(call["inputs"].get("function"))
        if problem is not None:
            return {"started": False, "returncode": None, "response": None, "diagnostics": [problem]}
        interpreter = call["interpreter"]
        if (_digest(worker_path()) != call["implementation"]["digest"]
                or _digest(interpreter) != call["implementation"]["interpreter_digest"]):
            return {"started": False, "diagnostics": [
                {"code": "module.changed", "message": "The interpreter or worker changed after preparation."}
            ]}
        directory = Path(call["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        request = request_document(call)
        write_json(directory / "request.json", request)
        stdout_path = directory / "stdout.log"
        stderr_path = directory / "stderr.log"
        work = directory / "work"
        work.mkdir(exist_ok=True)
        command = [interpreter, "-B", str(worker_path()), str(directory / "request.json"), str(directory / "response.json")]
        with stdout_path.open("w", encoding="utf-8") as stdout, stderr_path.open("w", encoding="utf-8") as stderr:
            process = subprocess.Popen(
                command,
                cwd=work,
                env={**(call.get("process") or os.environ), **call["variables"]},
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            outcome = wait_for(process, call.get("timeout"), call.get("cancel"))
        response = read_json(directory / "response.json")
        outcome["response"] = response
        return outcome


def _function_problem(function) -> dict | None:
    if not isinstance(function, str) or _FUNCTION.fullmatch(function) is None:
        return {
            "code": "module.port",
            "message": f"Function {function!r} is not a public module function.",
            "port": "function",
        }
    if any(part.startswith("_") for part in function.split(".")):
        return {
            "code": "module.port",
            "message": f"Function {function!r} is not a public module function.",
            "port": "function",
        }
    return None
