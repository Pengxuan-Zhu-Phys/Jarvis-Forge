"""Build one reader-facing account of a checked record for the web and print."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import re

from ..storage import ForgeError
from .checkpoint import checked_file
from .identity import digest_bytes, strict_loads
from .layout import attempt_path
from .values import get_pointer


_FIELD = re.compile(r"\{([^{}]+)\}")


def validate_metrics(case):
    if "series" in case:
        series = case["series"]
        if (not isinstance(series, dict) or set(series) != {"rows", "x", "y", "expected", "actual", "error"}
                or not all(isinstance(s, str) and s.strip() for s in series.values())
                or not isinstance(case.get("metrics"), dict) or series["rows"] not in case["metrics"]):
            raise ForgeError("Specify a measurement series with rows, x, y, expected, actual and error.")
    if not case.keys() & {"artifact", "step", "metrics", "observed"}:
        return
    asset, metrics = case.get("artifact"), case.get("metrics")
    if (("step" in case) == ("artifact" in case) or not isinstance(metrics, dict) or not metrics
            or (asset and (not asset.endswith(".json") or "\\" in asset
                           or set(asset.split("/")) & {"", ".", ".."}))):
        raise ForgeError("Specify a relative JSON artifact or a step and its metric labels.")
    for label, field in metrics.items():
        if isinstance(field, dict):
            if set(field) != {"path", "reduce"} or field["reduce"] not in ("count", "min", "max", "first_line"):
                raise ForgeError("Use a metric path with count, min, max or first_line.")
            field = field["path"]
        if not isinstance(label, str) or not label.strip() or not isinstance(field, str) or not field.startswith("/"):
            raise ForgeError("Specify a metric label and a JSON pointer.")
    if "observed" in case:
        fields = _FIELD.findall(case["observed"])
        if set(fields) != metrics.keys() or any(c in _FIELD.sub("", case["observed"]) for c in "{}"):
            raise ForgeError("Reference each metric by its exact label in the observed text.")


def _extract(payload, field):
    if isinstance(field, str):
        return get_pointer(payload, field)
    value = get_pointer(payload, field["path"])
    op = field["reduce"]
    if op == "first_line" and isinstance(value, str):
        return value.strip().splitlines()[0].strip()
    if op == "count" and isinstance(value, (str, dict, list)):
        return len(value)
    if op in ("min", "max") and isinstance(value, list) and all(type(v) in (int, float) for v in value):
        return (min if op == "min" else max)(value)
    raise ValueError(f"Unexpected value for {op}")


class Evidence:
    """Only project files in the completion seal, scoped to this variant and attempt."""

    def __init__(self, root, view):
        self.root, self.view = root, view
        mark = strict_loads(checked_file(root, "completion.json").read_text(encoding="utf-8"))
        if mark["result_digest"] != view["source_digest"]:
            raise ForgeError("The report source changed during export.")
        self.files = mark["files"]
        self.plan = strict_loads(self.read("plan.json"))
        self.paths = {m["instance"]: m["directory"] for m in self.plan["modules"]}
        self.variants = {(c["id"], v["key"]): (c, v) for c in self.plan.get("draft", {}).get("cases", [])
                         for v in c["variants"]}
        self.events = defaultdict(list)
        if "events.jsonl" in self.files:
            for line in self.read("events.jsonl").splitlines():
                if line.strip():
                    event = strict_loads(line)
                    self.events[event["instance"]].append(event)

    def read(self, relative):
        if relative not in self.files:
            raise ForgeError(f"No archived output for {relative}.")
        content = checked_file(self.root, relative).read_bytes()
        if digest_bytes(content) != self.files[relative]:
            raise ForgeError(f"Archived output changed: {relative}.")
        return content.decode("utf-8")

    def metrics(self, spec, sources):
        measured = {}
        for row in self.view["cases"]:
            key = row["case"], row["variant"]
            rule = spec.get("cases", {}).get(key[0], {})
            if "metrics" not in rule or row["execution"] != "succeeded":
                continue
            if "step" in rule:
                instance = self.variants[key][1]["instances"].get(rule["step"])
                events = self.events.get(instance)
                if not events or events[-1]["status"] != "succeeded" or instance not in self.paths:
                    raise ForgeError(f"No completed step {rule['step']} in case {key[0]}.")
                attempt = attempt_path(self.paths[instance], events[-1]["attempt"])
                relative = (attempt / "response.json").as_posix()
                payload = strict_loads(self.read(relative))["outputs"]
            else:
                origin = row["origin"]
                attempt = attempt_path(self.paths[origin["instance"]], origin["attempt"])
                relative = (attempt / "work" / rule["artifact"]).as_posix()
                payload = strict_loads(self.read(relative))
            values = {}
            for label, field in rule["metrics"].items():
                try:
                    values[label] = _extract(payload, field)
                except (TypeError, KeyError, IndexError, ValueError) as exc:
                    raise ForgeError(f"Missing or invalid metric {label} in {relative}.") from exc
            measured[key] = values
            sources.append({"run_id": self.view["run_id"], "case": key[0], "variant": key[1],
                            "path": relative, "sha256": self.files[relative]})
        return measured

    def case_timing(self, row):
        spec = self.variants.get((row["case"], row["variant"]))
        if not spec:
            return None
        case, variant = spec
        if case.get("native"):
            return _native(case, row)[0]
        return self.timing(set(variant["instances"].values()) & self.paths.keys())

    def timing(self, instances):
        # Measure the union of execution intervals. Parallel steps may overlap
        # and several cases can point at the same prerequisite.
        intervals = []
        for name in set(instances):
            starts = {}
            for event in self.events.get(name, []):
                attempt = event["attempt"]
                timestamp = datetime.fromisoformat(event["time"]).astimezone(timezone.utc)
                if event["status"] == "running":
                    starts[attempt] = timestamp
                elif attempt in starts:
                    start = starts.pop(attempt)
                    if timestamp < start:
                        return None
                    intervals.append((start, timestamp))
            if starts:
                return None
        if not intervals:
            return None
        intervals.sort()
        start = end = intervals[0][0]
        active = 0
        for left, right in intervals:
            if right > end:
                active += (right - max(end, left)).total_seconds()
                end = right
        return {"start": start.isoformat(), "end": end.isoformat(),
                "elapsed": (end - start).total_seconds(), "active": round(active, 6)}


def _plain(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(map(_plain, value))
    if isinstance(value, dict):
        return ". ".join(f"{k} = {_plain(v)}" for k, v in value.items())
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value) if value is not None else "null"


def _facts(row, rule, metrics, labels):
    expected, observed = [], []
    if rule.get("criterion"):
        expected.append(rule["criterion"].strip())
    if row.get("error"):
        observed.append(row["error"]["message"])
    compared = set()
    for assertion in row["assertions"]:
        if assertion["op"] == "compare":
            key = assertion["id"]
            compared.add(key)
            label = labels.get(key, key)
            unit = row["observations"][key].get("unit", "1")
            suffix = "" if unit == "1" else " " + unit
            value = _plain(assertion["actual"])
            delta = ("   |difference| " + _plain(assertion["absolute"])) if "absolute" in assertion else ""
            bound = " ± " + _plain(assertion["limit"]) if assertion.get("limit") else ""
            status = assertion.get("verdict", "passed" if assertion["passed"] else "failed").upper()
            observed.append(f"{label}   {_plain(assertion['expected'])}{bound}  →  {value}{suffix}{delta}   {status}")
            continue
        if assertion.get("op") == "native" and assertion.get("passed") and metrics and expected:
            continue
        if assertion.get("op") in ("equal", "native") and "expected" in assertion and "actual" in assertion:
            if not rule.get("criterion"):
                expected.append("Required value   " + _plain(assertion["expected"]))
            if not assertion.get("passed") or not metrics:
                if not assertion.get("passed") and rule.get("criterion"):
                    expected.append("Required value   " + _plain(assertion["expected"]))
                observed.append("Returned value   " + _plain(assertion["actual"]))
        else:
            observed.append(_plain(assertion))
    for key, obs in row["observations"].items():
        if key in compared:
            continue
        text = "Missing" if obs.get("missing") else _plain(obs.get("value"))
        if "uncertainty" in obs:
            text += " ± " + _plain(obs["uncertainty"])
        observed.append(f"{labels.get(key, key)}   {text} {obs.get('unit', '')}".strip())
    if metrics and rule.get("observed"):
        observed.append(_FIELD.sub(lambda m: _plain(metrics[m[1]]), rule["observed"].strip()))
    else:
        observed.extend(f"{label} = {_plain(value)}" for label, value in metrics.items())
    if not expected:
        expected.append("Complete the declared target and satisfy its checks.")
    if not observed:
        observed.append(f"Target {row['target']}   {row['execution']}. No measurements were recorded.")
    return expected, observed


def _native(case, row):
    name = case["native"]
    assertion = next((a for a in row["assertions"] if a.get("id") == name), None)
    if not assertion or not {"start", "stop"} <= assertion.keys() or "duration" not in row["observations"]:
        return None, [row.get("error", {}).get("message", "Missing native receipt")]
    first, last = [datetime.fromtimestamp(assertion[k], timezone.utc) for k in ("start", "stop")]
    seconds = row["observations"]["duration"]["value"]
    timing = {"start": first.isoformat(), "end": last.isoformat(), "active": seconds,
              "elapsed": (last - first).total_seconds()}
    observed = [f"pytest returned {assertion['actual']} for {name}"]
    if assertion.get("reason"):
        observed.append(assertion["reason"][-500:])
    return timing, observed


def reading(root, view, style, sources):
    """Keep recorded verdicts separate from explanatory text and derived statistics."""
    ctx = view["context"]
    name = ctx["record"]
    spec = style.get("records", {}).get(name, {})
    archive = Evidence(root, view)
    from .case_history import checks, outcome, previous
    from .sessions import project_root
    project = project_root(root)
    history = previous(project, view, archive.plan.get("record", {}).get("path")) if project and any(
        a["op"] == "compare" or "start" in a for c in view["cases"] for a in c["assertions"]) else []
    metrics = archive.metrics(spec, sources)
    cases = []
    selected = [(r, archive.variants[r["case"], r["variant"]]) for r in view["cases"]]
    uses = Counter(n for _, (_, v) in selected for n in set(v["instances"].values()))
    for row, (case, variant) in selected:
        key = row["case"], row["variant"]
        definitions = spec.get("cases", {})
        rule = definitions.get(key[0], definitions.get(case.get("native"), {}))
        instances = set(variant["instances"].values()) & archive.paths.keys()
        values = dict(metrics.get(key, {}))
        series = None
        if "series" in rule and values:
            fields = rule["series"]
            points = values.pop(fields["rows"])
            series = {k: [p[v] for p in points] for k, v in fields.items() if k != "rows"}
        expected, observed = _facts(row, rule, values, style["labels"])
        timing = archive.timing(instances)
        method = rule.get("method", case.get("description") or (case["title"] if "title" in rule else
                                                                  "Run " + ", ".join(variant["instances"]) + "."))
        section = rule.get("section")
        if case.get("native"):
            timing, observed = _native(case, row)
            expected = [rule.get("criterion") or case.get("criteria") or "Setup, test assertions and teardown must all pass."]
            if row["observations"].get("native_status", {}).get("value") == "skipped":
                expected.append("Only an explicitly approved skip reason can satisfy the gate.")
            section = "Native tests"
            method = rule.get("method") or case.get("description") or "Check " + case["title"][0].lower() + case["title"][1:] + "."
        revisions = sorted({a["revision"] for a in row["assertions"] if a.get("revision")})
        if revisions:
            expected.append("Benchmark " + ", ".join(revisions) + ". Values below show standard → measurement.")
        title = rule.get("title", case["title"])
        if key[1] != "1":
            title += f" [{key[1]}]"
        cases.append({"id": key[0], "variant": key[1], "title": title,
                      "method": method, "section": section, "note": rule.get("note"),
                      "benchmarks": checks(row), "native": case.get("native"), "series": series,
                      "measurements": row["observations"],
                      "history": [{"run_id": h["run_id"], "verdict": outcome(old),
                                   "observations": old["observations"]}
                                  for h in history if (old := h.get("results", {}).get(key))],
                      "expected": expected, "observed": observed,
                      "verdict": outcome(row),
                      "timing": timing, "shared": not case.get("native") and any(uses[n] > 1 for n in instances),
                      "reused": bool(row["origin"].get("reused"))})
    return {"project": style["title"], "title": spec.get("title", name), "description": spec.get("description"),
            "record_id": name, "revision": ctx["revision"], "plan": ctx["plan"],
            "run_id": view["run_id"], "source_digest": view["source_digest"],
            "inputs": {i["id"]: i["digest"] for i in archive.plan.get("inputs", []) if i.get("digest")},
            "history": [{k: v for k, v in entry.items() if k != "results"} for entry in history],
            "python": view["environment"].get("python", {}).get("actual"),
            "timing": archive.timing(uses), "status": view["run_summary"]["status"],
            "partial": bool(view.get("filter") or ctx.get("diagnostic")), "cases": cases}
