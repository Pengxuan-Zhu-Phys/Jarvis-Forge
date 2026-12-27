"""HEP scans with private Redis, independently recomputed observables and recorded outputs."""
import itertools
import json
import math
import os
from pathlib import Path
import socket
import sys
import tempfile
import uuid
from contextlib import contextmanager


@contextmanager
def workspace():
    """Release process-owned log files before removing a scan directory on NFS."""
    from jarvishep2.logging import shutdown_jarvis_logging

    with tempfile.TemporaryDirectory(prefix="forge-") as name:
        root = Path(name)
        paths = dict(MPLBACKEND="Agg", JARVIS_SAMPLERS_HOME=str(root / "samplers"),
                     JARVIS_SCAN_REF_REGISTRY=str(root / "refs.json"))
        previous = {key: os.environ.get(key) for key in paths}
        os.environ.update(paths)
        try:
            yield root
        finally:
            try:
                shutdown_jarvis_logging()
            finally:
                for key, value in previous.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


@contextmanager
def redis_server(root):
    from jarvishep2.queue.redis_server import ensure_local_redis

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        host, port = sock.getsockname()
    config = {"host": host, "port": port, "db": 0, "managed": False}
    server = ensure_local_redis(redis_config=config, work_dir=str(root), force_start=True)
    try:
        yield config
    finally:
        server.stop()


def card(method):
    bounds = {"Bridson": {"radius": 0.35, "max_attempt": 30, "seed": 42},
              "Random": {"point_number": 6, "seed": 11}, "Grid": {"seed": 0}}
    limits = {"min": 0.0, "max": 1.0, **({"num": 3} if method == "Grid" else {"length": 1.0})}
    return {
        "Scan": {"name": method.lower() + "-opera"},
        "EnvReqs": {"V2": {"workers": 2, "batch_size": {"Random": 2, "Grid": 3, "Bridson": 4}[method]}},
        "Sampling": {
            "Method": method, "Bounds": bounds[method],
            "Variables": [{"name": k, "distribution": {"type": "Flat", "parameters": dict(limits)}}
                          for k in ("x", "y")],
            "LogLikelihood": [{"name": "LogL_Z", "expression": "z"}],
        },
        "Operas": {"Modules": [{
            "name": "TrivialEggbox", "operator": "jarvishep2.testing.eggbox.eggbox2d_numpy",
            "call_mode": "call", "input": [{"name": k, "expression": k} for k in ("x", "y")],
            "output": [{"name": "z", "entry": "z"}],
        }]},
    }


def verify_rows(method, count, records):
    if not count or len(records) != count:
        raise ValueError(f"Archive length {len(records)} disagrees with {count} completed samples")
    points, max_error = [], 0.0
    for row in records:
        x, y = float(row["x"]), float(row["y"])
        if not (0 <= x <= 1 and 0 <= y <= 1):
            raise ValueError(f"Outside the unit square: {(x, y)}")
        expected = (math.sin(x) * math.cos(y) + 2.0) ** 5
        for key in ("z", "LogL_Z", "LogL"):
            value = float(row[key])
            if not math.isclose(value, expected, rel_tol=1e-10, abs_tol=1e-12):
                raise ValueError(f"{key} at {(x, y)}: {value} != {expected}")
            max_error = max(max_error, abs(value - expected))
        points.append((x, y))
    if len(set(points)) != count:
        raise ValueError("Duplicate coordinates")
    if method == "Grid":
        expected = list(itertools.product((0.0, 0.5, 1.0), repeat=2))
        if count != len(expected) or any(not any(math.dist(p, q) < 1e-8 for p in points) for q in expected):
            raise ValueError("Grid does not cover the expected 3 by 3 lattice")
    elif method == "Random":
        import numpy as np
        draws = np.random.default_rng(11).random((6, 2))
        if count != 6 or not np.allclose(sorted(points), sorted(map(tuple, draws)), rtol=0, atol=1e-12):
            raise ValueError("Random scan changed its budget or seeded proposals")
    elif method == "Bridson":
        if count < 4 or min(math.dist(p, q) for p, q in itertools.combinations(points, 2)) < 0.35 - 1e-7:
            raise ValueError("Bridson coverage or exclusion radius failed")
    else:
        raise ValueError(method)
    return {"method": method, "count": count, "max_absolute_error": max_error, "points": sorted(points)}


def scan(method, root):
    import yaml
    from jarvishep2.core import Jarvis2Core
    from jarvishep2.database import SimpleHDF5Writer

    path = root / "task.yaml"
    task = card(method)
    # HEP checks live process names across workspaces, even with private Redis.
    task["Scan"]["name"] = f"vf-{method.lower()}-{uuid.uuid4().hex[:12]}"
    path.write_text(yaml.safe_dump(task, sort_keys=False))
    with redis_server(root) as redis:
        core = Jarvis2Core()
        core.load_task_yaml(str(path))
        core.config.update(task_root=str(root), project_root=str(root), task_result_dir=str(root),
                           skip_render_plots=method != "Bridson")
        core.config["Runtime"].update(redis=redis, Watchdog={"enabled": False})
        core.runtime = core.config["Runtime"]
        core._populate_info_from_config()
        outcome = core.run(write_run_summary=False)
        if (not outcome.ok or outcome.failed or outcome.cancelled
                or outcome.submitted != outcome.completed or outcome.completed != outcome.archived):
            raise ValueError(f"Incomplete run: {outcome}")
        records = SimpleHDF5Writer(str(root / "DATABASE/samples.hdf5")).read_records()
        report = verify_rows(method, outcome.completed, records)
        if method == "Bridson":
            images = [p for p in root.rglob("*") if p.suffix.lower() in {".png", ".pdf", ".svg"}
                      and p.is_file() and p.stat().st_size]
            if (core.info["plot_scenes"].get("rendered") != "true"
                    or not any(p.stem == "samples" for p in images)):
                raise RuntimeError(f"Missing rendered plot under {root}")
            report["plots"] = sorted(str(p.relative_to(root)) for p in images)
    return report


if __name__ == "__main__":
    method = sys.argv[1]
    with workspace() as root:
        result = scan(method, root)
        Path(method.lower() + ".json").write_text(json.dumps(result, allow_nan=False, indent=2) + "\n")
