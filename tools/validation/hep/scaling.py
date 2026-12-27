"""Measure the warmed HEP pipeline, including child processes, Redis and HDF5."""
import json
import math
from pathlib import Path
import runpy
import shlex
import sys
import time

BUDGET = 16
MIN_SPEEDUP = 1.25


def calculator(path):
    output = "@Sdir/output_z.json"
    base = str(path.parent)
    return {"name": "AcceptanceSlow", "required_modules": [], "clone_shadow": False,
            "path": base, "installation": [], "initialization": [],
            "execution": {"path": base,
                          "commands": [{"cmd": f"python3 {shlex.quote(str(path))} {output}", "cwd": "@Sdir"}],
                          "input": [{"name": "inpjson", "path": "@Sdir/input.json", "type": "JSON",
                                     "save": False, "actions": [{"type": "Dump", "variables": [
                                         {"name": "seed", "expression": "1"}]}]}],
                          "output": [{"name": "oupjson", "path": output, "type": "JSON", "save": False,
                                      "variables": [{"name": "z", "entry": "z"}]}]}}


def measure(workers, root, redis, script):
    import numpy as np
    from jarvishep2.core import Jarvis2Core
    from jarvishep2.database import SimpleHDF5Writer
    from jarvishep2.sampling.sampler import SamplingVirtual

    db = str(root / "DATABASE/samples.hdf5")
    step = calculator(script)
    runtime = {"mode": "redis", "workers": workers, "redis": redis, "Watchdog": {"enabled": False}}
    core = Jarvis2Core({"Runtime": runtime, "task_root": str(root), "task_result_dir": str(root)})
    try:
        core.init_redis()
        core.init_factory({
            "sample_config": {"task_result_dir": str(root), "sample_dirs": str(root / "SAMPLE"),
                              "sample_artifacts": "always", "workflow_has_calculator": True,
                              "workflow_references_sdir": True},
            "mapper": {"type": "identity", "keys": ["x", "y"]},
            "calculator_modules": [step], "calculator_pools": {step["name"]: workers},
            "likelihood_expressions": [], "pull_timeout": 1, "handoff_to_staging": False,
        })
        core.init_archiver(db)
        sampler = SamplingVirtual()
        sampler.set_config(core.config)
        sampler.set_execution_plan_template(calculator_modules=[step], include_likelihood=False)
        core.set_sampler(sampler)
        core.factory.wait_for_worker_startup()
        pids = {worker.pid for worker in core.factory.workers if worker.pid and worker.is_alive()}
        if len(pids) != workers:
            raise RuntimeError(f"Expected {workers} live workers, got {pids}")

        def samples(label, size):
            batch = []
            for i in range(size):
                row = sampler._build_sample(np.array([0.1, 0.2]) * (i + 1))
                row.uuid = f"{label}-{workers}-{i}"
                batch.append(row)
            return batch

        core.submit_samples(samples("warmup", workers))
        core.wait_for_results(workers, timeout=120)
        batch = samples("measure", BUDGET)
        start = time.monotonic()
        core.submit_samples(batch)
        core.wait_for_results(workers + BUDGET, timeout=120)
        elapsed = time.monotonic() - start
    finally:
        core.shutdown(wait=True)
    rows = SimpleHDF5Writer(db).read_records()
    if len(rows) != workers + BUDGET or not all(float(r["z"]) == 1.0 for r in rows):
        raise ValueError("Worker scaling measurements require complete calculator outputs")
    return {"workers": workers, "sample_count": BUDGET, "elapsed_sec": elapsed,
            "samples_per_sec": BUDGET / elapsed, "archived": len(rows)}


def gate(one, two):
    for workers, result in enumerate((one, two), 1):
        if (result["workers"] != workers or result["sample_count"] != BUDGET
                or result["archived"] != workers + BUDGET or not math.isfinite(result["elapsed_sec"])
                or result["elapsed_sec"] <= 0
                or not math.isclose(result["samples_per_sec"], BUDGET / result["elapsed_sec"])):
            raise ValueError("Invalid throughput measurement")
    ratio = two["samples_per_sec"] / one["samples_per_sec"]
    return {"workers_1": one, "workers_2": two, "speedup_ratio": ratio, "min_required_ratio": MIN_SPEEDUP}


if __name__ == "__main__":
    runtime = runpy.run_path(sys.argv[1])
    results = []
    for workers in (1, 2):
        with runtime["workspace"]() as root, runtime["redis_server"](root) as redis:
            results.append(measure(workers, root, redis, Path(sys.argv[2])))
    metrics = gate(*results)
    Path("scaling.json").write_text(json.dumps({"gates": {"worker_scaling": metrics}}, allow_nan=False, indent=2))
    if metrics["speedup_ratio"] < MIN_SPEEDUP:
        raise SystemExit(f"Worker scaling below {MIN_SPEEDUP}: {metrics}")
