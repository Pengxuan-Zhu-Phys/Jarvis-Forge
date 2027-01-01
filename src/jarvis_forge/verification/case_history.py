"""Rebuildable controller-side index. An index row never grants acceptance."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from .errors import VerificationError
from .evidence import read_result
from .sessions import list_runs


def checks(row):
    return [a for a in row["assertions"] if a["op"] in {"compare", "native", "equal"}]


def outcome(row):
    """An approved skip satisfies the gate without becoming a measured pass."""
    if row["execution"] != "succeeded":
        return row["execution"]
    if row["verdict"] == "passed" and row["observations"].get("native_status", {}).get("value") == "skipped":
        return "skipped"
    return row["verdict"]


def measurements(rows, item=None):
    return [{"case": c["case"], "variant": c["variant"], "verdict": outcome(c), "gate_verdict": c["verdict"],
             "execution": c["execution"], "benchmarks": [a for a in checks(c)
                                                          if item is None or a.get("id") == item],
             "observations": {name: obs for name, obs in c["observations"].items()
                              if item is None or item == name}}
            for c in rows]


def previous(project, view, card, limit=3):
    """Only earlier, complete-scope runs of this record and plan, including failures."""
    ctx = view["context"]
    found = []
    for entry in list_runs(project):
        if entry["run_id"] == view["run_id"]:
            break
        if (not card or entry.get("record_path") != card or entry["record"] != ctx["record"]
                or entry["plan"] != ctx["plan"] or entry["diagnostic"]):
            continue
        found.append(entry)
    else:
        return []
    history = []
    for entry in found[-limit:]:
        root = project / ".jforge/runs"
        if entry.get("parent"):
            root = root / entry["parent"] / "children"
        path = root / entry["directory"]
        try:
            body = read_result(path)
        except VerificationError:
            history.append({"run_id": entry["run_id"], "status": "unverified"})
            continue
        if (body["context"]["record"] != ctx["record"] or body["context"]["plan"] != ctx["plan"]
                or body["context"].get("diagnostic")):
            continue
        history.append({"run_id": body["run_id"], "digest": body["digest"],
                        "revision": body["context"]["revision"], "status": body["summary"]["status"],
                        "results": {(r["case"], r["variant"]): r for r in body["cases"]}})
    return history


def publish(folder, project, entries):
    """Build a fresh snapshot from verified runs and replace it atomically.

    The caller is a local history reader. No compute worker opens a shared database.
    Ignore any previous database, including corrupt or stale schemas.
    """
    from .record_report import Evidence
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as work:
        path = Path(work) / "history.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE runs (run_id TEXT PRIMARY KEY, record TEXT, revision TEXT, plan TEXT,
                    partial INTEGER, status TEXT, digest TEXT, directory TEXT,
                    started_utc TEXT, ended_utc TEXT, elapsed_seconds REAL);
                CREATE TABLE cases (run_id TEXT, case_id TEXT, variant TEXT, execution TEXT,
                    verdict TEXT, gate_verdict TEXT, error TEXT, started_utc TEXT, ended_utc TEXT,
                    active_seconds REAL, PRIMARY KEY(run_id,case_id,variant));
                CREATE TABLE observations (run_id TEXT, case_id TEXT, variant TEXT, metric TEXT,
                    unit TEXT, value_json TEXT, details_json TEXT);
                CREATE TABLE comparisons (run_id TEXT, case_id TEXT, variant TEXT, metric TEXT,
                    reference TEXT, revision TEXT, expected_json TEXT, actual_json TEXT,
                    passed INTEGER, details_json TEXT);
                CREATE INDEX case_history ON cases(case_id,variant,run_id);
                CREATE INDEX metric_history ON observations(case_id,metric,variant);
                CREATE INDEX record_history ON runs(record,plan,partial);
            """)
            for directory, body in entries:
                run = body["run_id"]
                ctx = body["context"]
                archive = Evidence(project / directory, {"source_digest": body["digest"]})
                clock = archive.timing(archive.events) or {}
                db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (run, ctx["record"], ctx["revision"], ctx["plan"], bool(ctx.get("diagnostic")),
                            body["summary"]["status"], body["digest"], directory,
                            clock.get("start"), clock.get("end"), clock.get("elapsed")))
                for row in body["cases"]:
                    key = (run, row["case"], row["variant"])
                    clock = archive.case_timing(row) or {}
                    db.execute("INSERT INTO cases VALUES (?,?,?,?,?,?,?,?,?,?)",
                               (*key, row["execution"], outcome(row), row["verdict"],
                                row.get("error", {}).get("message"), clock.get("start"), clock.get("end"),
                                clock.get("active")))
                    db.executemany("INSERT INTO observations VALUES (?,?,?,?,?,?,?)", (
                        (*key, name, obs.get("unit"), json.dumps(obs.get("value")), json.dumps(obs))
                        for name, obs in row["observations"].items()))
                    db.executemany("INSERT INTO comparisons VALUES (?,?,?,?,?,?,?,?,?,?)", (
                        (*key, a.get("id"), a.get("reference", a["op"]), a.get("revision", ctx["revision"]),
                         json.dumps(a["expected"]), json.dumps(a["actual"]), a["passed"], json.dumps(a))
                        for a in checks(row)))
            db.commit()
        os.replace(path, folder / path.name)
