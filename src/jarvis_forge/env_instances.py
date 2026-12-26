"""Installed environments of one profile: records, the `default` view, state and selection.

`P/envs/NAME` holds the accepted recipe, what it is bound to and the script a
shell loads. A stored record is evidence, never a verdict: every reader compares
it with the packages, receipts and files on disk. `default` follows the direct
requests of the profile, so its record is always computed from them again.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from . import app_dependencies, env_recipes
from .package_operations import _inside
from .paths import directory_lock, named_path
from .storage import ForgeError, ForgeHome, digest, fingerprint, now, read_json, write_json, write_text

RECIPE, METADATA, ENTRY = FILES = (env_recipes.FILE, "metadata.json", "activate.sh")
# Present while the three files are being replaced; entries and readers refuse to load then.
PUBLISHING = "publishing.json"
DEFAULT = "default"
DEFAULT_FILES = tuple(f"envs/{DEFAULT}/{name}" for name in FILES)
SCRIPT = "script:"
PYTHON = ("executable", "version", "prefix", "base_prefix", "abi")
KINDS = ("default", "recipe", "script", "detached")
REPAIR = "jforge env repair"


def option(profile):
    """Commands in hints name the profile, so they work whatever is selected."""
    return f" --profile {profile.root.name}"


def directory(profile, name):
    if name != DEFAULT and (reason := env_recipes.check_name(name)):
        raise ForgeError(f"{name!r} is not an environment name. {reason}")
    return _inside(profile, named_path(profile.root / "envs", name))


def names(profile):
    """Every installed recipe environment, also those whose record is damaged."""
    parent = profile.root / "envs"
    return sorted(path.name for path in parent.glob("*")
                  if path.is_dir() and path.name != DEFAULT and not env_recipes.check_name(path.name)
                  and (path / METADATA).exists())


def exists(profile, name):
    return name in names(profile)


def summaries(profile):
    """Name each environment with its source and identity for the readable profile description."""
    rows = []
    for name in names(profile):
        try:
            record = read_json(directory(profile, name) / METADATA)
            rows.append({"name": name, "source": record["source"]["kind"], "revision": record["source"].get("revision"),
                         "identity": record["identity"]})
        except (ForgeError, KeyError, TypeError):
            rows.append({"name": name, "source": None, "revision": None, "identity": None})
    return rows


class Damaged(ForgeError):
    """A record that cannot say what its environment is bound to."""


def _damaged(profile, name, message):
    return Damaged(f"Environment {name} cannot be used: {message}",
                   hint=f"jforge env remove {name}{option(profile)}", details={"environment": name})


def _valid(record):
    resolved, owner, source = record.get("resolved"), record.get("owner"), record.get("source")
    return (
        record.get("schema_version") == 1 and record.get("kind") == "environment"
        and type(record.get("generation")) is int and isinstance(record.get("identity"), str)
        and isinstance(owner, dict) and isinstance(source, dict) and isinstance(source.get("sha256"), str)
        and isinstance(record.get("requested"), dict) and isinstance(record.get("conditions"), dict)
        and isinstance(record.get("activation"), dict) and isinstance(resolved, dict)
        and isinstance(resolved.get("packages"), dict) and isinstance(resolved["packages"].get("nodes"), list)
        and isinstance(resolved.get("apps"), list) and isinstance(resolved.get("bundles"), list)
    )


def load(base, profile, name):
    """Read one installed record after checking its shape and its owner."""
    folder = directory(profile, name)
    file = folder / METADATA
    if not folder.is_dir() or not (file.exists() or file.is_symlink()):
        raise ForgeError(f"No environment named {name} is installed in profile {profile.root.name}.",
                         hint=f"jforge env list{option(profile)}")
    if file.is_symlink() or not file.is_file():
        raise _damaged(profile, name, f"its record is not a regular file: {file}")
    try:
        record = read_json(file)
    except ForgeError as exc:
        raise _damaged(profile, name, str(exc)) from exc
    if not _valid(record) or record.get("name") != name:
        raise _damaged(profile, name, f"its record is invalid: {file}")
    owner = record["owner"]
    if owner.get("home") != str(base.root) or owner.get("root") != str(profile.root):
        raise _damaged(profile, name, f"its record belongs to {owner.get('root')}, not to {profile.root}.")
    return record


# --- what `default` contains -------------------------------------------------


def package_state(profile, data):
    """The committed package state; a profile without one has no packages."""
    file = profile.root / "packages.json"
    state = read_json(file).get(data["backend"]) if file.is_file() else None
    return state or {"roots": [], "packages": []}


def direct_roots(state):
    """Package roots that the user or a direct build asked for, not only an environment.

    Profiles written by earlier clients name no environment roots; all their roots are direct.
    """
    owned = set(state.get("environment_roots", []))
    return [spec for spec in state.get("roots", []) if spec not in owned]


def native_nodes(profile, backend, state, specs):
    """Follow the runtime dependencies of some committed package roots."""
    if not specs:
        return []
    if backend == "homebrew":
        from .homebrew_backend import closure

        return closure(state["packages"], specs)
    from .spack_backend import _requested_hashes, name_of

    lock = profile.root / "spack/spack.lock"
    try:
        wanted = list(_requested_hashes(lock, specs).values())
    except ForgeError:
        known = {row["name"]: row["hash"] for row in state["packages"] if row.get("root")}
        wanted = [known[name] for name in map(name_of, specs) if name in known]
    return app_dependencies.closure(state["packages"], wanted)[0]


def receipt_row(base, artifact_id, *, root):
    """One bound app output with the receipts that prove it."""
    file = app_dependencies.receipt_path(base, artifact_id)
    manifest = read_json(file)
    document = app_dependencies.load(base, manifest)
    from .build_names import app_name

    return {
        "name": app_name(manifest["build_id"]), "version": manifest.get("version"), "output": manifest["output"],
        "artifact_id": artifact_id, "root": root, "manifest_sha256": digest(file),
        "record_sha256": manifest["dependency_record"]["sha256"],
        "parameters": document.get("inputs", {}).get("parameters", {}),
        "external": bool(manifest.get("workspace_external")),
        "requires": [row["artifact_id"] for row in document["apps"]],
        "activation": manifest.get("activation"), "prefix": manifest.get("prefix"),
    }


def app_rows(base, roots):
    """Bind outputs and everything below them, upstream first, each output once."""
    rows, done = [], {}

    def visit(artifact_id, root):
        if artifact_id in done:
            if root:
                done[artifact_id]["root"] = True
            return
        row = receipt_row(base, artifact_id, root=root)
        done[artifact_id] = row
        for upstream in row["requires"]:
            visit(upstream, False)
        rows.append(row)

    for artifact_id in roots:
        visit(artifact_id, True)
    return rows


def package_paths(record):
    """Pair every bound package with the names from the environment down to it."""
    name, rows = record["name"], []

    def follow(nodes, roots, start):
        by_hash, by_name = {row["hash"]: row for row in nodes}, {row["name"]: row for row in nodes}
        pending = [(by_hash[key], start) for key in roots if key in by_hash]
        seen = set()
        while pending:
            node, path = pending.pop(0)
            if node["hash"] in seen:
                continue
            seen.add(node["hash"])
            step = [*path, f"{node['name']} {node['version']}"]
            rows.append((node, step))
            edges = node.get("dependencies") or node.get("node", {}).get("dependencies", [])
            pending += [(found, step) for edge in edges
                        if (found := by_hash.get(edge.get("hash")) or by_name.get(edge["name"]))]
        # A node that no request reaches is still bound; protect it as well.
        rows.extend((node, [*start, f"{node['name']} {node['version']}"]) for node in nodes if node["hash"] not in seen)

    packages = record["resolved"]["packages"]
    follow([{"external": False, **node} for node in packages["nodes"]],
           [row["hash"] for row in packages.get("requests", []) if row.get("hash")], [name])
    for bundle in record["resolved"]["bundles"]:
        follow([{"external": False, **node} for node in bundle["nodes"]],
               [row["hash"] for row in bundle.get("requests", []) if row.get("hash")], [name, bundle["name"]])
    return rows


def conditions(data):
    toolchain = data.get("toolchain") or {}
    return {"toolchain": app_dependencies.toolchain_identity(toolchain),
            "compilers": toolchain.get("drivers", {}), "python": data.get("python", {})}


def owner(base, profile, data):
    return {"home": str(base.root), "profile": profile.root.name, "root": str(profile.root),
            "backend": data["backend"], "host": data["host"], "target": data.get("target")}


def software_closure(base, profile, name, *, expected=None):
    """Packages and app artifacts this environment loads, including `default`.

    Callers use this instead of the whole profile inventory. An app that is
    enabled globally but not bound here is not part of the closure.
    """
    record = default_record(base, profile)[0] if name in {DEFAULT, "apt"} else load(base, profile, name)
    if expected is not None and record["identity"] != expected:
        raise ForgeError(f"Environment {name} changed while resolving its software.", code=1)
    names, hashes, artifacts = set(), set(), set()

    def take(nodes):
        for node in nodes:
            if node.get("name"):
                names.add(node["name"])
            if node.get("hash"):
                hashes.add(node["hash"])

    take(record["resolved"]["packages"]["nodes"])
    for bundle in record["resolved"]["bundles"]:
        take(bundle.get("nodes", []))
    for app in record["resolved"]["apps"]:
        if app.get("artifact_id"):
            artifacts.add(app["artifact_id"])
    return {"names": names, "hashes": hashes, "artifacts": artifacts}


def identity(record):
    """What a program that runs in this environment can see; nothing else changes it."""
    resolved, variables = record["resolved"], record["requested"].get("variables", {})

    def nodes(rows):
        return sorted([row["name"], row["hash"], row.get("record_sha256") or row.get("receipt_sha256"), row["prefix"]]
                      for row in rows)

    return fingerprint({
        "owner": {key: record["owner"].get(key) for key in ("home", "root", "backend", "target")},
        "packages": nodes(resolved["packages"]["nodes"]),
        "modifications": resolved["packages"].get("modifications", []),
        "apps": sorted([row["artifact_id"], row["manifest_sha256"], row["record_sha256"]] for row in resolved["apps"]),
        "bundles": sorted([row["name"], row["recipe_sha256"], nodes(row["nodes"])] for row in resolved["bundles"]),
        "variables": variables, "conditions": record["conditions"],
    })


def default_record(base, profile, data=None):
    """Describe `default` from the direct requests of the profile. Nothing is written."""
    from . import unified_profiles as profiles

    data = data or profiles.record(profile)
    state, problems = package_state(profile, data), []
    specs = direct_roots(state)
    apps = [row for row in data.get("apps", []) if row.get("enabled", True) and not row.get("external")]
    try:
        nodes = native_nodes(profile, data["backend"], state, specs)
    except ForgeError as exc:
        nodes = []
        problems.append(str(exc))
    rows = []
    for app in apps:
        try:
            rows += [row for row in app_rows(base, [app["artifact_id"]])
                     if row["artifact_id"] not in {known["artifact_id"] for known in rows}]
        except (ForgeError, KeyError) as exc:
            problems.append(f"{app['name']} {app.get('version')}: {exc}")
    requested = {"profiles": [profile.root.name], "packages": list(specs),
                 "apps": [{"name": app["name"], "version": app.get("version"), "set": {}} for app in apps],
                 "exclude": [], "variables": {}}
    text = "# Written by jforge from the direct apt and build requests of this profile.\n" + env_recipes.dump({
        "schema_version": 1, "kind": "environment", "name": DEFAULT,
        "packages": requested["packages"],
        "apps": [{"name": row["name"], "version": row["version"]} for row in requested["apps"]]})
    record = {
        "schema_version": 1, "kind": "environment", "name": DEFAULT, "generation": 0,
        "owner": owner(base, profile, data),
        "source": {"kind": "builtin", "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(), "request": fingerprint(requested)},
        "requested": requested,
        "resolved": {"packages": {"requests": [{"request": spec} for spec in specs], "nodes": nodes},
                     "apps": rows, "bundles": []},
        "conditions": conditions(data), "activation": {"format": 1, "entry": str(profile.root / ENTRY)},
        "unresolved": problems,
    }
    record["identity"] = identity(record)
    stored = profile.root / "envs" / DEFAULT / METADATA
    if stored.is_file() and not stored.is_symlink():
        try:
            saved = read_json(stored)
        except ForgeError:
            saved = {}
        if type(saved.get("generation")) is int:
            record["generation"] = saved["generation"] + (saved.get("identity") != record["identity"])
            record["created_at"] = saved.get("created_at")
    return record, text


DEFAULT_ENTRY = """#!/usr/bin/env bash
# Managed by Jarvis-Forge. The default environment of a profile is the profile entry.
source {entry} || return $?
return 0
"""


def sync_default(profile):
    """Write the `default` record after a committed change; equal content is left alone."""
    import shlex
    from . import unified_profiles as profiles

    data = profiles.record(profile)
    if not data or not (profile.root / "packages.json").is_file():
        return
    base = profiles.base_home(profile)
    record, text = default_record(base, profile, data)
    folder = directory(profile, DEFAULT)
    entry = DEFAULT_ENTRY.format(entry=shlex.quote(str(profile.root / ENTRY)))
    stored = read_json(folder / METADATA) if (folder / METADATA).is_file() else {}
    for file, content in ((folder / RECIPE, text), (folder / ENTRY, entry)):
        if not file.is_file() or file.read_text(encoding="utf-8") != content:
            write_text(file, content)
    if {key: stored.get(key) for key in record} != record:
        record["generation"] = max(record["generation"], 1)
        record["created_at"] = stored.get("created_at") or now()
        write_json(folder / METADATA, {**record, "updated_at": now()})


# --- does a record still hold ------------------------------------------------


def _problem(part, state, message, hint, path=(), **more):
    return {"part": part, "state": state, "message": message, "hint": hint,
            "repairable": hint is not None and hint.startswith(REPAIR), "dependency_path": list(path), **more}


def _check_nodes(backend, nodes):
    for node in nodes:
        if backend == "homebrew":
            from .homebrew_backend import check_keg

            check_keg(node)
        else:
            app_dependencies.check_package(node)


def binding_problems(base, profile, record, *, verified=None):
    """Compare the packages, apps and conditions of one record with the disk."""
    from . import builds, unified_profiles as profiles

    name, rows = record["name"], []
    again = f"jforge env install {name}{option(profile)}"
    data = profiles.record(profile)
    current, saved = conditions(data), record["conditions"]
    if record["owner"].get("backend") != data["backend"] or record["owner"].get("target") != data.get("target"):
        rows.append(_problem("profile", "stale", "The package backend or CPU target of the profile changed.", again))
    changed = [key for key in PYTHON if saved.get("python", {}).get(key) != current["python"].get(key)]
    if changed:
        rows.append(_problem(
            "python", "stale", f"It was prepared for Python {saved.get('python', {}).get('executable')}; "
            f"the profile now uses {current['python'].get('executable')}.", again, ["python"]))
    if saved.get("toolchain") != current["toolchain"] or saved.get("compilers") != current["compilers"]:
        rows.append(_problem("tools", "stale", "The build tools of the profile changed.", again, ["tools"]))
    for part, title, nodes in (
        ("packages", "the request", record["resolved"]["packages"]["nodes"]),
        *(("app", row["name"], row["nodes"]) for row in record["resolved"]["bundles"]),
    ):
        try:
            _check_nodes(data["backend"], nodes)
        except ForgeError as exc:
            path = getattr(exc, "path", [])
            rows.append(_problem(part, "stale", str(exc), again, [name, *([title] if part == "app" else []), *path]))
    verified = {} if verified is None else verified
    for row in record["resolved"]["apps"]:
        if not row["root"]:
            continue  # A root proves everything below it.
        label = f"{row['name']} {row['version']}"
        file = app_dependencies.receipt_path(base, row["artifact_id"])
        try:
            builds.artifact(base, row["artifact_id"], _verified=verified)
            for bound in _below(record, row):
                if digest(app_dependencies.receipt_path(base, bound["artifact_id"])) != bound["manifest_sha256"]:
                    raise ForgeError(f"{bound['name']} {bound['version']} was built again after this environment was installed.")
        except (ForgeError, OSError) as exc:
            lost = not file.is_file()
            rows.append(_problem("app", "stale", f"{label} is no longer installed." if lost else f"{label}: {exc}",
                                 again, [name, label, *getattr(exc, "path", [])]))
    return rows


def _below(record, row):
    known = {item["artifact_id"]: item for item in record["resolved"]["apps"]}
    pending, seen = [row["artifact_id"]], {}
    while pending:
        key = pending.pop(0)
        if key in seen or key not in known:
            continue
        seen[key] = known[key]
        pending += known[key]["requires"]
    return list(seen.values())


def file_problems(base, profile, record):
    """Compare the three managed files with the record.

    The entry may leave out search directories that are gone; `env repair` writes it so.
    """
    from . import unified_profiles as profiles

    name, folder, rows = record["name"], directory(profile, record["name"]), []
    repair = f"{REPAIR} {name}{option(profile)}"
    if (folder / PUBLISHING).exists():
        rows.append(_problem("record", "broken", "An update of this environment was interrupted.",
                             f"jforge env install {name}{option(profile)}"))
    recipe = folder / RECIPE
    if recipe.is_symlink() or not recipe.is_file():
        rows.append(_problem("recipe", "broken", f"The accepted recipe is missing: {recipe}", repair))
    elif digest(recipe) != record["source"]["sha256"]:
        rows.append(_problem(
            "recipe", "broken", f"The accepted recipe was edited: {recipe}. Forge keeps your text.",
            f"Copy {recipe} to a directory of your own and install it from there, then run {repair}."))
    entry = folder / ENTRY
    try:
        from .profile_entry import environment_text

        accepted = [environment_text(base, profile, profiles.record(profile), record, pruned=pruned) for pruned in (False, True)]
    except ForgeError as exc:
        rows.append(_problem("entry", "broken", str(exc), exc.hint))
        return rows
    if entry.is_symlink() or not entry.is_file() or entry.read_text(encoding="utf-8") not in accepted:
        rows.append(_problem("entry", "broken", f"The activation entry is missing or modified: {entry}", repair))
    return rows


def problems(base, profile, name, *, verified=None):
    """Everything that stops one environment from loading. Nothing is written or run."""
    from . import profile_entry, unified_profiles as profiles

    if name == DEFAULT:
        return [{"state": "broken", "dependency_path": [], **row}
                for row in profile_entry.problems(base, profile, profiles.record(profile))]
    record = load(base, profile, name)
    bound = binding_problems(base, profile, record, verified=verified)
    return bound + file_problems(base, profile, record)


def target(home):
    """The profile that plain names refer to, or None before one exists."""
    from .apt_profiles import active_home
    from .unified_profiles import record

    profile = active_home(home)
    return profile if record(profile) else None


def handoff(base, profile, name):
    """The one check before an entry is selected, printed or given to a shell. It reads files only."""
    import os
    from . import profile_entry, unified_profiles as profiles

    data = profiles.record(profile)
    if name == DEFAULT:
        profile_entry.handoff(base, profile, data)
        return profile.root / ENTRY
    load(base, profile, name)
    profiles.verify(profile, data)
    profiles.validate_python(data, os.environ)
    require(base, profile, name)
    return directory(profile, name) / ENTRY


def require(base, profile, name):
    if rows := problems(base, profile, name):
        raise ForgeError(
            f"Environment {name} of profile {profile.root.name} cannot be loaded:\n"
            + "\n".join("- " + row["message"] for row in rows),
            hint="\n".join(dict.fromkeys(row["hint"] for row in rows if row["hint"])) or None,
            details={"problems": rows})


def state(rows):
    if not rows:
        return "ready"
    return "broken" if any(row["state"] == "broken" for row in rows) else "stale"


def describe(base, profile, name, *, verified=None, details=False):
    """One row for lists and details; a damaged record becomes a broken row."""
    folder = directory(profile, name)
    row = {"kind": DEFAULT if name == DEFAULT else "recipe", "name": name, "profile": profile.root.name,
           "source": "builtin" if name == DEFAULT else None, "revision": None, "status": "broken", "reason": None,
           "path": str(profile.root / ENTRY if name == DEFAULT else folder / ENTRY), "description": ""}
    try:
        record = default_record(base, profile)[0] if name == DEFAULT else load(base, profile, name)
        found = problems(base, profile, name, verified=verified)
    except ForgeError as exc:
        return {**row, "reason": str(exc), "problems": [_problem("record", "broken", str(exc), exc.hint)]}
    row.update(source=record["source"]["kind"], revision=record["source"].get("revision"), status=state(found),
               reason=found[0]["message"] if found else None, problems=found,
               generation=record["generation"], identity=record["identity"], description=record.get("description", ""))
    if name == DEFAULT:
        row["description"] = "Direct apt and build requests"
    if details:
        row.update({key: record[key] for key in ("owner", "requested", "resolved", "conditions")},
                   origin=record["source"], created_at=record.get("created_at"), updated_at=record.get("updated_at"))
    return row


# --- sources -----------------------------------------------------------------


def ownership(base, profile, path):
    """Say who owns a recipe or script path; only managed files are ever replaced or deleted."""
    path = Path(path).resolve()
    home, root = base.root.resolve(), profile.root.resolve() if profile else None
    if root and path.is_relative_to(root / "envs"):
        return "managed"
    if root and path.is_relative_to(root / "src/envs"):
        return "working-copy"
    if path.is_relative_to(home / "environments") or path.is_relative_to(home / "env"):
        return "script"
    if path.is_relative_to(home / "envs"):
        return "catalog"
    return "external"


def check_source(profile, record, source):
    """An installed name keeps its source; replacing it is always an explicit step."""
    previous, name = record["source"], record["name"]
    if previous["kind"] == source["kind"] and (source["kind"] == "official" or previous.get("path") == source["path"]):
        if (source["kind"] == "project" and "binding" in previous
                and previous["binding"] != source.get("binding")):
            raise ForgeError(f"Environment {name} already belongs to {previous['binding']}. "
                             "Use distinct record, plan and tool names.")
        return
    own = str(profile.root / "src/envs" / name / env_recipes.FILE)
    if source["kind"] == "local" and source["path"] == own:
        return  # The editable copy that Forge gave out for exactly this environment.

    def place(row):
        return row["path"] if row["kind"] != "official" else f"the official catalog (revision {row.get('revision')})"

    raise ForgeError(
        f"Environment {name} is installed from {place(previous)}. This request reads {place(source)}.",
        hint=f"Give the recipe another name, or run jforge env remove {name}{option(profile)} first.",
        details={"environment": name, "installed_source": previous, "requested_source": source})


# --- names and selection -----------------------------------------------------


def script_exists(base, name):
    return (base.root / "environments" / name / "current.json").is_file()


def profiles_with(base, name):
    from . import unified_profiles as profiles

    return [scope.root.name for scope, _ in profiles._instances(base) if exists(scope, name)]


def check_new_script(base, name):
    """A script may not take a name that already means something else."""
    if name == DEFAULT:
        raise ForgeError("default is the package environment of every profile; choose another name.")
    if used := profiles_with(base, name):
        raise ForgeError(f"Profile {used[0]} already has an environment named {name}; choose another name.")


def check_new_recipe(base, name):
    if script_exists(base, name):
        raise ForgeError(f"A shell script is already registered as {name}. It stays as it is.",
                         hint="Give the recipe another name.")


def resolve(base, profile, reference):
    """Turn a name into (kind, name); a name with two meanings is refused, never guessed."""
    if reference.startswith(SCRIPT):
        return "script", reference[len(SCRIPT):]
    if reference in {DEFAULT, "apt"}:  # Saved data and cards of earlier clients say apt.
        return DEFAULT, DEFAULT
    recipe = profile is not None and profile.root.is_dir() and exists(profile, reference)
    script = script_exists(base, reference)
    if recipe and script:
        raise ForgeError(f"{reference} names both an environment of profile {profile.root.name} and a shell script.",
                         hint=f"Use {SCRIPT}{reference} for the script, or rename one of them.")
    return ("recipe" if recipe else "script"), reference


def _legacy_choice(home, *, profile):
    """Read the selection file of earlier clients. No file means the packages of the profile."""
    file = home.root / "env/selection.json"
    if not file.is_file():
        return {"type": DEFAULT, "name": DEFAULT} if profile else {"type": None, "name": None}
    value = read_json(file)
    if value.get("schema_version") != 1 or not (value.get("detached") is True or isinstance(value.get("name"), str)):
        raise ForgeError(f"Invalid environment selection: {file}")
    if value.get("detached") is True:
        return {"type": "detached", "name": None}
    if value["name"] in {"apt", DEFAULT}:
        return {"type": DEFAULT, "name": DEFAULT}
    return {"type": "script", "name": value["name"]}


def choice(base):
    """Return the saved choice of this host: type, name and profile.

    The type is default, recipe, script or detached. None means that nothing was
    ever chosen here. Whether the choice can still be loaded is a separate question.
    """
    from . import unified_profiles as profiles

    base = profiles.base_home(base)
    row = profiles.selection(base)
    if row is None:
        return {**_legacy_choice(base, profile=False), "profile": None}
    saved = row.get("environment")
    if saved is None:
        saved = _legacy_choice(profiles._scoped_home(base, "profiles", row["id"]), profile=True)
    elif (not isinstance(saved, dict) or saved.get("type") not in KINDS
          or (saved["type"] != "detached" and not isinstance(saved.get("name"), str))):
        raise ForgeError(f"Invalid environment selection: {profiles.selection_path(base)}", hint="jforge env use default")
    return {"type": saved["type"], "name": saved.get("name"), "profile": row["id"]}


def choose(base, kind, name=None, *, check=None):
    """Save the choice of this host; `check` runs under the locks, before anything is written."""
    from . import unified_profiles as profiles

    base = profiles.base_home(base)
    value = {"type": kind, "name": None if kind == "detached" else name}
    with directory_lock(base.root / "profiles", ".profiles.lock"):
        row = profiles.selection(base)
        if check:
            check()
        if row is None:
            # Scripts also work before any profile exists.
            record = {"detached": True} if kind == "detached" else {"name": "apt" if kind == DEFAULT else name}
            write_json(base.root / "env/selection.json", {"schema_version": 1, **record})
        else:
            profiles.save_choice(base, row["id"], value)
    return value


def users(base, profile, name):
    """Saved host rows that still choose one environment, with the hosts they belong to."""
    from . import unified_profiles as profiles

    index = profiles._selection_index(base)
    current = profiles._machine(profiles.host())  # The next choice of this host replaces all its rows.
    return [{"host": key, "current": isinstance(row.get("host"), dict) and profiles._machine(row["host"]) == current}
            for key, row in (index or {}).get("hosts", {}).items()
            if isinstance(row, dict) and row.get("id") == profile.root.name
            and (row.get("environment") or {}) == {"type": "recipe", "name": name}]
