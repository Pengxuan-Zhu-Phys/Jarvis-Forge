"""Export checked evidence. JarvisPLOT is an optional external process."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unicodedata

from ..builds import file_lock
from ..paths import sequence
from ..storage import ForgeError, write_json
from .case_history import outcome
from .errors import VerificationError
from .identity import digest_matches, file_digest, strict_loads
from .record_report import Evidence, reading, validate_metrics
from .sessions import find_run, project_root
from .yamlutil import load_yaml

FORMAT = "jarvisplot.report/flow-draft-3"


def template(path):
    if not path:
        return {"revision": "1", "title": "Verification report", "labels": {}}
    if path.is_symlink() or not path.is_file():
        raise ForgeError("Choose a regular report template.")
    try:
        doc = load_yaml(path)
    except VerificationError as exc:
        raise ForgeError(str(exc)) from exc
    data = doc.data
    if (not isinstance(data, dict) or set(data) - {"revision", "title", "labels", "description", "records"}
            or not isinstance(data.get("labels", {}), dict)
            or not all(isinstance(v, str) and v.strip() for v in
                       (data.get("revision"), data.get("title"), *data.get("labels", {}).values()))):
        raise ForgeError("Specify a template title, revision string and optional measurement labels.")
    def check(item, fields, optional=()):
        if (not isinstance(item, dict) or set(item) - set(fields) - set(optional)
                or any(not isinstance(item[k], str) or not item[k].strip() for k in fields if k in item)):
            raise ForgeError(f"Invalid report template section in {path}.")
    records = data.get("records", {})
    if not isinstance(records, dict) or not isinstance(data.get("description", ""), str):
        raise ForgeError("Specify a description string and a record mapping.")
    for record in records.values():
        check(record, ("title", "description"), ("cases", "signal"))
        if "signal" in record:
            spec = record["signal"]
            required = ("case", "step", "description", "production", "selection")
            check(spec, required, ("fields",))
            if (not all(spec.get(k) for k in required) or not isinstance(spec.get("fields", {}), dict)
                    or not all(isinstance(label, str) and isinstance(path, str) and len(path.split(".")) == 2
                               for label, path in spec.get("fields", {}).items())):
                raise ForgeError("Specify a signal case, step and analysis procedure.")
        if not isinstance(record.get("cases", {}), dict):
            raise ForgeError("Specify a mapping of case IDs.")
        for case in record.get("cases", {}).values():
            check(case, ("title", "method", "criterion", "artifact", "step", "section", "note", "observed"),
                  ("metrics", "series"))
            validate_metrics(case)
    return {"labels": {}, **data, "digest": doc.digest}


def _metrics(root, view, spec, sources):
    return Evidence(root, view).metrics(spec, sources)


def project_style(cwd, template_path=None):
    default = project_root(cwd) / "report.yaml"
    return template(template_path or (default if default.exists() else None))


def record_reading(cwd, view):
    source = find_run(cwd, view["run_id"])
    if not source or "members" in view:
        raise ForgeError("Choose an archived record.")
    return reading(source, view, project_style(cwd), [])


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


def _document(style, pages):
    return {"schema": FORMAT, "report_id": "verification", "title": style["title"],
            "frame": "@report/a4-reference-frame.json", "formats": "@report/report-components/catalog.json",
            "ruler": {"step": 5, "major": 25, "minor_length": 1.55, "major_length": 3.6},
            "sources": {}, "pages": pages}


def _formats(work):
    """Write a self-contained A4 layout without importing the renderer."""
    from importlib.resources import files
    import yaml

    layout = yaml.safe_load(files(__package__).joinpath("plot_layout.yaml").read_text(encoding="utf-8"))
    cards = {key: f"cards/{key}.json" for key in layout["styles"]}
    output = {"frame.json": layout["frame"], "page/index.json": layout["page"],
              "formats.json": {"schema": "jarvisplot.report-formats/draft-1", "cards": cards}}
    for key, style in layout["styles"].items():
        output[cards[key]] = {"schema": "jarvisplot.component-format/draft-1", "type": key, "style": style}
    for key, data in layout["furniture"].items():
        output["page/" + layout["page"]["formats"][key]] = data
    for name, data in output.items():
        write_json(work / name, data)
    return list(output)


def _page(pages, title, label):
    blocks = []
    pages.append({"title": title, "blocks": blocks})

    def add(kind, text=None, **fields):
        if len(blocks) >= 999:
            raise ForgeError("Too many blocks. Export a smaller selection.")
        if text is not None:
            fields["text"] = text
        blocks.append({"cid": f"B{len(blocks)+1:03d}", "type": kind, **fields})
    add("label", label)
    add("heading_1", title)
    return add


def _when(timing, *, full=False):
    if not timing:
        return "Timing unavailable"
    start, end = timing["start"], timing["end"]
    first = start[:23].replace("T", " ") if full else start[11:23]
    last = end[11:23] if end[:10] == start[:10] else end[:23].replace("T", " ")
    seconds = timing["elapsed" if full else "active"]
    return f"{first} - {last} UTC    /    {seconds:.3f} s {'elapsed' if full else 'active'}"


def _case_blocks(index, item):
    state = item["verdict"].upper() + ("    /    REUSED" if item["reused"] else "")
    yield "divider", None
    yield "heading_2", f"{index:02d}    {item['title']}"
    yield "label", state + "    /    " + _when(item["timing"])
    if item.get("native"):
        if not item["method"].startswith("Check "):
            yield "paragraph", item["method"]
        yield "paragraph", "Expected   " + " ".join(item["expected"])
        for text in item["observed"]:
            yield "caption", text
        if item["history"]:
            prior = item["history"][-1]
            seconds = prior["observations"].get("duration", {}).get("value")
            if seconds is not None:
                yield "caption", f"Previous run    {prior['verdict'].upper()}    /    {seconds:.3f} s"
        return
    yield "paragraph", item["method"].strip()
    yield "heading_3", "Expected"
    for text in item["expected"]:
        yield "paragraph", text
    yield "heading_3", "Observed"
    for text in item["observed"]:
        yield "paragraph", text
    if item["note"]:
        yield "caption", item["note"].strip()


def _printable(text):
    """A flow block is one paragraph. Preserve unsupported pictograms by code point."""
    return "".join(" " if c.isspace() else
                   f"U+{ord(c):04X}" if not c.isprintable() or unicodedata.category(c) == "So" else c
                   for c in text)


def _record_pages(pages, doc):
    import re
    import textwrap

    def printable(kind, text):
        # JPlot wraps words, while node IDs and pytest parameter values may contain no spaces.
        width = 48 if kind == "heading_2" else 72
        return re.sub(r"(\S{" + str(width) + r"})(?=\S)", r"\1 ", _printable(text).replace("::", " :: ")) if text else text

    def height(kind, text):
        step = {"divider": 20, "heading_2": 30, "heading_3": 20}.get(kind, 15)
        width = {"heading_2": 57, "caption": 106, "label": 90}.get(kind, 90)
        return step * max(1, len(textwrap.wrap(text or "", width=width)))

    def begin(section):
        title = _printable(section or doc["title"])
        label = f"{doc['project']}    /    {doc['plan'].upper()}    /    {doc['status'].upper()}"
        if doc["partial"]:
            label += "    /    PARTIAL SELECTION"
        add = _page(pages, title, label)
        python = "    /    Python " + doc["python"] if doc.get("python") else ""
        add("caption", f"{doc['record_id']}    /    Revision {doc['revision']}{python}    /    Run {doc['run_id']}")
        add("caption", _when(doc["timing"], full=True))
        return add, 90

    overview = any(c["series"] or c["native"] or any(a["op"] == "compare" for a in c["benchmarks"])
                   for c in doc["cases"])
    if overview:
        add, _ = begin(None)
        if doc["description"]:
            add("paragraph", _printable(doc["description"].strip()))
        add("heading_2", "Validation scope")
        counts = {}
        for case in doc["cases"]:
            group = case["section"] or doc["title"]
            counts.setdefault(group, []).append(case)
        for title, items in counts.items():
            passed = sum(c["verdict"] == "passed" for c in items)
            skipped = sum(c["verdict"] == "skipped" for c in items)
            add("paragraph", f"{title}    {passed} of {len(items)} passed" +
                (f"    /    {skipped} approved skips" if skipped else ""))
        add("divider")
        add("heading_2", "Benchmarks and evidence")
        if any(c["native"] for c in doc["cases"]):
            add("paragraph", "Each pytest item is checked against its own assertions. Its time includes setup, call and teardown. Subtests belong to their parent. The full node ID identifies the test input.")
        if any(c["series"] for c in doc["cases"]):
            add("paragraph", "The panels show saved positions, measured versus expected values and the largest absolute residual per point. The dashed line marks exact agreement. Points are ordered by coordinate.")
        add("paragraph", "The recorded standard stays fixed across replays. Earlier runs provide context and do not change the pass criteria.")
        add("heading_2", "Previous full runs")
        if not doc["history"]:
            add("paragraph", "No earlier full run of this plan is available.")
        for entry in doc["history"]:
            add("caption", f"{entry['run_id']}    /    {entry['status'].upper()}    /    Revision {entry.get('revision', 'unknown')}")
        add("divider")
        add("caption", "Evidence SHA-256   " + doc["source_digest"])
        for name, digest in list(doc["inputs"].items())[:3]:
            add("caption", f"Input {name}    {digest}")
    used, section = 0, None
    for index, item in enumerate(doc["cases"], 1):
        blocks = [(kind, printable(kind, text)) for kind, text in _case_blocks(index, item)]
        size = sum(height(*block) for block in blocks) + (200 if item["series"] else 0)
        if not used or section != item["section"] or used + size > (600 if item["native"] else 715):
            section = item["section"]
            add, used = begin(section)
            if index == 1 and doc.get("description") and not overview:
                intro = _printable(doc["description"].strip())
                add("paragraph", intro)
                used += height("paragraph", intro)
        for kind, text in blocks:
            # Preserve long diagnostics, splitting at word boundaries on continuation sheets.
            parts = textwrap.wrap(text, width=430, replace_whitespace=False) if text and len(text) > 430 else [text]
            for part in parts:
                points = height(kind, part)
                if used + points > 720:
                    add, used = begin(section)
                    add("label", f"CASE {index:02d}    /    CONTINUED")
                    used += 15
                add(kind, part)
                used += points
        if item["series"]:
            add("figure", series=item["series"])
            used += 200
        elif item["benchmarks"] and not item["native"] and item["history"]:
            previous = item["history"][-1]
            rows = []
            for name, current in item["measurements"].items():
                old = previous["observations"].get(name)
                if (old and old.get("compare") == current.get("compare") and old.get("unit") == current.get("unit")
                        and len(name) <= 24 and all(type(o.get("value")) in (int, float) for o in (old, current))):
                    rows.append([name.replace("_", " "), f"{old['value']:.6g}", f"{current['value']:.6g}"])
            if rows and used + 85 + 25 * len(rows) < 680:
                add("heading_3", "Previous measurements")
                add("caption", "Run " + previous["run_id"] + "    /    For context only")
                add("table", header=["Measurement", "Previous", "Current"], rows=rows)
                used += 85 + 25 * len(rows)
    if any(item["shared"] for item in doc["cases"]):
        add("caption", "Case timings include shared steps. The record measures elapsed time once across all steps.")


def _report_card(source, view, style, sources):
    """Compose record sections from the exact children verified with this playlist."""
    pages = []
    records = style.get("records", {})
    ctx = view["context"]
    members = view["members"] if "members" in view else [
        {"name": ctx["record"], "report": view, "status": view["run_summary"]["status"]}]
    plans = {m["report"]["context"]["plan"] for m in members if "report" in m}
    plan = ctx.get("plan") or (next(iter(plans)) if len(plans) == 1 else "record defaults")
    all_cases = [row for m in members for row in m.get("report", {}).get("cases", [])]
    total = len(all_cases)
    status = view["run_summary"]["status"]
    if "members" in view:
        add = _page(pages, style["title"], f"JARVIS FORGE    /    {plan.upper()}    /    {status.upper()}")
        scope = "record" if len(members) == 1 else "records"
        instances = "case instance" if total == 1 else "case instances"
        add("heading_2", f"{len(members)} {scope}   /   {total} {instances}")
        if style.get("description"):
            add("paragraph", _printable(style["description"].strip()))
        rows = []
        for m in members:
            name = m.get("name") or m["card"] or "Unavailable"
            label = records.get(name, {}).get("title", name)
            cases = m.get("report", {}).get("cases", [])
            if len(label) > 22:
                label = f"Record {len(rows) + 1:02d}"
            rows.append([label, str(len(cases)), m["status"]])
        for start in range(0, len(rows), 12):
            if start:
                add = _page(pages, style["title"], "PLAYLIST    /    CONTINUED")
            add("table", header=["Record", "Case instances", "Result"], rows=rows[start:start+12])
        add("divider")
        add("heading_2", "Scope and evidence")
        add("paragraph", f"Playlist {ctx['name']}   /   Revision {ctx['revision']}   /   Plan {plan}")
        passed = sum(outcome(c) == "passed" for c in all_cases)
        reused = sum(bool(c["origin"].get("reused")) for c in all_cases)
        add("paragraph", f"{passed} of {total} {instances} passed. {reused} used earlier results.")
        add("paragraph", "This report covers the archived run. The status command checks whether the "
            "same evidence still qualifies for the selected plan.")
        add("caption", "Run   " + view["run_id"])
        add("caption", "Result SHA-256   " + view["source_digest"])

    for pos, member in enumerate(members, 1):
        name = member.get("name") or member.get("card") or "Unavailable"
        spec = records.get(name, {})
        title = spec.get("title", name)
        sub = member.get("report")
        if not sub:
            add = _page(pages, title, f"RECORD   {pos:02d}    /    {member['status'].upper()}")
            add("paragraph", "No completed record archive is available.")
            for issue in member.get("diagnostics", []):
                add("paragraph", issue["message"])
            continue
        root = source / Path(member["result"]).parent if "result" in member else source
        if "signal" in spec:
            from . import signal_report
            snapshots = list(signal_report.snapshots(root, sub, spec["signal"], sources))
            for data in snapshots:
                signal_report.compose(pages, _page, data, spec["signal"])
            if snapshots:
                continue
        _record_pages(pages, reading(root, sub, style, sources))
    return _document(style, pages)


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
    return _document(style, pages)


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
    if not source:
        raise ForgeError("The requested report archive is unavailable.")
    style = project_style(cwd, template_path)
    if "members" in view and comparison is not None:
        raise ForgeError("Select one record run for a comparison.")
    review = source / "comparison.json"
    diffs, provenance = comparisons(view, comparison or (review if "members" not in view and review.is_file() else None))
    sources = []
    try:
        if not diffs or style.get("records"):
            document = _report_card(source, view, style, sources)
            if diffs:
                document["pages"].extend(card(view, style, diffs, (provenance or {}).get("reason"))["pages"])
        else:
            document = card(view, style, diffs, (provenance or {}).get("reason"))
    except (KeyError, TypeError, AttributeError, ValueError, OSError) as exc:
        raise ForgeError(f"Invalid measurement or comparison: {exc}") from exc
    parent = (out or project_root(cwd) / ".jforge/reports").absolute()
    if parent.is_symlink() or parent.resolve().is_relative_to((project_root(cwd) / ".jforge/runs").resolve()):
        raise ForgeError("Choose an export directory outside the run archive.")
    exe = shutil.which("jplot") if render else None
    if render and not exe:
        raise ForgeError("jplot is unavailable.", hint="Use --format jplot to export the JSON card.", code=1)
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as temporary:
        work = Path(temporary) / "report"
        work.mkdir()
        files = ["report.json"]
        for page in document["pages"]:
            for block in page["blocks"]:
                if "series" not in block:
                    continue
                from .plot_series import render as panel, render_comparison
                key = f"series-{len(document['sources']) + 1}"
                name = key + ".pdf"
                series = block.pop("series")
                if "comparison" in series:
                    render_comparison(series["comparison"], work / name)
                else:
                    panel(series, work / name)
                block["source"] = key
                document["sources"][key] = {"kind": "publication_pdf", "card": name, "view": "artwork"}
                files.append(name)
        if not diffs or style.get("records"):
            files.extend(_formats(work))
            document["formats"] = "formats.json"
            document["frame"] = "frame.json"
        write_json(work / "report.json", document)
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
                    "artifacts": sources,
                    "members": [{k: m[k] for k in ("name", "card", "status", "run_id", "result_digest") if k in m}
                                for m in view.get("members", [])],
                    "files": {name: file_digest(work / name) for name in files}}
        write_json(work / "metadata.json", metadata)
        with file_lock(parent / ".export.lock", blocking=True):
            dest = parent / sequence(parent, "report")
            work.rename(dest)
    return {"directory": str(dest), **metadata}
