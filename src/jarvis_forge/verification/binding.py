"""Bind the selected closure and freeze ``plan.json`` before dispatch.

Only tools and inputs that appear in the draft are resolved. Python is
probed, never installed. A binding that fails stays in the plan with its
reason and is not dispatched.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from .errors import Diagnostics
from .identity import canonical, digest_text, file_digest, seal
from .layout import attempt_name
from .modules.registry import Registry
from .paths import contained


def prepare(draft: dict, project: Path, *, cancelled=False) -> dict:
    """Check explicit requirements without installing or switching any environment."""
    diagnostics = Diagnostics()
    registry = Registry.open(project, diagnostics)
    builtin = None if diagnostics or registry.builtin is None else registry.builtin
    env = draft["environment"]
    problem = _unsupported(draft)
    if cancelled:
        problem = {"code": "module.cancelled", "message": "Cancelled before preparation."}
    bindings = {}
    for tool in draft["tools"]:
        row = {k: tool[k] for k in ("id", "role", "kind", "name")}
        info = problem or _bind_tool(tool, draft, project)
        bindings[tool["id"]] = {**row, "status": "blocked", **info}
    resources, published = ([], {}) if problem else _bind_resources(draft, project)
    python = env.get("python", {})
    runtimes = [b for b in bindings.values() if b.get("python_version")]
    if python and not runtimes and not problem:
        # An assertion-only card can still explicitly require Python.
        runtime = _probe_python("python3", env, set())
        if runtime.get("status") != "verified":
            problem = {k: runtime[k] for k in ("code", "message")}
        else:
            runtimes.append(runtime)
    reasons = [row["message"] for row in [*bindings.values(), *resources] if row.get("message")]
    if problem:
        reasons.append(problem["message"])
    environment = {"status": "blocked" if reasons else "verified", "reasons": list(dict.fromkeys(reasons))}
    if runtimes:
        environment["python"] = {
            "actual": runtimes[0]["python_version"],
            "matched": all(row.get("status") == "verified" for row in runtimes),
            "interpreters": [{key: row[key] for key in ("executable", "python_version", "interpreter_digest")}
                             for row in runtimes],
        }
    return {
        "bindings": bindings, "resources": resources, "published": published,
        "environment": environment, "builtin": builtin, "block": problem,
    }


def _unsupported(draft):
    env = draft["environment"]
    unsupported = [key for key in ("recipe", "profiles", "apps", "packages", "exclude") if env.get(key)]
    if unsupported:
        return {"code": "environment.unsupported",
                "message": "Local execution cannot verify " + ", ".join(unsupported) + "."}
    for key, value in env.get("variables", {}).items():
        if key in {"PATH", "HOME", "VIRTUAL_ENV", "JFORGE_HOME"} or key.startswith(("PYTHON", "PYENV_")) or "\0" in value:
            return {"code": "environment.unsupported",
                    "message": f"Cannot override {key} in the selected Python environment."}
    execution = draft["execution"]
    if execution.get("executors") and "local" not in execution["executors"]:
        return {"code": "execution.unsupported", "message": "The plan does not permit local execution."}
    return None


def freeze(draft: dict, prepared: dict, implementations: dict) -> dict:
    """Seal the execution plan. ``implementations`` records each leaf implementation."""
    modules = []
    for index, node in enumerate(draft["nodes"], 1):
        module = {
            "directory": attempt_name(index),
            "instance": node["path"],
            "call": node["path"].split("@", 1)[0],
            "capability": node["capability"],
            "provider": node["provider"],
            "revision": node["revision"],
            "descriptor": node["descriptor"],
            "descriptor_digest": node["descriptor_digest"],
            "implementation": implementations[node["path"]],
            "inputs": node["inputs"],
            "outputs": node["outputs"],
            "uses": node["uses"],
            "needs": node["needs"],
        }
        modules.append(module)
    instances = []
    for case in draft["cases"]:
        for variant in case["variants"]:
            for call, instance in sorted(variant["instances"].items()):
                instances.append({
                    "case": case["id"],
                    "variant": variant["key"],
                    "call": call,
                    "instance": instance,
                })
    source = draft["source"]
    body = {
        "schema": "jforge.plan/1",
        "record": {
            "name": source["name"],
            "revision": source["revision"],
            "path": source["path"],
            "digest": source["digest"],
        },
        "revision": source["revision"],
        "plan": draft["selection"]["plan"],
        "selection": draft["selection"],
        "modules": modules,
        "edges": draft["edges"],
        "bindings": prepared["bindings"],
        "inputs": prepared["resources"],
        "instances": instances,
        "draft": draft,
        "environment": prepared["environment"],
    }
    return seal(body)


def _bind_tool(tool: dict, draft: dict, project: Path) -> dict:
    kind = tool["kind"]
    consumers = [node for node in draft["nodes"] if any(
        use["tool"] == tool["id"] and use["capability"] == "python-interpreter" for use in node["uses"]
    )]
    if kind == "python" or (kind == "command" and consumers):
        modules = set()
        for node in consumers:
            for item in node["inputs"]:
                if item["port"] == "function":
                    function = item.get("value")
                    if not isinstance(function, str):
                        return {"code": "software.unsupported", "message": "Cannot freeze a dynamic function name."}
                    if "." in function and all(p.isidentifier() for p in function.split(".")):
                        modules.add(function.rsplit(".", 1)[0])
        if kind == "python":
            if tool.get("entry"):
                return {"code": "software.unsupported", "message": "Cannot verify a console script as a Python interpreter."}
            modules.add(tool["module"])
        command = tool["name"] if kind == "command" else "python3"
        return _probe_python(command, draft["environment"], modules, tool)
    if kind == "command" and not tool.get("version"):
        path = shutil.which(tool["name"])
        if path:
            return {"status": "verified", "path": path, "executable": path, "digest": file_digest(path)}
        return {"code": "software.missing", "message": f"Command {tool['name']!r} was not found on PATH."}
    if kind == "package":
        return _probe_package(tool, project)
    return {"code": "software.unsupported", "message": f"Cannot verify {tool['name']!r} locally."}


def _probe_package(tool: dict, project: Path) -> dict:
    """Record the distribution that is already present. Do not install or import it."""
    relative = tool.get("package")
    if not isinstance(relative, str):
        return {"code": "software.missing", "message": f"Package {tool['name']!r} has no project prefix."}
    prefix, code = contained(project, relative)
    if code is not None or prefix is None or not prefix.is_dir():
        return {"code": "software.missing", "message": f"Package prefix {relative!r} is not in the project."}
    probe_file = Path(__file__).with_name("package_probe.py")
    try:
        probe = subprocess.run(
            [sys.executable, "-B", str(probe_file)],
            input=json.dumps({"name": tool["name"], "prefix": str(prefix)}),
            capture_output=True, text=True, timeout=10, env=os.environ,
        )
        if probe.returncode != 0:
            raise ValueError(probe.stderr.strip()[-512:] or f"probe exited {probe.returncode}")
        facts = json.loads(probe.stdout)
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        return {"code": "software.missing", "message": f"Cannot read package {tool['name']!r}: {exc}."}
    if not facts.get("found"):
        return {"code": "software.missing", "message": f"Package {tool['name']!r} is not available in {relative!r}."}
    if tool.get("version") and not _version_ok(facts["version"], tool["version"]):
        return {"code": "package.version", "message":
                f"{tool['name']} version {facts['version']} does not satisfy {tool['version']}."}
    return {
        "status": "verified",
        "version": facts["version"],
        "digest": facts["digest"],
        "origin": f"{relative}/{facts['origin']}" if facts.get("origin") else "",
        "prefix": relative,
        "editable": bool(facts.get("editable")),
        "entries": facts.get("entries") or [],
        "modules": facts.get("modules") or [],
        "outside": bool(facts.get("outside")),
    }


def _probe_python(command, env, modules, tool=None):
    found = shutil.which(command)
    if not found:
        return {"code": "software.missing", "message": f"Command {command!r} was not found on PATH."}
    python = env.get("python", {})
    request = {"modules": sorted(modules), "required": python.get("modules", [])}
    if tool and tool["kind"] == "python":
        request["distribution"] = tool["name"]
    try:
        probe = subprocess.run(
            [found, "-B", str(Path(__file__).with_name("python_probe.py").absolute())],
            input=json.dumps(request), capture_output=True, text=True, timeout=10,
            env={**os.environ, **env.get("variables", {})},
        )
        if probe.returncode != 0:
            raise ValueError(probe.stderr.strip()[-512:] or f"probe exited {probe.returncode}")
        facts = json.loads(probe.stdout)
        executable = facts["executable"]
        digest = file_digest(executable)
        unavailable = facts["unavailable"]
        sources = {}
        for name, path in facts["origins"].items():
            try:
                source_digest = digest if path in ("built-in", "frozen") else file_digest(path)
            except OSError as exc:
                unavailable[name] = f"Cannot read module {name!r}: {exc}"
            else:
                sources[name] = {"origin": path, "digest": source_digest}
        version = facts["version"]
        result = {
            "path": found, "executable": executable, "prefix": facts["prefix"],
            "version": version, "python_version": version, "interpreter_digest": digest,
            "digest": digest, "sources": sources, "unavailable": unavailable,
        }
        if "distribution" in request:
            if tool["module"] in unavailable:
                raise ValueError(unavailable[tool["module"]])
            result.update(sources[tool["module"]], version=facts["distribution_version"])
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        return {"code": "software.missing", "message": f"Cannot verify {command!r}: {exc}."}
    for name, actual, spec in (("Python", version, python.get("version")),
                               ((tool or {}).get("name"), result["version"], (tool or {}).get("version"))):
        if spec and not _version_ok(actual, spec):
            return {**result, "code": "environment.version",
                    "message": f"{name} version {actual} does not satisfy {spec}."}
    return {**result, "status": "verified"}


def _version_ok(actual: str, constraint: str) -> bool:
    try:
        if constraint and constraint[0].isdigit():
            constraint = "==" + constraint
        return Version(actual) in SpecifierSet(constraint)
    except (InvalidSpecifier, InvalidVersion):
        return False


def _bind_resources(draft: dict, project: Path):
    rows = []
    published = {}
    for resource in draft.get("resources") or []:
        row = _bind_resource(resource, project)
        rows.append(row)
        if row["status"] == "verified":
            published[("inputs", resource["id"])] = row["artifact"]
    return rows, published


def _bind_resource(resource: dict, project: Path) -> dict:
    form = resource["form"]
    body = {"id": resource["id"], "form": form, "kind": resource["kind"], "status": "blocked"}
    if form != "path":
        return {
            **body,
            "code": "resource.unsupported",
            "message": f"Resource form {form!r} is not fetched by the local runner.",
        }
    relative = resource.get("path")
    if not isinstance(relative, str):
        return {**body, "code": "path.invalid", "message": f"Resource {resource['id']!r} has no project path."}
    path, code = contained(project, relative)
    if code is not None or path is None:
        return {**body, "code": code or "path.invalid", "message": f"Resource {resource['id']!r} is outside the project."}
    if not path.exists():
        return {**body, "code": "resource.missing", "message": f"Resource {resource['id']!r} is not in the project."}
    try:
        matches_kind = path.is_dir() if resource["kind"] == "tree" else path.is_file()
        if resource.get("unpack") or not matches_kind:
            return {**body, "code": "resource.unsupported", "message": f"Cannot verify resource {relative!r} as declared."}
        digest, size = _content_identity(path, resource["kind"])
    except OSError as exc:
        return {**body, "code": "resource.missing", "message": f"Resource {resource['id']!r} could not be read: {exc}."}
    expected = resource.get("sha256")
    if expected and expected != digest:
        return {
            **body,
            "code": "resource.digest",
            "message": f"Resource {resource['id']!r} digest does not match the declaration.",
            "digest": digest,
        }
    artifact = {
        "uri": f"input://{resource['id']}",
        "kind": resource["kind"],
        "size": size,
        "sha256": digest,
        "path": relative,
    }
    if resource.get("media_type"):
        artifact["media_type"] = resource["media_type"]
    return {**body, "status": "verified", "digest": digest, "artifact": artifact}


def _content_identity(path: Path, kind: str) -> tuple[str, int]:
    if kind == "file":
        return file_digest(path), path.stat().st_size
    rows = []
    total = 0
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            raise OSError(f"symlink in resource tree: {item}")
        if not item.is_file():
            continue
        relative = item.relative_to(path).as_posix()
        digest = file_digest(item)
        size = item.stat().st_size
        total += size
        rows.append({"path": relative, "size": size, "sha256": digest})
    return digest_text(canonical(rows)), total
