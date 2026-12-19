"""Compare one installed distribution with the identity declared by the record.

The adapter re-reads the distribution in a child process. It does not
install the package, import its modules, or select another Python.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from ..identity import file_digest
from ..paths import contained
from .protocol import request_document, result_document, write_json


def probe_path() -> Path:
    return Path(__file__).resolve().parent.parent / "package_probe.py"


class PackageInspect:
    capability = "package.inspect"

    def implementation(self, node, bindings) -> dict:
        binding = next((bindings[use["tool"]] for use in node["uses"]
                        if use["capability"] == "package" and use["tool"] in bindings), {})
        return {
            "id": "forge.package.inspect",
            "protocol": "jforge.module.request/1",
            "digest": file_digest(probe_path()),
            "content": binding.get("digest", ""),
        }

    def reject(self, call: dict) -> dict | None:
        del call
        return None

    def bind_runtime(self, uses, bindings) -> dict:
        for use in uses:
            if use.get("capability") != "package":
                continue
            binding = bindings.get(use["tool"]) or {}
            if binding.get("status") == "verified" and binding.get("prefix"):
                return {
                    "interpreter": sys.executable,
                    "prefix": binding["prefix"],
                    "package": binding["name"],
                    "native": binding if binding.get("native") else None,
                }
            return {"diagnostic": {
                "code": binding.get("code", "software.missing"),
                "message": binding.get("message", "package.inspect has no bound distribution."),
            }}
        return {"diagnostic": {
            "code": "software.missing",
            "message": "package.inspect has no bound distribution.",
        }}

    def execute(self, call: dict) -> dict:
        if file_digest(probe_path()) != call["implementation"].get("digest"):
            return {"started": False, "diagnostics": [{
                "code": "module.changed",
                "message": "The package probe changed after preparation.",
            }]}
        directory = Path(call["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        request = request_document(call)
        write_json(directory / "request.json", request)
        (directory / "stdout.log").write_text("", encoding="utf-8")
        stderr_path = directory / "stderr.log"
        stderr_path.write_text("", encoding="utf-8")
        project = Path(call["project"])
        if native := call.get("native"):
            prefix = Path(native["prefix"])
            facts = {**native, "found": prefix.is_dir(), "origin": str(prefix)}
            requested = call["inputs"].get("entry")
            if requested:
                from ..binding import executable
                if executable(prefix, requested):
                    facts["entries"] = [requested]
            response = _judge(request, call["inputs"], facts)
            write_json(directory / "response.json", response)
            return {"started": True, "returncode": 0, "killed": None, "response": response}
        prefix, code = contained(project, call["prefix"])
        if code is not None or prefix is None:
            response = result_document(request, "failed", {}, [{
                "code": "package.origin",
                "message": "The package prefix leaves the project.",
            }])
            write_json(directory / "response.json", response)
            return {"started": True, "returncode": 0, "response": response}
        with stderr_path.open("w", encoding="utf-8") as stderr:
            probe = subprocess.run(
                [call.get("interpreter") or sys.executable, "-B", str(probe_path())],
                input=json.dumps({"name": call["package"], "prefix": str(prefix)}),
                stdout=subprocess.PIPE, stderr=stderr, text=True,
                timeout=call.get("timeout") or 10, env=call.get("process") or os.environ,
            )
        if probe.returncode != 0:
            response = result_document(request, "failed", {}, [{
                "code": "software.missing",
                "message": "The package probe could not read the distribution.",
            }])
        else:
            facts = json.loads(probe.stdout)
            if facts.get("found") and facts.get("digest") != call["implementation"]["content"]:
                response = result_document(request, "failed", {}, [{
                    "code": "package.changed", "message": "Distribution contents changed after binding.",
                }])
            else:
                response = _judge(request, call["inputs"], facts)
        write_json(directory / "response.json", response)
        return {"started": True, "returncode": 0, "killed": None, "response": response}


def _judge(request: dict, inputs: dict, facts: dict) -> dict:
    if not facts.get("found"):
        return result_document(request, "failed", {}, [{
            "code": "software.missing",
            "message": facts.get("message") or "The distribution was not found.",
        }])
    identity = {
        "name": facts.get("name"),
        "version": facts.get("version"),
        "editable": bool(facts.get("editable")),
        "entries": facts.get("entries") or [],
        "modules": facts.get("modules") or [],
        "origin": facts.get("origin") or "",
        "digest": facts.get("digest") or "",
    }
    problem = _mismatch(inputs, facts, identity)
    outputs = {"identity": identity, "matched": problem is None}
    if problem is None:
        return result_document(request, "succeeded", outputs, [])
    return result_document(request, "failed", outputs, [problem])


def _mismatch(inputs: dict, facts: dict, identity: dict) -> dict | None:
    if facts.get("editable"):
        return {
            "code": "package.editable",
            "message": "An editable install cannot be used as the released distribution.",
            "actual": identity,
            "expected": False,
        }
    if facts.get("outside") or not identity["origin"]:
        return {
            "code": "package.origin",
            "message": "The distribution is outside the declared source prefix.",
            "actual": identity,
            "expected": facts.get("direct_url") or "",
        }
    if inputs.get("version") is not None and facts.get("version") != inputs["version"]:
        return {
            "code": "package.version",
            "message": f"Distribution version {facts.get('version')!r} is not {inputs['version']!r}.",
            "actual": identity,
            "expected": inputs["version"],
        }
    missing = [name for name in inputs.get("modules") or [] if name not in (facts.get("modules") or [])]
    if missing:
        return {
            "code": "package.modules",
            "message": f"The distribution does not own {missing}.",
            "actual": identity,
            "expected": inputs.get("modules"),
        }
    if inputs.get("entry") is not None and inputs["entry"] not in (facts.get("entries") or []):
        return {
            "code": "package.entry",
            "message": f"Console script {inputs['entry']!r} is not provided by this distribution.",
            "actual": identity,
            "expected": inputs["entry"],
        }
    return None
