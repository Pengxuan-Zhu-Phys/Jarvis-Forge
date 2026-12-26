"""Stage the independent environment catalog. Never install, publish or fetch resources."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from jarvis_forge import build_catalog, build_checks, builds, env_catalog, env_plans, env_recipes
from jarvis_forge import recipe_releases, release_catalog, spack_backend, unified_profiles
from jarvis_forge.build_names import app_name
from jarvis_forge.paths import component
from jarvis_forge.storage import ForgeError, read_json

ROOT = Path(__file__).resolve().parents[1]


def offline_indexes(directory):
    """Use non-numeric revisions so no real release can satisfy the sample by accident."""
    if __package__:
        from . import build_project_assets, build_recipe_assets
    else:
        import build_project_assets
        import build_recipe_assets

    projects = build_project_assets.build("offline-builds", directory / "builds",
                                          base_url=(directory / "builds").resolve().as_uri())
    build_recipe_assets.build("offline-recipes", directory / "recipes")
    return projects, read_json(directory / "recipes/recipes.json")


def _builds(index):
    release_catalog.check_index(index, rows="builds", kind="build", command="jforge build update")
    rows, catalog = {}, {}
    for row in index["builds"]:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ForgeError("Invalid build identifier in the build index.")
        name = app_name(component(row["id"]))
        if name in rows:
            raise ForgeError(f"Ambiguous build name in build index: {name}")
        rows[name] = row
    for file in sorted((ROOT / "builds").glob("*.yaml")):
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
    return required


def build(version, output, *, source=ROOT / "envs", build_index=None, recipe_index=None, offline=False):
    """Validate the complete set before writing any asset. Write the index last."""
    component(version)
    if offline:
        if build_index is not None or recipe_index is not None:
            raise ForgeError("Offline samples use their own build and package indexes.")
        with TemporaryDirectory() as directory:
            build_index, recipe_index = offline_indexes(Path(directory))
    elif build_index is None or recipe_index is None:
        raise ForgeError("Provide both resource indexes or request an offline sample.")
    rows, catalog = _builds(build_index)
    packages = {file.parent.name.replace("_", "-")
                for file in (ROOT / "recipes/spack_repo/jforge/packages").glob("*/package.py")}
    metadata = read_json(source / "release.json")
    index = {"schema_version": metadata.get("schema_version"), "revision": version,
             "requires_forge": metadata.get("requires_forge"), "envs": []}
    release_catalog.check_index(index, rows="envs", kind="environment", command=env_catalog.UPDATE)
    assets = {}
    for file in sorted(source.glob("*.yaml")):
        recipe = env_recipes.load(file, official=True)
        if recipe.name != file.stem:
            raise ForgeError(f"Environment name must match its file: {file}")
        row = {"id": recipe.name, "revision": version, "sha256": recipe.digest,
               "profiles": list(recipe.profiles), "description": recipe.description,
               **_requirements(recipe, rows, catalog, recipe_index, packages)}
        name = env_catalog.asset_name(row)
        row["url"] = name if offline else env_catalog.INDEX_URL.rsplit("/", 1)[0] + "/" + name
        index["envs"].append(row)
        assets[name] = recipe.text.encode("utf-8")
    if not assets:
        raise ForgeError("No environment YAML files found.")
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
    parser.add_argument("--build-index", type=Path)
    parser.add_argument("--recipe-index", type=Path)
    args = parser.parse_args()
    try:
        build(args.version, args.output, offline=args.offline,
              build_index=read_json(args.build_index) if args.build_index else None,
              recipe_index=read_json(args.recipe_index) if args.recipe_index else None)
    except (ForgeError, OSError) as error:
        parser.error(str(error))
    print(args.output / "envs.json")
