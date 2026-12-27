"""Compare uninterrupted and interrupted runs, opening archives only after shutdown."""
import json
import math
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import uuid

BUDGET = 256


def execute(root, mode, name, redis, script):
    from jarvishep2.core import Jarvis2Core
    from jarvishep2.runtime import checkpoint_policy

    task = runpy.run_path(script)["card"]("Random")
    task["Scan"]["name"] = name
    task["Sampling"]["Bounds"].update(point_number=BUDGET)
    task["Operas"]["Modules"][0].update(name="Sum", operator="jarvishep2.testing.resume.slow_sum")
    task.update(task_root=str(root), task_result_dir=str(root), scan_name=name, skip_render_plots=True,
                Runtime={"mode": "redis", "workers": 2, "batch_size": 4, "max_inflight": 8,
                         "redis": redis, "Watchdog": {"enabled": False}},
                EnvReqs={"V2": {"archiver": {"mode": "process", "batch_size": 4}}})
    if mode == "interrupt":
        checkpoint_policy.START_AFTER = 0.05
        submit = checkpoint_policy.CheckpointPolicy.submit

        def cut(self, payload):
            accepted = submit(self, payload)
            if accepted:
                if not self.wait(timeout=30):
                    raise TimeoutError("Checkpoint was not published")
                checkpoint_policy.CheckpointPolicy.submit = submit
                (root / "cut").touch()
                signal.raise_signal(signal.SIGINT)
            return accepted

        checkpoint_policy.CheckpointPolicy.submit = cut
    result = Jarvis2Core(task).run(resume=mode == "resume", write_run_summary=False)
    if mode == "interrupt":
        if not (root / "cut").exists() or result.exit_code != 130:
            raise RuntimeError(f"Expected an interrupted scan: {result}")
    elif not result.ok:
        raise RuntimeError(f"Failed {mode}: {result}")


def records(root):
    from jarvishep2.database import SimpleHDF5Writer

    rows = {}
    for path in sorted((root / "DATABASE").glob("*.hdf5")):
        for row in SimpleHDF5Writer(str(path)).read_records():
            key = str(row["uuid"])
            x, y = float(row["x"]), float(row["y"])
            if not key or key in rows or not all(math.isclose(float(row[k]), x + y, rel_tol=1e-12)
                                               for k in ("z", "LogL", "LogL_Z")):
                raise ValueError(f"Duplicate or invalid persisted point: {key}")
            rows[key] = (x, y, float(row["z"]), float(row["LogL"]), float(row["LogL_Z"]), str(row["status"]))
    return rows


def compare(base, script):
    server = runpy.run_path(script)["redis_server"]
    token = uuid.uuid4().hex[:12]
    snapshots = {}
    for mode in ("baseline", "interrupt", "resume"):
        label = "full" if mode == "baseline" else "split"
        name = f"vf-{label}-{token}"
        root = base / label
        root.mkdir(exist_ok=True)
        with server(root) as config:
            subprocess.run([sys.executable, "-I", __file__, script, mode, name, json.dumps(config)],
                           cwd=root, check=True, timeout=150)
        snapshots[mode] = records(root)
        if mode == "interrupt" and not (root / "checkpoints" / name / "Random/checkpoint.sqlite").is_file():
            raise ValueError("No checkpoint after interrupt")
    full, partial, final = (snapshots[k] for k in ("baseline", "interrupt", "resume"))
    if (len(full) != BUDGET or full != final or not 0 < len(partial) < BUDGET
            or not partial.items() <= final.items()):
        raise ValueError(f"Recovery mismatch: {len(full)}, {len(partial)}, {len(final)}")
    return {"budget": BUDGET, "before_resume": len(partial), "recovered": len(final), "matched": len(full)}


if __name__ == "__main__":
    if len(sys.argv) == 2:
        with runpy.run_path(sys.argv[1])["workspace"]() as root:
            Path("resume.json").write_text(json.dumps(compare(root, sys.argv[1]), indent=2))
    else:
        execute(Path.cwd(), sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), sys.argv[1])
