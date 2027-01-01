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

from .. import app_dependencies
from .errors import Diagnostics
from .identity import canonical, digest_text, file_digest, seal
from .layout import attempt_name
from .modules.registry import Registry
from .paths import contained
from .plan_links import module_timeouts


def prepare(draft: dict, project: Path, *, cancelled=False, runtime=None, executor=None) -> dict:
    """Check explicit requirements without installing or switching any environment."""
    diagnostics = Diagnostics()
    registry = Registry.open(project, diagnostics)
    builtin = None if diagnostics or registry.builtin is None else registry.builtin
    env = draft["environment"]
    problem = _unsupported(draft, managed=runtime is not None, executor=(executor or {}).get("kind", "local"))
    process = (runtime or {}).get("process")
    if cancelled:
        problem = {"code": "module.cancelled", "message": "Cancelled before preparation."}
    bindings = {}
    isolated = (runtime or {}).get("tools", {})
    processes = {}
    for node in draft["nodes"]:
        keys = {u["tool"] for u in node["uses"] if u["tool"] in isolated}
        if keys:
            if len(node["uses"]) != 1 or node["uses"][0]["capability"] != "command":
                problem = {"code": "environment.unmet", "message": "The tool requires a shared environment."}
            else:
                processes[node["path"]] = isolated[node["uses"][0]["tool"]]["process"]
    for tool in draft["tools"]:
        row = {k: tool[k] for k in ("id", "role", "kind", "name")}
        info = problem or _bind_tool(tool, draft, project, runtime=isolated.get(tool["id"], runtime))
        bindings[tool["id"]] = {**row, "status": "blocked", **info}
    for node in draft["nodes"]:
        child = processes.get(node["path"], process)
        libraries = [path for use in node["uses"] if use["capability"] == "command"
                     for path in bindings[use["tool"]].get("runtime_libraries", [])]
        if child is not None and libraries:
            processes[node["path"]] = app_dependencies.command_environment(child, libraries)
    resources, published = ([], {}) if problem else _bind_resources(draft, project)
    python = env.get("python", {})
    runtimes = [b for b in bindings.values() if b.get("python_version")]
    if python and not runtimes and not problem:
        # An assertion-only card can still explicitly require Python.
        interpreter = _probe_python("python3", env, set(), process=process)
        if interpreter.get("status") != "verified":
            problem = {k: interpreter[k] for k in ("code", "message")}
        else:
            runtimes.append(interpreter)
    reasons = [row["message"] for row in [*bindings.values(), *resources] if row.get("message")]
    if problem:
        reasons.append(problem["message"])
    environment = {"status": "blocked" if reasons else "verified", "reasons": list(dict.fromkeys(reasons))}
    if executor:
        environment["executor"] = executor
    if runtime:
        environment["managed"] = runtime["binding"]
    if runtimes:
        environment["python"] = {
            "actual": runtimes[0]["python_version"],
            "matched": all(row.get("status") == "verified" for row in runtimes),
            "interpreters": [{key: row[key] for key in (
                "executable", "python_version", "interpreter_digest", "required_sources"
            ) if key in row} for row in runtimes],
        }
    return {
        "bindings": bindings, "resources": resources, "published": published,
        "resolved": (runtime or {}).get("resolved"), "processes": processes,
        "environment": environment, "builtin": builtin, "block": problem, "process": process,
    }


def _unsupported(draft, *, managed=False, executor="local"):
    env = draft["environment"]
    unsupported = [key for key in ("recipe", "profiles", "apps", "packages", "exclude") if env.get(key)]
    if unsupported and not managed:
        return {"code": "environment.unsupported",
                "message": "Local execution cannot verify " + ", ".join(unsupported) + "."}
    for key, value in env.get("variables", {}).items():
        if key in {"PATH", "HOME", "VIRTUAL_ENV", "JFORGE_HOME"} or key.startswith(("PYTHON", "PYENV_")) or "\0" in value:
            return {"code": "environment.unsupported",
                    "message": f"Cannot override {key} in the selected Python environment."}
    execution = draft["execution"]
    if execution.get("executors") and executor not in execution["executors"]:
        return {"code": "execution.unsupported", "message": f"The plan does not permit {executor} execution."}
    return None


