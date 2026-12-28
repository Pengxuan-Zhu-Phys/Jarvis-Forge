"""Versioned project builds, CMake instances and verified cross-build outputs."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sys

import yaml
from jsonschema import Draft202012Validator
from packaging.specifiers import SpecifierSet, InvalidSpecifier
from packaging.version import Version

from . import app_dependencies, build_checks, build_environment, cmake, env_requests, install_log
from .cmake_progress import build_bar
from .app_dependencies import Unusable
from .downloads import unpack
from .environment_registry import show as registered_environment
from .package_operations import run_command, verified_archive
from .build_names import app_name
from .paths import object_path, record_path, named_path, semantic_name
from .storage import ForgeError, ForgeHome, digest, file_record, fingerprint, identifier, new_id, now, read_json, write_request, write_json, write_text
from .recipe_values import UniqueLoader, expand


def load(path, *, home=None, library_files=None):
    path = Path(path).expanduser().resolve()
    try:
        text = path.read_text()
        config = yaml.load(text, Loader=UniqueLoader)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ForgeError(f"Cannot read build {path}: {exc}") from exc
    raw_config = config
    card_sources = []
    if isinstance(config, dict) and ("Workflow" in config or ("name" in config and "schema_version" not in config)):
        from .build_cards import normalize
        config, card_sources = normalize(config, path, home, library_files)
    schema = json.loads(files("jarvis_forge").joinpath("schemas/build.schema.json").read_text())
    errors = list(Draft202012Validator(schema).iter_errors(config))
    if errors:
        error = errors[0]
        raise ForgeError(f"Invalid build at {'.'.join(map(str, error.absolute_path))}: {error.message}")
    if config.get("profiles") and config.get("platforms"):
        from .unified_profiles import presets
        known = presets()
        if any(known[name]["platform"] not in config["platforms"] for name in config["profiles"]):
            raise ForgeError(f"Build {config['id']} lists profiles outside its supported platforms.")
    for name in [*config.get("sources", {}), *config.get("requires", {}), *config.get("outputs", {})]:
        identifier(name)
    from .build_sources import archive_paths
    for source in config.get("sources", {}).values():
        archive_paths(source)
    environment = config.get("environment", {})
    if environment.get("name") and environment.get("shell"):
        raise ForgeError("Build environment selects name or shell, not both.")
    for key in environment.get("variables", {}):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ForgeError(f"Invalid environment variable: {key}")
    steps = config["steps"]
    if any(s["uses"] == "check" for s in steps):
        from . import standard_checks
        for step in steps:
            if step["uses"] == "check":
                standard_checks.validate(step["with"]["spec"])
        card_sources.append({"card": "jforge:standard_checks", "sha256": digest(Path(standard_checks.__file__))})
    ids = [s["id"] for s in steps]
    if len(set(ids)) != len(ids):
        raise ForgeError("Build step IDs must be unique.")
    pending, ordered, done = list(steps), [], set()
    while pending:
        ready = [s for s in pending if set(s.get("needs", [])) <= done]
        if not ready:
            raise ForgeError("Build has a dependency cycle or unknown prerequisite.")
        for step in ready:
            options = step["with"]
            dependencies = options.get("dependencies", [])
            for dep in dependencies:
                if dep.startswith("requires."):
                    if dep[9:] not in config.get("requires", {}):
                        raise ForgeError(f"Unknown build requirement: {dep}")
                elif dep not in step.get("needs", []):
                    raise ForgeError(f"Step {step['id']} must declare needs: [{dep}] before consuming it.")
            for values in options.get("paths", {}).values():
                if any("\x00" in v for v in values):
                    raise ForgeError("Environment paths cannot contain NUL.")
            ordered.append(step)
            pending.remove(step)
            done.add(step["id"])
    for output in config.get("outputs", {}).values():
        if output["step"] not in ids or any(s not in ids for s in output["publish_after"]):
            raise ForgeError("Build output references an unknown step.")
        producer = next(s for s in steps if s["id"] == output["step"])
        if producer["uses"] != "cmake.project" or "export" not in producer["with"]:
            raise ForgeError("An installation output requires a cmake.project export.")
        phases = producer["with"].get("phases", ["configure", "build", "install"])
        if producer["with"].get("in_place"):
            if "install" in phases:
                raise ForgeError("An in-place build does not run the install phase.")
        elif "install" not in phases:
            raise ForgeError("An installation output requires the install phase.")
    for requirement in config.get("requires", {}).values():
        try:
            SpecifierSet(requirement.get("version", ""))
        except InvalidSpecifier as exc:
            raise ForgeError(f"Invalid artifact version constraint: {exc}") from exc
    for resource in config.get('resources',[]):
        relative=Path(resource['path']);source=path.parent/relative
        if relative.is_absolute() or '..' in relative.parts or not source.resolve().is_relative_to(path.parent) or relative.suffix!='.py':
            raise ForgeError(f'Invalid build resource path: {relative}')
        if not source.is_file() or digest(source)!=resource['sha256']:raise ForgeError(f'Build resource changed: {source}')
        card_sources.append({'path':str(relative),'sha256':resource['sha256'],'content':source.read_bytes().decode('utf-8')})
    from .build_workspace import locate
    if workspace:=locate(path):
        workspace_data=read_json(workspace/'metadata.json')
        original=Path(workspace_data.get('source_root',workspace))
        for spec in config.get('sources',{}).values():
            if 'path' in spec and not Path(spec['path']).is_absolute() and not (workspace/spec['path']).exists():
                spec['path']=str((original/spec['path']).resolve())
        script=config.get('environment',{}).get('shell')
        if script and not (workspace/script).exists():
            config['environment']['shell']=str((original/script).resolve())
    raw_sha = digest(path)
    recipe_sha = fingerprint({"raw": raw_sha, "config": config, "cards": card_sources}) if card_sources else raw_sha
    from .build_workspace import locate
    workspace = locate(path)
    return {"path": str(path), "text": text, "sha256": recipe_sha, "raw_sha256": raw_sha,
            "raw_config": raw_config, "card_sources": card_sources, "config": config, "ordered": ordered,
            "workspace": str(workspace) if workspace else None}


def _planned_recipe(home, node, alias, request):
    """The recipe of the app that an environment plan fixed for one requirement."""
    from .build_apps import required

    name = required(home, node, alias)[1]
    if key := request.artifact(name):
        workspace = read_json(app_dependencies.receipt_path(home, key)).get("workspace")
        return Path(workspace) / "build.yaml" if workspace and (Path(workspace) / "build.yaml").is_file() else None
    return Path(request.sources[name])


def graph(home, reference, *, parameters=None):
    from .build_catalog import resolve
    nodes, visiting = {}, {}
    request = env_requests.current()

    def visit(path, dependency=None):
        item, saved = load(path, home=home), {}
        if request and dependency is not None:
            if item.get("workspace"):
                saved = read_json(Path(item["workspace"]) / "metadata.json").get("parameters") or {}
        elif dependency is not None:
            from .apt_profiles import active_home
            from .unified_profiles import record
            data=record(active_home(home))
            if data:
                candidates=[row for row in data.get('apps',[]) if row.get('enabled') and app_name(row['name'])==app_name(item['config']['id'])]
                if dependency.get('artifact'):candidates=[row for row in data.get('apps',[]) if row['artifact_id']==dependency['artifact']]
                for row in candidates:
                    if row.get('workspace') and Version(row['version']) in SpecifierSet(dependency.get('version','')) and (Path(row['workspace'])/'build.yaml').is_file():
                        item=load(Path(row['workspace'])/'build.yaml',home=home)
                        saved=read_json(Path(row['workspace'])/'metadata.json').get('parameters') or {}
                        break
        key = item["sha256"]
        if key in visiting:
            names = [*visiting.values(), app_name(item["config"]["id"])]
            raise ForgeError("Cross-build dependency cycle: " + " -> ".join(names))
        if key in nodes:
            return key
        visiting[key] = app_name(item["config"]["id"])
        links = {}
        for name, req in item["config"].get("requires", {}).items():
            chosen = _planned_recipe(home, item, name, request) if request else None
            links[name] = visit(chosen or resolve(home, req.get("build", req.get("workflow")), Path(item["path"]).parent),req)
        del visiting[key]
        selected = {**item["config"].get("parameters", {})}
        # An installed app keeps the parameters that it was built with.
        for name, value in {**saved, **(parameters or {})}.items():
            if name in selected:
                selected[name] = value
        nodes[key] = {**item, "requirements": links, "parameters": selected}
        return key

    root = visit(resolve(home, reference))
    unknown = set(parameters or {}) - set(nodes[root]["parameters"])
    if unknown:
        raise ForgeError("Unknown build parameters: " + ", ".join(sorted(unknown)))
    return {"root": root, "nodes": nodes}


def host_requirements(config):
    workflow = config.get("Workflow")
    result = {}
    for key in ("platforms", "profiles"):
        value = config.get(key) or (workflow.get(key) if isinstance(workflow, dict) else None)
        if value:
            result[key] = value
    steps = config.get("steps")
    if config.get("dependencies") or (isinstance(steps, list) and any(
            isinstance(step, dict) and step.get("uses") == "apt.install" for step in steps)):
        result["apt_backend"] = "spack"
    return result


def plan(home, reference, *, parameters=None, environment_name=None, source=None):
    value = graph(home, reference, parameters=parameters)
    _apply_source_override(value, source)
    commands = []
    for key, node in value["nodes"].items():
        for step in node["ordered"]:
            if step["uses"] == "cmake.project":
                options = step["with"]
                build_dir = "<preset-binary-dir>" if options.get("binary_dir") == "preset" else "<instance>/build/" + step["id"]
                prefix = "<source>" if options.get("in_place") else "<install-prefix>"
                commands.append({"build": node["config"]["id"], "step": step["id"],
                    "phases": options.get("phases", ["configure", "build", "install"]),
                    "argv": cmake.commands(options, options["source"], build_dir, prefix)})
    return {"build_id": value["nodes"][value["root"]]["config"]["id"],
            "workspace": value["nodes"][value["root"]].get("workspace"),
            "cmake_commands": commands,
            "environment_name": environment_name,
            "root": value["root"], "nodes": [{"recipe": k, "build": v["config"]["id"],
            "parameters": v["parameters"], "requires": v["requirements"], "steps": v["ordered"],
            **({"outputs_off": names} if (names := v["config"].get("environment", {}).get("outputs_off")) else {}),
            "sources": v["config"].get("sources", {}), "host_requirements": host_requirements(v["config"])}
            for k, v in value["nodes"].items()],
            "note": "Read-only graph; packages and compiler compatibility are resolved during execution."}


def interpolate(value, bindings):
    if isinstance(value, str):
        return expand(value, bindings)
    if isinstance(value, list):
        return [interpolate(v, bindings) for v in value]
    if isinstance(value, dict):
        return {k: interpolate(v, bindings) for k, v in value.items()}
    return value


@contextmanager
def file_lock(path, *, blocking=False, message=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise ForgeError(message or f"Build instance is busy: {path}", code=1) from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def source_cmake_lock(home, source):
    return record_path(home.root/'locks/sources','cmake',{'source':str(source)},create=True)/'operation.lock'


def _apply_source_override(selected_graph, source):
    """Point the root card's single local checkout at another directory."""
    if source is None:
        return
    node = selected_graph["nodes"][selected_graph["root"]]
    sources = node["config"].get("sources", {})
    local = [name for name, item in sources.items() if isinstance(item, dict) and "path" in item]
    if len(local) != 1:
        raise ForgeError("--source overrides a card with exactly one local source directory.")
    path = Path(source).expanduser().resolve()
    if not path.is_dir():
        raise ForgeError(f"Local source directory missing: {path}")
    sources[local[0]] = {"path": str(path)}


