"""A fresh process per measurement keeps cumulative child usage out of the controller."""
import json
from pathlib import Path
import platform
import resource
import subprocess
import sys
import time


def measure(output, argv):
    start = time.monotonic_ns()
    proc = subprocess.run(argv, check=False)
    elapsed = time.monotonic_ns() - start
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    info = {"exit": proc.returncode, "elapsed_seconds": elapsed / 1e9,
            "cpu_seconds": usage.ru_utime + usage.ru_stime,
            "host": [platform.system(), platform.release(), platform.machine(), platform.node()],
            "method": "getrusage", "scope": "maximum RSS of a waited child, not summed across processes",
            "interval": None, "cost": "one wrapper process, no sampling"}
    if sys.platform in {"darwin", "linux"} and usage.ru_maxrss > 0:
        info["peak_rss_bytes"] = usage.ru_maxrss * (1 if sys.platform == "darwin" else 1024)
    else:
        info["unobserved"] = ["peak_rss_bytes"]
    with Path(output).open("x") as handle:
        json.dump(info, handle, allow_nan=False)


if __name__ == "__main__":
    measure(sys.argv[1], sys.argv[2:])
