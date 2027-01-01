"""Profile-owned app workspaces, installation, reuse and physical reclamation."""

import base64
from copy import deepcopy
from contextlib import contextmanager, nullcontext, ExitStack
from contextvars import ContextVar
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
import os
import subprocess
import sys
import tempfile

from packaging.specifiers import SpecifierSet
from packaging.version import Version

from . import app_dependencies, build_checks, build_environment, builds, build_catalog, build_workspace, env_instances, env_requests
from . import dependency_planning, unified_profiles as profiles
from .build_names import app_name
from .package_operations import _inside, operation
from .paths import semantic_name, sequence
from .storage import ForgeError, ForgeHome, read_json, write_json, write_text


_LOCKED = ContextVar("forge_app_operation", default=frozenset())


@contextmanager
def locked(scope, *, unfinished="restore"):
    from . import package_lifecycle, package_operations
    from .scope_locks import lease

    with lease(scope):
        with _locked(scope) as first:
            if first and unfinished != "ignore" and package_lifecycle.interrupted(scope):
                # App and environment changes read the package state, so it is settled first.
                with package_operations.locked(scope):
                    pass
            yield


@contextmanager
def _locked(scope):
    """Yield whether this is the outermost use of the lock."""
    if str(scope.root) in _LOCKED.get():
        yield False
        return
    with builds.file_lock(
        scope.root / "locks/apps.lock",
        message="Another app operation is using this profile.",
    ):
        token = _LOCKED.set(_LOCKED.get() | {str(scope.root)})
        try:
            yield True
        finally:
            _LOCKED.reset(token)


@contextmanager
def reading(scope):
    from .scope_locks import lease

    with lease(scope, readonly=True):
        with _reading(scope):
            yield


@contextmanager
def _reading(scope):
    """Export a coherent snapshot without creating lock files in a read command."""
    import fcntl

    if str(scope.root) in _LOCKED.get():
        yield
        return
    try:
        descriptor = os.open(
            scope.root / "locks/apps.lock", os.O_RDONLY | os.O_NOFOLLOW
        )
    except OSError as exc:
        raise ForgeError(f"Profile read lock is unavailable: {scope.root}") from exc
    with os.fdopen(descriptor, "r") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ForgeError(
                "Another operation is changing this profile; try again when it finishes."
            ) from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def split(value):
    name, separator, version = str(value).partition("@")
    return app_name(name), version if separator else None


def selected(base, *, write=False, progress=None, confirm=None):
    from .apt_profiles import active_home, ensure_active

    scope = (
        ensure_active(base, progress=progress, confirm=confirm)
        if write
        else active_home(base)
    )
    data = profiles.record(scope)
    if not data:
        raise ForgeError(
            "Select a project profile first.",
            hint="jforge profile create ubuntu24",
        )
    profiles.verify(scope, data)
    profiles.validate_python(data, os.environ)
    return scope


def registered(scope):
    """The apps recorded in a profile, without looking at their files."""
    rows = []
    for app in profiles.record(scope).get("apps", []):
        row = deepcopy(app)
        row["app"] = row["name"]
        row["build_id"] = row.get("build_id", row["name"])
        row["output"] = row.get("output", "installation")
        rows.append(row)
    return sorted(rows, key=lambda row: (row["name"], row.get("version", "")))


def _busy(scope):
    """Tell whether another process holds the app lock of this profile."""
    import fcntl

    file = scope.root / "locks/apps.lock"
    if str(scope.root) in _LOCKED.get() or not file.is_file():
        return False
    with file.open("r") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(stream, fcntl.LOCK_UN)
    return False


def _last_run(base, workspace):
    """Return the newest run of a workspace with its request, or two empty records."""
    found = []
    for link in Path(workspace, "runs").glob("*"):
        path = base.root / "runs" / link.name
        if (path / "result.json").is_file() and (path / "request.json").is_file():
            request = read_json(path / "request.json")
            found.append((request.get("started_at", ""), link.name, request))
    if not found:
        return {}, {}
    _, name, request = max(found, key=lambda row: row[:2])
    return read_json(base.root / "runs" / name / "result.json"), request


def last_attempt(base, workspace, *, busy=False):
    """Summarize the newest run; the installed app can be older and still usable."""
    if not workspace:
        return None
    result, _ = _last_run(base, workspace)
    if not result:
        return None
    status, reason = result["status"], result.get("error")
    if status == "running":
        status = "building" if busy else "interrupted"
        reason = None if busy else "The build process stopped before it finished."
    return {
        "run_id": result["run_id"],
        "status": status,
        "started_at": result.get("started_at"),
        "finished_at": result.get("finished_at"),
        "step": result.get("failed_step", {}).get("id"),
        "reason": reason,
        "log": str(Path(result["attempt"]) / "build.log"),
    }


def _health(base, row, verified=None):
    """Return the state of one published output, the reason and the dependency path."""
    try:
        builds.artifact(base, row["artifact_id"], _verified=verified)
    except builds.Unusable as exc:
        return exc.state, str(exc), exc.path
    except ForgeError as exc:
        return "broken", str(exc), []
    return "ready", None, []


def installed(base, scope=None):
    """List the apps of a profile with their verified state and last attempt."""
    scope = scope or selected(base)
    busy, verified, rows = _busy(scope), {}, registered(scope)
    for row in rows:
        row["status"], row["reason"], path = _health(base, row, verified)
        if path:
            row["dependency_path"] = path
        row["last_attempt"] = last_attempt(base, row.get("workspace"), busy=busy)
        if (row["last_attempt"] or {}).get("status") == "building":
            row["status"], row["reason"] = "building", "A build of this app is running."
        elif row.get("workspace") and (Path(row["workspace"]) / JOURNAL).is_file():
            row["reason"] = (
                "A rebuild was interrupted. The next install command restores this version first."
            )
    return rows


def unfinished(base, scope):
    """List the fetched apps of a profile whose last build did not publish them."""
    busy, rows = _busy(scope), []
    known = {row.get("workspace") for row in registered(scope)}
    index = base.root / "builds/workspaces"
    candidates = {
        Path(read_json(file)["workspace"]) for file in index.glob("*/workspace.json")
    }
    for workspace in sorted(candidates):
        if str(workspace) in known or not build_workspace.locate(workspace):
            continue
        data = read_json(workspace / "metadata.json")
        if data.get("home") != str(base.root) or data.get("profile") != scope.root.name:
            continue
        attempt = last_attempt(base, workspace, busy=busy)
        if attempt and attempt["status"] != "passed":
            rows.append(
                {
                    "name": data.get("name"),
                    "version": data.get("version"),
                    "workspace": str(workspace),
                    "last_attempt": attempt,
                }
            )
    return rows


def describe(base, scope, row):
    """Add the recorded relations of one app to its state."""
    row = deepcopy(row)
    try:
        manifest = read_json(app_dependencies.receipt_path(base, row["artifact_id"]))
        document = app_dependencies.load(base, manifest)
    except ForgeError:
        return row
    row["requires"] = [
        {
            "name": app_name(app["app"]),
            "version": app["version"],
            "artifact_id": app["artifact_id"],
        }
        for app in document["apps"]
    ]
    row["packages"] = [
        {key: node[key] for key in ("name", "version", "hash", "prefix")}
        for node in document["native"]["packages"]
    ]
    row["required_by"] = [
        f"{other['name']} {other['version']}"
        for other in registered(scope)
        if row["artifact_id"] in _upstream_ids(base, other)
    ]
    return row


def _upstream_ids(base, row):
    path = app_dependencies.receipt_path(base, row["artifact_id"])
    return set(read_json(path).get("dependencies", [])) if path.is_file() else set()


def _matches(base, scope, reference):
    name, version = split(reference)
    return [
        row
        for row in installed(base, scope)
        if row["name"] == name and (version is None or row["version"] == version)
    ]


def _local(reference):
    path = Path(reference).expanduser()
    if path.is_dir() and (path / "build.yaml").is_file():
        return path / "build.yaml"
    return path if path.is_file() else None


def _source(base, scope, reference, *, fresh=False):
    if file := _local(reference):
        return file.resolve()
    name, version = split(reference)
    if not fresh:
        cwd = build_workspace.locate(Path.cwd())
        if (
            cwd
            and app_name(builds.load(cwd / "build.yaml", home=base)["config"]["id"])
            == name
            and (
                version is None
                or builds._declared_version(
                    builds.load(cwd / "build.yaml", home=base)["config"]
                )
                == version
            )
        ):
            return cwd / "build.yaml"
        for row in sorted(
            _matches(base, scope, reference),
            key=lambda row: row.get("enabled", False),
            reverse=True,
        ):
            workspace = row.get("workspace")
            if workspace and (Path(workspace) / "build.yaml").is_file():
                return Path(workspace) / "build.yaml"
        for candidate in sorted((scope.root / "src").glob(name + "-*/build.yaml")):
            loaded = builds.load(candidate, home=base)
            if version is None or builds._declared_version(loaded["config"]) == version:
                return candidate
    source = build_catalog.acquire(base, name, local_workspaces=False)
    loaded = builds.load(source, home=base)
    if version and builds._declared_version(loaded["config"]) != version:
        raise ForgeError(
            f"No recipe or installed version matches {reference}.",
            hint="jforge build list --available",
        )
    return source


