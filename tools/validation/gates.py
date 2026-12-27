"""Run the reviewed gates in a fresh directory containing an extracted bundle."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from jarvis_forge import testing
from jarvis_forge.verification.identity import file_digest, strict_loads


def checked_bundle(root, binding):
    from jarvis_forge import testing_evidence

    bound = root / "bundle/checker.yaml"
    if file_digest(bound) != binding["card"]:
        raise ValueError("The imported test card changed")
    config = testing.load_card(bound)
    project = Path(config["project"])
    subject = testing_evidence._archive_identity(config["subject"], project)
    if (subject["sha256"] != binding["subject"]["sha256"]
            or config["card_inputs"] != sorted(binding["inputs"])):
        raise ValueError("Changed archive or external inputs")
    for name, digest in binding["inputs"].items():
        path = bound.parent / name
        if not path.resolve().is_relative_to(bound.parent.resolve()):
            raise ValueError("External input outside the bundle")
        if path.is_symlink() or not path.is_file() or file_digest(path) != digest:
            raise ValueError(f"Missing or changed external input: {name}")
    expected = {plan: testing.select(config, profile=plan)["ids"]
                for plan in testing.GATE_PROFILES if plan in config["profiles"]}
    if not expected or expected != binding["plans"]:
        raise ValueError("Review changed gate selection")
    return config, subject


def check_mapping(binding, migration, plans):
    """Before executing product code, verify the imported plan and its prerequisites."""
    record, = migration["records"]
    if migration["source"] != {"kind": "checker", "sha256": binding["card"]}:
        raise ValueError("The migrated checker differs from the reviewed card")
    for plan in plans:
        selected = [case["old_id"] for case in record["cases"] if case["plan"] == plan]
        if not selected or selected != binding["plans"][plan]:
            raise ValueError(f"Review imported selection for {plan}")


def check_execution(entry, execution):
    """Require one fresh, unsharded execution including every non-pytest step."""
    steps = execution["steps"]
    if (execution["status"] != "passed" or not execution["full"] or execution["partial"]
            or execution["rerun_of"] or execution["reused"] or execution["source_changed"]
            or execution["batch"] != {"index": 1, "count": 1}
            or entry["runs"] != [execution["run_id"]] or entry["profile"] != execution["profile"]
            or entry["source"] != execution["source"] or entry["evidence"] != execution["evidence"]
            or execution["source_end"] != entry["source"] or execution["evidence_end"] != entry["evidence"]
            or [step["id"] for step in steps] != entry["selected"] or not steps):
        raise ValueError("Expected a fresh full run matching the checker report")
    checks, groups = {}, set()
    for step in steps:
        if step["status"] != "passed" or step.get("tree_modified") or not step.get("inputs_unchanged", True):
            raise ValueError(f"Unverified step: {step['id']}")
        if step["kind"] == "pytest":
            if step["pytest_exit_code"] != 0:
                raise ValueError(f"Unsuccessful pytest step: {step['id']}")
            groups.add(step["id"])
        else:
            checks[step["id"]] = [step["status"]]
    if checks != entry["checks"] or groups != set(entry["groups"]):
        raise ValueError("Missing or changed checker steps")


def gate_receipt(root, plan):
    """Join a single imported checker to its current native and project status."""
    from jarvis_forge import testing_run
    from jarvis_forge.storage import fingerprint
    from jarvis_forge.verification.evidence import read_result
    from jarvis_forge.verification.library import step_results

    def read(name):
        return strict_loads((root / name).read_text())

    binding = read("bundle/binding.json")
    config, subject = checked_bundle(root, binding)
    project = Path(config["project"])
    external = fingerprint({key: [(key, value)] for key, value in binding["inputs"].items()})
    migration = read("import.json")["migration"]
    check_mapping(binding, migration, [plan])
    run, status, native = (read(f"{plan}.{key}.json") for key in ("run", "status", "native"))
    member, = run["records"]
    record, = status["records"]
    card, = native["cards"]
    if (not all(item["ok"] and item["plan"] == plan and item["status"] == "passed" for item in (run, status))
            or not status["accepted"] or not record["accepted"] or not record["reuse"]["ok"]
            or member["card"] != record["card"] or record["card"] != migration["records"][0]["card"]
            or member["run_id"] != record["run_id"] or record["plan"] != plan
            or not native["ok"] or not native["accepted"] or native["profile"] != plan
            or not card["accepted"] or card["profile"] != plan
            or card["source"] != subject):
        raise ValueError(f"Inconsistent {plan} run and status receipts")
    identifier = card["acceptance_id"]
    if not re.fullmatch(r"[0-9]{4,}-checker", identifier):
        raise ValueError("Expected one complete checker run")
    report = root / "forge/checker/reports" / (identifier + ".json")
    entry, = strict_loads(report.read_text())["entries"]
    steps = binding["plans"][plan]
    if (not entry["accepted"] or entry["profile"] != plan or not entry["complete"]
            or entry["selected"] != steps or entry["runs"] != [identifier]
            or entry["source"] != card["source"] or entry["evidence"]["card"] != binding["card"]
            or entry["evidence"]["card_inputs"] != external
            or entry["evidence"]["subject"] != entry["source"]["source_key"]):
        raise ValueError(f"Wrong checker evidence for {plan}")
    path = Path(run["directory"])
    if not re.fullmatch(r"\.jforge/runs/[0-9]{4,}-playlist", path.as_posix()):
        raise ValueError("Expected a playlist archive")
    child, = (root / "gates" / path / "children").glob("*-run")
    result = read_result(child)
    step, = step_results(child, result, capability="checker.run")
    receipt = step["receipt"]
    if (result["run_id"] != member["run_id"] or receipt["profile"] != plan
            or receipt["acceptance_id"] != identifier or receipt["digest"] != file_digest(report)):
        raise ValueError("The project did not verify this checker report")
    directory = root / "forge/runs" / identifier
    execution = strict_loads((directory / "result.json").read_text())
    check_execution(entry, execution)
    cases = directory / "cases.jsonl"
    nodes = [strict_loads(line) for line in cases.read_text().splitlines()]
    observed = []
    for group, summary in entry["groups"].items():
        step = directory / "steps" / group
        cwd = step / "work" if config["groups"][group]["isolate"] == "installed" else project
        counts, rows, problems = testing_run.parse_junit(step / "junit.xml", project, cwd, step=group)
        if (problems or not rows or summary["reused"] or not counts.pop("consistent")
                or summary["counts"] != counts or summary["skips"] != testing_run.skip_summary(rows)):
            raise ValueError(f"Inconsistent test results for {group}")
        observed.extend(rows)

    def identities(rows):
        return sorted((x["step"], x["node"], x["outcome"]) for x in rows)

    if identities(observed) != identities(nodes) or len({(x["step"], x["node"]) for x in nodes}) != len(nodes):
        raise ValueError("Missing or duplicate case evidence")
    return {"plan": plan, "commit": binding["commit"], "run_id": member["run_id"], "accepted": True,
            "case_count": len(nodes), "cases": fingerprint(identities(nodes)),
            "checker": identifier, "host": execution["host"]["platform"], "forge": execution["forge_version"],
            "source": card["source"]["sha256"], "card": binding["card"], "checks": entry["checks"],
            "inputs": entry["evidence"]["inputs"], "external": entry["evidence"]["card_inputs"],
            "steps": steps, "groups": {k: {"counts": v["counts"], "skips": v["skips"]}
                                       for k, v in entry["groups"].items()}}


def run_gates(root, python, plans):
    """Use normal project commands. Keep both status checks and all native evidence."""
    binding = strict_loads((root / "bundle/binding.json").read_text())
    checked_bundle(root, binding)
    if not plans or len(set(plans)) != len(plans) or not set(plans) <= binding["plans"].keys():
        raise ValueError("Choose distinct, available full gate plans")
    home = root / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), JFORGE_HOME=str(root / "forge"),
               JFORGE_CONFIG_HOME=str(root / "config"), MPLCONFIGDIR=str(root / "mpl"),
               XDG_CACHE_HOME=str(home / ".cache"), XDG_CONFIG_HOME=str(home / ".config"),
               JARVIS_SAMPLERS_HOME=str(root / "samplers"), JARVIS_SCAN_REF_REGISTRY=str(root / "refs.json"),
               JARVIS_OPERAS_CURVE_CACHE_ROOT=str(root / "operas-cache"), PYTHONDONTWRITEBYTECODE="1",
               PATH=str(python.parent) + os.pathsep + os.environ["PATH"], MPLBACKEND="Agg")
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)
    command = [str(python), "-B", "-m", "jarvis_forge", "--home", env["JFORGE_HOME"], "--json"]

    def call(name, *args):
        with (root / (name + ".json")).open("xb") as out, (root / (name + ".log")).open("xb") as log:
            subprocess.run([*command, *args], cwd=root, env=env, stdout=out, stderr=log, check=True)
        return json.loads((root / (name + ".json")).read_text())

    call("init", "init")
    checker = root / "bundle/checker.yaml"
    project = root / "gates"
    create = ["project", "create", project.name, "--from", checker]
    preview = call("preview", *create, "--dry-run")["migration"]
    check_mapping(binding, preview, plans)
    imported = call("import", *create, "--digest", preview["digest"])["migration"]
    check_mapping(binding, imported, plans)
    for plan in plans:
        call(plan + ".run", "run", project, "--plan", plan)
        call(plan + ".status", "status", project, "--plan", plan)
        call(plan + ".native", "test", "status", checker, "--profile", plan)
        proof = gate_receipt(root, plan)
        with (root / (plan + ".proof.json")).open("x") as stream:
            json.dump(proof, stream, indent=2, allow_nan=False)
            stream.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", nargs="?", choices=sorted(testing.GATE_PROFILES),
                        help="Run only this plan. By default, run all bundled gates in order.")
    args = parser.parse_args()
    root = Path.cwd()
    binding = strict_loads((root / "bundle/binding.json").read_text())
    run_gates(root, Path(sys.executable), [args.plan] if args.plan else list(binding["plans"]))
