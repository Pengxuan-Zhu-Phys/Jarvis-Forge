"""Individual suite and benchmark leaves share the record scheduler."""
from __future__ import annotations

import os
from pathlib import Path
import shlex
import shutil
import sys

from ..checkpoint import checked_file
from ..identity import file_digest, strict_loads
from .protocol import write_json


def measure(ctx, argv, mode, exit_codes):
    path = Path(__file__).with_name("measure.py")
    binary = ctx.call["program"]
    ctx.call["program"] = sys.executable
    ctx.invoke(["-I", "-B", str(path), str(ctx.work / "measurements.json"), binary, *argv])
    data = strict_loads(checked_file(ctx.work, "measurements.json").read_text())
    if data["exit"] not in exit_codes:
        raise ValueError(f"Measured process exited {data['exit']}.")
    data["mode"] = mode
    write_json(ctx.work / "measurements.json", data)
    ctx.publish("measurements.json")
    return {"measurements": data, "exit": data["exit"]}


def entry(ctx):
    binary = Path(ctx.call["program"])
    return {"software": {"path": ctx.call.get("prefix") or str(binary.parent),
                         "entrypoint": str(binary), "digest": file_digest(binary)}}


def suite_step(ctx, tree, suite, step):
    from ...suite import load_suite, make_plan
    from ...environment import probe_command

    base = Path(ctx.call["run_dir"]) / "suite"
    base.mkdir(exist_ok=True)
    source = base / "source"
    origin = ctx.source(tree)
    if not source.exists():
        shutil.copytree(origin, source, symlinks=True)
    if source.is_symlink() or file_digest(checked_file(origin, suite)) != file_digest(checked_file(source, suite)):
        raise ValueError("Suite definition changed in the shared workspace.")
    config = load_suite(checked_file(source, suite))
    if config["config"].get("environment", {}).get("name"):
        if not ctx.call.get("process"):
            raise ValueError("Bind the managed environment on the record.")
        # The controller already activated and verified the environment.
        config["config"]["environment"].pop("name")
    plan = make_plan(config, base, materialize=True)
    for spec in plan["inputs"].values():
        target = Path(spec["snapshot"])
        if (not Path(spec["source"]).is_relative_to(source)
                or file_digest(checked_file(origin, Path(spec["source"]).relative_to(source).as_posix())) != spec["sha256"]):
            raise ValueError("Suite input is outside the staged tree.")
        target.parent.mkdir(exist_ok=True, parents=True)
        if not target.exists():
            shutil.copyfile(spec["source"], target)
        if target.is_symlink() or file_digest(target) != spec["sha256"]:
            raise ValueError("A shared input changed before execution.")
        archived = ctx.work / target.relative_to(base)
        archived.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(target, archived)
        ctx.publish(archived.relative_to(ctx.work).as_posix())
    selected = next((s for s in plan["steps"] if s["id"] == step), None)
    if not selected:
        raise ValueError(f"Missing suite step {step}.")
    cwd = Path(selected["cwd"])
    if not cwd.is_relative_to(base) and not cwd.is_relative_to(source):
        raise ValueError("Step directory leaves the suite.")
    cwd.mkdir(exist_ok=True, parents=True)
    script = ["set -e", "set -o pipefail"]
    if shell := plan["environment_shell"]:
        if (not Path(shell["path"]).is_relative_to(source)
                or file_digest(checked_file(origin, Path(shell["path"]).relative_to(source).as_posix())) != shell["sha256"]):
            raise ValueError("Activation leaves the suite.")
        shutil.copyfile(shell["path"], ctx.work / "activate.sh")
        if ctx.publish("activate.sh")["sha256"] != shell["sha256"]:
            raise ValueError("Suite activation changed.")
        script.append("source " + shlex.quote(shell["path"]))
    script.append(probe_command(ctx.work / "activation.json"))
    if "argv" in selected:
        script.append('command -v -- "$1" > ' + shlex.quote(str(ctx.work / "executable.txt")))
    script.append(selected.get("script", 'exec "$@"'))
    code = ctx.invoke(["--noprofile", "--norc", "-c", "\n".join(script), step, *selected.get("argv", [])],
                      env=selected["variables"], cwd=cwd, accepted=[selected["expect_exit_code"]])
    ctx.publish("activation.json")
    if "argv" in selected:
        ctx.publish("executable.txt", "text/plain")
    declared = {}
    for name in selected["artifacts"]:
        dest = ctx.work / "outputs" / name
        dest.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(checked_file(cwd, name), dest)
        declared["outputs/" + name] = ctx.publish("outputs/" + name, "application/octet-stream")
    return {"exit": code, "files": declared, "activation": strict_loads((ctx.work / "activation.json").read_text())}