def _workspace(base, scope, source, target):
    """Return the workspace that already holds this recipe at `target`, if any."""
    marker = target / "metadata.json"
    if source != target / "build.yaml" and not marker.is_file():
        return None
    existing = read_json(marker)
    if existing.get("home") != str(base.root) or existing.get("profile") not in (
        None,
        scope.root.name,
    ):
        raise ForgeError(f"Workspace belongs to another Forge home or profile: {target}")
    if source != target / "build.yaml":
        if existing.get("kind") != "workspace":
            raise ForgeError(f"Workspace belongs to another owner: {target}")
        if (target / "build.yaml").read_bytes() != source.read_bytes():
            raise ForgeError(
                f"Different recipe contents occupy {target}; the editable workspace is preserved."
            )
    return target


def fetch(base, reference, directory=None, *, scope=None, fresh=True):
    scope = scope or selected(base, write=True)
    source = _source(base, scope, reference, fresh=fresh)
    loaded = builds.load(source, home=base)
    name = app_name(loaded["config"]["id"])
    version = builds._declared_version(loaded["config"])
    external = directory is not None
    target = (
        Path(directory).expanduser().resolve()
        if external
        else scope.root / "src" / semantic_name(name, version)
    )
    if _workspace(base, scope, source, target):
        return target
    build_workspace.create(base, source, target)
    data = read_json(target / "metadata.json")
    data.update(
        name=name,
        version=version,
        profile=scope.root.name,
        external=external,
        source_root=str(source.parent),
        status="fetched",
    )
    write_json(target / "metadata.json", data)
    return target


PREFLIGHT = {"python", "project_python", "controller_python", "build_dir", "workflow_dir"}


def _preflight_steps(node):
    """Return the steps that look at the host only and need nothing of this build."""
    steps = []
    for step in node["ordered"]:
        own = step["uses"] == "check" and not step.get("needs")
        if not own and not step["id"].startswith("preflight."):
            continue
        names = re.findall(r"\$\{([^}]+)\}", json.dumps(step["with"]))
        if step["uses"] in {"check", "command"} and all(
            name in PREFLIGHT or name.startswith(("scripts.", "parameters."))
            for name in names
        ):
            steps.append(step)
    return steps


def _preflight(base, scope, rows, *, minimum=2):
    """Run the host checks of every app that will be built, before the first one starts.

    A single app runs its own checks first anyway; the build repeats all of them.
    An environment that also installs packages asks for them with `minimum=1`.
    """
    from . import standard_checks

    rows = list({row["name"]: row for row in rows if _builds(row)}.values())
    if len(rows) < minimum:
        return
    data = profiles.record(scope)
    for row in rows:
        node = row["node"]
        if not (steps := _preflight_steps(node)):
            continue
        environment, _, _ = build_environment.assemble(base, node, scope, data)
        python = data["python"]["executable"]
        card = str(Path(node["path"]).parent)
        bindings = {
            "python": python,
            "project_python": python,
            "controller_python": sys.executable,
            "build_dir": card,
            "workflow_dir": card,
            **{f"parameters.{key}": str(value) for key, value in node["parameters"].items()},
        }
        with operation(scope, "app-preflight", {"app": row["name"]}) as (directory, result):
            for resource in node["card_sources"]:
                if "script_id" in resource:
                    script = directory / "scripts" / resource["path"]
                    write_text(script, resource["content"])
                    bindings["scripts." + resource["script_id"]] = str(script)
            for step in steps:
                logs = directory / step["id"]
                logs.mkdir()
                options = builds.interpolate(step["with"], bindings)

                def invoke(argv, cwd=directory):
                    process = subprocess.run(
                        argv,
                        cwd=cwd,
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        timeout=step.get("timeout_seconds", 300),
                    )
                    (logs / "stdout.log").write_bytes(process.stdout)
                    (logs / "stderr.log").write_bytes(process.stderr)
                    if process.returncode:
                        detail = (process.stderr or process.stdout).decode(errors="replace").strip()
                        raise ForgeError(
                            f"The host checks of {row['name']} failed: "
                            + (detail or f"{shlex.join(argv)} returned {process.returncode}."),
                            code=1,
                        )

                if step["uses"] == "check":
                    standard_checks.execute(options["spec"], python, invoke, logs)
                else:
                    invoke(options["argv"], options.get("cwd", str(directory)))
            result["status"] = "passed"


def _request(base, source, parameters, workspace=None):
    """Return the root node of one request, with the parameters chosen earlier.

    A workspace keeps its explicit parameters until a new `--set` changes them.
    """
    workspace = workspace or build_workspace.locate(source)
    saved = (
        read_json(workspace / "metadata.json").get("parameters", {}) if workspace else {}
    )
    known = builds.load(source, home=base)["config"].get("parameters", {})
    chosen = {key: value for key, value in saved.items() if key in known}
    chosen.update(parameters or {})
    graph = builds.graph(base, str(source), parameters=chosen or None)
    return graph["nodes"][graph["root"]], chosen


def required(base, node, alias, *, named=None):
    """Return the recipe reference and the app name behind one requirement.

    Work for an environment reads a plain name as an app; a directory of that
    name in the current directory means nothing there.
    """
    named = env_requests.current() is not None if named is None else named
    requirement = node["config"]["requires"][alias]
    reference = requirement.get("build", requirement.get("workflow"))
    parent = Path(node["path"]).parent
    if not Path(reference).is_absolute() and (parent / reference).exists():
        reference = str(parent / reference)
    local = None if named and build_catalog.is_app_reference(reference) else _local(reference)
    if local:
        return reference, app_name(builds.load(local, home=base)["config"]["id"])
    return reference, split(reference)[0]


def _provide(base, scope, node, alias):
    """Choose how one required app is provided; the enabled version goes first."""
    requirement = node["config"]["requires"][alias]
    if request := env_requests.current():
        return _chosen(base, node, alias, request)
    if requirement.get("artifact"):
        manifest = builds.artifact(base, requirement["artifact"])
        if manifest.get("profile_instance") != scope.root.name:
            raise ForgeError("A pinned app dependency belongs to another profile.")
        return {
            "action": "reuse",
            "name": app_name(manifest["build_id"]),
            "version": manifest["version"],
            "artifact_id": manifest["artifact_id"],
        }
    reference, name = required(base, node, alias)
    standard = node["parameters"].get("cxx_standard")
    rows = [
        row
        for row in _matches(base, scope, name)
        if Version(row["version"]) in SpecifierSet(requirement.get("version", ""))
    ]
    enabled = next((row for row in rows if row.get("enabled")), None)

    def fits(row):
        return row["status"] == "ready" and (
            standard is None
            or builds.artifact(base, row["artifact_id"])["context"]["cxx_standard"]
            == str(standard)
        )

    chosen = enabled if enabled and fits(enabled) else None
    if chosen is None and (enabled is None or enabled["status"] == "ready"):
        chosen = max(
            filter(fits, rows), key=lambda row: Version(row["version"]), default=None
        )
    if chosen:
        return {
            "action": "reuse" if chosen.get("enabled") else "enable",
            "name": name,
            "version": chosen["version"],
            "artifact_id": chosen["artifact_id"],
            "row": chosen,
        }
    if enabled:
        reference = enabled["workspace"]
        reason = enabled["reason"] or f"The consumer needs C++ standard {standard}."
    else:
        reason = None
    return {
        "action": "build",
        "name": name,
        "reference": reference,
        "reason": reason,
        "artifact_id": None,
        "range": requirement.get("version", ""),
        "parameters": {} if standard is None else {"cxx_standard": standard},
    }


def _chosen(base, node, alias, request):
    """Take the app that the environment plan fixed for one requirement; nothing is selected here."""
    name = required(base, node, alias)[1]
    if key := request.artifact(name):
        manifest = builds.artifact(base, key)
        return {"action": "reuse", "name": name, "version": manifest["version"], "artifact_id": key}
    return {
        "action": "build", "name": name, "reference": str(request.sources[name]), "reason": None, "artifact_id": None,
        "range": node["config"]["requires"][alias].get("version", ""), "parameters": request.parameters.get(name, {}),
    }


