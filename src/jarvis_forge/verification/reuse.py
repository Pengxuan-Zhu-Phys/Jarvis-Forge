"""Reuse only explicitly deterministic producers with independently checked evidence."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import shutil
import tempfile
import threading

from .adapters.protocol import result_document, write_json
from .archive import COPIED
from .checkpoint import checked_file
from .errors import VerificationError
from .identity import canonical, digest_bytes, digest_text, file_digest, strict_loads
from .layout import attempt_path
from .plan_links import boundary_members


def _environment(prepared, consumers, *, primary):
    """Project the frozen binding onto the producer and its upstream tools.

    The archive still pins the whole plan. An isolated command consumes its
    own environment in full, including libraries not named in the record.
    """
    environment = prepared["environment"]
    managed = environment.get("managed")
    resolved = prepared.get("resolved")
    if managed and "primary" in managed:
        tools = {key: value for key, value in managed["tools"].items() if key in consumers}
        if not primary and consumers <= tools.keys():
            return {"status": environment["status"], "managed": {"tools": tools}}
        managed = managed["primary"]
        environment = {**environment, "managed": managed, "tools": tools}
    if not managed or not resolved:
        return environment
    omitted = {row["name"] for key, row in prepared["bindings"].items()
               if key not in consumers and row["kind"] == "app" and row["role"] == "subject"}
    apps = resolved.get("apps", [])
    if not any(item["name"] in omitted for item in apps):
        return environment
    remaining = {**resolved, "apps": [item for item in apps if item["name"] not in omitted]}
    context = {**managed, "identity": digest_text(canonical(remaining))}
    return {**environment, "managed": context}


def key_for(call, node, draft, prepared, predecessors, states=None, graph=None, *, timeout):
    """Reuse only explicit deterministic chains, never measurements."""
    if (node.get("reuse") is not True or call["attempt"] != 1
            or not (node.get("reproducible") or _recipe(node) or node["provider"] == "forge"
                    and node["capability"] in {"command.json", "command.run", "python.call", "bench.step"})
            or prepared["environment"]["status"] != "verified"
            or prepared["environment"].get("executor")):
        return None
    for case in draft["cases"]:
        for variant in case["variants"]:
            if variant["target"] == node["path"]:
                return None
            if node["path"] in variant["instances"].values() and variant["key"].startswith("repeat="):
                return None
    members = boundary_members(draft)
    for boundary in draft.get("boundaries", []):
        if (node["path"] in members[boundary["path"]]
                and boundary.get("reuse") is not True):
            return None
    # A control edge also contributes its entire upstream computation, even
    # when no value from it appears among this invocation's arguments.
    parents = {}
    todo = list(predecessors)
    nodes = {n["path"]: n for n in draft["nodes"]}
    while todo:
        path = todo.pop()
        if path in parents:
            continue
        if path in members:
            todo.extend(members[path])
            continue
        if path not in nodes or not (states or {}).get(path):
            return None
        parent = nodes[path]
        if not (parent.get("reproducible") or parent.get("reuse")):
            return None
        state = states[path]
        parents[path] = {"implementation": prepared["implementations"][path],
                         "descriptor": parent["descriptor_digest"], "inputs": state["inputs"],
                         "outputs": state["outputs"],
                         "tools": [prepared["bindings"][use["tool"]] for use in parent["uses"]]}
        todo.extend(graph[path])
    # Never write the process environment to the archive. A change to an
    # unclassified variable conservatively requires a fresh execution.
    process = {**(call["process"] or os.environ), **call["variables"]}
    consumers = {use["tool"] for path in [node["path"], *parents] for use in nodes[path]["uses"]}
    environment = _environment(prepared, consumers, primary=not node["uses"])
    return digest_text(canonical({
        "version": 3, "upstream": parents,
        "record": [draft["source"]["path"], draft["source"]["name"], draft["source"]["revision"]],
        "instance": node["path"], "contract": call["contract"], "implementation": call["implementation"],
        "inputs": call["inputs"], "origins": call["origins"],
        "tools": {use["slot"]: prepared["bindings"][use["tool"]] for use in node["uses"]},
        "environment": environment, "process": process,
        "machine": [platform.system(), platform.release(), platform.machine(), platform.node()],
        "execution": draft["execution"], "resources": node.get("resources"),
        "timeout": timeout,
    }))


def stamp(outcome, directory, key):
    if not key or (outcome.get("response") or {}).get("status") != "succeeded":
        return
    path = directory / "producer.json"
    write_json(path, {"schema": "jforge.producer/1", "key": key})
    outcome.setdefault("artifacts", {})[path.name] = file_digest(path)


def _read(root, name):
    return strict_loads(checked_file(root, name).read_text(encoding="utf-8"))


class Archives:
    """The earlier runs of one record, listed once for all steps of a run.

    Steps that run at the same time share it.
    """

    def __init__(self, project, record):
        self.project, self.record = project, record
        self._lock = threading.Lock()
        self._sources = None

    def sources(self, allowed):
        """The runs with one of these states, latest first."""
        from .sessions import list_runs

        with self._lock:
            if self._sources is None:
                runs = Path(self.project) / ".jforge/runs"
                self._sources = [
                    _Source((runs / row["parent"] / "children" if row.get("parent") else runs) / row["directory"],
                            row.get("status"))
                    for row in reversed(list_runs(Path(self.project))) if row["record_path"] == self.record]
        return [source for source in self._sources if source.status in allowed]


class _Source:
    """One earlier run. A complete check reads every file of the run, so it happens once."""

    def __init__(self, root, status):
        self.root, self.status = root, status
        self._lock = threading.Lock()
        self._modules = self._result = None
        self._checked = False
        self.files = self.plan = None  # Known after the check.

    def directory(self, instance):
        """Where the plan put this step. Nothing is verified yet."""
        with self._lock:
            if self._modules is None:
                self._modules = {}  # A plan that cannot be read offers nothing to the other steps either.
                self._modules = {row["instance"]: row["directory"] for row in _read(self.root, "plan.json")["modules"]}
        return self._modules.get(instance)

    def check(self):
        """Return the result after a complete check of the run."""
        from .evidence import read_result

        with self._lock:
            if not self._checked:
                self._checked = True
                result = read_result(self.root)
                self.files = _read(self.root, "completion.json")["files"]
                if self.status not in {"passed", "reported"}:
                    self.plan = _read(self.root, "plan.json")
                self._result = result
        if self._result is None:
            raise ValueError("The earlier run is damaged.")
        return self._result

    def document(self, name):
        """Read a file of the checked run, which must still be the file that was checked."""
        content = checked_file(self.root, name).read_bytes()
        if digest_bytes(content) != self.files.get(name):
            raise ValueError(f"{name} changed after the check.")
        return strict_loads(content.decode("utf-8"))


def _recipe(node):
    if node.get("provider") == "calculator" and node.get("capability") == "step":
        return next((row["value"]["recipe"] for row in node["inputs"] if row["port"] == "layout"), None)
    return None


def _recoverable(plan, result, instance, coordinates, recipe=None):
    """A failed gather permits recovery only from other successful members.

    Fail closed for unrelated failures, assertion failures and incomplete
    evidence. The archived and current producer must have the same coordinates.
    A cancellation says nothing about a producer that had already succeeded.
    """
    status = result["summary"]["status"]
    failures = [case for case in result["cases"] if case["verdict"] not in {"passed", "reported"}
                and not (case["execution"] == "cancelled" and all(row["passed"] for row in case["assertions"]))]
    if status == "cancelled" and not failures:
        return True
    if not (coordinates or recipe) or status not in {"failed", "cancelled"}:
        return False
    members = {n["path"]: n.get("foreach", []) for n in plan["draft"]["nodes"]}
    if members.get(instance) != (coordinates or []):
        return False
    for case in failures:
        source = case.get("error", {}).get("source")
        if recipe and not coordinates:
            # Independent explicit invocations of the same recipe have no batch axis.
            other = next((n for n in plan["draft"]["nodes"] if n["path"] == source), {})
            if (_recipe(other) != recipe or other.get("foreach") or
                    source.rpartition("/")[0] == instance.rpartition("/")[0]):
                return False
            continue
        other = members.get(source, [])
        if not any(a["group"] == b["group"] and a["axis"] == b["axis"] and a["index"] != b["index"]
                   for a, b in zip(coordinates, other)):
            return False
    return bool(failures)


def restore(call, request, draft, key, archives):
    """Only use a direct, completed producer, never an earlier replay."""
    if not key:
        return None
    node = next(n for n in draft["nodes"] if n["path"] == call["instance"])
    coordinates = node.get("foreach")
    allowed = {"passed", "reported", "cancelled"}
    if coordinates or _recipe(node):
        allowed.add("failed")
    for source in archives.sources(allowed):
        try:
            directory = source.directory(call["instance"])
            if not directory:
                continue
            relative = attempt_path(directory, 1)
            if not relative.is_relative_to("modules") or ".." in relative.parts:
                continue
            proof_path = (relative / "producer.json").as_posix()
            # A run made with another key does not need the complete check.
            if _read(source.root, proof_path) != {"schema": "jforge.producer/1", "key": key}:
                continue
            result = source.check()
            # The files of this step can have changed since another step caused the check.
            _, saved, original, _ = (source.document((relative / name).as_posix()) for name in (
                "producer.json", "response.json", "request.json", "outcome.json"))
            if (result["summary"]["status"] not in {"passed", "reported"}
                    and not _recoverable(source.plan, result, call["instance"], coordinates, _recipe(node))):
                continue
            if saved["status"] != "succeeded" or saved.get("origin", "").startswith(COPIED):
                continue
            if any(original[k] != request[k] for k in ("inputs", "contract", "implementation", "uses", "instance")):
                continue
            return _copy(source, relative, result, call, request, saved, key)
        except (VerificationError, OSError, TypeError, ValueError, AttributeError, KeyError, IndexError):
            # Missing or damaged archives never become input to a new run.
            continue
    return None


def _copy(source, relative_path, result, call, request, saved, key):
    old = source.root / relative_path
    target = Path(call["directory"])
    target.parent.mkdir(parents=True, exist_ok=True)
    outputs = saved["outputs"]
    origin = f"jforge-reuse:{result['run_id']}:{result['digest']}:{call['instance']}:1"
    artifacts = {}
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        folder = Path(stage) / "receipt"
        folder.mkdir()
        from .adapters import adapter_for
        adapter = adapter_for(call["contract"])
        if hasattr(adapter, "restore_saved"):
            outputs, artifacts = adapter.restore_saved(old, folder, (source.root, source.files), outputs, call)
        files = dict(outputs.get("files", {}))
        for doc in (() if hasattr(adapter, "restore_saved") else outputs.values()):
            if not isinstance(doc, dict) or not str(doc.get("uri", "")).startswith("artifact://"):
                continue
            name = Path(doc["path"]).relative_to(relative_path / "work").as_posix()
            if (relative_path / "work" / name).as_posix() not in source.files:
                raise ValueError("Producer did not archive its output.")
            if name in files and files[name]["sha256"] != doc["sha256"]:
                raise ValueError("Inconsistent producer document.")
            files[name] = doc
            doc["path"] = (target / "work" / name).relative_to(call["run_dir"]).as_posix()
            doc["uri"] = "artifact://" + doc["path"]
        for name, item in files.items():
            relative = f"work/{name}"
            src = checked_file(old, relative)
            dest = folder / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            if file_digest(dest) != item["sha256"] or dest.stat().st_size != item["size"]:
                raise ValueError("Producer output changed during reuse.")
            artifacts[relative] = item["sha256"]
        response = result_document(request, "succeeded", outputs, [])
        response["origin"] = origin
        write_json(folder / "request.json", request)
        write_json(folder / "response.json", response)
        write_json(folder / "reuse.json", {"schema": "jforge.reuse/1", "key": key, "origin": origin})
        artifacts["reuse.json"] = file_digest(folder / "reuse.json")
        (folder / "stdout.log").write_text(f"Reused producer {origin}\n", encoding="utf-8")
        (folder / "stderr.log").touch()
        folder.rename(target)
    return {"started": True, "returncode": 0, "killed": None,
            "response": response, "artifacts": artifacts}


def carry(call, request, draft, follows, predecessors):
    """Take a finished step from the cancelled run that this run continues.

    The user named that run, so no reuse declaration or key is needed. A step
    whose inputs or predecessors were produced again is executed again.
    """
    name = call["instance"]
    relative = follows["finished"].get(name)
    members = boundary_members(draft)
    needed = {leaf for path in predecessors for leaf in members.get(path, {path})}
    if relative is None or not needed <= follows["carried"].keys():
        return None
    root, result = follows["root"], follows["result"]
    old, target = root / relative, Path(call["directory"])
    # A retried step moves: its files came from a later attempt.
    here = target.relative_to(call["run_dir"]).as_posix()
    moved = {**{follows["finished"][step].as_posix(): path for step, path in follows["carried"].items()},
             relative.as_posix(): here}
    original, saved = _read(old, "request.json"), _read(old, "response.json")
    if any(_moved(original[key], moved) != request[key]
           for key in ("inputs", "contract", "implementation", "uses", "instance")):
        return None
    origin = saved.get("origin") or f"jforge-resume:{result['run_id']}:{result['digest']}:{name}:{original['attempt']}"
    artifacts = {}
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=target.parent) as stage:
            folder = Path(stage) / "receipt"
            folder.mkdir()
            from .adapters import adapter_for
            adapter = adapter_for(call["contract"])
            if hasattr(adapter, "restore_saved"):  # Also recreates empty directories.
                artifacts = adapter.restore_saved(old, folder, (root, result["artifacts"]), {}, call)[1]
            for item, digest in _read(old, "outcome.json")["files"].items():
                if item in artifacts or item in {"request.json", "response.json", "producer.json"}:
                    continue
                source, copy = checked_file(old, item), folder / item
                copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, copy)
                shutil.copymode(source, copy)
                if file_digest(copy) != digest:
                    raise ValueError(f"{item} changed.")
                if item not in {"stdout.log", "stderr.log"}:
                    artifacts[item] = digest
            if not saved.get("origin"):
                write_json(folder / "reuse.json", {"schema": "jforge.reuse/1", "origin": origin})
                artifacts["reuse.json"] = file_digest(folder / "reuse.json")
            response = result_document(request, "succeeded", _moved(saved["outputs"], moved), saved["diagnostics"])
            response["origin"] = origin
            write_json(folder / "request.json", request)
            write_json(folder / "response.json", response)
            folder.rename(target)
    except (OSError, ValueError) as exc:
        # Never repeat finished work silently because a copy failed.
        return {"started": False, "diagnostics": [{
            "code": "resume.copy", "message": f"Cannot take over the finished step {name!r}: {exc}"}]}
    follows["carried"][name] = here
    return {"started": True, "returncode": 0, "killed": None, "response": response, "artifacts": artifacts}


def _moved(value, moved):
    """Point artifact paths at the attempt that now holds them."""
    if isinstance(value, dict):
        return {key: _moved(item, moved) for key, item in value.items()}
    if isinstance(value, list):
        return [_moved(item, moved) for item in value]
    if isinstance(value, str) and "/" in value:
        scheme = "artifact://" if value.startswith("artifact://") else ""
        parts = value[len(scheme):].split("/")
        if new := moved.get("/".join(parts[:3])):
            return scheme + "/".join([new, *parts[3:]])
    return value