def freeze(draft: dict, prepared: dict, implementations: dict) -> dict:
    """Seal the execution plan. ``implementations`` records each leaf implementation."""
    # Older v1 archives predate frozen budgets. Keep their original projection readable.
    default = prepared.get("timeout_default_seconds")
    budgets = module_timeouts(draft, default) if default is not None else {}
    modules = []
    for index, node in enumerate(draft["nodes"], 1):
        module = {
            **budgets.get(node["path"], {}),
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
    if default is not None:
        body["timeout_default_seconds"] = default
    if prepared.get("references"):
        body["references"] = prepared["references"]
        if prepared.get("reference_values"):
            body["reference_values"] = prepared["reference_values"]
    return seal(body)


def executable(prefix, entry):
    """Only an executable resolved within the declared tool root may run."""
    path, error = contained(Path(prefix), entry)
    if error or not path or not path.is_file() or not os.access(path, os.X_OK):
        return None
    return {"executable": str(path), "digest": file_digest(path)}


def bundle_member(resolved, name, member):
    """A package entry point must belong to the requested build bundle."""
    candidates = [node for bundle in resolved.get("bundles", []) if bundle["name"] == name
                  for node in bundle["nodes"] if node["name"] == member and not node.get("external")]
    if len(candidates) == 1:
        return candidates[0]
    return None


def _runtime_libraries(resolved, bundle_name, member):
    nodes = [row for bundle in resolved["bundles"] if bundle["name"] == bundle_name for row in bundle["nodes"]]
    return app_dependencies.command_libraries(nodes, member)


def _entry(tool, draft, prefix, identity):
    command = any(use["tool"] == tool["id"] and use["capability"] == "command"
                  for node in draft["nodes"] for use in node["uses"])
    if not tool.get("entry") and not command:
        return identity
    entry = tool.get("entry") or f"bin/{tool['name']}"
    program = executable(prefix, entry)
    if not program:
        return {"code": "software.missing", "message": f"No executable {entry!r} inside {tool['name']}."}
    return {**identity, "source_digest": identity["digest"], **program}


def _bind_tool(tool: dict, draft: dict, project: Path, *, runtime=None) -> dict:
    process = (runtime or {}).get("process")
    kind = tool["kind"]
    consumers = [node for node in draft["nodes"] if any(
        use["tool"] == tool["id"] and use["capability"] == "python-interpreter" for use in node["uses"]
    )]
    if kind == "python" or (kind == "command" and consumers):
        from .subject import python_modules

        if any(item["port"] == "function" and not isinstance(item.get("value"), str)
               for node in consumers for item in node["inputs"]):
            return {"code": "software.unsupported", "message": "Cannot freeze a dynamic function name."}
        modules = set(python_modules(draft, tool["id"]))
        if kind == "python":
            if tool.get("entry"):
                return {"code": "software.unsupported", "message": "Cannot verify a console script as a Python interpreter."}
            modules.add(tool["module"])
        command = tool["name"] if kind == "command" else "python3"
        return _probe_python(command, draft["environment"], modules, tool, process=process)
    if kind == "command" and not tool.get("version"):
        if runtime:
            from .preparation import _command_in
            trusted = _command_in(tool["name"], runtime["prefixes"])
            path = shutil.which(tool["name"], path=process.get("PATH", "")) if process else trusted
            if not trusted or not path or Path(path).resolve() != trusted.resolve():
                return {"code": "command.outside", "message": f"Command {tool['name']} is not active in this environment."}
            path = str(trusted)
        else:
            path = shutil.which(tool["name"])
        if path:
            return {"status": "verified", "path": path, "executable": path, "digest": file_digest(path)}
        return {"code": "software.missing", "message": f"Command {tool['name']!r} was not found on PATH."}
    if kind == "archive":
        resource = next(item for item in draft["resources"] if item["id"] == tool["input"])
        found = _bind_resource(resource, project)
        if found.get("status") != "verified":
            return {"code": found["code"], "message": found["message"]}
        prefix = project / found["artifact"]["path"]
        return _entry(tool, draft, prefix, {"status": "verified", "digest": found["digest"],
                                            "prefix": str(prefix)})
    if runtime and kind in ("app", "package") and (kind == "app" or not tool.get("package")):
        resolved = runtime["resolved"]
        groups = [resolved["packages"], *resolved["bundles"]]
        rows = resolved["apps"] if kind == "app" else [r for g in groups for r in g["nodes"]]
        from .preparation import _spec_name
        row = next((r for r in rows if r["name"] == tool["name"]), None)
        if kind == "app" and tool.get("package"):
            row = bundle_member(resolved, tool["name"], tool["package"])
        if not row and kind == "package":
            row = next((r for r in rows if r["name"] == _spec_name(tool["name"])), None)
        if not row or not row.get("prefix") or not Path(row["prefix"]).is_dir():
            return {"code": "software.missing", "message": f"{tool['name']} has no usable installation."}
        if tool.get("version") and not _version_ok(row["version"], tool["version"]):
            return {"code": "software.version", "message": f"{tool['name']} does not satisfy {tool['version']}."}
        identity = {"status": "verified", "prefix": row["prefix"], "version": row["version"],
                    "native": True, "digest": digest_text(canonical(row))}
        if kind == "app" and tool.get("package"):
            libraries = _runtime_libraries(resolved, tool["name"], row)
            if libraries:
                identity["runtime_libraries"] = libraries
        return _entry(tool, draft, row["prefix"], identity)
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


def _probe_python(command, env, modules, tool=None, *, process=None):
    found = shutil.which(command) if process is None else shutil.which(command, path=process.get("PATH", os.defpath))
    process = os.environ if process is None else process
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
            env={**process, **env.get("variables", {})},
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
            "digest": digest, "abi": facts.get("abi") or "", "sources": sources,
            "unavailable": unavailable,
        }
        # Reinstalling the same version can change a worker without changing
        # the interpreter or its console script. Keep the actual import origins.
        if facts["required_origins"]:
            result["required_sources"] = {
                module: {"origin": path, "digest": digest if path in ("built-in", "frozen") else file_digest(path)}
                for module, path in facts["required_origins"].items()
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
    # Content hashes stay compatible with declared downloads. Only a private
    # executable copy also depends on directory structure and executable bits.
    copied = {ref for node in draft.get("nodes", []) if node["provider"] == "calculator"
              for row in node["inputs"] for ref in [row.get("ref"), *(b["ref"] for b in row.get("bindings", []))]}
    for resource in draft.get("resources") or []:
        row = _bind_resource(resource, project)
        if row["status"] == "verified" and f"inputs.{resource['id']}" in copied:
            from .calculator.artifacts import layout_digest
            handle = row["artifact"]
            try:
                handle["layout_sha256"] = layout_digest(project / handle["path"], handle["kind"])
            except (ValueError, OSError) as exc:
                row.update(status="blocked", code="resource.digest", message=str(exc))
        rows.append(row)
        if row["status"] == "verified":
            published[("inputs", resource["id"])] = row["artifact"]
    return rows, published


def _bind_resource(resource: dict, project: Path) -> dict:
    form = resource["form"]
    body = {"id": resource["id"], "form": form, "kind": resource["kind"], "status": "blocked"}
    if form != "path" or resource.get("unpack"):
        from .transport import inspect
        return inspect(resource, project)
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
    if "size" in resource and size != resource["size"]:
        return {**body, "code": "resource.size", "message": f"Size mismatch for input {resource['id']}."}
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


def _content_identity(path: Path, kind: str, *, links=None) -> tuple[str, int]:
    if kind == "file":
        return file_digest(path), path.stat().st_size
    rows = []
    total = 0
    for item in sorted(path.rglob("*")):
        if item.is_symlink():
            if links and item.relative_to(path).as_posix() in links:
                continue  # Calculator already verified the private link map.
            raise OSError(f"symlink in resource tree: {item}")
        if not item.is_file():
            continue
        relative = item.relative_to(path).as_posix()
        digest = file_digest(item)
        size = item.stat().st_size
        total += size
        rows.append({"path": relative, "size": size, "sha256": digest})
    return digest_text(canonical(rows)), total