def _dependencies(base, scope, node, visiting, progress, confirm, done=None):
    """Make every required app ready and enabled; return the chosen artifacts.

    Each required app that was built or enabled is added to done.
    """
    name = app_name(node["config"]["id"])
    if name in visiting:
        raise ForgeError(
            "Cross-build dependency cycle: " + " -> ".join([*visiting, name])
        )
    bindings = {}
    for alias in node["config"].get("requires", {}):
        choice = _provide(base, scope, node, alias)
        if choice["action"] == "enable":
            _enable(base, scope, choice["row"])
            if done is not None:
                done.append({"apps": [choice["row"]], "runs": []})
        elif choice["action"] == "build":
            child = fetch(base, choice["reference"], scope=scope, fresh=False)
            config = builds.load(child / "build.yaml", home=base)["config"]
            version = builds._declared_version(config)
            if Version(version) not in SpecifierSet(choice["range"]):
                raise ForgeError(
                    f"Dependency {alias} requires {choice['range']}; its recipe provides {version}."
                )
            if confirm:
                confirm(
                    {
                        "install": [{"name": app_name(config["id"]), "version": version}],
                        "rebuild": [],
                        "remove": [],
                    }
                )
            result = _install(
                base,
                str(child),
                scope=scope,
                progress=progress,
                confirm=confirm,
                _visiting=(*visiting, name),
                parameters={
                    key: value
                    for key, value in choice["parameters"].items()
                    if key in config.get("parameters", {})
                },
            )
            if done is not None and result["apps"]:
                done.append({"apps": result["apps"], "runs": [run for run in result["runs"]
                                                               if run["status"] == "passed"]})
            if result["status"] != "passed":
                run = result["runs"][-1]
                raise ForgeError(
                    f"Dependency {alias} failed: " + result.get("error", "build failed"),
                    code=1,
                    hint="Build log: " + str(Path(run["attempt"]) / "build.log"),
                )
            choice = _provide(base, scope, node, alias)
            if choice["action"] != "reuse":
                raise ForgeError(
                    f"Dependency {alias} does not meet the requirements of {name} after its installation.",
                    code=1,
                    hint=choice.get("reason"),
                )
        bindings[alias] = choice
    return bindings


PARTS = {
    "recipe": "recipe",
    "scripts": "companion scripts",
    "parameters": "parameters",
    "sources": "sources",
    "environment": "environment script",
    "python": "Python",
}


def _changes(base, artifact_id, inputs, bindings):
    """Say why an intact app does not answer this request, or return None."""
    manifest = read_json(app_dependencies.receipt_path(base, artifact_id))
    document = app_dependencies.load(base, manifest)
    built = document["inputs"]["request"]
    changed = [label for key, label in PARTS.items() if built.get(key) != inputs[key]]
    if changed:
        return "Changed since the last build: " + ", ".join(changed) + "."
    for row in document["apps"]:
        choice = bindings.get(row["alias"], {})
        if choice.get("artifact_id") is None:
            return f"The required app {choice.get('name', row['app'])} is built first."
        if choice["artifact_id"] != row["artifact_id"]:
            return (
                f"It was built with {app_name(row['app'])} {row['version']}; "
                f"the profile now selects {choice['version']}."
            )
    return None


def _continues(base, data, result, request, inputs):
    """Check that the last run was stopped in this workspace with the same request."""
    if not result or result["status"] == "passed" or request.get("inputs") != inputs:
        return False
    directory = base.root / "runs" / result["run_id"]
    state = directory / "graph.lock.json"
    nodes = read_json(state)["nodes"] if state.is_file() else {}
    instance = nodes.get(read_json(directory / "graph.json")["root"], {}).get("instance")
    return data.get("instance") in (None, instance)


def _decide(base, scope, workspace, node, bindings, *, rebuild=False):
    """Compare one request with the installed app and the last run; change nothing.

    Actions: reuse, enable, resume, install and rebuild. A rebuild replaces files
    that this workspace owns; every other existing file stops the installation.
    """
    name = app_name(node["config"]["id"])
    version = builds._declared_version(node["config"])
    from .build_sources import preview
    for key, source in node["config"].get("sources", {}).items():
        try:
            if source.get("shared"):
                preview(scope, source)
            if "path" in source:
                path = (Path(node["path"]).parent / Path(source["path"]).expanduser()).resolve()
                if not path.is_dir():
                    raise ForgeError(f"Local source directory missing: {path}")
        except ForgeError as exc:
            path = Path(node["path"])
            row = next((r for r in build_catalog.entries(base) if r["id"] == name
                        and build_catalog.cached_recipe(base, r) == path), None)
            revision = row["revision"] if row else None
            label = f"{name} ({revision})" if revision else name
            raise ForgeError(f"{label} sources.{key} in {path}: {exc}",
                             hint="Check the recipe source and its companion files before installing.",
                             details={"recipe": str(path), "revision": revision, "field": f"sources.{key}"}) from exc
    inputs = builds.request_inputs(base, node, profiles.record(scope)["python"])
    data = read_json(workspace / "metadata.json") if workspace else {}
    row = next(iter(_matches(base, scope, f"{name}@{version}")), None)

    def decision(action, reason=None, **details):
        return {
            "action": action,
            "reason": reason,
            "name": name,
            "version": version,
            "row": row,
            **details,
        }

    if row:
        if rebuild:
            return decision("rebuild", "Requested with --rebuild.")
        if not workspace or row.get("workspace") != str(workspace):
            return decision(
                "rebuild", f"This version is installed from {row.get('workspace')}."
            )
        if row["status"] != "ready":
            return decision("rebuild", row["reason"])
        if reason := _changes(base, row["artifact_id"], inputs, bindings):
            return decision("rebuild", reason)
        return decision("reuse" if row.get("enabled") or env_requests.current() else "enable")
    result, request = _last_run(base, workspace) if workspace else ({}, {})
    # A removed app can keep its files in a user-owned workspace.
    kept = {"artifact_id": data.get("artifact_id")}
    if (
        not rebuild
        and data.get("instance")
        and kept["artifact_id"]
        and data.get("profile") == scope.root.name
        and _health(base, kept)[0] == "ready"
        and not _changes(base, kept["artifact_id"], inputs, bindings)
    ):
        return decision(
            "enable", "Its verified files are still in the workspace.", kept=kept
        )
    if not rebuild and _continues(base, data, result, request, inputs):
        step = result.get("failed_step", {}).get("id")
        return decision(
            "resume",
            f"Run {result['run_id']} stopped"
            + (f" at step {step}." if step else " before it finished."),
            run=result["run_id"],
        )
    if data.get("instance") or result and result["status"] != "passed":
        return decision("rebuild", "An unfinished build with other inputs is replaced.")
    return decision("install")


JOURNAL = build_workspace.JOURNAL
# The dependency record goes back first: a manifest in place means a complete receipt.
RECEIPT = {
    app_dependencies.FILE: "dependencies.superseded.json",
    "manifest.json": "manifest.superseded.json",
}
PROFILE_FILES = ("metadata.json", "activate.sh", "profile.yaml", *env_instances.DEFAULT_FILES)


def _bytes(file):
    return file.read_bytes() if file.is_file() else None


def _pack(data):
    return None if data is None else base64.b64encode(data).decode("ascii")


def _unpack(data):
    return None if data is None else base64.b64decode(data)


def _put(file, data):
    """Restore one small file atomically; unchanged files keep their timestamps."""
    if data is None:
        file.unlink(missing_ok=True)
        return
    if _bytes(file) == data:
        return
    mode = file.stat().st_mode & 0o777 if file.is_file() else 0o600
    file.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=file.parent, prefix=".write-")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
        os.replace(name, file)
    finally:
        Path(name).unlink(missing_ok=True)


