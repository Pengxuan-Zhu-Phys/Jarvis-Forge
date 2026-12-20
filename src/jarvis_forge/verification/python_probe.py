"""Standard-library-only probe run by the selected Python, outside the controller."""

from __future__ import annotations

import importlib
import importlib.util
import json
from pathlib import Path
import sys
import sysconfig


def origin(name):
    spec = importlib.util.find_spec(name)
    if spec is None or not spec.origin:
        raise ImportError(f"No concrete module {name!r} in the selected Python.")
    return spec.origin


def probe(request):
    result = {
        "executable": sys.executable,
        "prefix": sys.prefix,
        "version": sys.version.split()[0],
        "abi": sysconfig.get_config_var("SOABI") or "",
    }
    result["required_origins"] = {}
    for module in request["required"]:
        loaded = importlib.import_module(module)
        spec = loaded.__spec__
        if spec and spec.origin:
            result["required_origins"][module] = spec.origin
    # The interpreter and explicitly required imports are shared. Optional
    # target modules, however, belong only to the calls that select them.
    result["origins"], result["unavailable"] = {}, {}
    for name in request["modules"]:
        try:
            result["origins"][name] = origin(name)
        except Exception as exc:
            result["unavailable"][name] = f"Cannot locate module {name!r}: {exc}"
    if "distribution" in request:
        from importlib.metadata import distribution

        dist = distribution(request["distribution"])
        owned = {Path(dist.locate_file(file)).resolve() for file in dist.files or ()}
        for name, source in list(result["origins"].items()):
            if Path(source).resolve() not in owned:
                del result["origins"][name]
                result["unavailable"][name] = f"The selected distribution does not own {name!r} at {source}."
        result["distribution_version"] = dist.version
    return result


if __name__ == "__main__":
    # Running this file by path must not shadow the target's stdlib queue.
    from pathlib import Path
    if sys.path and Path(sys.path[0]).resolve() == Path(__file__).resolve().parent:
        sys.path.pop(0)
    try:
        print(json.dumps(probe(json.load(sys.stdin))))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
