"""Give every build one known set of dependencies, whatever the calling shell has loaded.

A build starts from the caller's environment without anything that Forge
activated there. The profile toolchain, the packages of each step and the bound
apps are added on top. Explicit settings may not bring other apps back.
"""

from __future__ import annotations

from copy import copy
import json
import os
from pathlib import Path
import re

from .build_names import app_name
from .storage import ForgeError, digest, read_json

MARKERS = {
    "JFORGE_PROFILE_INSTANCE",
    "JFORGE_ACTIVE_OUTPUTS",
    "JFORGE_ENV_NAME",
    "JFORGE_ENV_REVISION",
}
# These variables select the user's account, Python and scratch space, not a dependency.
CALLER = {
    "HOME",
    "USER",
    "SHELL",
    "PWD",
    "OLDPWD",
    "TMPDIR",
    "PYENV_ROOT",
    "PYENV_VERSION",
    "VIRTUAL_ENV",
    "PYTHONHOME",
    "XDG_CACHE_HOME",
    "MPLCONFIGDIR",
}


def _inside(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")


def _spellings(path):
    return {os.path.normpath(path), os.path.realpath(path)}


def label(manifest):
    return f"{app_name(manifest['build_id'])} {manifest['version']}"


class Owners:
    """Find the app or profile that owns a path in this Forge home."""

    def __init__(self, base):
        self.apps = {}
        for file in sorted((base.root / "builds/artifacts").glob("*/manifest.json")):
            manifest = read_json(file)
            if isinstance(manifest.get("prefix"), str):
                for prefix in _spellings(manifest["prefix"]):
                    self.apps.setdefault(prefix, []).append(manifest)
        self.profiles = _spellings(str(base.root / "profiles"))

    def find(self, path):
        """Return the apps and the (profile, area) of one absolute path."""
        if not path.startswith("/"):
            return [], None
        for spelling in _spellings(path):
            for current in (spelling, *map(str, Path(spelling).parents)):
                if current in self.apps:
                    return self.apps[current], None
            for root in self.profiles:
                if _inside(spelling, root) and spelling != root:
                    name, _, rest = spelling[len(root) :].strip("/").partition("/")
                    return [], (name, rest.partition("/")[0])
        return [], None


def activation_snapshot(environment):
    """Read the two sets of exported values recorded by a managed shell entry."""
    snapshot = environment["_JFORGE_PROFILE_BUILD_ENV"]
    try:
        before, after = (json.loads(line) for line in snapshot.splitlines())
        if any(
            not isinstance(values, dict)
            or not all(isinstance(value, str) for value in values.values())
            for values in (before, after)
        ) or after.get("JFORGE_PROFILE_INSTANCE") != environment.get(
            "JFORGE_PROFILE_INSTANCE"
        ):
            raise ValueError("The snapshot describes another profile.")
    except (ValueError, TypeError) as exc:
        raise ForgeError(
            "Cannot read the active profile environment.",
            hint="Reload the profile in a fresh shell and retry.",
        ) from exc
    return before, after


def _before_activation(environment):
    """Undo the exports of an activated profile, keeping what the user changed later."""
    result = dict(environment)
    if not result.pop("_JFORGE_PROFILE_BUILD_ENV", None):
        return result
    before, after = activation_snapshot(environment)
    for key in before.keys() | after.keys():
        old, applied, current = before.get(key), after.get(key), result.get(key)
        if old == applied:
            continue
        if current == applied:
            if old is None:
                result.pop(key, None)
            else:
                result[key] = old
        elif key.endswith("PATH") and current is not None:
            added = set((applied or "").split(":")) - set((old or "").split(":"))
            result[key] = ":".join(
                part for part in current.split(":") if part not in added
            )
    return result


def clean(base, environment):
    """Return the caller's environment without the settings of any Forge activation."""
    environment = _before_activation(environment)
    owners, result = Owners(base), {}
    # A checkout that Forge builds in place can also hold the user's own virtual environment.
    python = os.path.join(environment.get("VIRTUAL_ENV") or os.devnull, "bin")
    for key, value in environment.items():
        if key in MARKERS or key.startswith("_JFORGE_"):
            continue
        if key not in CALLER and "/" in value:
            parts = value.split(os.pathsep)
            kept = [
                part for part in parts if part == python or not any(owners.find(part))
            ]
            if len(kept) != len(parts):
                if not kept:
                    continue
                value = os.pathsep.join(kept)
        result[key] = value
    return result


def _paths(value):
    """List the absolute paths inside one setting, such as a search list or a flag."""
    return list(
        dict.fromkeys(
            [
                *(part for part in re.split("[;:]", value) if part.startswith("/")),
                *re.findall(r"/[^\s;:,\"'\[\]]+", value),
            ]
        )
    )


class Dependencies:
    """The paths that one build node may use, and who owns any other path."""

    def __init__(self, base, profile, app, artifacts, own):
        self.app, self.profile, self.owners = app, profile.root.name, Owners(base)
        self.allowed = {
            spelling
            for path in (*own, *(item["prefix"] for item in closure(base, artifacts)))
            for spelling in _spellings(str(path))
        }

        self.native = set()

    def for_step(self, steps, records, producer, dependencies):
        """Use the same edges as publication, including prefix references and upstream runtimes."""
        from .app_dependencies import consumed

        used, requires = consumed(steps, records, producer)
        result = copy(self)
        groups = [records.get(name, {}).get("native", {}).get("packages", []) for name in used]
        groups += [dependencies[alias].get("runtime_packages", []) for alias in requires if alias in dependencies]
        result.native = {spelling for group in groups for node in group
                         for spelling in _spellings(node["prefix"])}
        return result

    def _stranger(self, path, packages):
        spellings = _spellings(path)
        # Check both the spelling in the recipe and the symlink destination, even
        # when one of them is inside the build's own source directory.
        for item in spellings:
            for root in self.owners.profiles:
                if not _inside(item, root):
                    continue
                name, _, rest = item[len(root):].strip("/").partition("/")
                if rest.partition("/")[0] != "pkg":
                    continue
                if name != self.profile:
                    return f"profile {name}", "A build uses one profile only."
                if not any(_inside(item, prefix) for prefix in self.native):
                    return f"profile {name}", f"List the packages that {self.app} needs under dependencies."
        if any(_inside(item, root) for item in spellings for root in self.allowed):
            return None
        apps, area = self.owners.find(path)
        if apps:
            owner = apps[-1]
            foreign = owner.get("profile_instance") not in (None, self.profile)
            return (
                label(owner) + (f" of profile {owner['profile_instance']}" if foreign else ""),
                f"Add {app_name(owner['build_id'])} under requires if {self.app} needs it.",
            )
        if not area or (area[0] == self.profile and (not packages or area[1] == "tools")):
            return None
        return f"profile {area[0]}", (
            f"List the packages that {self.app} needs under dependencies."
            if area[0] == self.profile
            else "A build uses one profile only."
        )

    def check(self, values, source, *, packages=False, hint=None):
        """Stop when a setting names a path of an app or profile that the build does not use."""
        for name, value in values.items():
            for path in _paths(value):
                if found := self._stranger(path, packages):
                    raise ForgeError(
                        f"{source} sets {name} to {path}. That path belongs to {found[0]}, "
                        f"which is not a dependency of {self.app}.",
                        hint=f"{hint or 'Remove the path.'} {found[1]}",
                    )


def check_settings(base, node, profile, artifacts, own):
    """Check the settings that a recipe spells out, before its first step runs."""
    from .app_dependencies import closure as package_closure
    from .spack_backend import name_of

    allowed = Dependencies(base, profile, app_name(node["config"]["id"]), artifacts.values(), own)
    variables = node["config"].get("environment", {}).get("variables", {})
    allowed.check(variables, "environment.variables", packages=True)
    # Preview can only see already installed prefixes. Execution checks the
    # concrete selection again, after the backend has resolved the request.
    records = {}
    for step in node["ordered"]:
        options = step["with"]
        if step["uses"] == "apt.install":
            inventory = read_json(profile.root / "packages.json").get("spack", {}).get("packages", [])
            names = {name_of(spec) for spec in options["specs"] if "$" not in spec} if inventory else set()
            roots = [row["hash"] for row in inventory if row["name"] in names]
            nodes, _ = package_closure(inventory, roots)
            records[step["id"]] = {"native": {"packages": nodes}, "packages": nodes}
        permit = allowed.for_step(node["ordered"], records, step["id"], artifacts)
        permit.check(search_paths(options), f"{step['id']}.paths")
        if step["uses"] == "cmake.project":
            permit.check(cache_values(options), f"The CMake cache of {step['id']}")


def native_search_paths(dependencies):
    """Expose development directories of this step's direct package requests only."""
    paths = {}
    for dependency in dependencies:
        native = dependency.get("native") or {}
        packages = {row["hash"]: row for row in native.get("packages", [])}
        for request in native.get("requests", []):
            row = packages.get(request["hash"])
            if not row:
                raise ForgeError(f"Missing native binding for {request['request']}.")
            if row.get("external"):
                continue
            prefix = Path(row["prefix"]).resolve()
            for directory, keys in (("include", ("CPATH", "CMAKE_INCLUDE_PATH")),
                                    ("lib64", ("LIBRARY_PATH", "CMAKE_LIBRARY_PATH")),
                                    ("lib", ("LIBRARY_PATH", "CMAKE_LIBRARY_PATH"))):
                path = (prefix / directory).resolve()
                if not path.is_dir() or not path.is_relative_to(prefix):
                    continue
                for key in keys:
                    if str(path) not in paths.setdefault(key, []):
                        paths[key].append(str(path))
    return paths


def search_paths(options):
    return {
        name: os.pathsep.join(values) for name, values in options.get("paths", {}).items()
    }


def cache_values(options):
    return {
        name: ";".join(map(str, entry["value"]))
        if isinstance(entry["value"], list)
        else str(entry["value"])
        for name, entry in options.get("cache", {}).items()
    }


def closure(base, artifacts):
    """Return the manifests of these apps and of every app they were built with."""
    from .app_dependencies import receipt_path

    pending, found = list(artifacts), {}
    while pending:
        manifest = pending.pop(0)
        if manifest["artifact_id"] in found:
            continue
        found[manifest["artifact_id"]] = manifest
        pending += [
            read_json(receipt_path(base, key)) for key in manifest.get("dependencies", [])
        ]
    return list(found.values())


def select(base, node, profile, name=None):
    """Find the explicit environment of one recipe: (script, origin, label)."""
    from .environment_registry import show

    settings = node["config"].get("environment", {})
    name = name or settings.get("name")
    if name in {"apt", "default"}:
        # The profile itself: every build already uses its tools and the packages it declares.
        return None, {"name": "apt", "profile": profile.root.name}, None
    if name:
        record = show(base, name, revision=settings.get("revision"), strict=True)
        origin = ({"name": name, "identity": record["identity"]} if record["kind"] == "recipe"
                  else {"name": name, "revision": record["revision"], "files": record["files"]})
        return Path(record["activation"]), origin, f"Environment {name}"
    if not settings.get("shell"):
        return None, {"inherited": True}, None
    script = (Path(node["path"]).parent / settings["shell"]).resolve()
    if not script.is_file():
        raise ForgeError(f"Environment script not found: {script}")
    return script, {"shell": str(script), "sha256": digest(script)}, settings["shell"]


def assemble(base, node, profile, managed, *, name=None, environment=None):
    """Build the environment that all steps of one node start from.

    Returns the environment, the origin of its explicit part and the settings
    to check once the required apps of the node are known.
    """
    from . import cmake, unified_profiles
    from .builds import safe_environment

    script, origin, source = select(base, node, profile, name)
    variables = node["config"].get("environment", {}).get("variables", {})
    caller = clean(base, os.environ if environment is None else environment)
    captured = cmake.capture(script, environment=caller) if script else caller
    loaded = captured.get("JFORGE_PROFILE_INSTANCE")
    if loaded not in (None, managed["id"]):
        raise ForgeError(
            f"{source} loads profile {loaded}, but this build uses profile {managed['id']}.",
            hint=f"Remove the profile activation from {source}.",
        )
    explicit = []
    if script:
        kept = {
            key: value
            for key, value in safe_environment(captured).items()
            if key not in CALLER
        }
        explicit.append((source, kept))
    if variables:
        explicit.append(("environment.variables", variables))
    selected = unified_profiles.build_environment(
        profile, managed, safe_environment({**captured, **variables}, variables)
    )
    selected.pop("JFORGE_ACTIVE_OUTPUTS", None)
    return selected, {**origin, "profile_instance": managed["id"]}, explicit