def _declared_version(config):
    versions={str(step.get('with',{}).get('export',{}).get('version')) for step in config.get('steps',[])
              if step.get('with',{}).get('export',{}).get('version')}
    return versions.pop() if len(versions)==1 else str(config.get('version','dev'))


def _instance_directory(base, config, instance, *, replaces=None):
    """Return the directory of one build; a workspace holds one build at a time.

    `replaces` names the unpublished build of the same run that this one continues.
    """
    from .build_names import app_name
    base=Path(base)
    if (base/'metadata.json').is_file() and read_json(base/'metadata.json').get('kind')=='workspace':
        data=read_json(base/'metadata.json')
        if data.get('instance') not in (None,instance,replaces):
            raise ForgeError('This workspace holds another build.',
                             hint=f'jforge build install {base} --rebuild')
        data['instance']=instance;write_json(base/'metadata.json',data)
        return base
    work=object_path(base,app_name(config['id']),{'instance':instance,'build':config['id']},
                     version=_declared_version(config),create=True)
    write_json(work/'.jforge-instance.json',{'schema_version':1,'instance':instance,'build':config['id']})
    return work


def artifact_key(home, build, instance, output, *, create=False):
    from .build_names import app_name
    path=record_path(home.root/'builds/artifacts','publish-'+app_name(build),
                     {'build':build,'instance':instance,'output':output},create=create)
    return path.name if path else None


def _artifact_exists(home, config, instance, name):
    key = artifact_key(home, config["id"], instance, name)
    return key is not None and (home.root / "builds/artifacts" / key / "manifest.json").is_file()


@contextmanager
def process_environment(values):
    previous = os.environ.copy()
    os.environ.clear()
    os.environ.update(values)
    if "JFORGE_CONTROLLER_LAUNCHER" in previous:
        os.environ["JFORGE_CONTROLLER_LAUNCHER"] = previous["JFORGE_CONTROLLER_LAUNCHER"]
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(previous)


# The tracked keys are part of the persisted shell entry format.
PROFILE_ENV_KEYS = {"PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "CC", "CXX", "FC",
                  "CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "LIBRARY_PATH", "LD_LIBRARY_PATH",
                  "CMAKE_PREFIX_PATH", "CMAKE_INCLUDE_PATH", "CMAKE_LIBRARY_PATH", "PKG_CONFIG_PATH",
                  "PYTHONHOME", "PYTHONPATH", "PYENV_ROOT", "PYENV_VERSION", "VIRTUAL_ENV", "LOADEDMODULES",
                  "MODULEPATH", "JFORGE_ACTIVE_OUTPUTS", "XDG_CACHE_HOME", "MPLCONFIGDIR"}
BUILD_ENV_KEYS = PROFILE_ENV_KEYS | {"PYTHONUSERBASE", "PYTHONNOUSERSITE"}


def safe_environment(values, extra=()):
    # Store explicit build context, not SSH agent sockets, tokens or passwords.
    keys = BUILD_ENV_KEYS.union(extra)
    return {k: v for k, v in values.items() if k in keys}


def source_identity(source, parent):
    if "path" not in source:
        return source
    path = (parent / Path(source["path"]).expanduser()).resolve()
    if not path.is_dir():
        raise ForgeError(f"Local source directory missing: {path}")
    # A git checkout's build writes ignored files into the tree. Hashing every
    # file would change the identity after each build and force a rebuild.
    from .testing_run import Source
    git_id = Source(path).identity()
    if git_id is not None:
        recorded = {key: git_id[key] for key in ("commit", "tree", "dirty", "dirty_digest")}
        return {"path": str(path), "git": recorded, "sha256": git_id["source_key"]}
    rows = []
    excluded = {".git", "build", "__pycache__", ".venv"}

    def visit(directory, ancestors):
        resolved = directory.resolve()
        if resolved in ancestors:
            raise ForgeError(f"Cyclic local source directory link: {directory}")
        subdirectories = []
        for file in sorted(directory.iterdir()):
            relative = str(file.relative_to(path))
            if file.is_dir():
                if file.name in excluded:
                    continue
                subdirectories.append(file)
                if file.is_symlink():
                    rows.append((relative, os.readlink(file), "directory"))
            elif file.is_symlink():
                rows.append((relative, os.readlink(file), digest(file) if file.is_file() else None))
            elif file.is_file():
                rows.append((relative, digest(file)))
            else:
                raise ForgeError(f"Unsupported local source file: {file}")
        for child in subdirectories:
            visit(child, ancestors | {resolved})

    visit(path, set())
    return {"path": str(path), "sha256": fingerprint(rows)}


def artifact(home, artifact_id, *, _path=(), _verified=None):
    """Return a published receipt whose files and dependencies still hold.

    Everything else raises Unusable with the state and the first broken dependency.
    """
    identifier(artifact_id)
    verified = {} if _verified is None else _verified
    if artifact_id in _path:
        raise Unusable("The dependency records form a cycle: " + " -> ".join([*_path, artifact_id]), state="broken")
    if artifact_id in verified:
        return verified[artifact_id]
    path = app_dependencies.receipt_path(home, artifact_id)
    if not path.is_file():
        raise Unusable(f"The build receipt is missing: {path}", state="broken")
    value = read_json(path)
    if value.get("status") != "ready":
        raise Unusable(f"Artifact is not ready: {artifact_id}", state="broken")
    try:
        cmake.verify_manifest(Path(value["prefix"]), value["files"])
    except ForgeError as exc:
        raise Unusable(str(exc), state="broken") from exc
    for file, expected in value.get("evidence", {}).items():
        if not Path(file).is_file() or digest(Path(file)) != expected:
            raise Unusable(f"An activation file of {value['build_id']} is missing or modified: {file}", state="broken")
    app_dependencies.check(home, value, lambda key: artifact(
        home, key, _path=(*_path, artifact_id), _verified=verified))
    verified[artifact_id] = value
    return value


