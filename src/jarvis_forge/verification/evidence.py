"""Write and read back the local run evidence.

``plan.json`` is sealed before dispatch. ``result.json`` is sealed after the
graph finishes. A run without ``completion.json`` cannot be read back.
Evidence files are addressed relative to the archive directory.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from threading import Lock

from .archive import COPIED, _load, archive_files, load_archive
from .checkpoint import files_for_attempt
from .layout import attempt_path
from .errors import Diagnostic, Location, VerificationError
from .identity import digest_matches, seal
from .observers import aggregate, evaluate, observer_for
from .schemaio import validate_execution
from .values import get_pointer, is_published, published_value


class EventLog:
    def __init__(self, path: Path, run_id: str, *, resume: bool = False):
        self.path = path
        self.run_id = run_id
        self._lock = Lock()
        self.seq = 0
        path.parent.mkdir(parents=True, exist_ok=True)
        if resume and path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.seq += 1
        else:
            path.write_text("", encoding="utf-8")

    def emit(self, **fields):
        with self._lock:
            self._emit(**fields)

    def _emit(self, **fields):
        self.seq += 1
        event = {
            "schema": "jforge.event/1",
            "run": self.run_id,
            "seq": self.seq,
            "time": datetime.now(timezone.utc).isoformat(),
            **fields,
        }
        problems = validate_execution(event, "execution-event")
        if problems:
            raise VerificationError([Diagnostic(
                "plan.internal",
                "Event failed its schema: " + problems[0],
                Location("events.jsonl", self.seq, 1),
            )])
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n")


def build_result(draft: dict, frozen: dict, graph: dict, *, run_id: str, run_dir=None) -> dict:
    require = (draft.get("execution") or {}).get("require", "passed")
    cases = []
    for case in draft["cases"]:
        for variant in case["variants"]:
            cases.append(_case(case, variant, graph, require, frozen))
    artifacts = _artifacts(graph, frozen, run_dir)
    subject = _subject(frozen["bindings"])
    summary = _summary(cases, graph["nodes"])
    return seal({
        "schema": "jforge.result/1",
        "run_id": run_id,
        "plan_digest": frozen["digest"],
        "subject": subject,
        "environment": frozen["environment"],
        "context": _context(draft, require),
        "cases": cases,
        "artifacts": artifacts,
        "summary": summary,
    })


def _context(draft: dict, require: str) -> dict:
    body = {
        "record": draft["source"]["name"],
        "revision": draft["source"]["revision"],
        "plan": draft["selection"]["plan"],
        "selection": draft["selection"]["cases"],
        "require": require,
    }
    if draft["selection"].get("partial"):
        body["diagnostic"] = True
    return body


def write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(document, sort_keys=True, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def commit_result(run_dir: Path, result: dict, plan_digest: str | None = None) -> None:
    schema = "execution-result" if plan_digest else "playlist-result"
    problems = validate_execution(result, schema)
    if problems or not digest_matches(result):
        raise VerificationError([Diagnostic(
            "plan.internal",
            "Result failed its schema: " + (problems[0] if problems else "digest"),
            Location("result.json", 1, 1),
        )])
    write_json(run_dir / "result.json", result)
    mark = {
        "schema": "jforge.completion/1",
        "run_id": result["run_id"],
        "plan_digest": plan_digest,
        "result_digest": result["digest"],
        "files": archive_files(run_dir, result),
    }
    # Only publish a completion mark for evidence that the offline reader accepts.
    _load(run_dir, build_result, pending=mark)
    write_json(run_dir / "completion.json", mark)


def read_result(directory, *, children=None) -> dict:
    """Check the sealed record or playlist and rederive its conclusions offline."""
    return load_archive(Path(directory), build_result, children=children)


def _case(case: dict, variant: dict, graph: dict, require: str, frozen: dict) -> dict:
    plan_digest = frozen["digest"]
    target = variant["target"]
    state = graph["nodes"].get(target) or graph["boundaries"].get(target) or {
        "status": "blocked",
        "attempt": 0,
        "diagnostics": [{"code": "module.blocked", "message": f"Target {target!r} did not run."}],
        "inputs": {},
        "capability": "",
    }
    observer = observer_for(state.get("capability", ""))
    execution = observer.execution(state)
    selected = set(variant["instances"].values())
    assertions = []
    for path, member in graph["nodes"].items():
        if path in selected:
            if path == target and case.get("native"):
                name = case["native"]
                rows = member.get("outputs", {}).get("results", {})
                member = {**member, "outputs": {"results": {name: rows[name]} if name in rows else {}}}
            assertions.extend(observer_for(member["capability"]).assertions(member))
    observations = _observations(variant["observe"], graph["published"])
    if case.get("native") and execution == "succeeded":
        name = case["native"]
        native = state["outputs"]["results"].get(name)
        if native is None:
            observations["native_status"] = {"source": target, "value": None, "missing": True}
        else:
            observations["native_status"] = {"source": target, "value": native["status"]}
            phases = native["phases"]
            observations["duration"] = {"source": target, "unit": "s",
                                        "value": sum(p["duration"] for p in phases if not p.get("subtest"))}
            assertions[-1].update(start=phases[0]["start"], stop=phases[-1]["stop"],
                                  reason=next((p["reason"] for p in phases if p["reason"]), ""))
    missing = any(not is_published(graph["published"], item["ref"]) for item in variant["evidence"])
    refs = {name: row["observations"] for name, rows in frozen.get("reference_values", {}).items()
            for row in rows if row["case"] == case["id"] and row["variant"] == variant["key"]}
    verdict, problem = evaluate(execution, assertions, require, observations, missing, refs)
    body = {
        "case": case["id"],
        "variant": variant["key"],
        "target": target,
        "execution": execution,
        "verdict": verdict,
        "assertions": assertions,
        "observations": observations,
        "evidence": _evidence(variant.get("evidence") or [], state),
        "origin": {
            "instance": target,
            "attempt": state.get("attempt", 0),
            "plan_digest": plan_digest,
        },
        "native": state.get("status", "failed"),
    }
    reused = {name: item["origin"] for name, item in graph["nodes"].items()
              if name in selected and item.get("origin", "").startswith(COPIED)}
    if reused:
        body["origin"]["reused"] = reused
    if verdict == "failed":
        diagnostic = problem or (state.get("diagnostics") or [{}])[0]
        error = {
            "code": diagnostic.get("code", "module.failed"),
            "message": diagnostic.get("message", "The case failed."),
        }
        source = state.get("blocked_by") or diagnostic.get("source")
        if source:
            error["source"] = source
        body["error"] = error
    return body


def _observations(specs, published) -> dict:
    found = {}
    for spec in specs:
        item = {"source": spec.get("from", "")}
        if "unit" in spec:
            item["unit"] = spec["unit"]
        if "compare" in spec:
            item["compare"] = spec["compare"]
        ref = spec.get("from", "")
        if not ref or not is_published(published, ref):
            item["value"] = None
            item["missing"] = True
        else:
            value = published_value(published, ref)
            try:
                item["value"] = get_pointer(value, spec.get("pointer", ""))
                if "uncertainty_pointer" in spec:
                    item["uncertainty"] = get_pointer(value, spec["uncertainty_pointer"])
            except (KeyError, IndexError, TypeError, ValueError):
                item.setdefault("value", None)
                item["missing"] = True
        found[spec["name"]] = item
    return found


def _evidence(specs, state: dict) -> list:
    rows = [{"ref": item["ref"]} for item in specs if item.get("ref")]
    if state.get("log"):
        rows.append({"log": state["log"]})
    return rows


def _subject(bindings: dict) -> dict:
    chosen = None
    for binding in bindings.values():
        if binding.get("role") == "subject":
            chosen = binding
            break
    if chosen is None:
        return {"status": "missing"}
    body = {
        "id": chosen["id"],
        "role": chosen.get("role", "subject"),
        "kind": chosen.get("kind", ""),
        "name": chosen.get("name", ""),
        "status": chosen.get("status", "blocked"),
    }
    for key in ("version", "digest", "executable", "origin"):
        if chosen.get(key):
            body[key] = chosen[key]
    return body


def _summary(cases: list, nodes: dict) -> dict:
    counts = {"passed": 0, "failed": 0, "reported": 0}
    executions = {"succeeded": 0, "failed": 0, "blocked": 0, "cancelled": 0, "interrupted": 0}
    for case in cases:
        counts[case["verdict"]] = counts.get(case["verdict"], 0) + 1
        executions[case["execution"]] = executions.get(case["execution"], 0) + 1
    return {
        "status": aggregate([c["verdict"] for c in cases] + [
            node["status"] for node in nodes.values() if node["status"] in {"interrupted", "cancelled"}
        ]),
        "cases": len(cases),
        "modules": len(nodes),
        "passed": counts["passed"],
        "failed": counts["failed"],
        "reported": counts["reported"],
        "blocked": executions["blocked"],
        "cancelled": executions["cancelled"],
        "interrupted": executions["interrupted"],
    }


def _artifacts(graph, frozen, run_dir):
    rows = ["plan.json", "metadata.json", "events.jsonl", "result.json"]
    for module in frozen["modules"]:
        state = graph["nodes"][module["instance"]]
        for number in range(1, state["attempt"] + 1):
            path = attempt_path(module["directory"], number)
            rows.extend((path / name).as_posix() for name in files_for_attempt(Path(run_dir) / path))
    return rows
