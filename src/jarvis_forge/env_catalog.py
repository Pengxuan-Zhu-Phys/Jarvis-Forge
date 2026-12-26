"""Official environment recipes: their own index, cache and editable copies.

The index keeps every entry of the Release. Hosts that share one Forge home see
different entries, so filtering happens when the index is read. Queries use the
verified local copy only; `update` and the first `acquire` open connections.
"""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import unquote, urlsplit

from . import env_recipes
from .build_names import app_name
from .package_operations import _inside, operation
from .paths import component, directory_lock, named_path, object_path, semantic_name, temporary_directory
from .release_catalog import SHA256, cache_asset, download_asset, download_index, meets
from .storage import ForgeError, digest, now, read_json, write_json

INDEX_URL = "https://github.com/Pengxuan-Zhu-Phys/Jarvis-Forge/releases/download/envs/envs.json"
UPDATE = "jforge env update"


def _index_file(home):
    return home.root / "envs/catalog/index.json"


def index(home):
    """Return the verified index, or None before the first update."""
    file = _index_file(home)
    if file.is_symlink():
        raise ForgeError(f"The environment index must not be a symbolic link: {file}")
    return read_json(file) if file.is_file() else None


def entries(home):
    return (index(home) or {}).get("envs", [])


def _profiles(home):
    """Profiles whose recipes can matter here: the given one, else every one of this platform."""
    from .unified_profiles import host, presets

    platform = host()["platform"]
    return [name for name, row in presets().items() if row["platform"] == platform]


def _preset(profile):
    from .unified_profiles import record

    data = record(profile) if profile else None
    return (data.get("preset") or data["name"]) if data else None


def visible(home, profile=None):
    """List the official recipes for one profile, or for this platform without a profile."""
    accepted = {preset} if (preset := _preset(profile)) else set(_profiles(home))
    return [row for row in entries(home) if accepted & set(row["profiles"])]


def search(home, term, profile=None):
    term = term.lower()
    return [row for row in visible(home, profile)
            if term in row["id"].lower() or term in row.get("description", "").lower()]


def asset_name(row):
    return f"{row['id']}-{row['revision']}-{row['sha256'][:12]}.yaml"


def _asset_url(index_url, row):
    """Remote assets share the release URL. Local samples stay beside their index."""
    source = urlsplit(index_url)
    name = asset_name(row)
    if source.scheme == "https" and row["url"] == index_url.rsplit("/", 1)[0] + "/" + name:
        return row["url"]
    if source.scheme == "file" and source.netloc in {"", "localhost"}:
        parent = Path(unquote(source.path)).resolve().parent
        file = parent / name
        if row["url"] in (name, file.as_uri()) and not file.is_symlink():
            return file.as_uri()
        raise ForgeError(f"The Release index does not describe environment {row['id']} correctly. "
                         f"Expected a local asset named {name} beside the index.")
    raise ForgeError(f"Invalid asset URL for environment {row['id']}.")


def _requirements(row):
    return {key: row[key] for key in ("requires_builds", "requires_recipes") if key in row}