def compatible(value, request, context):
    return (value["output"] == request["output"] and app_name(value["build_id"]) == app_name(request["build_id"])
            and (not request.get("artifact") or value["artifact_id"] == request["artifact"])
            and value.get("contract") == request.get("contract", "cmake-prefix/v1")
            and Version(value["version"]) in SpecifierSet(request.get("version", ""))
            and set(request.get("features", [])) <= set(value.get("features", []))
            and interface(value["context"]) == interface(context))


def enabled_artifacts(home):
    from .apt_profiles import active_home
    from .unified_profiles import record
    return {row["artifact_id"] for row in (record(active_home(home)) or {}).get("apps", []) if row.get("enabled")}


def find_artifact(home, request, context):
    paths = list((home.root / "builds/artifacts").glob("*/manifest.json"))
    if request.get("artifact"):
        result = artifact(home, request["artifact"])
        if not compatible(result, request, context):
            raise ForgeError("Explicit artifact does not satisfy build requirements.")
        return result
    enabled = enabled_artifacts(home)
    matches = []
    for path in paths:
        value = read_json(path)
        if value.get("artifact_id") not in enabled:
            continue
        if compatible(value, request, context):
            try:
                matches.append(artifact(home, value["artifact_id"]))
            except ForgeError:
                continue
    if len(matches) > 1:
        raise ForgeError("Multiple compatible artifacts; bind requires.NAME.artifact explicitly: " +
                         ", ".join(v["artifact_id"] for v in matches))
    return matches[0] if matches else None


def request_identity(node, sources, context, origin, *, requires=None, workspace=None, rebuild=None):
    """Identify what was asked for, before any package is resolved.

    Installed packages and the caller's shell do not take part: the first are
    recorded by the steps that select them, the second is not an input.
    """
    identity = {"recipe": node["sha256"], "parameters": node["parameters"], "sources": sources, "context": context,
                "environment_origin": origin, "requires": requires or {}}
    if workspace:
        identity["workspace"] = str(workspace)
    if rebuild:
        identity["rebuild"] = rebuild
    return fingerprint(identity)


def request_inputs(home, node, python, *, sources=None):
    """What one install request asks for, in parts that can be compared one by one.

    Packages, compilers and upstream apps are not part of it: the dependency
    record of the installed app names the ones it was built with.
    """
    config, parent = node["config"], Path(node["path"]).parent
    environment = config.get("environment", {})
    origin = {key: environment[key] for key in ("name", "revision", "shell") if key in environment}
    if environment.get("shell"):
        script = (parent / environment["shell"]).resolve()
        if not script.is_file():
            raise ForgeError(f"Environment script not found: {script}")
        origin["sha256"] = digest(script)
    elif environment.get("name"):
        origin["files"] = registered_environment(home, environment["name"])["files"]
    return {
        # Text for people and the list of supported hosts do not change the result.
        "recipe": fingerprint({key: value for key, value in config.items()
                               if key not in {"description", "platforms", "profiles", "sources", "parameters"}}),
        "scripts": {item["path"]: item["sha256"] for item in node.get("card_sources", []) if "path" in item},
        "parameters": node["parameters"],
        "sources": sources if sources is not None else {
            name: source_identity(value, parent) for name, value in config.get("sources", {}).items()},
        "environment": origin,
        "python": {key: python.get(key) for key in app_dependencies.PYTHON},
    }


def record_failure(home, run_id, error):
    """The build passed, but its result could not be committed; the run did not succeed."""
    path = home.root / "runs" / run_id / "result.json"
    write_json(path, {**read_json(path), "status": "failed", "error": str(error), "finished_at": now(),
                      "failed_step": {"id": "publish", "title": "Publish the app"}})


def _source_archive(home, source, log, name, *, show_progress):
    if not show_progress or os.environ.get("NO_COLOR"):
        return verified_archive(home, source, log)

    from rich.progress import BarColumn, DownloadColumn, Progress, SpinnerColumn, TaskProgressColumn, TextColumn
    from .cli import _console

    console = _console(stderr=True)
    if not console.is_terminal or console.is_dumb_terminal:
        return verified_archive(home, source, log)
    with Progress(
        SpinnerColumn(), TextColumn("{task.description}", markup=False),
        BarColumn(bar_width=None), TaskProgressColumn(text_format_no_percentage=""),
        DownloadColumn(binary_units=True), console=console, transient=True,
        redirect_stdout=False, redirect_stderr=False,
    ) as display:
        task = None

        def update(completed, total):
            nonlocal task
            if task is None:
                task = display.add_task(f"Downloading {name}", completed=completed, total=total)
            else:
                display.update(task, completed=completed, total=total, refresh=True)

        return verified_archive(home, source, log, progress=update)


class _AptInstallProgress:
    """Drive one build package step with the apt install display."""

    def __init__(self, record, display, logs):
        self.record = record
        self.display = display
        self.verbose = display.verbose
        self.combined_logs = logs

    def __call__(self, message):
        self.record(message, component="APT", echo=False)
        self.display(message)

    def activity(self, description, *, download=False):
        self.record(description, component="APT", echo=False)
        return self.display.activity(description, download=download)

    def installation_plan(self, packages, overwrite=()):
        self.display.installation_plan(packages, overwrite)

    def output(self, stream, data):
        self.display.output(stream, data)

    def output_finished(self):
        self.display.output_finished()

    def command_failure(self, number, code, stderr):
        return self.display.command_failure(number, code, stderr)


def _step_title(step):
    name, _, action = step["id"].partition(".")
    if action.startswith("command-"):
        if name == "preflight":
            return "Preflight checks" if step["uses"] == "check" else "Preflight command"
        if name in {"checks", "acceptance"} or f"{name}.install" in step.get("needs", ()):
            return "Acceptance checks" if step["uses"] == "check" else "Acceptance command"
    if step["uses"] == "apt.install":
        return "Install dependencies" if name == "packages" else f"Install {name} dependencies"
    if step["uses"] == "cmake.project":
        return "Build " + step["id"].removesuffix(".install")
    if step["uses"] == "check":
        return f"Check {name}"
    return "Run " + step["id"]


def _require_spack_profile(selected):
    from .apt_profiles import backend_name

    if backend_name(selected) != "spack":
        raise ForgeError(f"This build requires a Spack apt profile. Current profile {selected.root.name} uses Homebrew.",
                         hint="jforge profile show")


def check_graph(home, selected_graph, scope=None):
    """Stop before a run when the profile, the host or the recipes cannot fit together."""
    from .apt_profiles import active_home, backend_name
    from .unified_profiles import record, verify

    scope = scope or active_home(home)
    managed = record(scope)
    if not managed:
        raise ForgeError("Builds require a project profile.", hint="jforge profile create ubuntu24")
    verify(scope, managed)
    build_checks.graph(home, selected_graph, managed, backend_name(scope))
    return scope, managed


CONFIGURE = ".jforge-configure.json"


def _configure_request(argv, script, source, environment, bound):
    """Describe one configure run so that a later one can reuse, repeat or discard it."""
    effective = cmake.capture(script, environment=environment, cwd=source)
    for key in ("_", "SHLVL", "PWD", "OLDPWD"):
        effective.pop(key, None)
    return {"schema_version": 3, "dependencies": bound,
            "fingerprint": fingerprint({"configure": argv, "environment": effective, "dependencies": bound}),
            "options": sorted(re.split("[:=]", value)[0] for value in argv if value.startswith("-D")),
            "generator": argv[argv.index("-G") + 1] if "-G" in argv else None}


def _configure_action(build, requested, *, shared):
    """Decide between reusing, repeating and starting a configuration from nothing.

    Objects compiled against a replaced dependency can look current to the build
    tool, because the paths stay the same and old timestamps are preserved.
    """
    marker, cache = build / CONFIGURE, build / "CMakeCache.txt"
    if not marker.is_file():
        return "configure"
    saved = read_json(marker)
    if saved.get("fingerprint") == requested["fingerprint"]:
        # Other presets can reconfigure a shared directory; a private one only follows its own build.
        if saved.get("complete") and cache.is_file() and (not shared or saved.get("cache_sha256") == digest(cache)):
            return "reuse"
        return "configure"
    # An option that is no longer passed would survive in the cache.
    if shared or (saved.get("dependencies") == requested["dependencies"] and saved.get("generator") == requested["generator"]
                  and set(saved.get("options", [])) <= set(requested["options"])):
        return "configure"
    return "clean"


