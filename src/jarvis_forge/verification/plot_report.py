"""Export checked evidence. JarvisPLOT is an optional external process."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from ..paths import sequence
from ..storage import ForgeError, write_json
from .errors import VerificationError
from .identity import digest_matches, file_digest, strict_loads
from .sessions import find_run, project_root
from .yamlutil import load_yaml

FORMAT = "jarvisplot.report/flow-draft-3"


def template(path):
    if not path:
        return {"revision": "1", "title": "Verification report", "labels": {}}
    try:
        doc = load_yaml(path)
    except VerificationError as exc:
        raise ForgeError(str(exc)) from exc
    data = doc.data
    if (not isinstance(data, dict) or set(data) - {"revision", "title", "labels"}
            or not isinstance(data.get("labels", {}), dict)
            or not all(isinstance(v, str) and v.strip() for v in
                       (data.get("revision"), data.get("title"), *data.get("labels", {}).values()))):
        raise ForgeError("Specify a template title, revision string and optional measurement labels.")
    return {"labels": {}, **data, "digest": doc.digest}


def comparisons(view, path):
    if path is None:
        return {}, None
    try:
        data = strict_loads(path.read_text(encoding="utf-8"))
        if data.get("schema") == "jforge.review/1":
            if (not digest_matches(data) or data["result_digest"] != view["source_digest"]
                    or data["run_id"] != view["run_id"]):
                raise ValueError("Invalid comparison receipt.")
            items = data["comparisons"]
        else:
            items = {"reference": data}
        for item in items.values():
            if (item["schema"] != "jforge.comparison/1" or item["new"]["digest"] != view["source_digest"]
                    or item["new"]["run_id"] != view["run_id"]):
                raise ValueError("The comparison belongs to another run.")
        return items, {"digest": file_digest(path), "reason": data.get("reason")}
    except (OSError, AttributeError, TypeError, ValueError, KeyError) as exc:
        raise ForgeError(f"Cannot use comparison {path}: {exc}") from exc


def _value(value):
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _measurement(obs):
    if not obs or obs.get("missing"):
        return "Missing"
    text = _value(obs.get("value"))
    if "uncertainty" in obs:
        text += " ± " + _value(obs["uncertainty"])
    return (text + " " + obs.get("unit", "")).strip()


def card(view, style, comparisons, reason=None):
    ctx = view["context"]
    pages = []
    for case in view["cases"]:
        name, variant = case["case"], case["variant"]
        facts = [f"Execution · {case['execution']}   Verdict · {case['verdict']}"]
        if case.get("error"):
            facts.append(case["error"]["message"])
        for key, obs in case["observations"].items():
            label = style["labels"].get(key, key)
            facts.append(f"{label}   {_measurement(obs)}")
        for assertion in case["assertions"]:
            facts.append("Assertion   " + _value(assertion))
        if reason:
            facts.append(str(reason))
        for key, diff in comparisons.items():
            baseline = diff.get("old") or {}
            facts.append(f"{key} · {baseline.get('run_id', 'Unavailable')}")
            facts.extend(item["message"] for item in diff["reasons"])
            for pair in diff["cases"]:
                if (pair["case"], pair["variant"]) != (name, variant):
                    continue
                for label, row in pair["observations"].items():
                    facts.append(f"{label}   {_measurement(row.get('old'))} → {_measurement(row.get('new'))}"
                                 + "   " + _value({k: v for k, v in row.items() if k not in ("old", "new")}))
        # Keep scientific numbers as supplied. Never round or calculate a new error.
        lines = [s[start:start + 145] for s in facts for start in range(0, len(s), 145)]
        for pos in range(0, len(lines), 7):
            number = len(pages) + 1
            if number > 999:
                raise ForgeError("Choose a smaller report with --case.")
            sections = [("heading_1", f"{ctx['record']} · {name}"),
                        ("paragraph", f"Revision {ctx['revision']}   Plan {ctx['plan']}   Variant {variant}"),
                        *[("paragraph", text) for text in lines[pos:pos + 7]],
                        ("caption", "Run " + view["run_id"])]
            pages.append({"title": f"{name} · {number}",
                          "blocks": [{"cid": f"{chr(65+i)}{number:03d}", "type": kind, "text": text}
                                     for i, (kind, text) in enumerate(sections)]})
    return {"schema": FORMAT, "report_id": "verification", "title": style["title"],
            "frame": "@report/a4-reference-frame.json", "formats": "@report/report-components/catalog.json",
            "ruler": {"step": 5, "major": 25, "minor_length": 1.55, "major_length": 3.6},
            "sources": {}, "pages": pages}


def _invoke(exe, action, directory):
    args = [exe, "report", action, "report.json"]
    if action == "build":
        args.extend(["--out", "pdf"])
    try:
        result = subprocess.run([*args, "--both", "--json"], cwd=directory, capture_output=True,
                                stdin=subprocess.DEVNULL, text=True, timeout=300)
        body = strict_loads(result.stdout)
        if (result.returncode or body.get("ok") is not True or body.get("api_version") != 1
                or body.get("command") != "report " + action):
            raise ValueError(str(body.get("error") or body.get("diagnostics") or result.stderr))
        return body["data"]
    except (OSError, AttributeError, KeyError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ForgeError(f"jplot report {action} failed. {exc}", code=1) from exc


def export(cwd, view, *, render, out=None, template_path=None, comparison=None):
    source = find_run(cwd, view["run_id"])
    style = template(template_path)
    review = source / "comparison.json"
    diffs, provenance = comparisons(view, comparison or (review if review.is_file() else None))
    try:
        document = card(view, style, diffs, (provenance or {}).get("reason"))
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise ForgeError(f"Invalid measurement or comparison: {exc}") from exc
    parent = (out or project_root(cwd) / ".jforge/reports").absolute()
    if parent.is_symlink() or parent.resolve().is_relative_to(source.resolve()):
        raise ForgeError("Choose an export directory outside the run archive.")
    exe = shutil.which("jplot") if render else None
    if render and not exe:
        raise ForgeError("jplot is unavailable.", hint="Use --format jplot to export the JSON card.", code=1)
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as temporary:
        work = Path(temporary) / "report"
        work.mkdir()
        write_json(work / "report.json", document)
        files = ["report.json"]
        if render:
            _invoke(exe, "validate", work)
            outputs = _invoke(exe, "build", work)
            for name in ("JarvisPLOT-Flow-Print.pdf", "JarvisPLOT-Flow-Design.pdf"):
                path = work / "pdf" / name
                if (name not in outputs.get("outputs", []) or not path.is_file() or path.is_symlink()
                        or path.parent.is_symlink() or not path.read_bytes().startswith(b"%PDF-")):
                    raise ForgeError(f"jplot did not produce {name}.", code=1)
                files.append("pdf/" + name)
        metadata = {"schema": "jforge.report-export/1", "format": FORMAT, "run_id": view["run_id"],
                    "source_digest": view["source_digest"], "context": view["context"], "filter": view["filter"],
                    "template": style, "comparison": provenance,
                    "files": {name: file_digest(work / name) for name in files}}
        write_json(work / "metadata.json", metadata)
        dest = parent / sequence(parent, "report")
        work.rename(dest)
    return {"directory": str(dest), **metadata}