def _check_rows(value):
    """Check the shape of every index row before anything is downloaded."""
    from .unified_profiles import presets

    known, seen = presets(), set()
    if not isinstance(value.get("revision"), str) or not value["revision"].strip():
        raise ForgeError("The environment Release index requires a revision.")
    if not isinstance(value.get("requires_forge"), str) or not value["requires_forge"].strip():
        raise ForgeError("Missing or blank requires_forge in the environment Release index.")
    for row in value["envs"]:
        name = row.get("id") if isinstance(row, dict) else None
        if reason := env_recipes.check_name(name):
            raise ForgeError(f"Invalid environment name in the Release index: {name!r}. {reason}")
        if name in seen:
            raise ForgeError(f"The Release index lists environment {name} twice.")
        seen.add(name)
        component(row.get("revision") if isinstance(row.get("revision"), str) else "")
        if (not isinstance(row.get("sha256"), str) or not SHA256.fullmatch(row["sha256"])
                or not isinstance(row.get("url"), str)):
            raise ForgeError(f"Environment {name} requires a url and a SHA-256 in the Release index.")
        if not isinstance(row.get("description"), str):
            raise ForgeError(f"Invalid description for environment {name}.")
        profiles = row.get("profiles")
        if (not isinstance(profiles, list) or not profiles
                or any(not isinstance(item, str) or item not in known for item in profiles)
                or len(profiles) != len(set(profiles))):
            raise ForgeError(f"Invalid supported profiles for environment {name}.")
        builds = row.get("requires_builds", {})
        if not isinstance(builds, dict) or not all(
            env_recipes.APP.fullmatch(key) and key == app_name(key) and isinstance(item, str) and item.strip()
            for key, item in builds.items()
        ):
            raise ForgeError(f"Invalid requires_builds for environment {name}.")
        native = row.get("requires_recipes")
        if "requires_recipes" in row and (not isinstance(native, str) or not native.strip()):
            raise ForgeError(f"Invalid requires_recipes for environment {name}.")


def _cached(home, row, *, create=False):
    """Return the cached file of one index row. A revision never changes its content."""
    parent = home.root / "envs/recipes"
    directory = parent / semantic_name(row["id"], row["revision"])
    _inside(home, directory)
    marker = directory / "metadata.json"
    identity = {"kind": "environment", "sha256": row["sha256"], **_requirements(row)}
    if marker.is_file() and read_json(marker).get("identity") != identity:
        raise ForgeError(
            f"The official catalog changed environment {row['id']} without a new revision ({row['revision']}).",
            hint="The earlier recipe stays in use. Report this to the catalog maintainer.",
        )
    if not create:  # Another process can be creating this directory; only its record makes it valid.
        return directory / env_recipes.FILE if marker.is_file() else None
    return object_path(parent, row["id"], identity, create=True, version=row["revision"]) / env_recipes.FILE


def _verify_recipe(file, row):
    recipe = env_recipes.load(file, official=True)
    if recipe.name != row["id"] or sorted(recipe.profiles) != sorted(row["profiles"]) \
            or recipe.description != row.get("description", ""):
        raise ForgeError(f"The Release index does not describe environment {row['id']} correctly.")
    return recipe


def update(home, url=INDEX_URL):
    """Refresh the index and every changed recipe; a failure keeps the previous catalog."""
    home.require_initialized()
    with operation(home, "env-catalog-update", {"source": url}) as (logs, result):
        with temporary_directory(logs, "stage-recipes") as directory:
            staged = Path(directory)
            value = download_index(url, staged / "index.json", logs / "index", rows="envs", kind="environment",
                                   command=UPDATE)
            _check_rows(value)
            files = {}
            for row in value["envs"]:
                asset_url = _asset_url(url, row)
                cached = _cached(home, row)
                if cached and cached.is_symlink():
                    raise ForgeError(f"The environment cache must not be a symbolic link: {cached}")
                if cached and cached.is_file() and digest(cached) == row["sha256"]:
                    _verify_recipe(cached, row)
                    continue
                name = row["id"]
                folder = staged / name
                folder.mkdir()
                files[name] = download_asset(asset_url, folder / env_recipes.FILE, logs / ("recipe-" + name),
                                             row["sha256"], ("Environment", name))
                _verify_recipe(files[name], row)
            with directory_lock(home.root / "envs/catalog", ".lock"):
                before = index(home) or {}
                changed = any(before.get(key) != value[key] for key in ("envs", "requires_forge"))
                if before.get("revision") == value["revision"] and changed:
                    raise ForgeError(
                        f"The official catalog changed without a new revision ({value['revision']}).",
                        hint="The earlier catalog stays in use. Report this to the catalog maintainer.")
                for row in value["envs"]:
                    if row["id"] in files:
                        destination = _cached(home, row, create=True)
                        if destination.is_file() and digest(destination) != row["sha256"]:
                            destination.unlink()  # A damaged cache file; its checked replacement is at hand.
                        cache_asset(files[row["id"]], destination, row["sha256"], "environment")
                write_json(_index_file(home), {**value, "source": url, "updated_at": now()})
        old = {row["id"]: row["revision"] for row in before.get("envs", [])}
        new = {row["id"]: row["revision"] for row in value["envs"]}
        shown = {row["id"] for row in visible(home)}
        result.update(
            source=url, revision=value["revision"], path=str(_index_file(home)), changed=changed,
            added=sorted(set(new) - set(old)), removed=sorted(set(old) - set(new)),
            updated=sorted(name for name in set(new) & set(old) if new[name] != old[name]),
            excluded={row["id"]: row["profiles"] for row in value["envs"] if row["id"] not in shown})
        return result