def own_paths(scope, node, workspace=None):
    """List the directories that belong to one build, whatever is installed in them now."""
    config, parent = node["config"], Path(node["path"]).parent
    name = semantic_name(app_name(config["id"]), _declared_version(config))
    own = [workspace] if workspace else []
    own += [scope.root / area / name for area in ("src", "build", "apps")]
    for item in config.get("sources", {}).values():
        if "path" in item:
            own.append((parent / Path(item["path"]).expanduser()).resolve())
        elif item.get("shared"):
            from .build_sources import location
            own.append(location(scope, item))
    return own


def interface(context):
    """Return the parts of a build context that decide whether two binaries fit together."""
    return {**{key: context.get(key) for key in ("platform", "machine", "cxx_standard", "profile_instance")},
            "tools": {key: context.get("tools", {}).get(key) for key in ("CC", "CXX", "FC", "python")}}


def _clean_attempt(home, build, prefix, owner=None):
    """Drop the private output of an unfinished build; a published prefix is never touched.

    In a workspace only a prefix that the workspace created is removed.
    """
    from .build_workspace import claim_directory, owns

    shutil.rmtree(build)
    published = prefix and any(read_json(path).get("prefix") == str(prefix)
                               for path in (home.root / "builds/artifacts").glob("*/manifest.json"))
    if prefix and prefix.exists() and not published and (owner is None or owns(owner, prefix)):
        shutil.rmtree(prefix)
    build.mkdir(parents=True)
    if owner and prefix and not published:
        claim_directory(home, owner, prefix, prefix=True)


