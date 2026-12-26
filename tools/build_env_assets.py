"""Stage the independent environment catalog. Never install, publish or fetch resources."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and not __package__:
    # jfrecipes invokes this file with the maintainer's Python in isolated mode.
    # Always validate against the checkout, even if another Forge is installed.
    sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tools")]

from jarvis_forge import build_catalog, build_checks, builds, env_catalog, env_plans, env_recipes
from jarvis_forge import recipe_releases, release_catalog, spack_backend, unified_profiles
from jarvis_forge.build_names import app_name
from jarvis_forge.paths import component
from jarvis_forge.storage import ForgeError, digest, read_json

if __package__:
    from . import build_project_assets, build_recipe_assets
else:
    import build_project_assets
    import build_recipe_assets


def offline_indexes(directory, *, build_source=ROOT / "builds", recipe_source=ROOT / "recipes"):
    """Use non-numeric revisions so no real release can satisfy the sample by accident."""
    projects = build_project_assets.build("offline-builds", directory / "builds", source=build_source,
                                          base_url=(directory / "builds").resolve().as_uri())
    build_recipe_assets.build("offline-recipes", directory / "recipes", source=recipe_source)
    return projects, read_json(directory / "recipes/recipes.json")


def _builds(index, source):
    release_catalog.check_index(index, rows="builds", kind="build", command="jforge build update")
    rows, catalog = {}, {}
    for row in index["builds"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ForgeError("Invalid build identifier in the build index.")
        name = app_name(component(row["id"]))
        if name in rows:
            raise ForgeError(f"Ambiguous build name in build index: {name}")
        rows[name] = row
    for file in sorted(source.glob("*.yaml")):
        node = builds.load(file)
        name = app_name(node["config"]["id"])
        if name in catalog:
            raise ForgeError(f"Duplicate build source for {name}.")
        if name in rows:
            catalog[name] = node
    return rows, catalog


def _revision(node, row):
    scripts = {item["path"]: item["sha256"] for item in node["card_sources"] if "script_id" in item}
    published = {item["path"]: item["sha256"] for item in build_catalog.resources(row)}
    if (node["config"]["id"] != row["id"] or node["raw_sha256"] != row.get("sha256")
            or scripts != published):
        raise ForgeError(f"Build or companion scripts differ from the build index: {row['id']}")
    if "platforms" in row and row["platforms"] != node["config"].get("platforms"):
        raise ForgeError(f"Build platform metadata does not match the recipe: {row['id']}")
    return row.get("revision")


def _requirements(recipe, rows, catalog, native, packages):
    """Use the install solver for versions, parameters, exclusions and transitive builds."""
    choices = env_plans.catalog_choices(recipe, catalog)
    revisions = {name: _revision(choice.node, rows[name]) for name, choice in sorted(choices.items())}
    required = {"requires_builds": revisions} if revisions else {}
    presets, specs = unified_profiles.presets(), set()
    for profile in recipe.profiles:
        target = presets[profile]
        backend, platform = target["backend"], target["platform"]
        direct = env_recipes.packages(recipe, backend)
        if backend == "spack":
            specs.update(direct.values())
        for name, choice in choices.items():
            node = choice.node
            problems = build_checks.recipe(node, {"name": profile, "toolchain": {}}, backend, platform=platform)
            if problems:
                raise ForgeError(f"{recipe.name} on {profile}: {problems[0][0]}")
            specs.update(spack_backend.name_of(spec) for spec in env_plans._specs(node))
    if needed := specs & packages:
        recipe_releases.check_manifest(native)
        available = native.get("packages")
        if (not isinstance(available, list) or not all(isinstance(item, str) for item in available)
                or not needed.issubset(available)):
            raise ForgeError(f"{recipe.name} requires package recipes for {', '.join(sorted(needed))}.")
        required["requires_recipes"] = native["version"]
    return required, needed


def _native_files(archive, needed, packages):
    """Read the repository descriptor and consumed packages without extracting the archive."""
    root = PurePosixPath("jforge-spack-recipes/spack_repo/jforge")
    names, files = [], {}
    try:
        with tarfile.open(archive, "r:gz") as stream:
            for item in stream:
                path = PurePosixPath(item.name)
                if ".." in path.parts or path.is_absolute() or not (item.isfile() or item.isdir()):
                    raise ForgeError(f"Unexpected native archive entry: {item.name}")
                if item.isdir() or not path.is_relative_to(root):
                    continue
                key = path.relative_to(root)
                if len(key.parts) >= 3 and key.parts[0] == "packages":
                    name = key.parts[1].replace("_", "-")
                    if len(key.parts) == 3 and key.name == "package.py":
                        names.append(name)
                    if name not in needed:
                        continue
                if key in files:
                    raise ForgeError(f"Duplicate native archive entry: {key}")
                checksum = hashlib.sha256()
                with stream.extractfile(item) as file:
                    for chunk in iter(lambda: file.read(1024 * 1024), b""):
                        checksum.update(chunk)
                files[key] = checksum.hexdigest()
    except (tarfile.TarError, EOFError) as error:
        raise ForgeError(f"Cannot read native recipe archive: {archive}") from error
    if sorted(names) != packages:
        raise ForgeError("The native recipe archive and index list different packages.")
    return files


def _check_native(native, needed, archive, source):
    expected = native["archive"]["sha256"]
    with TemporaryDirectory() as directory:
        local = build_recipe_assets.build("local", Path(directory), source=source)
        manifest = read_json(local.parent / "recipes.json")
        if manifest["archive"]["sha256"] == expected and native["packages"] == manifest["packages"]:
            return
        if archive is None:
            raise ForgeError("The local native archive differs from the recipe index. "
                             "Supply --recipe-archive to compare the required package sources.")
        sources = _native_files(local, needed, manifest["packages"])
        published = _native_files(archive, needed, native["packages"])
        for path in sorted(sources.keys() | published.keys()):
            if sources.get(path) != published.get(path):
                raise ForgeError(f"Native recipe differs from the indexed archive: {path}")


def build(version, output, *, source=ROOT / "envs", build_index=None, recipe_index=None, recipe_archive=None,
          build_source=ROOT / "builds", recipe_source=ROOT / "recipes", offline=False):
    """Validate the complete set before writing any asset. Write the index last."""
    component(version)
    if offline:
        if build_index is not None or recipe_index is not None or recipe_archive is not None:
            raise ForgeError("Offline samples use their own build and package indexes.")
        with TemporaryDirectory() as directory:
            build_index, recipe_index = offline_indexes(Path(directory), build_source=build_source,
                                                       recipe_source=recipe_source)
    elif build_index is None or recipe_index is None:
        raise ForgeError("Provide both resource indexes or request an offline sample.")
    if recipe_archive is not None:
        # A paired publication includes native recipes even when all environment
        # entries happen to need only built-in packages.
        archive = recipe_releases.check_manifest(recipe_index)
        if digest(recipe_archive) != archive["sha256"]:
            raise ForgeError("The native recipe archive digest differs from the recipe index.")
    rows, catalog = _builds(build_index, build_source)
    packages = {file.parent.name.replace("_", "-")
                for file in (recipe_source / "spack_repo/jforge/packages").glob("*/package.py")}
    metadata = read_json(source / "release.json")
    index = {"schema_version": metadata.get("schema_version"), "revision": version,
             "requires_forge": metadata.get("requires_forge"), "envs": []}
    release_catalog.check_index(index, rows="envs", kind="environment", command=env_catalog.UPDATE)
    assets = {}
    needed = set()
    for file in sorted(source.glob("*.yaml")):
        if file.is_symlink() or not file.is_file():
            raise ForgeError(f"Expected a regular environment recipe: {file}")
        recipe = env_recipes.load(file, official=True)
        if recipe.name != file.stem:
            raise ForgeError(f"Environment name must match its file: {file}")
        requirements, native = _requirements(recipe, rows, catalog, recipe_index, packages)
        needed.update(native)
        row = {"id": recipe.name, "revision": version, "sha256": recipe.digest,
               "profiles": list(recipe.profiles), "description": recipe.description, **requirements}
        name = env_catalog.asset_name(row)
        row["url"] = name if offline else env_catalog.INDEX_URL.rsplit("/", 1)[0] + "/" + name
        index["envs"].append(row)
        assets[name] = recipe.text.encode("utf-8")
    if not assets:
        raise ForgeError("No environment YAML files found.")
    if needed and not offline:
        _check_native(recipe_index, needed, recipe_archive, recipe_source)
    env_catalog._check_rows(index)
    assets["envs.json"] = (json.dumps(index, indent=2) + "\n").encode()
    for name in assets:
        if (output / name).exists() or (output / name).is_symlink():
            raise FileExistsError(output / name)
    output.mkdir(parents=True, exist_ok=True)
    for name, content in assets.items():
        with (output / name).open("xb") as stream:
            stream.write(content)
    return index


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--source", type=Path, default=ROOT / "envs")
    parser.add_argument("--build-source", type=Path, default=ROOT / "builds")
    parser.add_argument("--recipe-source", type=Path, default=ROOT / "recipes")
    parser.add_argument("--build-index", type=Path)
    parser.add_argument("--recipe-index", type=Path)
    parser.add_argument("--recipe-archive", type=Path, help="Check required sources in the indexed Spack archive.")
    args = parser.parse_args()
    try:
        build(args.version, args.output, offline=args.offline, source=args.source,
              build_source=args.build_source, recipe_source=args.recipe_source,
              build_index=read_json(args.build_index) if args.build_index else None,
              recipe_index=read_json(args.recipe_index) if args.recipe_index else None,
              recipe_archive=args.recipe_archive)
    except (ForgeError, OSError, ValueError) as error:
        parser.error(str(error))
    print(args.output / "envs.json")
