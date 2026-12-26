"""Local bench sources in the original multi-project library."""

from pathlib import Path
import os
import sys

from . import bench_cards
from .storage import ForgeError, digest, fingerprint, read_json, write_json


def snapshot(root, source, cases=()):
    path = (Path(root) / source["path"]).resolve()
    if not path.is_relative_to(root):
        raise ForgeError("Benchmark path leaves the project.")
    card = bench_cards.load(path)
    profile, selected = bench_cards.select_cases(card, profile=source.get("profile"), cases=cases)
    if card["sha256"] != digest(path):
        raise ForgeError("The benchmark changed while reading the playlist.")
    return card, profile, selected


def inventory(project, source):
    card, profile, cases = snapshot(project["root"], source)
    rows = []
    for case in cases:
        name = case["name"]
        rows.append({"id": f"{project['id']}/{source['id']}/{name}", "title": name,
                     "project": project["id"], "source": source["id"], "shelf": project["shelf"],
                     "subjects": [project["id"], *source.get("subjects", [])], "kind": "bench",
                     "sha256": card["sha256"], "profiles": [profile["name"]], "needs": [],
                     "require": profile.get("require"), "exclusive": []})
    return rows, []


def freeze(unit):
    names = [item.rsplit("/", 1)[-1] for item in unit["cases"]]
    card, profile, cases = snapshot(unit["root"], unit["source"], names)
    if sorted(names) != sorted(c["name"] for c in cases):
        raise ForgeError("The selected benchmark cases have changed.")
    return {"card": card["path"], "sha256": card["sha256"], "snapshot": fingerprint(cases),
            "profile": profile["name"], "require": profile.get("require"),
            "environment": unit["environment"] or card.get("environment")}


def run(home, directory, unit, jobs, invoke):
    from . import env_runtime
    snapshot = freeze(unit)
    if any(unit[k] != v for k, v in snapshot.items()):
        raise ForgeError("The queued benchmark changed. Submit a new job.")
    env_runtime.check(unit["environment_binding"], env_runtime.queued_binding(home, unit["environment"], {}, None))
    names = [item.rsplit("/", 1)[-1] for item in unit["cases"]]
    argv = [sys.executable, "-m", "jarvis_forge", "--home", str(home.root), "--json",
            "bench", "run", unit["card"], "--profile", unit["profile"], "--jobs", str(jobs),
            "--executor", unit["source"].get("executor", "local")]
    for name in names:
        argv.extend(["--case", name])
    if unit["environment"]:
        argv.extend(["--env", unit["environment"]])
    env = {**os.environ, "JFORGE_PLAYLIST_JOB": directory.parent.name,
           "_JFORGE_PLAYLIST_BENCH_BINDING": fingerprint(unit["environment_binding"])}
    code = invoke(argv, directory, unit["root"], env, test=True)
    if (directory.parent / "cancel").exists() or code == 130:
        return {name: {"status": "interrupted", "reason": "Cancelled."} for name in names}
    result = read_json(directory / "test.json")
    rows = {case["name"]: case for case in result.get("cases", [])}
    if set(rows) != set(names):
        raise ForgeError(result.get("error", {}).get("message") or "Incomplete benchmark report.")
    write_json(directory / "benchmark.json", result)
    output = {}
    for name in names:
        case = rows[name]
        actual = case["status"]
        ok = actual == "passed" or (actual == "reported" and unit["require"] != "passed")
        status = "skipped" if actual == "skipped" else "passed" if ok else "failed"
        output[name] = {"status": status, "bench_status": actual, "bench_run": result.get("run_id"),
                        "reason": case.get("reason") or f"Benchmark {actual}. Required {unit['require'] or 'complete'}."}
    if (code and not any(row["status"] == "failed" for row in output.values())
            or all(row["status"] == "skipped" for row in output.values())):
        raise ForgeError("Benchmark did not complete the requested selection.")
    return output