def execute(home, reference=None, *, parameters=None, environment_name=None, jobs=None, resume=None, source=None, progress=None, verbose=False, as_json=False, confirm=None):
    """Run one build graph, or continue a saved run at the first step that no longer holds."""
    from .parallelism import policy

    parallel = policy()
    jobs = parallel["build_jobs"] if jobs is None else min(jobs, parallel["build_jobs"])
    parallel.update(build_jobs=jobs, cmake_jobs=min(jobs, 16), homebrew_make_jobs=min(jobs, 16))

    if jobs < 1:
        raise ForgeError("Jobs must be positive.")
    run_id = identifier(resume) if resume else None
    if resume:
        from .package_operations import _inside

        home.require_initialized()
        directory = home.root / "runs" / run_id
        request = read_json(directory / "request.json")
        if request.get("kind") != "build":
            raise ForgeError("This run is not a project build.")
        if source is not None:
            raise ForgeError("Resume uses the saved source checkout.")
        if not request.get("profile_path"):
            raise ForgeError("The profile of the saved run is not available.")
        selected_graph = read_json(directory / "graph.json")
        environment_name = request.get("environment_name")
        scope, managed = check_graph(home, selected_graph, ForgeHome(_inside(home, Path(request["profile_path"]))))
        if managed["id"] != request["profile_instance"]:
            raise ForgeError("The profile of the saved run is not available.")
        request["toolchain"] = managed["toolchain"]
    else:
        selected_graph = graph(home, reference, parameters=parameters)
        _apply_source_override(selected_graph, source)
        scope, managed = check_graph(home, selected_graph)
        home.require_initialized()
        root = selected_graph["nodes"][selected_graph["root"]]
        run_id = new_id("build", root=home.root / "runs")
        directory = home.root / "runs" / run_id
        request = {"kind": "build", "run_id": run_id, "suite_id": root["config"]["id"], "started_at": now(),
                   "environment_name": environment_name, "workspace": root.get("workspace"),
                   "apt_profile": {"backend": managed["backend"], "path": str(scope.root)},
                   "profile_instance": managed["id"], "profile_path": str(scope.root), "toolchain": managed["toolchain"],
                   "inputs": request_inputs(home, root, managed["python"])}
    toolchain = managed["toolchain"]
    directory.mkdir(parents=True, exist_ok=True)
    with file_lock(directory / "run.lock"):
        state_path = directory / "graph.lock.json"
        state = read_json(state_path) if resume and state_path.exists() else {"schema_version": 1, "nodes": {}}
        if not resume:
            write_request(directory, request)
            write_json(directory / "graph.json", selected_graph)
        attempts = directory / "attempts" / new_id("attempt", root=directory / "attempts")
        attempts.mkdir(parents=True)
        result = {**request, "path": str(directory), "attempt": str(attempts), "status": "running", "nodes": {},
                  "parallelism": parallel}
        result.pop("inputs", None)
        write_json(directory / "result.json", result)
        if request.get("workspace"):
            # A killed process leaves this link; the next command finds the unfinished run through it.
            from .build_workspace import link_run
            link_run(Path(request["workspace"]), directory)
        from .build_logging import ProcessLog
        process_log = ProcessLog(attempts / "build.log", "Jarvis-Forge.Build", progress if verbose else None)
        install_log.note(f"Build log: {attempts / 'build.log'}")
        active_step = None
        built_nodes = {}
        bindings_by_parent = state.setdefault("dependency_bindings", {})

        def event(message, component="Build", *, echo=True, display=None):
            if (component != "APT" or echo) and not message.startswith("Command: "):
                install_log.note(display or message)
            with (attempts / "events.jsonl").open("a") as out:
                out.write(json.dumps({"at": now(), "message": message}) + "\n")
            if echo:
                process_log(message, module="Jarvis-Forge." + component)
                if progress and not verbose:
                    progress(display if display is not None else message)
            else:
                process_log.write(message, module="Jarvis-Forge." + component)

        def run_node(key, policy="reuse-or-build", requirement=None, locked_artifact=None):
            nonlocal active_step
            node = selected_graph["nodes"][key]
            config = node["config"]
            old = state["nodes"].get(key, {})
            node_dir = record_path(attempts, config["id"], {"node": key}, create=True)
            node_dir.mkdir(exist_ok=True)
            (node_dir / "build.yaml").write_text(node["text"])
            environment, environment_origin, explicit = build_environment.assemble(
                home, node, scope, managed, name=environment_name)
            observed = cmake.tools(environment)
            context = {"tools": observed, "platform": sys.platform, "machine": os.uname().machine,
                       "cxx_standard": str(node["parameters"].get("cxx_standard", "unspecified")),
                       "profile_instance": managed["id"]}
            if requirement:
                # A consumer's selected C++ standard is an explicit ABI requirement.
                if interface(context) != interface(requirement["context"]):
                    raise ForgeError(f"Incompatible compiler/Python/C++ standard for dependency {config['id']}.")
                req = {**requirement, "build_id": config["id"]}
                if requester := env_requests.current():
                    req["artifact"] = req.get("artifact") or requester.artifact(app_name(config["id"]))
                existing = None
                if locked_artifact and not req.get("artifact") and (policy == "rebuild" or locked_artifact in enabled_artifacts(home)):
                    try:
                        existing = artifact(home, locked_artifact)
                    except Unusable as exc:
                        event(f"{exc} Select {config['id']} again.")
                    else:
                        if not compatible(existing, req, context):
                            existing = None
                if existing:
                    pass
                elif req.get("artifact"):
                    existing = find_artifact(home, req, context)
                elif key in built_nodes:
                    return built_nodes[key]
                elif policy != "rebuild":
                    existing = find_artifact(home, req, context)
                if existing:
                    row = {"outputs": {req["output"]: existing}, "status": "reused"}
                    result["nodes"].setdefault(key, row)
                    event(f"Reuse {config['id']}: {existing['artifact_id']}")
                    return row
                if policy == "reuse-only":
                    raise ForgeError(f"No compatible installed artifact for {config['id']}.")
            dependencies = {}
            locked = bindings_by_parent.setdefault(key, {})
            for name, child in node["requirements"].items():
                req = config["requires"][name]
                provided = run_node(child, req.get("policy", "reuse-or-build"), {**req, "context": context},
                                    locked_artifact=locked.get(name))
                if req["output"] not in provided["outputs"]:
                    raise ForgeError(f"Dependency does not export {req['output']}.")
                dependencies[name] = provided["outputs"][req["output"]]
                if not compatible(dependencies[name], {**req, "build_id": selected_graph["nodes"][child]["config"]["id"]}, context):
                    raise ForgeError(f"Dependency {name} is incompatible with this consumer.")
                locked[name] = dependencies[name]["artifact_id"]
                write_json(state_path, state)
            parent = Path(node["path"]).parent
            sources = {n: source_identity(v, parent) for n, v in config.get("sources", {}).items()}
            contents = {n: digest(app_dependencies.receipt_path(home, a["artifact_id"])) for n, a in dependencies.items()}
            if conflict := build_checks.exclusion(node, [build_checks.from_manifest(home, a) for a in dependencies.values()]):
                raise ForgeError(conflict[0][0], hint=conflict[0][1])
            workspace = Path(node["workspace"]) if node.get("workspace") else None
            workspace_external=bool(workspace and read_json(workspace/'metadata.json').get('external',True))
            permitted = build_environment.Dependencies(
                home, scope, app_name(config["id"]), dependencies.values(), own_paths(scope, node, workspace))
            for label, values in explicit:
                permitted.check(values, label, packages=True)
            renewal = old.get("rebuild", run_id) if policy == "rebuild" else None
            instance = request_identity(
                node, sources, context, environment_origin, workspace=workspace, rebuild=renewal,
                requires={n: {"artifact_id": a["artifact_id"], "manifest_sha256": contents[n]} for n, a in dependencies.items()})
            replaced = None
            if old.get("instance") and old["instance"] != instance:
                event(f"The compilers, Python or required apps of {config['id']} changed since the saved run; check every step again.")
                replaced, old = old["instance"], {}
            work = _instance_directory(
                workspace if workspace else scope.root / "src",
                config, instance, replaces=replaced,
            )
            if workspace:
                from .build_workspace import link_run
                link_run(workspace, directory)
                event(f"Workspace: {workspace}; build directory: {work}", echo=verbose)
            with file_lock(work / "instance.lock"):
                existing_outputs = {}
                for name in config.get("outputs", {}):
                    aid = artifact_key(home, config["id"], instance, name)
                    if aid is None:
                        continue
                    manifest = home.root / "builds/artifacts" / aid / "manifest.json"
                    if not manifest.exists():
                        continue
                    saved = read_json(manifest)
                    prefix = Path(saved["prefix"])
                    if not saved.get("in_place") and not prefix.exists() and not prefix.is_symlink():
                        # The app was removed; its receipt stays until a successful build replaces it.
                        continue
                    try:
                        checked = artifact(home, aid)
                    except ForgeError:
                        # A manual rebuild in the same checkout changes the required files.
                        # Build in place and register again.
                        if not saved.get("in_place"):
                            raise
                        continue
                    existing_outputs[name] = checked
                if existing_outputs and len(existing_outputs) == len(config.get("outputs", {})):
                    row = {"status": "reused", "outputs": existing_outputs, "instance": instance}
                    state["nodes"][key] = {**old, **row, "environment": environment,
                                           "environment_origin": environment_origin, "tools": observed}
                    write_json(state_path, state)
                    result["nodes"][key] = row
                    built_nodes[key] = row
                    return row
                row = {"instance": instance, "environment": environment, "tools": observed, "steps": old.get("steps", {}),
                       "outputs": old.get("outputs", {}), "rebuild": renewal, "identity": instance,
                       "environment_origin": environment_origin}
                state["nodes"][key] = row
                write_json(state_path, state)
                python = observed.get("python", {}).get("path", "python3")
                bindings = {"build_dir": str(parent), "workflow_dir": str(parent), "work": str(work),
                            "python": python, "project_python": python, "controller_python": sys.executable}
                for resource in node.get("card_sources", []):
                    if "script_id" not in resource:
                        continue
                    content = resource["content"].encode("utf-8")
                    if hashlib.sha256(content).hexdigest() != resource["sha256"]:
                        raise ForgeError("Modified companion script snapshot.")
                    frozen = record_path(work / "check-scripts", "freeze-check", {"sha256": resource["sha256"]}, create=True) / Path(resource["path"]).name
                    frozen.parent.mkdir(parents=True, exist_ok=True)
                    frozen.write_bytes(content)
                    archived = node_dir / "scripts" / resource["path"]
                    archived.parent.mkdir(parents=True, exist_ok=True)
                    archived.write_bytes(content)
                    bindings["scripts." + resource["script_id"]] = str(frozen)
                bindings.update({"parameters." + k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in node["parameters"].items()})
                pending_archives = {}
                for name, item in sources.items():
                    if "path" in item:
                        source_dir = Path(item["path"])
                    else:
                        if item.get("shared"):
                            from .build_sources import location
                            target = location(scope, item)
                            source_dir = target
                        else:
                            target = named_path(work / "src", name, create=True)
                            source_dir = target / item.get("subdir", "")
                        pending_archives[name] = (item, target)
                        if not source_dir.resolve().is_relative_to(target.resolve()):
                            raise ForgeError("Source subdirectory escapes the extracted archive.")
                    if "path" in item and not source_dir.is_dir():
                        raise ForgeError(f"Source directory not found: {source_dir}")
                    bindings["sources." + name] = str(source_dir)
                for name, value in dependencies.items():
                    bindings[f"requires.{name}.prefix"] = value["prefix"]
                records = {}
                in_place = any(step["with"].get("in_place") for step in node["ordered"] if step["uses"] == "cmake.project")
                for index, step in enumerate(node["ordered"], 1):
                    step_id = step["id"]
                    total = len(node["ordered"])
                    title = _step_title(step)
                    active_step = {"build": config["id"], "id": step_id, "title": title,
                                   "index": index, "total": total}
                    project = app_name(config["id"]) + " · " if config["id"] != request["suite_id"] else ""
                    event(f"[{index}/{total}] {config['id']} / {step_id}",
                          display=f"[{index}/{total}] {project}{title}")
                    # Download sources only when the first consuming step is ready;
                    # ROOT preflight and apt dependencies run before its large archive.
                    for name, (source_spec, target) in list(pending_archives.items()):
                        if "${sources." + name + "}" not in json.dumps(step["with"]):
                            continue
                        log = node_dir / (name + "-download")
                        def download(spec):
                            detail = f" ({log.with_suffix('.stderr.log')})" if verbose else ""
                            event(f"Download source {name}{detail}")
                            return _source_archive(home, spec, log, name,
                                show_progress=progress is not None and not verbose and not as_json)
                        if source_spec.get("shared"):
                            from .build_sources import acquire
                            acquire(scope, source_spec, download)
                        else:
                            marker = target / ".jforge-extracted"
                            if not marker.is_file() or marker.read_text() != source_spec["sha256"]:
                                archive = download(source_spec)
                                from .build_workspace import locate as workspace_of, owned, record_output
                                claimant = work if workspace_of(work) else None
                                if target.exists() or target.is_symlink():
                                    known = owned(home, claimant, target) if claimant else (target/".jforge-extracted").is_file()
                                    if target.is_symlink() or not known:
                                        raise ForgeError(f"Unregistered source directory is preserved: {target}")
                                    shutil.rmtree(target)
                                target.parent.mkdir(exist_ok=True)
                                event(f"Extract source {name}")
                                unpack(archive, target)
                                if claimant:
                                    record_output(claimant, target)
                                marker.write_text(source_spec["sha256"])
                        if not Path(bindings["sources." + name]).is_dir():
                            raise ForgeError(f"Source subdirectory missing: {bindings['sources.' + name]}")
                        del pending_archives[name]
                    options = interpolate(step["with"], bindings)
                    step_dir = named_path(node_dir, step_id, create=True)
                    step_dir.mkdir()
                    try:
                        record = _step(home, step, options, work, step_dir, environment, observed,
                                       context, records, dependencies, jobs, event, row["steps"].get(step_id),
                                       scope=scope, workspace=workspace if workspace_external else None, verbose=verbose, as_json=as_json,
                                       show_progress=progress is not None,
                                       toolchain=toolchain, build_id=config["id"], confirm=confirm,
                                       permitted=permitted.for_step(node["ordered"], records, step_id, dependencies),
                                       bound=app_dependencies.bound(node["ordered"], records, step_id, contents,
                                                                    {"tools": observed, "toolchain": toolchain}))
                        records[step_id] = record
                        row["steps"][step_id] = record
                        row["identity"] = fingerprint({"instance": instance, "native": {
                            name: [node["hash"] for node in value["native"]["packages"]]
                            for name, value in records.items() if value.get("native")}})
                        if record.get("prefix"):
                            bindings[f"steps.{step_id}.prefix"] = record["prefix"]
                        ambiguous = set()
                        for package in record.get("packages", []):
                            name = package["name"]
                            binding = f"packages.{name}.prefix"
                            if binding in bindings and bindings[binding] != package["prefix"]:
                                ambiguous.add(binding)
                            bindings[binding] = package["prefix"]
                        for binding in ambiguous:
                            bindings.pop(binding, None)
                        write_json(step_dir / "result.json", record)
                        write_json(state_path, state)
                    except BaseException:
                        row["steps"].pop(step_id, None)
                        write_json(state_path, state)
                        raise
                    active_step = None
                outputs = {}
                requested = request_inputs(home, node, managed["python"], sources={
                    # A build inside a checkout can change what the checkout contains.
                    name: source_identity(config["sources"][name], parent) if in_place else value
                    for name, value in sources.items()})
                app_dependencies.verify_steps(records)
                for name, required in dependencies.items():
                    if digest(app_dependencies.receipt_path(home, required["artifact_id"])) != contents[name]:
                        raise ForgeError(f"The required app {required['build_id']} changed during this build.", code=1,
                                         hint="Run the same install command again.")
                for name, spec in config.get("outputs", {}).items():
                    producer = records[spec["step"]]
                    if not producer.get("export"):
                        raise ForgeError("Output has no installation export.")
                    metadata = producer["export"]
                    artifact_id = artifact_key(home, config["id"], instance, name, create=True)
                    used, aliases = app_dependencies.consumed(node["ordered"], records, spec["step"])
                    native = app_dependencies.native(records, used)
                    apps = [app_dependencies.upstream(alias, config["requires"][alias], dependencies[alias], contents[alias])
                            for alias in sorted(aliases)]
                    record = {
                        "schema_version": 1, "kind": "app-dependencies",
                        "owner": {"home": str(home.root), "profile": managed["id"], "profile_root": str(scope.root),
                                  "backend": managed["backend"], "workspace": str(workspace) if workspace else None,
                                  "workspace_external": workspace_external, "app": config["id"], "output": name,
                                  "artifact_id": artifact_id},
                        "conditions": {**context, "toolchain": app_dependencies.toolchain_identity(toolchain),
                                       "python": managed["python"]},
                        "inputs": {"request": requested, "instance": instance, "identity": row["identity"], "recipe": key,
                                   "scripts": [{k: v for k, v in item.items() if k != "content"} for item in node.get("card_sources", [])],
                                   "parameters": node["parameters"], "sources": sources,
                                   "environment": {"origin": environment_origin, "variables": config.get("environment", {}).get("variables", {})},
                                   "presets": {step["id"]: {k: step["with"][k] for k in ("configure_preset", "build_preset", "binary_dir")
                                                            if k in step["with"]}
                                               for step in node["ordered"] if step["id"] in used and step["uses"] == "cmake.project"}},
                        "native": native, "apps": apps, "checks": app_dependencies.checks(node["ordered"], used),
                    }
                    installed = {"artifact_id": artifact_id, "build_id": config["id"], "output": name,
                                 "recipe": key, "run_id": run_id, "instance": instance,
                                 "status": "ready", "contract": "cmake-prefix/v1", "context": context,
                                 "prefix": producer["prefix"], "version": metadata["version"],
                                 "features": metadata.get("features", []), "package": metadata["package"],
                                 "runtime_packages": app_dependencies.runtime(home, native["packages"], apps),
                                 "cmake_dir": metadata.get("cmake_dir"), "activation": producer["activation"],
                                 "dependencies": [app["artifact_id"] for app in apps],
                                 "evidence": producer["evidence"], "profile_instance": managed["id"],
                                 "files": producer["files"] if producer.get("in_place") else cmake.manifest(Path(producer["prefix"]))}
                    if workspace:
                        installed.update(workspace=str(workspace),workspace_external=workspace_external)
                    if producer.get("in_place"):
                        installed.update(in_place=True)
                    receipt = app_dependencies.receipt_path(home, artifact_id)
                    # The manifest pins the record, so a receipt without its facts never looks ready.
                    installed["dependency_record"] = app_dependencies.publish(receipt.parent, record)
                    write_json(receipt, installed)
                    outputs[name] = installed
                row["outputs"] = outputs
                write_json(state_path, state)
                finished = {"status": "passed", "outputs": outputs, "instance": instance}
                result["nodes"][key] = finished
                built_nodes[key] = finished
                return finished

        try:
            event(("Resume " if resume else "Build ") + app_name(request["suite_id"]), echo=not verbose)
            final = run_node(selected_graph["root"])
            from .shell_repair import artifact_activation

            outputs = {name: {**value, "activation": str(artifact_activation(home, value))}
                       for name, value in final["outputs"].items()}
            result.update(status="passed", outputs=outputs)
            if request.get("workspace"):
                from .build_workspace import publish
                publish(Path(request["workspace"]), result)
            try:
                from .env_entries import attach_build_outputs

                attached = attach_build_outputs(home, result)
                if attached:
                    result["environment_entry"] = attached["activation"]
            except ForgeError as exc:
                result["environment_entry_error"] = str(exc)
                raise
        except KeyboardInterrupt:
            result.update(status="interrupted", error="Interrupted.")
        except (ForgeError, OSError, ValueError) as exc:
            result.update(status="failed", error=str(exc))
            if isinstance(exc, ForgeError) and exc.hint:
                result["hint"] = exc.hint
        finally:
            if active_step is not None and result["status"] in {"failed", "interrupted"}:
                result["failed_step"] = active_step
            result["finished_at"] = now()
            process_log.write("Build " + result["status"] + (": " + result["error"] if result.get("error") else ""),
                              level="ERROR" if result["status"] == "failed" else "WARNING" if result["status"] == "interrupted" else "INFO")
            write_json(attempts / "result.json", result)
            write_json(directory / "result.json", result)
        return result