def _upstream(ctx, entries):
    parents = {}
    for key, rows in entries.items():
        outputs, dirs = {}, []
        for row in rows:
            for name, docs in row.items():
                for item in docs:
                    path = ctx.source(item)
                    outputs.setdefault(name, []).append(str(path))
                    if str(path.parent) not in dirs:
                        dirs.append(str(path.parent))
        parents[key] = {"outputs": outputs, "dirs": dirs}
    return parents


def bench_step(ctx, tree, card, plan, case, step, index, count, upstream, fetch, software):
    from ... import bench, bench_cards
    root = ctx.source(tree)
    source = bench_cards.load(checked_file(root, card))
    _, cases = bench_cards.select_cases(source, profile=plan)
    item = next((row for row in cases if row["name"] == case), None)
    task = next((row for row in source["steps"] if row["name"] == step), None)
    if not item or not task or index >= count:
        raise ValueError("The benchmark selection changed.")
    for facts in software.values():
        if file_digest(facts["entrypoint"]) != facts["digest"]:
            raise ValueError("A benchmark executable changed.")
    bindings = bench_cards.bindings_for(source, item, task, index=index, count=count, task=ctx.work,
                                        upstream=_upstream(ctx, upstream), software=software,
                                        fetch={key: {"path": str(ctx.source(artifact))} for key, artifact in fetch.items()})
    if bench_cards.step_repeat(task, bindings) != count:
        raise ValueError("The repeat count changed.")
    bench._stage(task, bindings, ctx.work, write=True)
    env = {"BENCH_DIR": source["dir"], "CASE_DIR": item.get("dir") or "", "CASE_NAME": case,
           "TASK_DIR": str(ctx.work), "SEED": str(bindings["seed"] or ""), "REPEAT_INDEX": str(index)}
    env.update({key: str(value) for key, value in bench_cards.expand(task["env"], bindings, where=step).items()})
    if comparison := task.get("compare"):
        target = bench_cards.expand(comparison["actual"], bindings, where=step)
        expected = bench_cards.expand(comparison["expected"], bindings, where=step)
        select = bench_cards.expand(comparison["select"], bindings, where=step)
        rows = []
        sources = target if isinstance(target, list) else [target]
        for i, source_path in enumerate(sources):
            found = bench.select_items(bench._load_document(Path(source_path)), select)
            if expected == "baseline":
                if not found:
                    raise ValueError("No matching benchmark results.")
                rows.append({"source": i, "actual": found, "status": "recorded"})
                continue
            reference = bench._load_document(Path(expected))
            rows.extend(bench._compare_document(found, reference, comparison, f"r{i:03d}:" if len(sources) > 1 else ""))
        if not rows:
            raise ValueError("No matching benchmark results.")
        write_json(ctx.work / "comparison.json", rows)
        ctx.publish("comparison.json")
        if any(row["status"] == "failed" for row in rows):
            raise ValueError("Benchmark comparison failed.")
        return {"files": {}, "summary": {}, "metrics": {"comparison": rows}, "exit": 0}
    commands = list(task["commands"])
    if task.get("verify"):
        commands.append(task["verify"])
    for command in commands:
        expanded = bench_cards.expand(command, bindings, where=step)
        argv = (["bash", "--noprofile", "--norc", "-c", expanded] if isinstance(expanded, str)
                else list(map(str, expanded)))
        if not argv or not argv[0]:
            raise ValueError("An empty benchmark command cannot be executed.")
        program = shutil.which(argv[0], path=(ctx.call.get("process") or os.environ).get("PATH"))
        if not program:
            raise ValueError(f"Missing executable {argv[0]}.")
        ctx.call["program"] = program
        ctx.invoke(argv[1:], env=env)
    outputs, files, metrics = {}, {}, {}
    for name, pattern in task["outputs"].items():
        matches = sorted(ctx.work.glob(pattern))
        if not matches:
            raise ValueError(f"Missing output {name}.")
        outputs[name] = []
        for path in matches:
            if path.is_symlink():
                raise ValueError("Symlink in benchmark output.")
            for f in sorted(path.rglob("*")) if path.is_dir() else [path]:
                if not f.is_file():
                    continue
                rel = f.relative_to(ctx.work).as_posix()
                ref = files[rel] = ctx.publish(rel, "application/octet-stream")
                outputs[name].append(ref)
                if f.suffix == ".json":
                    metrics.setdefault(name, []).append(strict_loads(f.read_text()))
        if not outputs[name]:
            raise ValueError(f"No files matched the declared output {name}.")
    return {"files": files, "summary": outputs, "metrics": metrics, "exit": 0}
