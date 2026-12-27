"""Review a pinned product against a delivered project and replay original checks separately."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import xml.etree.ElementTree as ET

import yaml

from jarvis_forge import testing
from jarvis_forge.verification.handoff import inventory, pin
from jarvis_forge.verification.identity import file_digest


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf8")


def reviewed(path, digest):
    if path.is_symlink() or not path.is_file() or file_digest(path) != digest:
        raise ValueError(f"Review changed or missing input: {path}")
    return path


def workflow(path, policy):
    """Read the original commands as data. Never execute shell fragments from a workflow."""
    document = yaml.load(path.read_text(encoding="utf8"), Loader=yaml.BaseLoader)
    job = document["jobs"][policy["job"]]
    commands, profiles = [], []
    for step in job["steps"]:
        code = step.get("run", "").replace(chr(92) + "\n", " ").strip()
        for line in code.splitlines():
            if line.strip().startswith("python -m pytest"):
                commands.append(shlex.split(line)[3:])
            elif line.strip().startswith("jforge "):
                args = shlex.split(line)
                if args[1:2] == ["--home"]:
                    args = [args[0], *args[3:]]
                if args == ["jforge", "init"]:
                    continue
                if len(args) == 9 and args[6:8] == ["|", "tee"]:
                    args = args[:6]
                if len(args) != 6 or args[:5] != ["jforge", "--json", "test", "run", "--profile"]:
                    raise ValueError(f"Review workflow selectors: {path}")
                profiles.append(args[5])
    if (set(document["on"]) != set(policy["events"]) or commands != policy.get("pytest", [])
            or profiles != ([policy["profile"]] if "profile" in policy else [])
            or bool(profiles) == bool(commands)
            or document["permissions"] != {"contents": "read"}):
        raise ValueError(f"Review workflow events, privileges and selectors: {path}")
    return {"events": document["on"], "runner": job["runs-on"], "job": policy["job"],
            "pytest": commands, "profiles": profiles, "sha256": file_digest(path)}


def coverage(spec, original, scopes, gates):
    card = next(c for c in original["cards"] if c["file"] == spec["checker"])
    groups = {g: card["groups"][g] for steps in gates.values() for g in steps if g in card["groups"]}
    files = {path for group in groups.values() for path in group["files"]}
    pairs = spec["pairs"]
    cases = {Path(m["card"]).stem + "." + c for scope in scopes.values()
             for m in scope["members"] for c, _ in m["cases"]}
    named = {name for names in pairs.values() for name in names}
    selectors = {arg.split("::")[0] for job in spec["workflows"].values() for args in job.get("pytest", [])
                 for arg in args if arg.startswith("tests/")}
    if (set(pairs) - files or named != cases or selectors - set(pairs)
            or any(not names for names in pairs.values())):
        raise ValueError("Review unmatched original files, CI selectors or independent cases")
    return {"profiles": card["profiles"], "gates": gates, "groups": groups, "checks": card["checks"],
            "behavioral_pairs": pairs, "reference_only_files": sorted(files - set(pairs)),
            "equivalence_approved": False}


def review(source, project, spec):
    original = inventory(source)
    if original["commit"] != spec["commit"] or original["review"]:
        raise ValueError(f"Review the product revision and inventory: {original['review']}")
    for path, item in original["files"].items():
        if item["state"] != "tracked" and not (item["state"] == "local" and item["kind"] == "input"):
            raise ValueError(f"Review local test or modified input: {path}")
    for path, digest in spec["inputs"].items():
        reviewed(source / path, digest)
    workflows = {name: workflow(reviewed(source / job["path"], job["sha256"]), job)
                 for name, job in spec["workflows"].items()}
    checker = testing.load_card(source / spec["checker"])
    gates = {name: testing.select(checker, profile=name)["ids"] for name in spec["plans"]}
    for job in workflows.values():
        for profile in job["profiles"]:
            path = testing.project_card(source)
            if path != source / spec["checker"]:
                raise ValueError("The workflow would run a different test card")
            job["selection"] = testing.select(checker, profile=profile)["ids"]
    if {v["path"] for v in spec["workflows"].values()} != {
            path for path, item in original["files"].items() if item["kind"] == "ci"}:
        raise ValueError("Review new or removed workflows")
    manifest = yaml.safe_load((project / "jarvis.forge.yaml").read_text())
    if (manifest["name"], manifest["revision"]) != (spec["project"], spec["revision"]):
        raise ValueError("Wrong validation project or revision")
    scopes = {plan: pin(project, plan) for plan in spec["plans"]}
    if {name: data["digest"] for name, data in scopes.items()} != spec["plans"]:
        raise ValueError("Review changed validation inputs or selection")
    return {"original": original, "workflows": workflows, "scopes": scopes,
            "comparison": coverage(spec, original, scopes, gates)}


def snapshot(source, spec, output, corpus):
    """Read only the selected revision. Never copy working data from the test tree."""
    target = output / source.name
    target.mkdir()
    with tempfile.TemporaryFile() as data:
        subprocess.run(["git", "archive", "--format=tar", spec["commit"], "--",
                        *spec["snapshot"], *spec["inputs"]], stdout=data, cwd=source, check=True)
        data.seek(0)
        with tarfile.open(fileobj=data) as archive:
            for member in archive:
                path = target / member.name
                if not path.resolve().is_relative_to(target) or not (member.isdir() or member.isfile()):
                    raise ValueError(f"Unsupported snapshot entry: {member.name}")
                if member.isfile():
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as stream, path.open("xb") as dest:
                        shutil.copyfileobj(stream, dest)
                    path.chmod(0o755 if member.mode & 0o111 else 0o644)
    siblings = dict(spec.get("siblings", {}))
    if corpus:
        for name, patterns in spec.get("corpus", {}).items():
            siblings[name] = [*siblings.get(name, []), *patterns]
    inputs = {}
    for name, patterns in siblings.items():
        if not name or name in {".", "..", source.name} or Path(name).name != name:
            raise ValueError(f"Invalid sibling name: {name}")
        root = source.parent / name
        for pattern in patterns:
            if root.is_symlink() or Path(pattern).is_absolute() or ".." in Path(pattern).parts:
                raise ValueError(f"Unexpected reference pattern: {name}/{pattern}")
            paths = sorted(root.glob(pattern))
            if not paths:
                raise ValueError(f"Missing reference inputs: {name}/{pattern}")
            for path in paths:
                if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                    raise ValueError(f"Unexpected reference input: {path}")
                rel = path.relative_to(source.parent)
                dest = output / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    raise ValueError(f"Duplicate reference input: {rel}")
                shutil.copyfile(path, dest)
                inputs[rel.as_posix()] = file_digest(dest)
    return target, inputs


def junit(path, allowed):
    rows = []
    for case in ET.parse(path).iter("testcase"):
        state = "passed"
        reason = ""
        for child in case:
            if child.tag in {"failure", "error", "skipped"}:
                reason = child.get("message", "").removeprefix("Skipped: ")
                state = child.tag
                if state == "skipped" and not any(re.fullmatch(rule, reason) for rule in allowed):
                    state = "unexpected-skip"
                break
        rows.append({"class": case.get("classname"), "name": case.get("name"),
                     "status": state, "reason": reason})
    return {"cases": rows, "passed": any(row["status"] == "passed" for row in rows)
            and all(row["status"] in {"passed", "skipped"} for row in rows)}


def replay(root, python, job, out):
    out.mkdir()
    home = out / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), MPLBACKEND="Agg", MPLCONFIGDIR=str(home / "mpl"),
               JARVIS_SCAN_REF_REGISTRY=str(home / "refs.json"), JARVIS_SAMPLERS_HOME=str(home / "samplers"),
               PATH=str(python.parent) + os.pathsep + os.environ["PATH"], JFORGE_STEP_DIR=str(out))
    for key in ("PYTHONPATH", "PYTHONHOME", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        env.pop(key, None)
    if "profile" in job:
        from compare_ci import evidence

        forge = out / "forge"
        env.update(JFORGE_HOME=str(forge), JFORGE_CONFIG_HOME=str(home / "config"))
        command = [str(python), "-I", "-m", "jarvis_forge", "--home", str(forge)]
        with (out / "ci.log").open("wb") as log, (out / "ci.json").open("wb") as result:
            subprocess.run([*command, "init"], cwd=root, env=env, stdout=log, stderr=log, check=True)
            run = subprocess.run([*command, "--json", "test", "run", "--profile", job["profile"]],
                                 cwd=root, env=env, stdout=result, stderr=log, timeout=7200)
        if run.returncode:
            return False
        scope = evidence(out)["scope"]
        write(out / "report.json", scope)
        return scope["profile"] == job["profile"] and scope["steps"] == job["selection"]
    reports = []
    for index, args in enumerate(job["pytest"], 1):
        path = out / f"{index}.xml"
        command = [str(python), "-m", "pytest", *args, "--tb=short", "-ra", "--junitxml", str(path)]
        with (out / f"{index}.log").open("wb") as log:
            result = subprocess.run(command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
                                    timeout=7200)
        report = junit(path, job.get("allowed_skips", [])) if path.is_file() else {"cases": [], "passed": False}
        report.update(argv=command, exit_code=result.returncode, passed=report["passed"] and result.returncode == 0)
        reports.append(report)
        write(out / "report.json", reports)
    return bool(reports) and all(row["passed"] for row in reports)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("policy", type=Path)
    parser.add_argument("source", type=Path)
    parser.add_argument("project", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--python", type=Path, help="Reference Python with pytest. Omit for review only.")
    parser.add_argument("--workflow", action="append", help="Select original workflow jobs by policy key.")
    parser.add_argument("--plan", choices=sorted(testing.GATE_PROFILES), action="append",
                        help="Run a complete imported gate. Repeat to run both in order.")
    args = parser.parse_args()
    if not args.python and (args.workflow or args.plan):
        parser.error("Provide the reference --python to run original tests")
    if args.plan and len(set(args.plan)) != len(args.plan):
        parser.error("Select each plan once")
    spec = yaml.safe_load(args.policy.read_text())
    source = args.source.resolve()
    out = args.output.resolve()
    if any(out.is_relative_to(p.resolve()) for p in (source, args.project)):
        parser.error("Choose a new directory outside both projects")
    report = review(source, args.project.resolve(), spec)
    out.mkdir()
    write(out / "review.json", report)
    if not args.python:
        return
    selected = args.workflow or ([] if args.plan else spec["workflows"])
    jobs = {key: spec["workflows"][key] for key in selected}
    results = {}
    for name, job in jobs.items():
        with tempfile.TemporaryDirectory(dir=out) as directory:
            root, inputs = snapshot(source, spec, Path(directory), False)
            write(out / f"{name}-inputs.json", inputs)
            results[name] = replay(root, args.python.absolute(), {**job, **report["workflows"][name]}, out / name)
            write(out / "results.json", results)
    if args.plan:
        from gates import run_gates
        from prepare import prepare
        prepare(source, spec, args.project.resolve(), out / "bundle")
        run_gates(out, args.python.absolute(), args.plan)
        results.update({plan: True for plan in args.plan})
        write(out / "results.json", results)
    if not all(results.values()):
        raise SystemExit(f"Reference checks failed: {results}")


if __name__ == "__main__":
    main()