def _step(home, step, options, work, logs, environment, observed, context, records, dependencies, jobs, progress,
          previous, *, scope, permitted, workspace=None, verbose=False, as_json=False, toolchain=None, build_id=None,
          confirm=None, bound=None, show_progress=False):
    used = []
    selections = []
    for name in options.get("dependencies", []):
        app = name.startswith("requires.")
        used.append(dependencies[name[9:]] if app else records[name])
        selections.append((used[-1]["build_id"] if app else step["id"],
                           used[-1].get("runtime_packages" if app else "packages", [])))
    app_dependencies.conflicts(selections)
    selected_packages = {package["name"] for _, packages in selections for package in packages}
    scripts = [v["activation"] for v in used if v.get("activation")]
    exported_dependencies = [path for v in used if (path := v.get("runtime_activation", v.get("activation")))]
    paths = {k: list(v) for k, v in options.get("paths", {}).items()}
    prefix_paths = [v["prefix"] for v in used if v.get("prefix")]
    prefix_paths.extend(package["prefix"] for dependency in used for package in dependency.get("packages", []))
    if prefix_paths:
        paths.setdefault("CMAKE_PREFIX_PATH", []).extend(prefix_paths)
    native_paths = {}
    if step["uses"] == "cmake.project":
        if options.get("native_search_paths"):
            native_paths = build_environment.native_search_paths(used)
            for key, values in native_paths.items():
                paths.setdefault(key, []).extend(values)
        write_json(logs / "dependency-paths.json", {key: list(dict.fromkeys(values)) for key, values in paths.items()})
        progress("Dependency paths: " + str(logs / "dependency-paths.json"), component="CMake", echo=verbose)
    # A dependency can export a different compiler even if the outer CMake
    # cache is pinned. Nested configure and try_compile read the process env.
    drivers = (toolchain or {}).get("drivers", {})

    def child_script(filename, entries):
        return cmake.write_environment(logs / filename, base=environment, scripts=entries, paths=paths,
                                       variables=drivers if entries else None)

    archived_script = child_script("environment.sh", scripts)
    runtime_scripts = [str(cmake.runtime_activation(Path(path)))
                       if Path(path).name not in cmake.CHILD_ENVIRONMENT_FILES else path for path in scripts]
    script = archived_script
    if runtime_scripts != scripts:
        script = child_script("runtime-environment.sh", runtime_scripts)
    permitted.check(build_environment.search_paths(options), f"{step['id']}.paths")
    if scripts or paths:
        # The loaded dependencies prove themselves here; nothing else may come with them.
        effective = cmake.capture(script, environment=environment)
        permitted.check({key: value for key, value in effective.items() if key.endswith("PATH")},
                        f"The environment of {step['id']}",
                        hint="Check the activation script of the required app.")
    number = 0

    def invoke(argv, cwd, title="Command", *, observer=None):
        nonlocal number
        number += 1
        progress("Command: " + shlex.join(argv), echo=verbose,
                 component="CMake" if step["uses"] == "cmake.project" else "Checker" if step["uses"] == "check" else "Calculator")
        try:
            run_command(argv, cwd, script, logs, str(number), step.get("timeout_seconds", 86400),
                        progress=progress if verbose else observer, process_env=environment, combined_logs=logs)
        except ForgeError as exc:
            command_record = logs / f"command-{number}.json"
            if not command_record.is_file():
                raise
            command = read_json(command_record)
            code = command.get("exit_code")
            if command["status"] != "failed" or not isinstance(code, int) or code <= 0:
                raise
            message = f"{title} failed (exit {code})."
            if not verbose:
                detail = (logs / f"command-{number}.stderr.log").read_text(errors="replace").strip()
                if detail:
                    message += "\n" + detail
            raise ForgeError(message, code=exc.code) from exc
    if step["uses"] == "apt.install":
        from . import dependency_planning
        from . import spack_backend as backend

        _require_spack_profile(scope)
        project_python = observed.get("python", {}).get("path", "python3")
        batch = dependency_planning.current()
        scoped = env_requests.current() is not None
        if previous and batch and not batch.can_resume(scope, options["specs"], previous["native"], scoped=scoped):
            progress(f"Apply the current package plan for {step['id']}.", component="APT")
            previous = None
        if previous:
            try:
                for node in previous["native"]["packages"]:
                    app_dependencies.check_package(node)
                for file, sha in previous["evidence"].items():
                    if not Path(file).is_file() or digest(Path(file)) != sha:
                        raise ForgeError(f"The saved package environment changed: {file}")
            except ForgeError as exc:
                progress(f"{exc} Resolve the packages of {step['id']} again.", component="APT")
            else:
                with process_environment(environment):
                    backend.validate_project_python(ForgeHome(Path(previous["profile"])), previous["packages"],
                                                    options["specs"], project_python)
                return previous
        from .apt_profiles import ensure_active
        from .apt_progress import AptProgress
        from .cli import _console
        from .toolchains import binding
        # Package dependencies belong to the selected project profile and
        # use the compiler supplied by its shared platform.
        # The screen uses the same phase and package display as `jforge apt install`.
        display = AptProgress(_console(stderr=True), verbose=verbose, as_json=as_json, indent="  ")
        from .apt_progress import progress_context
        reporter = _AptInstallProgress(progress, display, logs)
        try:
            with process_environment(environment), progress_context(display):
                target = ensure_active(home, progress=reporter, selected=scope)
                _require_spack_profile(target)
                if binding(target) != toolchain:
                    raise ForgeError("The project's toolchain binding changed since the build started.",
                                     hint="Start a new build run with the selected toolchain.")
                installed = backend.transact(target, "install", options["specs"], jobs=jobs,
                                             timeout=step.get("timeout_seconds", 86400), progress=reporter,
                                             project_python=project_python, confirm=confirm, select=True,
                                             scoped=scoped)
            display.close(success=True)
        finally:
            display.close()
        from .shell_activation import modification_script
        from .shell_repair import BUILD_HEADER

        native = app_dependencies.bind(installed["packages"], installed["selection"])
        chosen = {node["hash"] for node in native["packages"]}
        activation = work / (step["id"] + "-native-activate.sh")
        from .build_workspace import check_script, locate as workspace_of, record_output
        if workspace_of(work):
            check_script(work, activation)
        # Keep the original receipt, but never export a transitive compiler
        # choice from a native dependency into a consumer's shell.
        changes = [item for item in native["modifications"] if item["name"] not in drivers]
        write_text(activation, BUILD_HEADER + modification_script(changes))
        if workspace_of(work):
            record_output(work, activation)
        return {"status": "passed", "packages": [row for row in installed["packages"] if row["hash"] in chosen],
                "native": native, "activation": str(activation), "evidence": {str(activation): digest(activation)},
                "profile": str(target.root)}
    if step["uses"] == "check":
        from .standard_checks import execute
        report = execute(options["spec"], observed["python"]["path"], lambda argv: invoke(argv, work, "Check"), logs)
        if not verbose:
            detail = f" · Python {report['python']['version']}" if options["spec"].get("python") else ""
            progress("  Checks passed" + detail, component="Checker")
        return {"status": "passed", "report": report, "artifacts": {str(logs / "checks.json"): digest(logs / "checks.json")}}
    if step["uses"] == "command":
        cwd = Path(options.get("cwd", str(work)))
        if not cwd.is_dir():
            raise ForgeError(f"Command working directory missing: {cwd}")
        invoke(options["argv"], cwd)
        artifacts = {}
        for name in options.get("artifacts", []):
            file = cwd / name
            if not file.resolve().is_relative_to(cwd.resolve()) or not file.is_file():
                raise ForgeError(f"Required command artifact missing or outside cwd: {file}", code=1)
            artifacts[str(file)] = digest(file)
        exported = None
        if exported_dependencies:
            exported = str(cmake.write_environment(logs / "command-activate.sh", scripts=[
                cmake.runtime_activation(Path(path)) for path in exported_dependencies
            ]))
        return {"status": "passed", "artifacts": artifacts, "activation": str(script), "runtime_activation": exported}
    source = Path(options["source"])
    if not source.is_dir():
        raise ForgeError(f"CMake source not found: {source}")
    if options.get("binary_dir") == "preset":
        preset_name = options.get("configure_preset")
        if not isinstance(preset_name, str) or not preset_name:
            raise ForgeError("binary_dir preset requires configure_preset.")
        build = cmake.preset_binary_dir(source, preset_name)
    else:
        build = work / "build" / step["id"] if workspace else scope.root / "build" / work.name / step["id"]
    from .build_names import app_name
    exported=options.get('export',{})
    app=app_name(build_id or exported.get('package') or 'app')
    version=str(exported.get('version') or 'dev')
    prefix = source if options.get("in_place") else (
        work / "install" if workspace else scope.root / "apps" / semantic_name(app, version))
    lock = file_lock(source_cmake_lock(home, source), blocking=True,
                     message=f"CMake source is busy: {source}") if options.get("lock") == "source" else nullcontext()
    from .build_workspace import claim_directory, locate as workspace_of, record_output
    # The workspace records each directory it creates; recovery removes only those.
    claimant = work if workspace_of(work) else None
    with lock:
        if claimant and options.get("binary_dir") != "preset":
            claim_directory(home, claimant, build.parent)
        if claimant and not options.get("in_place"):
            claim_directory(home, claimant, prefix, prefix=True)
        if options.get("in_place"):
            profile_instance = context.get("profile_instance")
            owner = build / ".jforge-profile.json"
            if owner.is_file():
                if read_json(owner).get("id") != profile_instance:
                    raise ForgeError("This checkout was configured under a different profile. Use a separate checkout.")
            elif profile_instance:
                if (build / "CMakeCache.txt").is_file():
                    raise ForgeError("This checkout already has a CMake build. Use a clean checkout for this profile.")
                write_json(owner, {"id": profile_instance})
        build.mkdir(parents=True, exist_ok=True)
        configured = json.loads(json.dumps(options))
        cache = configured.setdefault("cache", {})
        if toolchain or native_paths:
            from .toolchains import cmake_runtime_paths

            cmake_runtime_paths(toolchain or {}, cache, libraries=native_paths.get("LIBRARY_PATH", ()))
        if toolchain:
            if "cmake" in toolchain.get("tools", {}):
                selected_cmake = toolchain["tools"]["cmake"]["commands"]["cmake"]
                requested = options.get("executable", "cmake")
                if requested != "cmake" and Path(requested).resolve() != Path(selected_cmake).resolve():
                    raise ForgeError(f"The build asks for {requested}, but the profile uses {selected_cmake}.")
                configured["executable"] = selected_cmake
        python_artifacts = {}
        for dependency in used:
            python = dependency.get("report", {}).get("python", {})
            if (python.get("development") and python["path"] == observed.get("python", {}).get("path")
                    and cache.get("Python3_EXECUTABLE", {}).get("value") == python["path"]):
                for variable, kind, path in (
                    ("Python3_INCLUDE_DIR", "PATH", str(Path(python["header"]).parent)),
                    ("Python3_LIBRARY", "FILEPATH", python["library"]),
                ):
                    if variable not in cache:
                        cache[variable] = {"type": kind, "value": path}
                        python_artifacts[variable] = path
        for key, value in observed.items():
            variable = {"CC": "CMAKE_C_COMPILER", "CXX": "CMAKE_CXX_COMPILER", "FC": "CMAKE_Fortran_COMPILER", "python": "Python3_EXECUTABLE"}.get(key)
            if variable is None:
                continue
            cache.setdefault(variable, {"type": "FILEPATH", "value": value["path"]})
        python_cmake = {}
        for dependency in used:
            report = dependency.get("report", {})
            if report.get("python", {}).get("path") == cache.get("Python3_EXECUTABLE", {}).get("value"):
                for module in report.get("modules", {}).values():
                    if module.get("cmake_dir"):
                        variable = module["cmake_package"] + "_DIR"
                        expected = module["cmake_dir"]
                        if variable in cache and Path(cache[variable]["value"]).resolve() != Path(expected).resolve():
                            raise ForgeError(f"{variable} differs from the selected Python module: {expected}")
                        cache[variable] = {"type": "PATH", "value": expected}
                        python_cmake[variable] = expected
            if dependency.get("package") and dependency.get("cmake_dir"):
                variable = dependency["package"] + "_DIR"
                cache[variable] = {"type": "PATH", "value": str(Path(dependency["prefix"]) / dependency["cmake_dir"])}
        selected_standard = str(cache.get("CMAKE_CXX_STANDARD", {}).get("value", "unspecified"))
        if context["cxx_standard"] != "unspecified" and context["cxx_standard"] != selected_standard:
            raise ForgeError("CMake C++ standard must match the declared cxx_standard parameter.")
        permitted.check(build_environment.cache_values(configured), f"The CMake cache of {step['id']}")
        invocation = cmake.commands(configured, source, build, prefix, jobs=min(jobs, 16))
        marker = build / CONFIGURE
        for phase in options.get("phases", ["configure", "build", "install"]):
            if phase == "configure":
                argv = invocation["configure"]
                requested = _configure_request(argv, script, source, environment, bound)
                action = _configure_action(build, requested, shared=options.get("binary_dir") == "preset")
                if action == "reuse":
                    permitted.check(cmake.cache_values(build), f"{build / 'CMakeCache.txt'}")
                    progress("Reuse CMake configuration")
                    continue
                if action == "clean":
                    progress("The dependencies of this unfinished build changed; build it from the beginning.", component="CMake")
                    _clean_attempt(home, build, None if options.get("in_place") else prefix, claimant)
                write_json(marker, {**requested, "complete": False})
                query = build / ".cmake/api/v1/query"
                query.mkdir(parents=True, exist_ok=True)
                for kind in ("codemodel-v2", "cache-v2", "toolchains-v1"):
                    (query / kind).touch()
            title = f"CMake {phase}"
            with build_bar(phase == "build" and show_progress and not verbose and not as_json) as observer:
                progress("  " + title, component="CMake", echo=not verbose and observer is None)
                invoke(invocation[phase], source, title, observer=observer)
            if phase == "configure":
                actual = cmake.cache_values(build)
                permitted.check(actual, f"{build / 'CMakeCache.txt'}", hint=(
                    "CMake found this path by itself or kept it from an earlier configuration. "
                    "Remove the CMakeCache.txt file, or turn the optional feature off in the recipe."))
                for variable, expected in python_cmake.items():
                    if Path(actual.get(variable, "")).resolve() != Path(expected).resolve():
                        raise ForgeError(f"CMake selected a different {variable} than the selected Python module.", code=1)
                for dep in used:
                    if dep.get("package") and dep.get("cmake_dir"):
                        expected = Path(dep["prefix"]) / dep["cmake_dir"]
                        if Path(actual.get(dep["package"] + "_DIR", "")).resolve() != expected.resolve():
                            raise ForgeError("CMake selected a different dependency installation.", code=1)
                if "CMAKE_CXX_STANDARD" in cache and str(cache["CMAKE_CXX_STANDARD"]["value"]) != actual.get("CMAKE_CXX_STANDARD"):
                    raise ForgeError("CMake selected a different C++ standard.", code=1)
                for selected, variable in (("CC", "CMAKE_C_COMPILER"), ("CXX", "CMAKE_CXX_COMPILER"), ("FC", "CMAKE_Fortran_COMPILER")):
                    if selected in observed and actual.get(variable) and Path(actual[variable]).resolve() != Path(observed[selected]["path"]).resolve():
                        raise ForgeError(f"CMake selected a different {selected}; select it in the environment instead.", code=1)
                for variable, resolved in (("Python3_INCLUDE_DIR", "_Python3_INCLUDE_DIR"),
                                           ("Python3_LIBRARY", "_Python3_LIBRARY_RELEASE")):
                    if variable in python_artifacts:
                        path = actual.get(resolved) or actual.get(variable)
                        if path and Path(path).resolve() != Path(python_artifacts[variable]).resolve():
                            raise ForgeError(f"CMake selected {path} for {variable}, expected {python_artifacts[variable]}.", code=1)
                write_json(logs / "cmake-cache.json", actual)
                shutil.copyfile(build / "CMakeCache.txt", logs / "CMakeCache.txt")
                write_json(marker, {**requested, "complete": True, "cache_sha256": digest(build / "CMakeCache.txt")})
        reply = build / ".cmake/api/v1/reply"
        if reply.is_dir():
            shutil.copytree(reply, logs / "cmake-file-api", dirs_exist_ok=True)
        cache_record = {}
        for name in options.get("required_files", []):
            if Path(name).is_absolute() or ".." in Path(name).parts:
                raise ForgeError(f"Required file must stay inside the build prefix: {name}")
            file = prefix / name
            if not file.is_file():
                raise ForgeError(f"Installed file missing: {file}", code=1)
            if options.get("in_place"):
                cache_record.setdefault("files", {})[name] = (
                    {"link": os.readlink(file)} if file.is_symlink() else file_record(file))
        if options.get("in_place"):
            cache_file = build / "CMakeCache.txt"
            if not cache_file.is_file():
                raise ForgeError(f"In-place build has no CMake cache: {cache_file}", code=1)
            cache_record.update(in_place=True, files=cache_record.get("files", {}))
    metadata = options.get("export")
    if not metadata:
        return {"status": "passed", "prefix": str(prefix), "activation": str(script), **cache_record}
    if context["cxx_standard"] == "unspecified":
        actual_standard = cmake.cache_values(build).get("CMAKE_CXX_STANDARD")
        if actual_standard:
            raise ForgeError("Exported CMake projects must declare a matching cxx_standard parameter.")
    from .shell_repair import PATH_LISTS, _path_status, _variable_kind

    exported_paths = {}
    for name, values in metadata.get("paths", {}).items():
        paths = [str(prefix / value) for value in values]
        if name in PATH_LISTS:
            # Package layouts can have just lib or lib64. Check after install.
            kind = _variable_kind(name)
            paths = [path for path in paths if _path_status(path, kind)[0] != "invalid"]
        exported_paths[name] = paths
    activation_scripts = [cmake.runtime_activation(Path(path)) for path in exported_dependencies]
    if metadata.get("activation"):
        activation_scripts.append(prefix / metadata["activation"])
    for name in [metadata.get("cmake_dir"), metadata.get("activation")]:
        if name and not (prefix / name).exists():
            raise ForgeError(f"Export path missing: {prefix / name}", code=1)
    if options.get("in_place"):
        exported_paths.setdefault("PATH", []).insert(0, str(prefix))
    else:
        exported_paths.setdefault("CMAKE_PREFIX_PATH", []).insert(0, str(prefix))
    # Consumer environments must not inherit the producer's compiler/Python/PATH.
    # Dependency activation scripts and explicit paths carry the runtime closure.
    activation = work / (step["id"] + "-activate.sh")
    if claimant:
        from .build_workspace import check_script
        check_script(claimant, activation)
    cmake.write_environment(activation, scripts=activation_scripts, paths=exported_paths,
                            profile_instance=context.get("profile_instance"), build_id=build_id)
    if claimant:
        record_output(claimant, activation)
    # Each required app proves its own activation; only files of this build are evidence here.
    upstream = {str(cmake.runtime_activation(Path(value["activation"]))) for value in dependencies.values()}
    evidence = {str(file): digest(file) for file in (activation, *activation_scripts) if str(file) not in upstream}
    return {"status": "passed", "prefix": str(prefix), "activation": str(activation),
            "package": metadata["package"], "cmake_dir": metadata.get("cmake_dir"),
            "version": metadata["version"], "features": metadata.get("features", []),
            "export": metadata, "evidence": evidence, **cache_record}


