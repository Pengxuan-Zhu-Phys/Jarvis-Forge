"""Reuse only explicitly deterministic producers with independently checked evidence."""

from __future__ import annotations

import os
from pathlib import Path
import platform
import shutil
import tempfile

from .adapters.protocol import result_document, write_json
from .checkpoint import checked_file
from .errors import VerificationError
from .identity import canonical, digest_text, file_digest, strict_loads
from .layout import attempt_path
from .plan_links import boundary_members


def key_for(call, node, draft, prepared, predecessors):
    """Refuse undecidable external effects, control dependencies and measurements."""
    if (node.get("reuse") is not True or predecessors or call["attempt"] != 1
            or node["capability"] not in {"command.json", "command.run", "python.call"}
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
    # Never write the process environment to the archive. A change to an
    # unclassified variable conservatively requires a fresh execution.
    process = {**(call["process"] or os.environ), **call["variables"]}
    return digest_text(canonical({
        "version": 1,
        "record": [draft["source"]["path"], draft["source"]["name"], draft["source"]["revision"]],
        "instance": node["path"], "contract": call["contract"], "implementation": call["implementation"],
        "inputs": call["inputs"], "origins": call["origins"],
        "tools": {use["slot"]: prepared["bindings"][use["tool"]] for use in node["uses"]},
        "environment": prepared["environment"], "process": process,
        "machine": [platform.system(), platform.release(), platform.machine(), platform.node()],
        "execution": draft["execution"], "resources": node.get("resources"),
        "timeout": node.get("timeout_seconds"),
    }))


def stamp(outcome, directory, key):
    if not key or (outcome.get("response") or {}).get("status") != "succeeded":
        return
    path = directory / "producer.json"
    write_json(path, {"schema": "jforge.producer/1", "key": key})
    outcome.setdefault("artifacts", {})[path.name] = file_digest(path)


def _read(root, name):
    return strict_loads(checked_file(root, name).read_text(encoding="utf-8"))


def _origins(project, record):
    from .sessions import list_runs

    for row in reversed(list_runs(project)):
        if row["record_path"] != record or row.get("status") not in {"passed", "reported"}:
            continue
        path = project / ".jforge/runs"
        if row.get("parent"):
            path = path / row["parent"] / "children"
        yield path / row["directory"]


def restore(call, request, draft, key):
    """Only use a direct, completed producer, never an earlier replay."""
    from .evidence import read_result

    if not key:
        return None
    for source in _origins(Path(call["project"]), draft["source"]["path"]):
        try:
            plan = _read(source, "plan.json")
            module = next((m for m in plan["modules"] if m["instance"] == call["instance"]), None)
            if not module:
                continue
            relative = attempt_path(module["directory"], 1)
            if not relative.is_relative_to("modules") or ".." in relative.parts:
                continue
            proof_path = (relative / "producer.json").as_posix()
            proof = _read(source, proof_path)
            if proof != {"schema": "jforge.producer/1", "key": key}:
                continue
            result = read_result(source)
            if (result["summary"]["status"] not in {"passed", "reported"}
                    or proof_path not in result["artifacts"]):
                continue
            old = source / relative
            saved = _read(old, "response.json")
            if saved["status"] != "succeeded" or saved.get("origin", "").startswith("jforge-reuse:"):
                continue
            original = _read(old, "request.json")
            if any(original[k] != request[k] for k in ("inputs", "contract", "implementation", "uses", "instance")):
                continue
            return _copy(source, relative, result, call, request, saved, key)
        except (VerificationError, OSError, TypeError, ValueError, AttributeError, KeyError, IndexError):
            # Missing or damaged archives never become input to a new run.
            continue
    return None


def _copy(source, relative_path, result, call, request, saved, key):
    old = source / relative_path
    target = Path(call["directory"])
    target.parent.mkdir(parents=True, exist_ok=True)
    outputs = saved["outputs"]
    origin = f"jforge-reuse:{result['run_id']}:{result['digest']}:{call['instance']}:1"
    artifacts = {}
    with tempfile.TemporaryDirectory(dir=target.parent) as stage:
        folder = Path(stage) / "receipt"
        folder.mkdir()
        for name, item in outputs.get("files", {}).items():
            relative = f"work/{name}"
            src = checked_file(old, relative)
            dest = folder / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            if file_digest(dest) != item["sha256"] or dest.stat().st_size != item["size"]:
                raise ValueError("Producer output changed during reuse.")
            artifacts[relative] = item["sha256"]
        if "document" in outputs:
            doc = outputs["document"]
            name = Path(doc["path"]).relative_to(relative_path / "work").as_posix()
            if name not in outputs["files"] or doc["sha256"] != outputs["files"][name]["sha256"]:
                raise ValueError("Document is not a published output.")
            doc["path"] = (target / "work" / name).relative_to(call["run_dir"]).as_posix()
            doc["uri"] = "artifact://" + doc["path"]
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
