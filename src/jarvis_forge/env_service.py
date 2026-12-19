"""Environments for verification projects: declare, inspect, plan, prepare, bind and use.

A project only states what it needs. These functions share the planner and the
transactions of `jforge env`, so a project never installs anything by itself.
None of them changes the environment that a shell loads. The contract is in
Jarvis-Books Docs/Jarvis-Forge/ENV_RECIPE_DESIGN.md, section 项目服务.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import re

from . import env_instances as instances, env_recipes, env_runtime
from .build_names import app_name
from .storage import ForgeError

NEEDS = ("description", "profiles", "packages", "apps", "exclude", "variables")


@dataclass(frozen=True)
class Declaration:
    """Requirements that another file states inline. That file owns the environment of this name."""

    recipe: env_recipes.Recipe
    source: dict

    @property
    def name(self):
        return self.recipe.name


def declare(name, origin, **needs):
    """Check inline requirements with the rules of env.yaml. Nothing is written."""
    if unknown := sorted(set(needs) - set(NEEDS)):
        raise ForgeError(f"{origin}: Unknown environment field: {', '.join(unknown)}.", hint="Use " + ", ".join(NEEDS) + ".")
    try:
        recipe = env_recipes.parse(env_recipes.dump({"schema_version": 1, "kind": "environment", "name": name, **needs}), origin)
    except ForgeError as exc:
        if not (rows := exc.details.get("problems")):
            raise
        # The line numbers belong to generated text; the field names are those of the caller.
        raise ForgeError("\n".join(f"{origin}: {row['field'] or name}: {row['message']}" for row in rows),
                         details={"problems": [{**row, "line": None} for row in rows]}) from exc
    return Declaration(recipe, {"kind": "project", "path": str(origin)})


def _name(target):
    return target.name if isinstance(target, Declaration) else str(target)


def inspect(home, profile, target):
    """Read the state of one installed environment. Nothing is written, run or downloaded.

    `ready` also means that a declaration still asks for what is installed.
    """
    name = _name(target)
    if name != instances.DEFAULT and not instances.exists(profile, name):
        return {"name": name, "profile": profile.root.name, "installed": False, "status": None, "ready": False, "problems": []}
    row = instances.describe(home, profile, name, details=True)
    problems = list(row["problems"])
    if isinstance(target, Declaration) and "origin" in row:
        try:
            instances.check_source(profile, {"name": name, "source": row["origin"]}, target.source)
        except ForgeError as exc:
            problems.append(instances._problem("source", "stale", str(exc), exc.hint))
        if row["origin"].get("request") != target.recipe.identity:
            problems.append(instances._problem("recipe", "stale", "The declaration asks for other software or variables.", None))
    return {**row, "installed": True, "ready": not problems, "problems": problems}


def unmet(home, profile, name, target):
    """Compare a fixed environment, chosen with --env, with what a project declares."""
    row, recipe, rows = inspect(home, profile, name), target.recipe, []
    if not row["installed"]:
        return [f"Environment {name} is not installed in profile {profile.root.name}."]
    rows += [item["message"] for item in row["problems"]]
    if "resolved" not in row:
        return rows
    resolved, requested = row["resolved"], row["requested"]
    groups = [resolved["packages"], *resolved["bundles"]]
    requests = {item["request"] for group in groups for item in group["requests"]}
    nodes = {node["name"]: node["version"] for group in groups for node in group["nodes"]}
    apps = {item["name"]: item for item in resolved["apps"]}
    bundles = {item["name"] for item in resolved["bundles"]}
    for spec, package in env_recipes.packages(recipe, row["owner"]["backend"]).items():
        if spec not in requests and not _meets(spec, package, nodes.get(package)):
            rows.append(f"Package {spec} is not proven in {name}." if package in nodes else f"{name} does not contain package {spec}.")
    for app in recipe.apps:
        found = apps.get(app["name"])
        if not found and app["name"] not in bundles:
            rows.append(f"{name} does not contain app {app['name']}.")
        elif app["version"] and (found or {}).get("version") != app["version"]:
            rows.append(f"{name} contains {app['name']} {(found or {}).get('version')}, not {app['version']}.")
        rows += [f"{app['name']} in {name} was built with {key}={found['parameters'].get(key)}, not {value}."
                 for key, value in app["set"].items() if found and str(found["parameters"].get(key)) != str(value)]
    rows += [f"{name} contains {app}, which this declaration excludes." for app in recipe.exclude
             if app_name(app) in apps or app_name(app) in bundles]
    rows += [f"{name} does not set {key}={value}." for key, value in recipe.variables.items()
             if requested["variables"].get(key) != value]
    return rows


def _meets(spec, name, version):
    """Accept a bare name or one exact version. Other constraints need the native solver."""
    if version is None:
        return False
    wanted = re.fullmatch(r"@=?([A-Za-z0-9_.-]+)", spec[len(name):]) if spec.startswith(name) else None
    return spec == name or bool(wanted) and (version == wanted[1] or version.startswith(wanted[1] + "."))


def plan(home, profile, targets):
    """Say what `prepare` would reuse, install and build, without doing it."""
    from . import env_transactions

    return env_transactions.install(home, profile, targets, dry_run=True)


def prepare_many(home, profile, targets, **options):
    """Plan project declarations together, then recheck them under the environment writer lock."""
    from . import env_transactions

    return env_transactions.install(home, profile, targets, **options)


def prepare(home, profile, target, *, install=True, **options):
    """Make one environment ready and return its binding. A ready one is used as it is.

    With `install=False` missing software is an error, as on a compute node.
    """
    from . import env_transactions

    name, report = _name(target), None
    if not install:
        row = inspect(home, profile, target)
        if not row["ready"]:
            reasons = [item["message"] for item in row["problems"]] or [f"Environment {name} is not installed."]
            raise ForgeError(f"Environment {name} is not ready, and this run may not install software:\n"
                             + "\n".join("- " + text for text in reasons),
                             hint="Prepare it first on a host that can install software.", details={"problems": row["problems"]})
    elif name != instances.DEFAULT:
        report = env_transactions.install(home, profile, [target], **options)
        name = report["plans"][0]["name"]  # A path names its environment in the file.
    return {"name": name, "report": report, "binding": bind(home, profile, name)}


def bind(home, profile, name):
    """The identity that a run records. It changes only when a program could see a difference."""
    from .apt_profiles import using_profile

    with using_profile(home, profile):
        return env_runtime.binding(name, env_runtime.resolve(home, name))


@contextmanager
def use(home, profile, binding, owner):
    """Yield the variables of a bound environment and keep its software until the block ends.

    `owner` names the run in the message that another command gets when it
    wants to remove or rebuild the same software.
    """
    from contextlib import ExitStack
    from . import build_apps, env_pins
    from .apt_profiles import using_profile
    from .scope_locks import lease

    name = binding["name"]
    with ExitStack() as run, using_profile(home, profile):
        run.enter_context(lease(profile))
        with build_apps.reading(profile):  # No writer is between its check and its change while the pin appears.
            found = env_runtime.resolve(home, name)
            env_runtime.check(binding, env_runtime.binding(name, found))
            if found["kind"] == instances.DEFAULT:
                run.enter_context(env_pins.hold(profile, instances.default_record(home, profile)[0], owner))
            elif found["kind"] == "recipe":
                run.enter_context(env_pins.hold(profile, instances.load(home, profile, name), owner))
        yield env_runtime.capture(home, name, found)