def step_path(home, run_id, step_name, *, pending=False):
    """Resolve a step in the latest attempt; qualify duplicates as build.step."""
    directory = home.run_path(run_id)
    result = read_json(directory / "result.json")
    attempt = Path(result["attempt"])
    graph_value = read_json(directory / "graph.json")
    matches = []
    for key, node in graph_value["nodes"].items():
        for step in node["ordered"]:
            if step_name in {step["id"], node["config"]["id"] + "." + step["id"]}:
                node_directory = record_path(attempt, node["config"]["id"], {"node": key})
                if node_directory is None:
                    continue
                candidate = named_path(node_directory, step["id"])
                if candidate.is_dir() or pending:
                    matches.append(candidate)
    if len(matches) != 1:
        raise ForgeError("Step unavailable or ambiguous; use --step WORKFLOW.STEP.")
    return matches[0]


def summary(result):
    return {k: v for k, v in result.items() if k not in {"nodes", "outputs"}} | {
        "outputs": [{"name": n, **{k: a.get(k) for k in ("artifact_id", "version", "prefix", "activation")}}
                    for n, a in result.get("outputs", {}).items()],
        "nodes": [{"recipe": k, "status": v["status"], "instance": v.get("instance")}
                  for k, v in result.get("nodes", {}).items()]}
