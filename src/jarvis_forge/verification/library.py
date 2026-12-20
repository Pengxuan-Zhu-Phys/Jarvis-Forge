"""Read-only project history and reports. Archive validation precedes rendering."""

from __future__ import annotations

import csv
import html
import io
import json

from ..storage import ForgeError
from .errors import VerificationError
from .evidence import read_result
from .sessions import find_run, list_runs, project_root


def _cases(body, case=None, item=None):
    if "members" in body:
        raise ForgeError("Select a record run id from the playlist.")
    return [row for row in body["cases"] if (case is None or row["case"] == case)
            and (item is None or item in row["observations"])]


def step_results(directory, result, *, step=None, capability=None):
    """Read only responses covered by the already verified result."""
    from .checkpoint import checked_file
    from .identity import strict_loads
    from .layout import attempt_path
    plan = strict_loads(checked_file(directory, "plan.json").read_text())
    for module in plan["modules"]:
        if capability and module["capability"] != capability:
            continue
        if step and step != module["instance"]:
            continue
        number = 1
        while True:
            path = attempt_path(module["directory"], number)
            if (path / "outcome.json").as_posix() not in result["artifacts"]:
                break
            relative = (path / "response.json").as_posix()
            number += 1
            if relative not in result["artifacts"]:
                continue
            response = strict_loads(checked_file(directory, relative).read_text())
            if response["status"] == "succeeded":
                outputs = response["outputs"]
                yield {"instance": module["instance"], "capability": module["capability"],
                       "attempt": number - 1, **{k: outputs[k] for k in ("metrics", "measurements", "exit", "receipt")
                                                if k in outputs}}


def history(cwd, *, record=None, plan=None, case=None, item=None, step=None):
    root = project_root(cwd)
    if root is None:
        raise ForgeError("Run history from a verification project.")
    found = []
    for entry in list_runs(cwd):
        if not entry.get("record_path") or (record is not None and record != entry["record"]):
            continue
        if plan is not None and plan != entry["plan"]:
            continue
        folder = root / ".jforge/runs"
        if entry.get("parent"):
            folder = folder / entry["parent"] / "children"
        row = {k: entry[k] for k in ("run_id", "record", "plan", "diagnostic", "status")}
        try:
            body = read_result(folder / entry["directory"])
        except VerificationError as exc:
            found.append({**row, "valid": False, "status": "unverified", "reason": str(exc)})
            continue
        cases = _cases(body, case, item)
        if not cases:
            continue
        row.update(valid=True, digest=body["digest"], cases=len(cases))
        if step:
            row["steps"] = list(step_results(folder / entry["directory"], body, step=step))
            if not row["steps"]:
                continue
        if case or item:
            row["measurements"] = [
                {"case": c["case"], "variant": c["variant"], "verdict": c["verdict"],
                 "observations": {name: obs for name, obs in c["observations"].items()
                                  if item is None or item == name}}
                for c in cases]
        found.append(row)
    return found


def report(cwd, identifier, *, case=None):
    try:
        path = find_run(cwd, identifier)
        if path is None:
            raise ForgeError(f"No verification run {identifier!r}.")
        body = read_result(path)
    except VerificationError as exc:
        raise ForgeError(str(exc)) from exc
    selected = _cases(body, case)
    if not selected:
        raise ForgeError(f"This record has no case {case!r}.")
    return {"schema": "jforge.record-report/1", "run_id": body["run_id"],
            "source_digest": body["digest"], "context": body["context"], "subject": body["subject"],
            "environment": body["environment"], "run_summary": body["summary"],
            "filter": case, "cases": selected}


def _rows(view):
    yield ("Case", "Variant", "Execution", "Verdict", "Item", "Value", "Unit", "Error")
    for row in view["cases"]:
        for name, measurement in row["observations"].items() or [("", {})]:
            value = json.dumps(measurement["value"], ensure_ascii=False, sort_keys=True) if "value" in measurement else ""
            yield (row["case"], row["variant"], row["execution"], row["verdict"], name, value,
                   measurement.get("unit", ""), row.get("error", {}).get("message", ""))


def render(view, fmt):
    if fmt == "json":
        return json.dumps(view, indent=2, ensure_ascii=False, allow_nan=False)
    if fmt == "csv":
        output = io.StringIO(newline="")
        writer = csv.writer(output, lineterminator="\n")
        writer.writerows(_rows(view))
        return output.getvalue().rstrip("\n")
    if fmt != "md":
        raise ForgeError("Choose --format json, md or csv.")
    def escape(value):
        return html.escape(str(value)).replace("|", "&#124;").replace("\r", "").replace("\n", "<br>")
    lines = [f"# {escape(view['context']['record'])}", "", f"Run {escape(view['run_id'])}", ""]
    for index, row in enumerate(_rows(view)):
        lines.append("| " + " | ".join(map(escape, row)) + " |")
        if not index:
            lines.append("| " + " | ".join("---" for _ in row) + " |")
    return "\n".join(lines)
