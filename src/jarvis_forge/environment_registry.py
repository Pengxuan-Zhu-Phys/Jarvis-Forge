"""Versioned, interpreter-independent records for user-selected environments."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import shlex
import shutil
import subprocess

from .paths import named_path
from .storage import ForgeError, ForgeHome, digest, identifier, new_id, now, read_json, write_json


def _inside(home, path):
    if not path.resolve().is_relative_to(home.root.resolve()):
        raise ForgeError(f"Environment path escapes the Forge home: {path}")
    for parent in (path, *path.parents):
        if parent == home.root:
            break
        if parent.is_symlink():
            raise ForgeError(f"Managed environment paths must not be symbolic links: {parent}")
    return path


def _base(home, name, *, create=False):
    identifier(name)
    if name.lower() == "apt":
        raise ForgeError("The apt environment is managed by jforge apt; choose another name.")
    return _inside(home, named_path(home.root / "environments", name, create=create))


@contextmanager
def _locked(home):
    _inside(home, home.root / "environments")
    _inside(home, home.root / "locks")
    home.initialize()
    with _inside(home, home.root / "locks/environments.lock").open("a+") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ForgeError("Another environment update is in progress.") from exc
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def verify(record):
    """Check the exact planned files, including wrappers from retained revisions."""
    root = Path(record["path"])
    home = ForgeHome(Path(record["home"]))
    for relative, expected in record["files"].items():
        part = Path(relative)
        if part.is_absolute() or ".." in part.parts:
            raise ForgeError("Invalid environment file record.")
        path = _inside(home, root / part)
        if (not path.is_file() or digest(path) != expected
                or (part.parts[0] == "bin" and not os.access(path, os.X_OK))):
            raise ForgeError(f"Managed environment file is missing or modified: {path}",
                             hint="Register a new revision with jforge env add NAME --shell PATH --replace.")


def _recipe(base, profile, name, *, strict):
    """Describe one installed recipe environment in the fields that every consumer reads."""
    from . import env_instances as instances
    from .profile_entry import package_settings

    if strict:
        instances.handoff(base, profile, name)
    record = instances.load(base, profile, name)
    row = instances.describe(base, profile, name)
    folder = instances.directory(profile, name)
    files = {file: digest(folder / file) for file in instances.FILES if (folder / file).is_file()}
    return {"schema_version": 1, "managed_by": "jforge-env-recipe", "kind": "recipe", "home": str(base.root),
            "name": name, "profile": profile.root.name, "revision": record["source"].get("revision"),
            "generation": record["generation"], "identity": record["identity"], "path": str(folder),
            "variable_names": sorted(set(record["requested"]["variables"]) |
                                     {change["name"] for change in package_settings(record)}),
            "activation": str(folder / instances.ENTRY), "entry": str(folder / instances.ENTRY),
            "description": record.get("description", ""), "source": record["source"], "files": files,
            "status": row["status"], "problems": row["problems"]}


def _lookup(home, name):
    """Use the same name and ambiguity rules for observation and activation."""
    from . import env_instances as instances

    if name.startswith(instances.SCRIPT):
        kind, name, profile = "script", name[len(instances.SCRIPT):], None
    else:
        try:
            profile = instances.target(home)
        except ForgeError:
            if name in {instances.DEFAULT, "apt"} or not instances.script_exists(home, name):
                raise
            profile = None  # A script needs no usable profile.
        kind, name = instances.resolve(home, profile, name)
    return kind, name, profile


def _script_record(home, name, revision):
    base = _base(home, name)
    if revision is None:
        pointer = base / "current.json"
        if not pointer.is_file():
            raise ForgeError(f"Environment not found: {name}", hint="jforge env list")
        current = read_json(pointer)
        if current.get("schema_version") != 1 or current.get("name") != name:
            raise ForgeError(f"Invalid environment pointer: {pointer}")
        revision = current.get("revision")
    if not isinstance(revision, str):
        raise ForgeError("Invalid environment revision.")
    identifier(revision)
    directory = _inside(home, base / "revisions" / revision)
    manifest = directory / "manifest.json"
    record = read_json(manifest)
    if (record.get("schema_version") != 1 or record.get("name") != name
            or record.get("revision") != revision or not isinstance(record.get("files"), dict)
            or not {"activate.sh", "source.sh"}.issubset(record["files"])):
        raise ForgeError(f"Invalid environment manifest: {manifest}")
    record = {**record, "kind": "script", "home": str(home.root), "path": str(directory),
              "activation": str(directory / "activate.sh")}
    try:
        verify(record)
        record["status"] = "legacy_python" if record.get("python") else "ready"
    except ForgeError:
        record["status"] = "modified_or_missing"
    return record


def observe(home, name, revision=None):
    """Inspect the binding on disk without publishing entries or probing an interpreter."""
    from . import env_instances as instances, unified_profiles

    kind, name, profile = _lookup(home, name)
    if kind == "script":
        record = _script_record(home, name, revision)
        if revision is None and record["status"] == "ready":
            from .env_entries import named_entry_matches

            if not named_entry_matches(home, record):
                record["status"] = "modified_or_missing"
        return record
    if revision is not None or profile is None or (unified_profiles.record(profile) or {}).get("status") != "ready":
        raise ForgeError(f"Cannot verify the installed environment {name}.")
    return instances.describe(home, profile, name)


def show(home, name, revision=None, *, strict=False):
    """Resolve one name: the default environment, an installed recipe or a registered script.

    `script:NAME` always means the script. A name with two meanings is refused.
    """
    from . import env_instances as instances

    kind, name, profile = _lookup(home, name)
    if kind == "recipe":
        if revision:
            raise ForgeError("--revision reads a retained script. A recipe environment has one installed state.",
                             hint=f"jforge env show {name}{instances.option(profile)}")
        return _recipe(home, profile, name, strict=strict)
    if kind == instances.DEFAULT:
        from .apt_profiles import active_home
        from .env_entries import publish_apt

        base = home
        home = active_home(home)
        if revision:
            raise ForgeError("Use jforge profile show NAME --path for the activation script of a profile.")
        state_path = home.root / "packages.json"
        state = read_json(state_path) if state_path.exists() else {}
        from .unified_profiles import record as profile_record
        if managed:=profile_record(home):
            from .profile_entry import handoff, problems
            entry=home.root/'activate.sh'
            if strict:
                handoff(base, home, managed)
                found = []
            else:
                try:
                    found = problems(base, home, managed)
                except ForgeError as exc:
                    found = [{'part': 'profile', 'message': str(exc), 'hint': exc.hint, 'repairable': False}]
            return {'schema_version':1,'managed_by':'jforge-profile','kind':'default','home':str(base.root),'name':instances.DEFAULT,
                    'revision':state.get('last_operation_id'), 'path':str(home.root),'activation':str(entry),'entry':str(entry),
                    'backend_activation':state.get('activation'),'description':'Profile '+managed['id'],
                    'builds':managed.get('apps',[]),'profile':managed['id'],'files':{},
                    'identity':instances.default_record(base, home, managed)[0]['identity'],
                    'status':'broken' if found else 'ready','problems':found}
        if not state.get("activation"):
            raise ForgeError("No apt environment has been published.", hint="jforge apt install PACKAGE")
        backend = _inside(home, Path(state["activation"]))
        if strict and backend.is_file():
            from .package_operations import environment_path

            backend = Path(environment_path(home))
        elif not strict and state.get("activation_repair"):
            from .spack_backend import repair_entry

            try:
                backend, _ = repair_entry(home, state)
            except ForgeError:
                backend = _inside(home, Path(state["activation"]))
        if backend.is_file():
            entry = publish_apt(base, home, backend)
            activation = Path(entry["activation"])
            record = {"schema_version": 1, "managed_by": "jforge-apt", "home": str(base.root),
                      "name": "apt", "revision": state["last_operation_id"], "path": str(activation.parent),
                      "activation": str(activation), "entry": str(activation),
                      "backend_activation": str(backend), "description": entry["description"],
                      "builds": entry["builds"], "profile": entry["profile"],
                      "files": {"activate.sh": digest(activation)}}
        else:
            record = {"schema_version": 1, "managed_by": "jforge-apt", "home": str(base.root),
                      "name": "apt", "revision": state["last_operation_id"], "path": str(backend.parent),
                      "activation": str(backend), "backend_activation": str(backend),
                      "description": "Active user-local packages", "builds": [], "files": {}}
        record["kind"] = instances.DEFAULT
        record["status"] = "ready" if Path(record["activation"]).is_file() else "missing"
    else:
        record = _script_record(home, name, revision)
        current = read_json(_base(home, name) / "current.json").get("revision")
        if record["status"] == "ready" and record["revision"] == current:
            from .env_entries import publish_named

            record["entry"] = publish_named(home, record)["activation"]
    if strict:
        if record["status"] == "legacy_python":
            raise ForgeError(f"Environment {name!r} has a retired Python override.",
                             hint="Select Python with pyenv and register the shell script again with env add --replace.")
        if record["status"] != "ready":
            raise ForgeError(f"Environment {name!r} has missing or modified files.")
        verify(record)
    return record


def scripts(home):
    """Every registered script with its state; a damaged one does not hide the others."""
    rows = []
    for path in sorted((home.root / "environments").glob("*/current.json")):
        name = path.parent.name
        if name == "apt":
            continue
        try:
            rows.append(show(home, "script:" + name))
        except (ForgeError, OSError) as exc:
            rows.append({"kind": "script", "name": name, "revision": None, "status": "broken", "reason": str(exc),
                         "path": str(path.parent), "activation": None, "description": ""})
    return rows


def list_environments(home):
    """Scripts and the package environment of the selected profile, without its recipe environments."""
    from .apt_profiles import active_home
    records = scripts(home)
    state_path = active_home(home).root / "packages.json"
    if state_path.exists() and read_json(state_path).get("activation"):
        records.append(show(home, "default"))
    return sorted(records, key=lambda item: item["name"])


def _publish(home, name, script, origin, description, parent=None):
    revision = new_id("env", root=_base(home, name, create=True) / "revisions")
    directory = _inside(home, _base(home, name) / "revisions" / revision)
    directory.mkdir(parents=True, mode=0o700)
    files = {"source.sh": script}
    lines = ["#!/usr/bin/env bash", "# Managed by Jarvis-Forge; explicitly source this file to activate.",
             "source " + shlex.quote(str(directory / "source.sh")),
             "_jforge_env_status=$?", 'if [ "$_jforge_env_status" -ne 0 ]; then return "$_jforge_env_status"; fi',
             "unset _jforge_env_status",
             "export JFORGE_ENV_NAME=" + shlex.quote(name),
             "export JFORGE_ENV_REVISION=" + shlex.quote(revision)]
    files["activate.sh"] = ("\n".join(lines) + "\n").encode()
    checks = {}
    for relative, content in files.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(content)
        path.chmod(0o400)
        checks[relative] = hashlib.sha256(content).hexdigest()
    record = {"schema_version": 1, "managed_by": "jforge-env", "name": name, "revision": revision,
              "created_at": now(), "parent_revision": parent, "description": description,
              "source": origin, "files": checks}
    write_json(directory / "manifest.json", record)
    write_json(_base(home, name) / "current.json", {"schema_version": 1, "name": name, "revision": revision})
    return show(home, "script:" + name, revision, strict=True)


def add(home, name, shell, *, replace=False, description=None):
    base = _base(home, name)
    shell = shell.expanduser().resolve()
    if not shell.is_file():
        raise ForgeError(f"Environment script is not a file: {shell}")
    content = shell.read_bytes()
    bash = shutil.which("bash")
    if not bash:
        raise ForgeError("Bash is required to check environment script syntax.")
    check = subprocess.run([bash, "--noprofile", "--norc", "-n"], input=content,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
    if check.returncode:
        raise ForgeError("Invalid Bash environment script: " + check.stderr.decode(errors="replace"))
    with _locked(home):
        previous = show(home, "script:" + name) if (base / "current.json").exists() else None
        if not previous:
            from .env_instances import check_new_script

            check_new_script(home, name)
        if previous and not replace:
            raise ForgeError(f"Environment {name!r} already exists.", hint="Use --replace to save a new revision.")
        return _publish(home, name, content, {"path": str(shell), "sha256": hashlib.sha256(content).hexdigest()},
                        description if description is not None else (previous or {}).get("description", ""),
                        (previous or {}).get("revision"))


def repair(home, name, *, dry_run=False, workspace_sources=(), save_unchanged=True):
    from .shell_repair import Repair

    base = _base(home, name)

    def inspect():
        previous = show(home, "script:" + name, strict=True)
        script = Path(previous["path"]) / "source.sh"
        directory = _inside(home, base / "repairs" / "preview")
        operation = Repair(script, directory, dry_run, workspace_sources=workspace_sources)
        content = operation.scan(script)
        report = operation.report(changed=content != operation.originals[script],
                                  name=name, previous_revision=previous["revision"],
                                  activation=previous["activation"])
        if not dry_run and (report["changed"] or save_unchanged):
            content = operation.allocate(content)
            operation.save(report)
            if report["changed"]:
                selected = _publish(home, name, content.encode("utf-8"),
                                    {**previous["source"], "repair": report["report"]},
                                    previous["description"], previous["revision"])
                report.update(activation=selected["activation"], revision=selected["revision"])
                write_json(Path(report["report"]), report)
        return report

    if dry_run or not (base / "current.json").is_file():
        return inspect()
    with _locked(home):
        return inspect()