def entry(home, name, profile=None):
    """Return one index row for this profile; explain why a name cannot be used."""
    if reason := env_recipes.check_name(name):
        raise ForgeError(f"{name!r} is not an environment name. {reason}")
    value = index(home)
    if value is None:
        raise ForgeError("No official environment catalog is cached.", hint=UPDATE)
    row = next((row for row in value["envs"] if row["id"] == name), None)
    if row is None:
        raise ForgeError(f"No official environment is named {name}.",
                         hint=f"jforge env list --available\n{UPDATE}")
    accepted = [preset] if (preset := _preset(profile)) else _profiles(home)
    if not set(accepted) & set(row["profiles"]):
        raise ForgeError(
            f"Environment {name} supports profiles {', '.join(row['profiles'])}. "
            + (f"The selected profile is {accepted[0]}." if preset else "This host supports " + ", ".join(accepted) + "."),
            details={"supported_profiles": row["profiles"]})
    return row


def recipe(home, row):
    """Read one official recipe from the cache after comparing it with the index."""
    file = _cached(home, row)
    if file is None or file.is_symlink() or not file.is_file() or digest(file) != row["sha256"]:
        raise ForgeError(f"The cached recipe of environment {row['id']} is missing or modified.", hint=UPDATE)
    return _verify_recipe(file, row)


def acquire(home, name, profile=None):
    """Return the official (recipe, row) of a name; only a missing cache is downloaded."""
    current = index(home)
    if current is None:
        update(home)
    row = entry(home, name, profile)
    file = _cached(home, row)
    if file is None or not file.is_file():
        update(home, (current or {}).get("source", INDEX_URL))
        row = entry(home, name, profile)
    return recipe(home, row), row


def check_resources(home, profile, row):
    """Check that the build and package catalogs are new enough for an official recipe."""
    from . import build_catalog, recipe_releases

    used, missing, commands = {"builds": {}}, [], []
    requirements = row.get("requires_builds", {})
    builds = {app_name(item["id"]): item["revision"] for item in build_catalog.entries(home)} if requirements else {}
    for name, required in requirements.items():
        actual = builds.get(app_name(name))
        used["builds"][app_name(name)] = actual
        if actual is None or not meets(actual, required):
            missing.append(f"build recipe {app_name(name)} {required} (cached: {actual or 'none'})")
            commands.append("jforge build update")
    if required := row.get("requires_recipes"):
        actual = (recipe_releases.current(profile) or {}).get("version")
        used["recipes"] = actual
        if actual is None or not meets(actual, required):
            missing.append(f"package recipes {required} (cached: {actual or 'none'})")
            commands.append("jforge apt update")
    if missing:
        raise ForgeError(f"Environment {row['id']} needs " + " and ".join(missing) + ".",
                         hint="\n".join(dict.fromkeys(commands)))
    return used


def work_directory(profile, name):
    """The place of the editable copy that belongs to one profile."""
    return _inside(profile, named_path(profile.root / "src/envs", name))


