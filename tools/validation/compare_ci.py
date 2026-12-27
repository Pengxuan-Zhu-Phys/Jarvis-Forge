"""Compare complete, freshly executed Forge checker reports across hosts."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET

import yaml

from jarvis_forge.storage import ForgeError
from jarvis_forge.verification.identity import canonical, digest_text, file_digest, strict_loads


def evidence(root):
    """Read only archived files. Paths in reports refer to the originating host."""
    if root.is_file() and root.name.endswith(".status.json"):
        from gates import gate_receipt

        proof = gate_receipt(root.parent, root.name.removesuffix(".status.json"))
        # Host and run identifiers identify a particular execution. The
        # archive digest, test outcomes and check statuses must agree.
        run = {key: proof.pop(key) for key in ("host", "forge", "commit", "run_id", "checker")}
        return {"scope": proof, **run}
    payload = strict_loads((root / "ci.json").read_text())
    run, = payload["runs"]
    summary = payload["summary"]
    entry, = summary["entries"]
    selected = run["groups"]
    if (not payload["ok"] or payload["command"] != "test run"
            or any(doc["status"] != "passed" for doc in (payload, run, summary, entry))
            or not entry["complete"] or run["partial"] or run["source_changed"]
            or run["batch"] != {"index": 1, "count": 1} or run["reused"] or run["rerun_of"]
            or not selected or len(set(selected)) != len(selected) or selected != entry["selected"]
            or entry["runs"] != [run["run_id"]] or entry["profile"] != run["profile"]
            or any(doc["acceptance_id"] != payload["acceptance_id"] for doc in (summary, run))
            or [s["id"] for s in run["steps"]] != selected):
        raise ValueError(f"Incomplete or unsuccessful CI run in {root}")

    directory, = (root / "forge/runs").glob("*-checker")
    path = directory / "checker.yaml"
    spec = yaml.safe_load(path.read_text())
    if (directory.name != run["run_id"] or spec["id"] != run["suite_id"]
            or spec["profiles"][run["profile"]] != run["seeds"]
            or not set(run["seeds"]) <= set(selected)):
        raise ValueError("The archived card does not match the selected profile")
    steps = {p.name: p for p in (directory / "steps").iterdir() if p.is_dir()}
    inputs, tests, interpreters, totals = {}, [], set(), {}
    junit_nodes = Counter()
    for step in run["steps"]:
        name = step["id"]
        folder = steps[name]
        if step["status"] != "passed" or step.get("tree_modified") or not step.get("inputs_unchanged", True):
            raise ValueError(f"Failed, reused or modified step: {name}")
        if step["kind"] != "pytest":
            manifest = strict_loads((folder / "inputs.json").read_text())["inputs"]
            for members in manifest.values():
                for filename, digest in members:
                    if not filename or not re.fullmatch("[0-9a-f]{64}", digest):
                        raise ValueError(f"Invalid input entry in {name}")
                    if inputs.setdefault(filename, digest) != digest:
                        raise ValueError(f"Input changed during the run: {filename}")
            continue
        interpreters.add(step["python"]["version"].split()[0])
        xml = ET.parse(folder / "junit.xml")
        cases = list(xml.iter("testcase"))
        if not cases or step["pytest_exit_code"] != 0:
            raise ValueError(f"No successful test collection for {name}")
        # pytest can count passing subtests in the suite total without emitting
        # a second testcase element. Compare both levels across hosts.
        counts = step["counts"]
        suites = list(xml.iter("testsuite"))
        total = sum(int(s.attrib["tests"]) for s in suites)
        if (not counts["consistent"] or total < len(cases) or counts["tests"] != total
                or counts["passed"] != total or any(counts[k] for k in ("failed", "errors", "skipped", "xfailed"))
                or any(int(s.attrib.get(k, 0)) for s in suites for k in ("failures", "errors", "skipped"))):
            raise ValueError(f"Inconsistent pytest and JUnit totals for {name}")
        totals[name] = total
        for case in cases:
            if any(child.tag in {"failure", "skipped", "error"} for child in case):
                raise ValueError(f"Expected a passing CI case in {name}")
            tests.append((name, case.attrib["classname"], case.attrib["name"]))
            junit_nodes[name, case.attrib["file"], case.attrib["name"]] += 1

    rows = [strict_loads(line) for line in (directory / "cases.jsonl").read_text().splitlines()]
    nodes = [(row["step"], row["node"]) for row in rows]
    case_nodes = Counter((step, node.split("::", 1)[0], node.split("::")[-1]) for step, node in nodes)
    if (not inputs or not nodes or any(row["outcome"] != "passed" for row in rows)
            or len(set(nodes)) != len(nodes) or case_nodes != junit_nodes):
        raise ValueError("Missing input hashes, duplicate tests or inconsistent case logs")
    scope = {"suite": spec["id"], "profile": run["profile"], "card": file_digest(path),
             "steps": selected, "pytest_totals": totals, "inputs": digest_text(canonical(inputs)),
             "cases": digest_text(canonical(sorted(nodes))), "junit": digest_text(canonical(sorted(tests)))}
    return {"scope": scope, "case_count": len(nodes), "input_count": len(inputs),
            "host": run["host"]["platform"], "python": sorted(interpreters), "forge": run["forge_version"],
            "commit": (run["source"] or {}).get("commit")}


def compare(receipts):
    if len(receipts) < 2:
        raise ValueError("Provide at least two CI runs to compare")
    first, *others = receipts
    ids = [row["run_id"] for row in receipts if "run_id" in row]
    if len(ids) != len(set(ids)):
        raise ValueError("Provide distinct gate executions")
    for other in others:
        changes = [key for key in sorted(first["scope"].keys() | other["scope"].keys())
                   if key not in first["scope"] or key not in other["scope"]
                   or first["scope"][key] != other["scope"][key]]
        if changes:
            raise ValueError("CI evidence differs in " + ", ".join(changes))
    return {"scope": first["scope"], "runs": [{k: v for k, v in r.items() if k != "scope"} for r in receipts]}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", type=Path, nargs="+",
                        help="CI directories or matching <plan>.status.json files with their run archives")
    args = parser.parse_args()
    try:
        print(json.dumps(compare([evidence(path) for path in args.directories]), indent=2))
    except (ForgeError, OSError, KeyError, TypeError, ValueError, ET.ParseError, yaml.YAMLError) as error:
        parser.error(str(error))
