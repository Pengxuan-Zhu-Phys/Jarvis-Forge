"""Find what makes a build request impossible before anything is created or installed.

Previews, installs and upgrades ask the same questions. All answers come from
recipes, receipts and the profile record; no project script runs here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re
import sys

from packaging.specifiers import SpecifierSet
from packaging.version import InvalidVersion, Version

from .build_names import app_name
from .storage import ForgeError, read_json

CONTRACT = "cmake-prefix/v1"


@dataclass
class Problem:
    """One reason why a request cannot succeed, with the way from the request to it."""

    path: tuple
    message: str
    hint: str | None = None
    details: dict = field(default_factory=dict)
    code: int = 2

    def row(self):
        return {
            "app": self.path[-1],
            "path": list(self.path),
            "message": self.message,
            "hint": self.hint,
            **self.details,
        }


def failure(path, error):
    return Problem(tuple(path), str(error), error.hint, error.details, error.code)


def report(problems):
    """Raise one error that names every problem; return when there is none."""
    unique = list(
        {(item.path[-1], item.message): item for item in reversed(problems)}.values()
    )[::-1]
    if not unique:
        return
    details = {"problems": [item.row() for item in unique]}
    if len(unique) == 1:
        item = unique[0]
        through = (
            " Required through " + " → ".join(item.path) + "."
            if len(item.path) > 1 and " → ".join(item.path) not in item.message
            else ""
        )
        raise ForgeError(
            item.message + through,
            hint=item.hint,
            code=item.code,
            details={**item.details, **details},
        )
    lines = [f"{len(unique)} problems stop this request."]
    lines += [f"{' → '.join(item.path)}: {item.message}" for item in unique]
    hints = dict.fromkeys(item.hint for item in unique if item.hint)
    raise ForgeError("\n".join(lines), hint="\n".join(hints) or None, details=details)


def _standard(parameters):
    return str(parameters.get("cxx_standard", "unspecified"))


def _export(config, output):
    """Return the CMake export behind one output of a recipe, or None."""
    step = config.get("outputs", {}).get(output, {}).get("step")
    return next(
        (row["with"].get("export", {}) for row in config["steps"] if row["id"] == step),
        None,
    )


def recipe(node, managed, backend, *, platform=None):
    """Check a build against a target profile, defaulting to the current host."""
    platform = platform or sys.platform
    config, found = node["config"], []
    name = config["id"]
    platforms = config.get("platforms", [])
    if platforms and platform not in platforms:
        supported = ", ".join(platforms)
        found.append(
            (
                f"Build {name} requires platform {supported}. Current platform is {platform}.",
                f"Run this build on a supported host ({supported}).",
            )
        )
    profiles = config.get("profiles", [])
    current = managed.get("preset") or managed["name"]
    if profiles and current not in profiles:
        found.append(
            (
                f"Build {name} supports profiles {', '.join(profiles)}. Current profile is {current}.",
                f"jforge profile create {profiles[0]}; jforge profile use {profiles[0]}",
            )
        )
    if backend != "spack" and any(
        step["uses"] == "apt.install" for step in node["ordered"]
    ):
        found.append(
            (
                f"Build {name} requires a Spack apt profile. Current profile {managed['name']} uses Homebrew.",
                "jforge profile show",
            )
        )
    tool = managed["toolchain"].get("tools", {}).get("cmake", {})
    selected = tool.get("commands", {}).get("cmake")
    standard = _standard(node["parameters"])
    for step in node["ordered"]:
        if step["uses"] != "cmake.project":
            continue
        requested = step["with"].get("executable", "cmake")
        if (
            selected
            and requested != "cmake"
            and "${" not in requested
            and Path(requested).resolve() != Path(selected).resolve()
        ):
            found.append(
                (
                    f"Build {name} asks for {requested}, but the profile uses {selected}.",
                    "Remove the executable setting from the recipe.",
                )
            )
        value = str(
            step["with"].get("cache", {}).get("CMAKE_CXX_STANDARD", {}).get("value", "nothing")
        )
        if match := re.fullmatch(r"\$\{parameters\.([^}]+)\}", value):
            value = str(node["parameters"].get(match[1]))
        if standard != "unspecified" and "${" not in value and value != standard:
            found.append(
                (
                    f"Build {name} declares cxx_standard {standard}, but step {step['id']} "
                    f"sets CMAKE_CXX_STANDARD to {value}.",
                    'Set CMAKE_CXX_STANDARD to "${parameters.cxx_standard}".',
                )
            )
    return found


def requirement(consumer, alias, *, producer=None, manifest=None):
    """Check what one recipe requires against a recipe or an installed app."""
    wanted = consumer["config"]["requires"][alias]
    name = app_name(consumer["config"]["id"])
    output = wanted["output"]
    if manifest:
        child = app_name(manifest["build_id"])
        offered = output if manifest["output"] == output else None
        version, features = manifest["version"], manifest.get("features", [])
        contract = manifest.get("contract")
        standard = manifest.get("context", {}).get("cxx_standard", "unspecified")
    else:
        child = app_name(producer["config"]["id"])
        export = _export(producer["config"], output)
        offered = None if export is None else output
        version, features = (export or {}).get("version"), (export or {}).get("features", [])
        contract = CONTRACT
        standard = _standard(producer["parameters"])
    if offered is None:
        return [(f"{name} needs output {output} of {child}, which {child} does not provide.", None)]
    found = []
    accepted = wanted.get("version", "")
    try:
        fits = Version(str(version)) in SpecifierSet(accepted)
    except InvalidVersion:
        fits = False
    if not fits:
        found.append(
            (
                f"{name} needs {child} {accepted or 'with a valid version'}, but {child} provides {version}.",
                "Refresh the recipes with jforge build update, or change the version range.",
            )
        )
    if missing := sorted(set(wanted.get("features", [])) - set(features)):
        found.append((f"{name} needs {child} with {', '.join(missing)}.", None))
    if contract != wanted.get("contract", CONTRACT):
        found.append((f"{name} cannot use the output format of {child}: {contract}.", None))
    used = _standard(consumer["parameters"])
    if used != standard:
        found.append(
            (
                f"{name} uses C++ standard {used}, but {child} uses {standard}.",
                f"Set the same cxx_standard in {name} and {child}.",
            )
        )
    return found


@dataclass
class Provided:
    """One app or package that a build loads, with everything it brings along."""

    name: str
    names: set
    brings: list = field(default_factory=list)


def from_recipe(node, brings=()):
    config = node["config"]
    packages = {
        app_name(step["with"]["export"]["package"])
        for step in config["steps"]
        if step["with"].get("export", {}).get("package")
    }
    return Provided(app_name(config["id"]), {app_name(config["id"]), *packages}, list(brings))


def from_manifest(base, manifest):
    """Follow the recorded dependencies of one installed app."""
    from .app_dependencies import load, receipt_path

    name = app_name(manifest["build_id"])
    document = load(base, manifest)
    apps = [
        from_manifest(base, read_json(receipt_path(base, row["artifact_id"])))
        for row in document["apps"]
    ]
    packages = [
        Provided(row["name"], {app_name(row["name"])})
        for row in document["native"]["packages"]
    ]
    return Provided(name, {name, app_name(manifest["package"])} if manifest.get("package") else {name}, [*apps, *packages])


def exclusion(node, brings):
    """Say how an output that this recipe excludes would still get loaded."""
    names = {app_name(name) for name in node["config"].get("environment", {}).get("outputs_off", ())}
    start = app_name(node["config"]["id"])
    pending = [((start,), item) for item in brings] if names else []
    while pending:
        path, item = pending.pop(0)
        path = (*path, item.name)
        if names & item.names:
            return [
                (
                    f"{start} excludes {item.name}, but needs it: {' → '.join(path)}.",
                    f"Remove {item.name} from environment.outputs_off, or require an app that works without it.",
                )
            ]
        pending += [(path, child) for child in item.brings]
    return []


def graph(base, selected, managed, backend):
    """Check a whole recipe graph, required builds first."""
    from .builds import artifact

    nodes, problems, provided = selected["nodes"], [], {}

    def visit(key, path):
        node = nodes[key]
        path = (*path, app_name(node["config"]["id"]))
        brings = []
        for alias, child in node["requirements"].items():
            try:
                if pinned := node["config"]["requires"][alias].get("artifact"):
                    manifest = artifact(base, pinned)
                    brings.append(from_manifest(base, manifest))
                    found = requirement(node, alias, manifest=manifest)
                else:
                    brings.append(provided[child] if child in provided else visit(child, path))
                    found = requirement(node, alias, producer=nodes[child])
            except ForgeError as exc:
                problems.append(failure(path, exc))
            else:
                problems.extend(Problem(path, *row) for row in found)
        problems.extend(Problem(path, *row) for row in recipe(node, managed, backend))
        problems.extend(Problem(path, *row) for row in exclusion(node, brings))
        provided[key] = from_recipe(node, brings)
        return provided[key]

    visit(selected["root"], ())
    report(problems)
