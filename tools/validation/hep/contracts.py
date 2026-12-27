"""Exercise installed HEP contracts in a fresh interpreter, including deliberate faults."""
from concurrent.futures import TimeoutError as FutureTimeoutError
from importlib import import_module, metadata, util
import json
from pathlib import Path
import runpy
import shutil
import sys
from unittest.mock import patch


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def distribution(wheel=False):
    import jarvishep2
    from jarvishep2.versioning import ecosystem_versions, get_runtime_version

    version = metadata.version("Jarvis-HEP")
    package = Path(jarvishep2.__file__).resolve()
    dist = metadata.distribution("Jarvis-HEP")
    install = json.loads(dist.read_text("direct_url.json") or "{}")
    editable = install.get("dir_info", {}).get("editable", False)
    prefix = Path(sys.prefix).resolve()
    cli = Path(shutil.which("Jarvis")).resolve()
    require(util.find_spec("pytest") is None, "Use a product-only environment")
    require(cli.is_relative_to(prefix), "Jarvis and Python belong to different environments")
    require(get_runtime_version() == jarvishep2.__version__ == version, "Mixed distribution and runtime")
    if wheel or not editable:
        require(not editable and package.is_relative_to(prefix)
                and package == Path(dist.locate_file("jarvishep2/__init__.py")).resolve(),
                "Release requires an installed, non-editable distribution")
    else:
        from urllib.parse import urlparse, unquote
        source = Path(unquote(urlparse(install["url"]).path)).resolve()
        require(package == source / "jarvishep2/__init__.py", "Editable package is shadowed")
    names = {"Jarvis-HEP": "Jarvis-HEP", "Jarvis-HEP-Sampler": "Jarvis-HEP-Sampler",
             "Jarvis-Operas": "Jarvis-Operas", "Jarvis-PLOT": "JarvisPLOT",
             "Jarvis-HEP-Portal": "Jarvis-HEP-Portal"}
    versions = {label: metadata.version(name) for label, name in names.items()}
    read = metadata.version
    for missing in [None, *list(names)[1:]]:
        def lookup(name):
            if missing and name == names[missing]:
                raise metadata.PackageNotFoundError(name)
            if name == "Jarvis-HEP":
                return "1.0.0"
            return read(name)

        with patch("importlib.metadata.version", side_effect=lookup):
            rows = ecosystem_versions()
            require(rows == [{"name": k, "version": None if k == missing else v} for k, v in versions.items()],
                    f"Unexpected ecosystem with {missing} unavailable: {rows}")
    return {"package": str(package), "cli": str(cli), "interpreter": sys.executable,
            "editable": editable, "versions": versions}


def sdk():
    from jarvishep2.sampler_sdk import SDK_SPECIFIER, SamplerSDKError, require_sampler_sdk
    import jarvis_hep_sampler

    installed = require_sampler_sdk()
    require(installed == metadata.version("Jarvis-HEP-Sampler") == jarvis_hep_sampler.__version__
            and SDK_SPECIFIER == ">=1.2.2", "Incorrect sampler dependency")
    for value in ("1.2.1", "1.2.2rc1", "1.2.2", "1.3.0"):
        with patch("jarvishep2.sampler_sdk.version", return_value=value):
            try:
                actual = require_sampler_sdk()
            except SamplerSDKError as exc:
                require(value in ("1.2.1", "1.2.2rc1") and SDK_SPECIFIER in str(exc), str(exc))
            else:
                require(value in ("1.2.2", "1.3.0") and actual == value, value)
    with patch.object(jarvis_hep_sampler, "HOST_CONTRACT_VERSION", 0):
        try:
            require_sampler_sdk()
        except SamplerSDKError as exc:
            require("host contract 4" in str(exc), str(exc))
        else:
            raise ValueError("Incompatible host contract accepted")
    return {"installed": installed, "required": SDK_SPECIFIER}


def aliases():
    pairs = {"Sampling.bridson": "sampling.bridson", "Module.calculator": "calculators.calculator",
             "contracts.methods": "cardload.contracts.methods"}
    for alias, name in pairs.items():
        canonical = import_module("jarvishep2." + name)
        spec = canonical.__spec__
        require(import_module("jarvishep2." + alias) is canonical and canonical.__spec__ is spec
                and spec.name == "jarvishep2." + name and spec.parent == canonical.__package__, alias)
    return pairs


def schema():
    from jarvishep2.task_schema import schema_catalog_lint_errors, task_card_validator

    task = runpy.run_path(sys.argv[2])["card"]("Grid")
    require(not schema_catalog_lint_errors(), "Invalid schema catalog")
    validator = task_card_validator()
    validator.validate(task)
    task["Sampling"]["UnexpectedField"] = 1
    errors = list(validator.iter_errors(task))
    require(any(list(e.path) == ["Sampling"] and "UnexpectedField" in e.message for e in errors),
            "Unexpected sampling key was not diagnosed at its origin")
    return {"rejected": [e.message for e in errors]}


def scheduler():
    from jarvishep2.management.jobs import Invocation
    from jarvishep2.async_subprocess import AsyncSubprocessScheduler, SubprocessJob, SubprocessRuntimeConfig

    def command(code, timeout=None):
        return SubprocessJob(cmd=[sys.executable, "-c", code], shell=False,
                             cwd=str(Path.cwd()), timeout_sec=timeout)

    queue = AsyncSubprocessScheduler(SubprocessRuntimeConfig(max_concurrency=1, log_policy="quiet"))
    try:
        busy = queue.submit(command("import time; time.sleep(.5)"))
        invocation = Invocation(queue)
        try:
            invocation.run(command("open('late-write','w').close()"), timeout=0.02)
        except FutureTimeoutError:
            require(invocation.close(), "Timed out invocation did not close")
        else:
            raise ValueError("Queued writer did not time out")
        require(busy.result(timeout=8).ok, "Blocking job failed")
        stopped = queue.run(command("import time; time.sleep(5)", 0.2), timeout=8)
        require(stopped.timed_out and not stopped.ok, "Running child was not terminated")
        following = Invocation(queue)
        require(following.run(command("pass"), timeout=8).ok and following.close(), "Queue did not recover")
        require(not queue.active_subprocess_pids(), "Scheduler leaked a running child")
    finally:
        queue.shutdown()
    require(not Path("late-write").exists(), "Cancelled job executed")
    return {"queued_timeout": True, "running_timeout": True, "queue_recovered": True}


if __name__ == "__main__":
    probes = {"distribution": distribution, "wheel": lambda: distribution(wheel=True), "sdk": sdk,
              "schema": schema, "aliases": aliases, "scheduler": scheduler}
    case = sys.argv[1]
    Path(case + ".json").write_text(json.dumps(probes[case](), indent=2, allow_nan=False) + "\n")
