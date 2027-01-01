"""Run large Portal reads outside the scheduler GIL, one per active step."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from ..adapters.process import wait_for
from ..identity import canonical, strict_loads
from ..portal_io import PortalIO
from . import commands, validation

WORKER_BYTES = 64 * 1024 * 1024


async def read(io, spec, call, deadline):
    if io._path(spec["path"]).stat().st_size < WORKER_BYTES:
        return await io.read(spec)
    # No input file or executable is taken from the child program's environment.
    # Only descriptors and the small extracted result cross this boundary.
    with TemporaryDirectory(dir=call["directory"]) as folder:
        root = Path(folder).resolve()
        request = {
            "root": str(io.root),
            "spec": spec,
            "portal": call["inputs"]["layout"]["providers"]["portal"],
        }
        (root / "request").write_text(canonical(request), encoding="utf-8")
        env = dict(
            os.environ,
            PYTHONPATH=os.pathsep.join(str(Path(p).resolve()) for p in sys.path if p),
        )
        limit = commands.remaining(call, deadline)
        with (root / "log").open("wb") as log:
            proc = subprocess.Popen(
                [sys.executable, "-m", __spec__.name],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            status = wait_for(proc, limit, call.get("cancel"))
        if status["killed"]:
            raise commands.Halt(status["killed"])
        if status["returncode"]:
            raise ValueError("Portal read failed: " + commands._tail(root / "log"))
        return strict_loads((root / "result").read_text(encoding="utf-8"))


if __name__ == "__main__":
    request = strict_loads(Path("request").read_text(encoding="utf-8"))
    spec = request["spec"]
    if (
        validation.providers({"input": [], "output": [spec]})["portal"]
        != request["portal"]
    ):
        raise ValueError("Portal provider changed in the reader process")
    values = asyncio.run(PortalIO(Path(request["root"])).read(spec))
    Path("result").write_text(canonical(values), encoding="utf-8")