def _discard(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _cleanup(paths):
    """Remove transaction backups after the commit; failures never undo the commit."""
    pending = []
    for path in paths:
        try:
            _discard(path)
        except OSError as exc:
            pending.append({"path": str(path), "error": str(exc)})
    return pending


def _transaction_paths(scope, workspace, data, sources, *, in_place=False):
    """Directories a build of this app writes and a rebuild moves away first."""
    directory = semantic_name(data["name"], data["version"])
    external = data.get("external", True) if workspace else False
    paths = [workspace / "build" if external else scope.root / "build" / directory]
    if not in_place:
        paths.insert(0, workspace / "install" if external else scope.root / "apps" / directory)
    # Downloaded source trees are owned by the workspace; local checkouts are not.
    if workspace:
        paths += [workspace / "src" / name for name, source in sources.items() if "url" in source]
    return paths


class Rebuild:
    """Replace one app at its original absolute paths, or undo exactly that work.

    The workspace journal names every path before it is renamed. A path is put
    back only from a backup with the recorded inode, so an interrupted command
    can finish its recovery later and repeated recovery changes nothing.
    """

    def __init__(
        self,
        base,
        scope,
        workspace,
        *,
        in_place=False,
        data=None,
        old_scope=None,
        publication_only=False,
    ):
        self.base, self.workspace = base, workspace
        self.publication_only = publication_only
        original = read_json(workspace / "metadata.json")
        data = data or original
        sources = builds.load(workspace / "build.yaml", home=base)["config"].get("sources", {})
        paths = [] if publication_only else _transaction_paths(
            scope, workspace, data, sources, in_place=in_place)
        self.record = {
            "schema_version": 1,
            "kind": "app-rebuild",
            "home": str(base.root),
            "workspace": str(workspace),
            "app": {"name": data["name"], "version": data["version"]},
            "state": "preparing",
            "paths": [{"path": str(path), "state": "unchanged"} for path in paths],
            "profiles": [
                {
                    "root": str(owner.root),
                    "packages": _pack(_bytes(owner.root / "packages.json")),
                    "files": {
                        name: _pack(_bytes(owner.root / name)) for name in PROFILE_FILES
                    },
                }
                for owner in (scope, old_scope)
                if owner
            ],
            "files": {
                str(file): _pack(_bytes(file))
                for file in (
                    workspace / "metadata.json",
                    workspace / ".jforge-instance.json",
                    *(path for path in build_workspace.scripts(workspace) if build_workspace.owns(workspace, path)),
                )
            },
            "receipts": []
            if publication_only
            else [
                str(file) for file in self._receipts([str(path) for path in paths])
            ],
        }

    def _receipts(self, paths):
        for file in sorted((self.base.root / "builds/artifacts").glob("*/manifest.json")):
            row = read_json(file)
            if row.get("prefix") in paths or row.get("workspace") == str(
                self.workspace
            ):
                yield file

    @property
    def journal(self):
        return self.workspace / JOURNAL

    @classmethod
    def load(cls, base, workspace):
        """Return the unfinished rebuild of this workspace, after checking its owner."""
        journal = workspace / JOURNAL
        if not journal.is_file():
            return None
        record = read_json(journal)
        roots = [Path(row["root"]) for row in record.get("profiles", [])]
        if (
            record.get("schema_version") != 1
            or record.get("kind") != "app-rebuild"
            or record.get("home") != str(base.root)
            or record.get("workspace") != str(workspace)
            or any(root.parent != base.root / "profiles" for root in roots)
        ):
            raise ForgeError(f"Invalid rebuild record: {journal}")
        for row in record["paths"]:
            path = Path(row["path"])
            if not any(path.is_relative_to(root) for root in (workspace, *roots)) or (
                row.get("backup")
                and Path(row["backup"]).parent != path.parent / "rollback"
            ):
                raise ForgeError(f"Invalid rebuild record: {journal}")
        self = cls.__new__(cls)
        self.base, self.workspace, self.record = base, workspace, record
        self.publication_only = False
        return self

    def _note(self):
        """Keep the journal current; restored paths are also recognized by inode."""
        try:
            write_json(self.journal, self.record)
        except OSError:
            pass

    def start(self):
        write_json(self.journal, self.record)
        # A recorded identity at a path that is absent now can only come from this build.
        build_workspace.forget_outputs(
            self.workspace, [row["path"] for row in self.record["paths"]
                             if not (Path(row["path"]).exists() or Path(row["path"]).is_symlink())])
        for row in self.record["paths"]:
            path = Path(row["path"])
            if path.is_symlink():
                raise ForgeError(f"Refusing to rebuild through a symlink: {path}")
            if not path.exists():
                row["state"] = "absent"
                continue
            if not build_workspace.owned(self.base, self.workspace, path):
                raise build_workspace.unowned_error(path)
            backup = path.parent / "rollback"
            backup /= sequence(backup, "rebuild-" + path.name)
            row.update(
                state="moving", backup=str(backup), original=build_workspace.identity(path)
            )
            write_json(self.journal, self.record)
            path.rename(backup)
            row["state"] = "moved"
            write_json(self.journal, self.record)
        for file in map(Path, self.record["receipts"]):
            for name, superseded in reversed(RECEIPT.items()):
                if file.with_name(name).is_file():
                    file.with_name(name).rename(file.with_name(superseded))
        data = read_json(self.workspace / "metadata.json")
        data.pop("instance", None)
        write_json(self.workspace / "metadata.json", data)
        self.record["state"] = "building"
        write_json(self.journal, self.record)

    def finish(self):
        """Commit by removing the journal; a later cleanup failure keeps the new app."""
        if self.publication_only:
            return []
        self.journal.unlink()
        stale = [Path(row["backup"]) for row in self.record["paths"] if "backup" in row]
        stale += [
            Path(file).with_name(superseded)
            for file in self.record["receipts"]
            for superseded in RECEIPT.values()
        ]
        pending = _cleanup(stale)
        try:
            build_workspace.prune_outputs(self.workspace)
        except (OSError, ForgeError) as exc:
            pending.append({"path": str(self.workspace / build_workspace.OUTPUTS), "error": str(exc)})
        return pending

    def _inspect(self, row):
        """Compare the recorded paths with the disk; return a reason to stop, if any.

        Content at an original path is removed only when the workspace recorded
        it as created after the move. Anything else stays with its backup.
        """
        path = Path(row["path"])
        row.pop("discard", None)
        present = path.exists() or path.is_symlink()
        if row["state"] == "absent":
            if present:
                if not build_workspace.owns(self.workspace, path):
                    return "content of unknown origin occupies the original path"
                row["discard"] = True
            return None
        if row["state"] not in {"moving", "moved", "restored"}:
            return None
        backup = Path(row["backup"])

        def original(candidate):
            return candidate.is_dir() and build_workspace.identity(candidate) == row.get("original")

        if original(path):
            row["state"] = "restored"
            return None
        if not original(backup):
            return (
                "the backup changed after it was made"
                if backup.exists()
                else "the backup is missing"
            )
        row["state"] = "moved"
        if present:
            if not build_workspace.owns(self.workspace, path):
                return "content of unknown origin occupies the original path"
            row["discard"] = True
        return None

    def _restore_paths(self):
        rows = self.record["paths"]
        problems = []
        for row in rows:
            try:
                reason = self._inspect(row)
            except OSError as exc:
                reason = str(exc)
            if reason:
                problems.append({"path": row["path"], "backup": row.get("backup"), "reason": reason})
        if problems:
            self._note()
            return problems
        for row in reversed(rows):
            path = Path(row["path"])
            try:
                if row.pop("discard", False):
                    _discard(path)
                    build_workspace.forget_outputs(self.workspace, [path])
                if row["state"] == "moved":
                    Path(row["backup"]).rename(path)
                    row["state"] = "restored"
                if row["state"] == "restored":
                    if build_workspace.identity(path) != row["original"]:
                        raise build_workspace.unowned_error(path)
                    build_workspace.record_output(self.workspace, path)
                elif row["state"] == "absent":
                    row["state"] = "unchanged"
                self._note()
            except (OSError, ForgeError) as exc:
                self._note()
                return [
                    {
                        "path": row["path"],
                        "backup": row.get("backup"),
                        "reason": str(exc),
                    }
                ]
        return []

    def _restore_profile(self, saved):
        """Undo what this rebuild wrote; keep every commit made after it.

        The rebuild owns the row of its version only while that row is the one
        it wrote: from its workspace, or still the artifact it started with.
        Other versions of the app, other apps and packages are later commits.
        The version selection goes back only while this version is selected.
        """
        scope = ForgeHome(Path(saved["root"]))
        files = {name: _unpack(data) for name, data in saved["files"].items()}
        app = self.record["app"]
        before = json.loads(files["metadata.json"])
        current = read_json(scope.root / "metadata.json")
        old = {row["artifact_id"]: row for row in before.get("apps", [])}

        def version(row):
            return row["name"] == app["name"] and row["version"] == app["version"]

        def written(row):
            return version(row) and (row.get("workspace") == str(self.workspace) or row["artifact_id"] in old)

        def later(data):
            """The record without this rebuild's own effects: its row and the switch to it."""
            rows = []
            for row in data.get("apps", []):
                if version(row):
                    continue
                if row["name"] == app["name"]:
                    row = {key: value for key, value in row.items() if key != "enabled"}
                rows.append(row)
            return {**data, "apps": rows}

        apps = current.get("apps", [])
        selected = next((row for row in apps if row["name"] == app["name"] and row.get("enabled")), None)
        # An explicit drop leaves registered versions with no enabled row.
        stands = written(selected) if selected else not any(row["name"] == app["name"] for row in apps)
        if (stands and all(written(row) for row in apps if version(row))
                and _bytes(scope.root / "packages.json") == _unpack(saved["packages"])
                and later(current) == later(before)):
            for name, data in files.items():
                _put(scope.root / name, data)
            return
        restored = [row for row in before.get("apps", []) if version(row)]
        if not stands:
            restored = [{**row, "enabled": False} for row in restored]
        merged, placed = [], False
        for row in apps:
            if written(row):
                if not placed:
                    merged += restored
                    placed = True
                continue
            if version(row):
                restored = []  # Another workspace committed this version later; keep its row.
            elif row["name"] == app["name"] and stands:
                row = {**row, "enabled": old.get(row["artifact_id"], {}).get("enabled", False)}
            merged.append(row)
        if not placed:
            merged += restored
        write_json(scope.root / "metadata.json", {**current, "apps": merged})
        profiles.refresh_activation(scope)
        profiles.sync_definition(scope)

    def rollback(self):
        """Restore what this rebuild changed; return what still needs the user."""
        problems = self._restore_paths()
        steps = [lambda row=row: self._restore_profile(row) for row in self.record["profiles"]]
        steps.append(self._restore_files)
        if not problems:
            steps.insert(0, self._drop_new_receipts)
        for step in steps:
            try:
                step()
            except (OSError, ForgeError) as exc:
                problems.append(
                    {"path": str(self.workspace), "backup": None, "reason": str(exc)}
                )
        if self.publication_only:
            return problems
        if problems:
            self.record["problems"] = problems
            self._note()
        else:
            self.journal.unlink(missing_ok=True)
        return problems

    def _drop_new_receipts(self):
        if self.publication_only:
            return
        known = set(self.record["receipts"])
        for file in list(
            self._receipts(
                [row["path"] for row in self.record["paths"]]
            )
        ):
            if str(file) not in known:
                file.unlink()
                file.with_name(app_dependencies.FILE).unlink(missing_ok=True)

    def _restore_files(self):
        for file in map(Path, self.record["receipts"]):
            for name, superseded in RECEIPT.items():
                if file.with_name(superseded).is_file():
                    file.with_name(superseded).replace(file.with_name(name))
        files = self.record["files"]
        if not self.publication_only:
            for file in list(build_workspace.scripts(self.workspace)):
                if str(file) not in files and build_workspace.owns(self.workspace, file):
                    file.unlink()
                    build_workspace.forget_outputs(self.workspace, [file])
        for name, data in files.items():
            file = Path(name)
            if file.parent != self.workspace:
                raise ForgeError(f"Invalid workspace recovery path: {file}")
            if file.suffix == ".sh":
                if file not in build_workspace.scripts(self.workspace):
                    raise ForgeError(f"Missing ownership record for workspace script: {file}")
                build_workspace.check_script(self.workspace, file)
            _put(file, _unpack(data))
            if file.suffix == ".sh" and data is not None:
                build_workspace.record_output(self.workspace, file)


def _recovery_hint(workspace, problems):
    lines = [
        row["path"]
        + ": "
        + row["reason"]
        + (f" (backup: {row['backup']})" if row.get("backup") else "")
        for row in problems
    ]
    return (
        "Nothing was deleted. "
        + "; ".join(lines)
        + ". Move unrelated content away or put the backup back, then run the same command again. "
        + f"To keep the current files instead, delete {workspace / JOURNAL}."
    )


def _recover(base, workspace, progress=None):
    """Finish the recovery of an interrupted rebuild before using its workspace."""
    if not (workspace / JOURNAL).is_file():
        return
    tx = Rebuild.load(base, workspace)
    with ExitStack() as locks:
        for row in sorted(tx.record["profiles"], key=lambda row: row["root"]):
            locks.enter_context(locked(ForgeHome(Path(row["root"]))))
        problems = tx.rollback()
    app = tx.record["app"]
    if problems:
        raise ForgeError(
            f"An earlier rebuild of {app['name']} {app['version']} is not fully restored.",
            hint=_recovery_hint(workspace, problems),
        )
    if progress:
        progress(f"Restored {app['name']} {app['version']} after an interrupted rebuild.")


def _changed_in_place(base, scope, prefix):
    """A shared source tree has no backup, so ask the files which programs survived."""
    changed = []
    for row in installed(base, scope):
        if row.get("in_place") and row.get("prefix") == prefix:
            try:
                builds.artifact(base, row["artifact_id"])
            except ForgeError as exc:
                changed.append(
                    {"name": row["name"], "version": row["version"], "reason": str(exc)}
                )
    return changed


def _enable(base, scope, app):
    """Switch to one verified version; nothing is resolved or built."""
    manifest = builds.artifact(base, app["artifact_id"])
    if manifest.get("profile_instance") != scope.root.name:
        raise ForgeError("App belongs to a different profile.")
    if env_requests.current() and any(row["artifact_id"] == app["artifact_id"] for row in registered(scope)):
        return manifest  # An environment loads its receipt; the selection of default stays.
    _check_consumers(
        base, scope, app_name(manifest["build_id"]), manifest["version"], "enable"
    )
    saved = {
        file: file.read_bytes() if file.is_file() else None
        for file in (scope.root / name for name in PROFILE_FILES)
    }
    data = profiles.record(scope)
    try:
        if any(row["artifact_id"] == app["artifact_id"] for row in data.get("apps", [])):
            for row in data["apps"]:
                if row["name"] == app_name(manifest["build_id"]):
                    row["enabled"] = row["artifact_id"] == app["artifact_id"]
            write_json(scope.root / "metadata.json", data)
            profiles.refresh_activation(scope)
        else:
            from .env_entries import attach_build
            from .shell_repair import artifact_activation

            attach_build(
                base,
                scope,
                build_id=manifest["build_id"],
                output=manifest["output"],
                artifact_id=manifest["artifact_id"],
                activation=str(artifact_activation(base, manifest)),
            )
        profiles.sync_definition(scope)
    except BaseException:
        for file, content in saved.items():
            if content is None:
                file.unlink(missing_ok=True)
            else:
                file.write_bytes(content)
        raise
    return manifest


def _located(base, scope, source, *, rebuild=False):
    """Return the workspace that a request names, if this profile may build it."""
    workspace = build_workspace.locate(source)
    if not workspace:
        return None
    data = read_json(workspace / "metadata.json")
    if data.get("home") != str(base.root):
        raise ForgeError(
            f"Workspace belongs to another Forge home: {workspace}",
            hint="Fetch the recipe into a new workspace in the current Forge home.",
        )
    if data.get("profile") not in (None, scope.root.name):
        if data.get("external") is False:
            raise ForgeError(
                "Internal app workspaces belong to their original profile.",
                hint="Fetch this app into the selected profile instead of moving its workspace.",
            )
        if not rebuild:
            raise ForgeError(
                f"Workspace belongs to profile {data['profile']}.",
                hint=f"Use --profile {data['profile']}, or --rebuild to select the current profile.",
            )
    return workspace


def _install(base, reference, **options):
    """Build or enable one app; the result also lists the required apps it built or enabled."""
    upstream = []
    try:
        result = _install_one(base, reference, _upstream=upstream, **options)
    except ForgeError as exc:
        raise _after(exc, upstream)
    if not upstream:
        return result
    return {**result, "apps": [row for item in upstream for row in item["apps"]] + result["apps"],
            "runs": [run for item in upstream for run in item["runs"]] + result["runs"]}


def _install_one(
    base,
    reference,
    *,
    scope,
    parameters=None,
    rebuild=False,
    progress=None,
    confirm=None,
    _visiting=(),
    _upstream=None,
    verbose=False,
    as_json=False,
):
    """Build or enable one app of a checked request, its required apps first."""
    source = _source(base, scope, reference)
    workspace = _located(base, scope, source, rebuild=rebuild)
    if workspace:
        _recover(base, workspace, progress)
    else:
        workspace = fetch(base, str(source), scope=scope, fresh=False)
    data = read_json(workspace / "metadata.json")
    if not data.get("name"):
        loaded = builds.load(workspace / "build.yaml", home=base)
        data.update(
            name=app_name(loaded["config"]["id"]),
            version=builds._declared_version(loaded["config"]),
            external=True,
        )
    old_scope = (
        profiles._scoped_home(base, "profiles", data["profile"])
        if data.get("profile") not in (None, scope.root.name)
        else None
    )
    if old_scope and not profiles.record(old_scope):
        old_scope = None
    if old_scope:
        _dependent_apps(
            base,
            old_scope,
            [
                row
                for row in installed(base, old_scope)
                if row.get("workspace") == str(workspace)
            ],
            "remove",
        )
    node, chosen = _request(base, workspace / "build.yaml", parameters)
    data.update(profile=scope.root.name, parameters=chosen)
    bindings = _dependencies(base, scope, node, _visiting, progress, confirm, _upstream)
    decision = _decide(base, scope, workspace, node, bindings, rebuild=rebuild)
    requester = env_requests.current()
    activation = str(
        workspace / "activate.sh" if data["external"] else scope.root / "activate.sh"
    )
    label = data["name"] + "@" + data["version"]
    if decision["action"] in {"reuse", "enable"}:
        _enable(base, scope, decision["row"] or decision["kept"])
        if requester:
            requester.built(_matches(base, scope, label))
        return {
            "status": "passed",
            "action": "reused" if decision["action"] == "reuse" else "enabled",
            "apps": _matches(base, scope, label),
            "activation": activation,
            "runs": [],
        }
    in_place = any(
        step["with"].get("in_place")
        for step in node["ordered"]
        if step["uses"] == "cmake.project"
    )
    _check_owned(base, scope, workspace, node)
    rebuild = decision["action"] == "rebuild"
    existing = _matches(base, scope, label)
    plan = {"install": [], "rebuild": existing if rebuild else [], "remove": []}
    _check_consumers(base, scope, data["name"], data["version"], decision["action"])
    if rebuild:
        if confirm is None:
            raise ForgeError(
                "App rebuilding requires confirmation.",
                hint="jforge build install APP --rebuild --yes",
            )
        if progress:
            progress(f"Rebuild {label}: {decision['reason']}")
        confirm(plan)
        if in_place and progress:
            progress(
                "In-place source build: existing binaries can change and cannot be rolled back."
            )
    if not rebuild:
        # The request survives a failed first build, so the same command continues it.
        write_json(workspace / "metadata.json", data)
    tx = Rebuild(
        base,
        scope,
        workspace,
        in_place=in_place,
        data=data,
        old_scope=old_scope,
        publication_only=not rebuild,
    )
    resume = decision.get("run")
    result = None
    shared = next((row["prefix"] for row in existing if row.get("in_place")), None)
    try:
        write_json(workspace / "metadata.json", data)
        if rebuild:
            tx.start()
        result = builds.execute(
            base,
            None if resume else str(workspace),
            parameters=chosen or None,
            resume=resume,
            progress=progress,
            confirm=confirm,
            verbose=verbose,
            as_json=as_json,
        )
        if result["status"] != "passed":
            problems = tx.rollback()
            tx = None
            failed = {
                "status": result["status"],
                "action": "failed",
                "apps": [],
                "runs": [result],
                "error": result.get("error"),
            }
            if problems:
                failed["unrestored"] = problems
                failed["hint"] = _recovery_hint(workspace, problems)
            elif rebuild and in_place:
                failed["changed_apps"] = _changed_in_place(base, scope, shared)
                if failed["changed_apps"]:
                    failed["hint"] = (
                        "The shared source tree was rebuilt in place, so these apps no longer match "
                        "their last verified build: "
                        + ", ".join(
                            f"{row['name']} {row['version']}"
                            for row in failed["changed_apps"]
                        )
                        + "."
                    )
            return failed
        if old_scope:
            old = profiles.record(old_scope)
            old["apps"] = [
                row
                for row in old.get("apps", [])
                if row.get("workspace") != str(workspace)
            ]
            write_json(old_scope.root / "metadata.json", old)
            profiles.refresh_activation(old_scope)
            profiles.sync_definition(old_scope)
        profiles.sync_definition(scope)
        cleanup_pending = tx.finish()
        tx = None
        if requester:
            requester.built(_matches(base, scope, label))
        return {
            "status": "passed",
            "action": "installed",
            "cleanup_pending": cleanup_pending,
            "reason": decision["reason"],
            "apps": _matches(base, scope, label),
            "needs_rebuild": _outdated(base, scope, label),
            "activation": activation,
            "runs": [result],
        }
    except BaseException as exc:
        if tx is None:
            raise
        problems = tx.rollback()
        if result and result["status"] == "passed":
            builds.record_failure(base, result["run_id"], str(exc) or "Interrupted.")
        if problems and isinstance(exc, Exception):
            raise ForgeError(
                f"{exc} The previous {data['name']} {data['version']} is not fully restored.",
                code=getattr(exc, "code", 1),
                hint=_recovery_hint(workspace, problems),
            ) from exc
        raise


def _builds(row):
    return row["action"] not in {"reuse", "enable"}


def _check_owned(base, scope, workspace, node):
    """A build writes or moves only directories that its own workspace owns.

    An installation of the same version elsewhere is no evidence for this
    workspace, so files that nothing here created stop the request.
    """
    config = node["config"]
    data = {"name": app_name(config["id"]), "version": builds._declared_version(config),
            "external": (read_json(workspace / "metadata.json") if workspace else {}).get("external", True)}
    if not workspace:
        build_workspace.require_free(scope.root / "src" / semantic_name(data["name"], data["version"]))
    in_place = any(step["with"].get("in_place") for step in node["ordered"] if step["uses"] == "cmake.project")
    if workspace:
        build_workspace.check_script(workspace, workspace / "activate.sh")
        for path in build_workspace.scripts(workspace):
            build_workspace.check_script(workspace, path)
    paths = _transaction_paths(scope, workspace, data, config.get("sources", {}), in_place=in_place)
    for index, path in enumerate(paths):
        if (path.exists() or path.is_symlink()) and (path.is_symlink() or not build_workspace.owned(
                base, workspace, path, prefix=index == 0 and not in_place)):
            raise build_workspace.unowned_error(path)


def _plan(
    base, scope, source, problems, *, parameters=None, rebuild=False, workspace=None, _path=()
):
    """List what one request needs, required apps first, and collect what stops it.

    Nothing changes here. `problems` receives every reason that recipes, receipts
    and the profile already show, so that one answer covers the whole request.
    """
    loaded = builds.load(source, home=base)["config"]
    name, version = app_name(loaded["id"]), builds._declared_version(loaded)
    if name in _path:
        raise ForgeError("Cross-build dependency cycle: " + " -> ".join([*_path, name]))
    path = (*_path, name)

    @contextmanager
    def noted():
        try:
            yield
        except ForgeError as exc:
            problems.append(build_checks.failure(path, exc))

    if workspace is None:
        target = scope.root / "src" / semantic_name(name, version)
        workspace = build_workspace.locate(source) or _workspace(base, scope, source, target)
        source = workspace / "build.yaml" if workspace else source
    if workspace:
        recorded = read_json(workspace / "metadata.json").get("version")
        if recorded not in (None, version):
            raise ForgeError(
                "Workspace version differs from its recorded installation.",
                hint="Fetch the new version into a new workspace directory; each workspace holds one app version.",
            )
    node, _ = _request(base, source, parameters, workspace)
    rows, bindings, brings, found, present = [], {}, [], [], {}
    for alias in node["config"].get("requires", {}):
        with noted():
            choice = _provide(base, scope, node, alias)
            bindings[alias] = choice
            if choice["action"] == "enable":
                # Enabling turns the current version off; ask its consumers first.
                _check_consumers(base, scope, choice["name"], choice["version"], "enable")
            if choice["action"] != "build":
                manifest = read_json(
                    app_dependencies.receipt_path(base, choice["artifact_id"])
                )
                present[alias] = manifest
                brings.append(build_checks.from_manifest(base, manifest))
                found += build_checks.requirement(node, alias, manifest=manifest)
                rows.append({**choice, "reason": None, "node": None})
                continue
            child = _source(base, scope, choice["reference"])
            known = builds.load(child, home=base)["config"].get("parameters", {})
            nested = _plan(
                base,
                scope,
                child,
                problems,
                parameters={
                    key: value
                    for key, value in choice["parameters"].items()
                    if key in known
                },
                _path=path,
            )
            rows += nested
            brings.append(nested[-1]["provides"])
            found += build_checks.requirement(node, alias, producer=nested[-1]["node"])
    decision = {"action": "install", "reason": None, "name": name, "version": version}
    with noted():
        decision = _decide(base, scope, workspace, node, bindings, rebuild=rebuild)
        if _builds(decision):
            _check_owned(base, scope, workspace, node)
        _check_consumers(base, scope, name, version, decision["action"])
    if _builds(decision):
        managed = profiles.record(scope)
        found += build_checks.recipe(node, managed, managed["backend"])
        found += build_checks.exclusion(node, brings)
        problems += [build_checks.Problem(path, *row) for row in found]
        with noted():
            own = builds.own_paths(scope, node, workspace)
            build_environment.check_settings(base, node, scope, present, own)
    rows.append(
        {**decision, "node": node, "path": path, "provides": build_checks.from_recipe(node, brings)}
    )
    unique = {}
    for row in rows:
        unique.setdefault((row["name"], row["version"]), row)
    return list(unique.values())


def _named(base, source):
    try:
        return app_name(builds.load(source, home=base)["config"]["id"])
    except ForgeError:
        return str(source)


def _survey(base, scope, requests, problems=()):
    """Plan every (source, options) of one request; raise once for all problems."""
    problems, plans = list(problems), []
    for source, options in requests:
        try:
            plans.append(_plan(base, scope, source, problems, **options))
        except ForgeError as exc:
            problems.append(build_checks.failure((_named(base, source),), exc))
    build_checks.report(problems)
    return plans


def install_all(
    base,
    references,
    *,
    scope=None,
    parameters=None,
    rebuild=False,
    dry_run=False,
    progress=None,
    confirm=None,
    verbose=False,
    as_json=False,
):
    """Check the whole request, then provide app by app; a failed build ends the request.

    Apps that were committed before the failure stay installed.
    """
    from .apt_profiles import using_profile, validate_active

    scope = scope or selected(
        base, write=not dry_run, progress=progress, confirm=confirm
    )
    validate_active(scope)
    with using_profile(base, scope):
        sources = [_source(base, scope, reference) for reference in references]
        located = [_located(base, scope, source, rebuild=rebuild) for source in sources]
        scopes = {scope.root: scope}
        for workspace in filter(None, located):
            name = read_json(workspace / "metadata.json").get("profile") or scope.root.name
            owner = profiles._scoped_home(base, "profiles", name)
            if profiles.record(owner):
                scopes[owner.root] = owner
        with ExitStack() as locks:
            if not dry_run:
                for root in sorted(scopes):
                    locks.enter_context(locked(scopes[root]))
                for workspace in filter(None, located):
                    _recover(base, workspace, progress)
            options = {"parameters": parameters, "rebuild": rebuild}
            plans = _survey(base, scope, [(source, options) for source in sources])
            batch = _native_plan(scope, plans)
            if dry_run:
                return [_solved(scope, rows, batch) for rows in plans]
            locks.enter_context(batch.executing())
            _preflight(base, scope, [row for rows in plans for row in rows])
            results = []
            for reference, source in zip(references, sources):
                try:
                    if results:
                        # The apps before this one can have changed what it meets.
                        _survey(base, scope, [(source, options)])
                    result = _install(
                        base,
                        reference,
                        scope=scope,
                        parameters=parameters,
                        rebuild=rebuild,
                        progress=progress,
                        confirm=confirm,
                        verbose=verbose,
                        as_json=as_json,
                    )
                except ForgeError as exc:
                    raise _after(exc, results)
                results.append(result)
                if result["status"] != "passed":
                    break
            return results


def _after(error, results):
    """Say which apps of the same request are already committed.

    Earlier requests come first, then the required apps of the failed one.
    """
    def sentence(rows):
        return "This command already installed " + ", ".join(
            f"{row['name']} {row['version']}" for row in rows) + "."

    done = [
        {key: row[key] for key in ("name", "version")}
        for result in results
        for row in result["apps"]
    ]
    known = error.details.get("installed", [])
    merged = done + [row for row in known if row not in done]
    if merged != known:
        hint = (error.hint or "").replace(sentence(known), "").strip() if known else error.hint
        error.details = {**error.details, "installed": merged}
        error.hint = " ".join(filter(None, [hint, sentence(merged)]))
    return error


def install(base, reference, **options):
    result, = install_all(base, [reference], **options)
    return result


def _planned(rows):
    return [
        {key: row.get(key) for key in ("name", "version", "action", "reason")}
        for row in rows
    ]


def preview(base, scope, source, **options):
    """Report the action for every app and solve only the packages that a build needs."""
    rows, = _survey(base, scope, [(source, options)])
    return _solved(scope, rows)


def _native_plan(scope, plans):
    requirements, steps = [], []
    for rows in plans:
        for row in rows:
            if not _builds(row):
                continue
            owner = " → ".join(row.get("path") or (row["name"],))
            for step in row["node"]["ordered"]:
                if step["uses"] == "apt.install":
                    steps.append(step["with"]["specs"])
                    requirements.extend((spec, owner) for spec in steps[-1])
    batch = dependency_planning.solve(scope, requirements)
    batch.check_order(scope, steps, scoped=False)
    return batch


def _solved(scope, rows, batch=None):
    batch = batch or _native_plan(scope, [rows])
    packages = batch.view({" → ".join(row.get("path") or (row["name"],)) for row in rows if _builds(row)})
    return {
        "status": "planned",
        "dry_run": True,
        "apps": _planned(rows),
        "changes": packages["changes"],
        "packages": packages,
        "runs": [],
    }


def _outdated(base, scope, label):
    """List enabled apps that still refer to the previous build of this one."""
    name, _ = split(label)
    return [
        {"name": row["name"], "version": row["version"], "reason": row["reason"]}
        for row in installed(base, scope)
        if row.get("enabled")
        and row["name"] != name
        and row["status"] != "ready"
        and any(
            split(step)[0] == name for step in row.get("dependency_path", [])
        )
    ]


def _dependent_apps(base, scope, removed, action, *, working=False):
    """Stop before an enabled app loses an app it was built with.

    Every path counts: cbs also needs what root needs. With `working`, only
    consumers that are still usable protect the old build of their dependency.
    """
    ids = {row["artifact_id"] for row in removed}
    if not ids:
        return
    usage = app_dependencies.usage(scope)
    ignored, broken = set(ids), set()
    if working:
        broken = {
            row["artifact_id"] for row in installed(base, scope) if row["status"] != "ready"
        }
        ignored |= broken

    def protected(user, artifact_id):
        if user.get("environment"):
            # An environment loads exact receipts. Another selected version leaves them alone,
            # and files that are already broken are no reason to keep them.
            return action != "disable" and artifact_id not in broken
        return user["artifact_id"] not in ignored

    blocked = [
        record
        for row in removed
        for record in app_dependencies.blocking(
            [
                user
                for user in usage.apps.get(row["artifact_id"], [])
                if protected(user, row["artifact_id"])
            ],
            action=action,
            required={key: row[key] for key in ("name", "version", "artifact_id")},
        )
    ]
    if blocked:
        raise app_dependencies.blocked(
            scope, blocked, "Enabled apps need apps that this command would change."
        )
    if lost := [row for row in usage.unknown_apps if protected(row, None)]:
        raise app_dependencies.unverified(scope, lost, "required apps")


def _check_consumers(base, scope, name, version, action):
    """Check the enabled apps around one planned action; previews ask the same question.

    Consumers are found by the artifact they were built with, so a version that
    is turned off is protected as long as an enabled app still uses it.
    """
    if action == "reuse":
        return
    rows = [row for row in registered(scope) if row["name"] == name]
    if not env_requests.current():
        _dependent_apps(
            base, scope, [row for row in rows if row.get("enabled") and row["version"] != version], "disable"
        )
    elif action == "rebuild":
        for row in rows:
            if row["version"] == version and row.get("enabled") and _health(base, row)[0] == "ready":
                raise ForgeError(
                    f"The default environment uses {name} {version} with other settings. "
                    "Both builds would need the same directory.",
                    hint="Use the installed app as it is, or choose another version or another profile.",
                )
    if action == "rebuild":
        # Apps that no longer match this version gain nothing from its old files.
        _dependent_apps(
            base,
            scope,
            [row for row in rows if row["version"] == version],
            "rebuild",
            working=True,
        )


def remove(base, references, *, dry_run=False, confirm=None, scope=None):
    scope = scope or selected(base)
    with nullcontext() if dry_run else locked(scope):
        return _remove(base, references, dry_run=dry_run, confirm=confirm, scope=scope)


def _remove(base, references, *, dry_run=False, confirm=None, scope=None):
    scope = scope or selected(base)
    rows = []
    for reference in references:
        matches = _matches(base, scope, reference)
        if not dry_run:
            for row in matches:
                _recover(base, Path(row["workspace"]))
        if not matches:
            raise ForgeError(f"No installed app matches {reference}.")
        rows.extend(matches)
    rows = list({row["artifact_id"]: row for row in rows}.values())
    _dependent_apps(base, scope, rows, "remove")
    _removal_paths(base, scope, rows)
    result = {
        "status": "planned" if dry_run else "passed",
        "dry_run": dry_run,
        "apps": rows,
        "action": "removed",
        "activation": str(scope.root / "activate.sh"),
    }
    if dry_run:
        return result
    if confirm is None:
        raise ForgeError(
            "App removal requires confirmation.", hint="jforge build remove APP --yes"
        )
    confirm({"install": [], "rebuild": [], "remove": rows})
    kept = [
        row
        for row in profiles.record(scope).get("apps", [])
        if row["artifact_id"] not in {item["artifact_id"] for item in rows}
    ]
    result["cleanup_pending"] = _delete(base, scope, rows, kept)
    return result


def _removal_paths(base, scope, rows):
    """Apply the same ownership checks in the preview and immediately before removal."""
    removed = {row["artifact_id"] for row in rows}
    live = {row.get("prefix") for row in profiles.record(scope)["apps"] if row["artifact_id"] not in removed}
    paths = set()
    for row in rows:
        if row.get("external"):
            continue
        for parent in ("apps", "src", "build"):
            path = scope.root / parent / semantic_name(row["name"], row["version"])
            if str(scope.root / "apps" / path.name) in live or not (path.exists() or path.is_symlink()):
                continue
            workspace = Path(row["workspace"])
            if parent == "src":
                marker = path / "metadata.json"
                if (path != workspace or path.is_symlink() or marker.is_symlink() or not marker.is_file()
                        or read_json(marker).get("artifact_id") != row["artifact_id"]):
                    raise build_workspace.unowned_error(path)
            elif not build_workspace.owned(base, workspace, path):
                raise build_workspace.unowned_error(path)
            paths.add(_inside(scope, path))
    return paths


def _delete(base, scope, rows, kept):
    """Drop the records, then the managed files; return backups left for cleanup."""
    paths = _removal_paths(base, scope, rows)
    moved = {}
    saved = {
        file: file.read_bytes() if file.is_file() else None
        for file in (scope.root / name for name in PROFILE_FILES)
    }
    try:
        for path in paths:
            backup = (
                path.parent
                / "rollback"
                / sequence(path.parent / "rollback", "remove-" + path.name)
            )
            backup.parent.mkdir(parents=True, exist_ok=True)
            path.rename(backup)
            moved[path] = backup
        data = profiles.record(scope)
        data["apps"] = kept
        write_json(scope.root / "metadata.json", data)
        profiles.refresh_activation(scope)
        profiles.sync_definition(scope)
    except BaseException:
        for path, backup in moved.items():
            backup.rename(path)
        for file, content in saved.items():
            if content is None:
                file.unlink(missing_ok=True)
            else:
                file.write_bytes(content)
        raise
    return _cleanup(moved.values())


def autoremove(base, *, dry_run=False, confirm=None, scope=None):
    scope = scope or selected(base)
    with nullcontext() if dry_run else locked(scope):
        return _autoremove(base, dry_run=dry_run, confirm=confirm, scope=scope)


def _autoremove(base, *, dry_run=False, confirm=None, scope=None):
    scope = scope or selected(base)
    disabled = [
        row
        for row in installed(base, scope)
        if not row.get("enabled") and not row.get("external")
    ]
    # A disabled version can still carry an enabled app that was built with it.
    usage = app_dependencies.usage(scope)
    rows = [row for row in disabled if row["artifact_id"] not in usage.apps]
    kept_apps = [
        record
        for row in disabled
        for record in app_dependencies.blocking(
            usage.apps.get(row["artifact_id"], []),
            required={key: row[key] for key in ("name", "version", "artifact_id")},
        )
    ]
    if not rows:
        return {
            "status": "passed",
            "action": "removed",
            "apps": [],
            "kept": kept_apps,
            "dry_run": dry_run,
            "activation": str(scope.root / "activate.sh"),
        }
    pending = []
    _dependent_apps(base, scope, rows, "remove")
    _removal_paths(base, scope, rows)
    if not dry_run:
        if confirm is None:
            raise ForgeError(
                "App autoremove requires confirmation.",
                hint="jforge build autoremove --yes",
            )
        confirm({"install": [], "rebuild": [], "remove": rows})
        ids = {row["artifact_id"] for row in rows}
        kept = [
            row
            for row in profiles.record(scope)["apps"]
            if row["artifact_id"] not in ids
        ]
        pending = _delete(base, scope, rows, kept)
    return {
        "status": "planned" if dry_run else "passed",
        "action": "removed",
        "apps": rows,
        "kept": kept_apps,
        "dry_run": dry_run,
        "cleanup_pending": pending,
        "activation": str(scope.root / "activate.sh"),
    }


def _bundle(source, base):
    loaded = builds.load(source, home=base)
    copies = {"build.yaml": source.read_bytes()}
    for row in loaded["card_sources"]:
        if {"path", "content", "sha256"}.issubset(row):
            copies[row["path"]] = row["content"].encode()
    return copies


def _bundle_changed(workspace, copies):
    return any(
        not (workspace / name).is_file() or (workspace / name).read_bytes() != content
        for name, content in copies.items()
    )


def _check_editable(workspace, metadata, copies):
    tracked = {"build.yaml": metadata["sha256"], **metadata.get("resource_hashes", {})}
    for name, expected in tracked.items():
        file = _inside(ForgeHome(workspace), workspace / name)
        if (
            not file.is_file()
            or hashlib.sha256(file.read_bytes()).hexdigest() != expected
        ):
            raise ForgeError(
                f"Workspace has local edits: {file}",
                hint="Use build install DIR for your edits, or fetch the updated recipe into another directory.",
            )
    for name, content in copies.items():
        file = _inside(ForgeHome(workspace), workspace / name)
        if name not in tracked and file.exists() and file.read_bytes() != content:
            raise ForgeError(f"New recipe resource would overwrite a user file: {file}")


def _newer(base, scope, active, reference):
    """Find the recipe that replaces one enabled app, and the workspace that will hold it."""
    name, version = split(reference)
    if version:
        raise ForgeError(
            "Use app names with upgrade; select a version with build install APP@VERSION."
        )
    current = next((row for row in active if row["name"] == name), None)
    if not current:
        raise ForgeError(f"No enabled installed app matches {reference}.")
    if current.get("external"):
        # An external editable recipe is authoritative; never replace it.
        workspace = Path(current["workspace"])
        source = workspace / "build.yaml"
    else:
        source = _source(base, scope, reference, fresh=True)
        version = builds._declared_version(builds.load(source, home=base)["config"])
        workspace = scope.root / "src" / semantic_name(name, version)
    copies = _bundle(source, base)
    changed = (
        workspace.is_dir()
        and source != workspace / "build.yaml"
        and _bundle_changed(workspace, copies)
    )
    if changed:
        _check_editable(workspace, read_json(workspace / "metadata.json"), copies)
    return source, workspace, copies, changed


def upgrade(base, references=(), *, dry_run=False, confirm=None, progress=None, verbose=False, as_json=False):
    """Upgrade from the refreshed catalog, preserving edited workspace inputs."""
    from .apt_profiles import using_profile

    scope = selected(base, write=not dry_run, progress=progress, confirm=confirm)
    with using_profile(base, scope), (nullcontext() if dry_run else locked(scope)), ExitStack() as stack:
        active = [row for row in registered(scope) if row.get("enabled")]
        if not dry_run:
            for row in active:
                if row.get("workspace"):
                    _recover(base, Path(row["workspace"]), progress)
        problems, found = [], []
        for reference in list(references) or [row["name"] for row in active]:
            try:
                found.append(_newer(base, scope, active, reference))
            except ForgeError as exc:
                problems.append(build_checks.failure((split(reference)[0],), exc))
        surveyed = _survey(
            base,
            scope,
            [
                (source, {"workspace": workspace if workspace.is_dir() else None})
                for source, workspace, _, _ in found
            ],
            problems,
        )
        plans = []
        batch = _native_plan(scope, surveyed)
        if dry_run:
            plans = [_solved(scope, rows, batch) for rows in surveyed if rows[-1]["action"] != "reuse"]
        else:
            stack.enter_context(batch.executing())
            _preflight(base, scope, [row for rows in surveyed for row in rows])
        results = []
        for source, workspace, copies, changed in () if dry_run else found:
            original = {}
            try:
                if changed:
                    metadata = read_json(workspace / "metadata.json")
                    copies = {
                        workspace / name: content for name, content in copies.items()
                    }
                    original = {
                        file: file.read_bytes() if file.is_file() else None
                        for file in [*copies, workspace / "metadata.json"]
                    }
                    for file, content in copies.items():
                        if not file.resolve().is_relative_to(workspace.resolve()):
                            raise ForgeError("Recipe update escapes its workspace.")
                        file.parent.mkdir(parents=True, exist_ok=True)
                        file.write_bytes(content)
                    metadata["sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
                    metadata["resource_hashes"] = {
                        str(file.relative_to(workspace)): hashlib.sha256(
                            content
                        ).hexdigest()
                        for file, content in copies.items()
                        if file.name != "build.yaml"
                    }
                    write_json(workspace / "metadata.json", metadata)
                elif not workspace.is_dir():
                    workspace = fetch(base, str(source), scope=scope, fresh=True)
                _survey(base, scope, [(workspace / "build.yaml", {})])
                result = _install(
                    base,
                    str(workspace),
                    scope=scope,
                    progress=progress,
                    confirm=confirm,
                    verbose=verbose,
                    as_json=as_json,
                )
                if result["status"] != "passed":
                    for file, content in original.items():
                        if content is None:
                            file.unlink(missing_ok=True)
                        else:
                            file.write_bytes(content)
                    return result
                if result["action"] != "reused":
                    results.append(result)
            except BaseException:
                for file, content in original.items():
                    if content is None:
                        file.unlink(missing_ok=True)
                    else:
                        file.write_bytes(content)
                raise
        return {
            "status": "planned" if dry_run else "passed",
            "dry_run": dry_run,
            "apps": [app for result in results for app in result["apps"]]
            if not dry_run
            else [app for plan in plans for app in plan["apps"]],
            "runs": [run for result in results for run in result["runs"]],
            "cleanup_pending": [
                row for result in results for row in result.get("cleanup_pending", [])
            ],
            "plans": plans,
            "activation": str(scope.root / "activate.sh"),
        }
