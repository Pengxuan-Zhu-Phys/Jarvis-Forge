"""Run pinned source and wheel projects in separate environments and compare their evidence."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import yaml

from jarvis_forge.verification.delivery import fetch_project
from jarvis_forge.verification.handoff import pin
from jarvis_forge.verification.identity import canonical, digest_text, file_digest


def check_receipt(run, status, plan, digest):
    def members(value):
        return [(item["card"], item["run_id"]) for item in value["records"]]

    if (not run["ok"] or not status["ok"] or not status["accepted"] or not members(run)
            or len(set(members(run))) != len(members(run)) or members(run) != members(status)
            or any(item["status"] != "passed" or not item["accepted"] for item in status["records"])
            or any(v["plan"] != plan or v["scope_digest"] != digest or v["status"] != "passed"
                   for v in (run, status))):
        raise ValueError("The status does not certify this run and its reviewed selection")


def outputs(project, run, names):
    # Only read declared outputs of this newly created playlist, after status verified its archive.
    root = project / run["directory"] / "children"
    artifacts = {}
    for child in root.glob("*/result.json"):
        result = json.loads(child.read_text())
        for relative in result["artifacts"]:
            path = Path(relative)
            if path.parent.name != "outputs" or path.name not in names:
                continue
            if path.name in artifacts:
                raise ValueError(f"Ambiguous output: {path.name}")
            artifacts[path.name] = json.loads((child.parent / path).read_text())
    if set(names) != set(artifacts):
        raise ValueError(f"Missing declared outputs: {set(names) - set(artifacts)}")
    return artifacts


def package_identity(spec, identity):
    """Check actual imports against the reviewed package, including data files."""
    rule = spec["package"]
    package = Path(identity["package"]).resolve(strict=True).parent
    if package.name != rule["directory"] or identity["versions"][rule["distribution"]] != spec["version"]:
        raise ValueError("Wrong installed distribution or version")
    files = {}
    for path in package.rglob("*"):
        relative = path.relative_to(package)
        if path.is_symlink():
            raise ValueError(f"Unexpected package link: {relative}")
        if path.is_file() and not ("__pycache__" in relative.parts and path.suffix == ".pyc"):
            files[relative.as_posix()] = file_digest(path)
    digest = digest_text(canonical(files))
    if not files or digest != rule["digest"]:
        raise ValueError(f"Installed package differs from the reviewed tree: {digest}")
    return {"digest": digest, "files": len(files)}


def compare(spec, source, wheel):
    for name, keys in spec["compare"].items():
        for key in keys:
            if source[name][key] != wheel[name][key]:
                raise ValueError(f"Source and wheel disagree: {name} {key}")
    identity = spec["identity"]
    if source[identity]["editable"] is not True or wheel[identity]["editable"] is not False:
        raise ValueError("Expected separate editable and wheel installations")


def execute(spec, catalog, product, where, output, controller):
    plan = {"source": "acceptance", "wheel": "release"}[where]
    digest = spec["plans"][plan]
    output.mkdir()
    with tempfile.TemporaryDirectory(dir=output) as directory:
        work = Path(directory)
        project = fetch_project(spec["project"], output / spec["project"], catalog)
        if pin(project, plan)["digest"] != digest:
            raise ValueError("The delivered project differs from the reviewed scope")
        home = work / "home"
        home.mkdir()
        env = dict(os.environ, HOME=str(home), JFORGE_HOME=str(home / "forge"),
                   JFORGE_CONFIG_HOME=str(home / "config"), XDG_CACHE_HOME=str(home / "cache"),
                   XDG_CONFIG_HOME=str(home / "config"), MPLCONFIGDIR=str(home / "mpl"), MPLBACKEND="Agg",
                   JARVIS_SAMPLERS_HOME=str(home / "samplers"), JARVIS_SCAN_REF_REGISTRY=str(home / "refs.json"),
                   PATH=str(product / "bin") + os.pathsep + os.environ["PATH"],
                   OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", PYTHONDONTWRITEBYTECODE="1")
        for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
            env.pop(key, None)
        python = product / "bin/python3"
        for name in ("python3", "python"):
            if not (product / "bin" / name).is_file():
                raise ValueError(f"Missing target interpreter: {name}")
        subprocess.run([python, "-I", "-m", "pip", "check"], cwd=work, env=env, check=True)
        with (output / "packages.txt").open("wb") as stream:
            subprocess.run([python, "-I", "-m", "pip", "list", "--format=freeze"],
                           cwd=work, env=env, check=True, stdout=stream)
        if where == "wheel":
            script, *args = spec["wheel_probe"]
            subprocess.run([python, "-I", project / script, *args], env=env, cwd=work, check=True, timeout=120)

        def call(verb, *flags):
            path = output / (verb + ".json")
            with path.open("wb") as stream:
                result = subprocess.run([controller, "--home", env["JFORGE_HOME"], "--json", verb,
                                         project, "--plan", plan, "--digest", digest, *flags],
                                        cwd=work, env=env, stdout=stream)
            if result.returncode:
                print(path.read_text()[-1800:])
                for log in (project / ".jforge").glob("runs/*/children/*/modules/*/*/stderr.log"):
                    if "Traceback" in log.read_text(errors="replace"):
                        print(log.read_text(errors="replace")[-1200:])
                result.check_returncode()
            return json.loads(path.read_text())

        run = call("run", "--no-install", "--redo")
        status = call("status")
        check_receipt(run, status, plan, digest)
        data = outputs(project, run, set(spec["compare"]) | set(spec["collect"]))
        if Path(data[spec["identity"]]["interpreter"]).parent != product / "bin":
            raise ValueError("Product was loaded with a different interpreter")
        if "package" in spec:
            package = package_identity(spec, data[spec["identity"]])
            (output / "package.json").write_text(json.dumps(package, indent=2) + "\n")
        (output / "outputs.json").write_text(json.dumps(data, allow_nan=False, indent=2) + "\n")
        return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("policy", "catalog", "source", "wheel", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    controller = shutil.which("jforge")
    if not controller:
        parser.error("Install the Forge controller on PATH")
    spec = yaml.safe_load(args.policy.read_text())
    output = args.output.resolve()
    output.mkdir()
    variants = [execute(spec, args.catalog.resolve(), root.resolve(), name, output / name, controller)
                for name, root in (("source", args.source), ("wheel", args.wheel))]
    compare(spec, *variants)
    (output / "matched.json").write_text(json.dumps(spec["compare"], indent=2) + "\n")


if __name__ == "__main__":
    main()