def working_copy(profile, name):
    """Return the editable copy of a name with its recorded origin, or None."""
    directory = work_directory(profile, name)
    file, marker = directory / env_recipes.FILE, directory / "metadata.json"
    if not file.is_file() or file.is_symlink():
        return None
    record = read_json(marker) if marker.is_file() and not marker.is_symlink() else {}
    return {"path": str(file), "name": name, "record": record,
            "edited": digest(file) != record.get("source", {}).get("sha256")}


def _write_new(file, content):
    """Create one file; an existing file, even a new one, is never replaced."""
    file.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        file.unlink(missing_ok=True)
        raise


def _occupied(file, content, name, hint):
    """Compare an existing target; return True when it already has this content."""
    if not (file.exists() or file.is_symlink()):
        return False
    if file.is_symlink() or not file.is_file():
        raise ForgeError(f"{file} is not a regular file. Nothing was written.", hint=hint)
    if file.read_bytes() != content:
        raise ForgeError(f"{file} differs from the official recipe of {name}. Your file is kept.", hint=hint)
    return True


def fetch(home, profile, name, directory=None, *, dry_run=False):
    """Give the user an editable copy of an official recipe; never change an existing one."""
    row = acquire(home, name, profile)[1]
    content = _cached(home, row).read_bytes()
    option = f" --profile {profile.root.name}" if profile else ""
    if directory is not None:
        folder = Path(directory).expanduser().absolute()
        if folder.exists() and not folder.is_dir():
            raise ForgeError(f"Not a directory: {folder}")
        folder = folder.resolve()
        if folder.is_relative_to(home.root.resolve()):
            raise ForgeError(f"{folder} belongs to Forge. Choose a project directory of your own.")
        file = folder / env_recipes.FILE
    elif profile is None:
        raise ForgeError("No profile is selected, so there is no place for an internal copy.",
                         hint=f"jforge env fetch {name} ./{name}")
    else:
        file = work_directory(profile, name) / env_recipes.FILE
    present = _occupied(file, content, name, f"jforge env fetch {name} ./{name}-new{option}")
    source = {"kind": "official", "name": name, "revision": row["revision"], "sha256": row["sha256"],
              **_requirements(row)}
    if not present and not dry_run:
        _write_new(file, content)
    if directory is None and not dry_run:
        marker = file.parent / "metadata.json"
        if not marker.is_file() or read_json(marker).get("source") != source:
            write_json(marker, {"schema_version": 1, "kind": "environment-source", "name": name,
                                "profile": profile.root.name, "source": source, "created_at": now()})
    install = f"jforge env install {name if directory is None else file.parent}{option}"
    return {"environment": name, "source": source["kind"], "revision": row["revision"], "path": str(file),
            "changed": not present, "dry_run": dry_run, "next": install}


def source(home, profile, reference):
    """Decide where the recipe of one install reference comes from.

    A path is always the user's own definition. A name uses the editable copy of
    this profile first, then the verified catalog, and never the current directory.
    """
    if env_recipes.is_path(reference):
        value = env_recipes.load(reference)
        return value, {"kind": "local", "path": value.origin}
    if reason := env_recipes.check_name(reference):
        raise ForgeError(f"{reference!r} is not an environment name. {reason}")
    if copy := working_copy(profile, reference):
        value = env_recipes.load(copy["path"])
        if value.name != reference:
            raise ForgeError(f"The editable copy of {reference} now has the name {value.name}: {copy['path']}",
                             hint=f"jforge env install {Path(copy['path']).parent}")
        recorded = copy["record"].get("source", {})
        if not copy["edited"] and recorded.get("kind") == "official":
            row = next((row for row in entries(home) if row["id"] == reference
                        and all(row[key] == recorded.get(key) for key in ("revision", "sha256"))), None)
            resources = check_resources(home, profile, row or {**recorded, "id": reference})
            return value, {**recorded, "path": copy["path"], "resources": resources}
        return value, {"kind": "local", "path": copy["path"]}
    value, row = acquire(home, reference, profile)
    return value, {"kind": "official", "name": reference, "revision": row["revision"], "sha256": row["sha256"],
                   "path": str(_cached(home, row)), "resources": check_resources(home, profile, row)}
