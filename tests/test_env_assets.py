"""Exercise the actual official YAML files, with local releases and isolated package stores."""

from pathlib import Path
import shutil
import subprocess

import pytest

from env_fixtures import Setting, tree
from jarvis_forge import build_catalog, env_catalog, env_plans, env_recipes, release_catalog, unified_profiles
from jarvis_forge.standard_checks import evaluate
from jarvis_forge.storage import ForgeError, ForgeHome, digest, write_json
from profile_fixtures import project_profile
from test_env_commands import Commands
from test_homebrew_backend import setup_brew as setup_brew

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests/fixtures/envs/envs.json"


def check_python(entry):
    probe = ["python3", "-I", "-c", "import sys; print(sys.executable, sys.prefix, sys.base_prefix)"]
    activated = ["/bin/bash", "--noprofile", "--norc", "-c", 'source "$1" && shift && exec "$@"', "probe", str(entry)]
    assert subprocess.check_output([*activated, *probe]) == subprocess.check_output(probe)


@pytest.fixture
def assets(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    from tools import build_env_assets
    return build_env_assets


@pytest.fixture
def sample(assets, tmp_path):
    output = tmp_path / "release"
    assets.build("offline-envs", output, offline=True)
    return output.rename(tmp_path / "relocated release") / "envs.json"


def test_offline_catalog_matches_sources_and_profiles(sample, tmp_path, monkeypatch):
    assert sample.read_bytes() == SAMPLE.read_bytes()
    setting = Setting(tmp_path, monkeypatch)
    env_catalog.update(setting.home, sample.as_uri())
    row = env_catalog.entry(setting.home, "cbs-analysis", setting.profile)
    env_catalog._cached(setting.home, row).unlink()
    assert env_catalog.acquire(setting.home, row["id"], setting.profile)[0].digest == row["sha256"]
    for row in env_catalog.entries(setting.home):
        source = ROOT / "envs" / (row["id"] + ".yaml")
        assert row["sha256"] == digest(source) == digest(sample.parent / row["url"])
        assert env_catalog.recipe(setting.home, row).request == env_recipes.load(source, official=True).request
    for preset, wanted in (("ubuntu22", []), ("ubuntu24", ["cbs-analysis", "gambit-dev"]),
                           ("ubuntu26", ["cbs-analysis", "gambit-dev"]), ("macos", ["node-dev"])):
        monkeypatch.setattr(unified_profiles, "record", lambda profile: {"preset": preset})
        assert [row["id"] for row in env_catalog.visible(setting.home, setting.profile)] == wanted


def test_staged_release_uses_independent_revisions_and_fixed_urls(assets, tmp_path, monkeypatch):
    builds, native = assets.offline_indexes(tmp_path)
    # 1.2.12 rejects source.archives and cmake.native_search_paths. Reject
    # that client at catalog update, before it downloads an unusable card.
    with monkeypatch.context() as old:
        old.setattr(release_catalog, "__version__", "1.2.12")
        with pytest.raises(ForgeError, match="requires Jarvis-Forge"):
            release_catalog.check_index(builds, rows="builds", kind="build", command="jforge build update")
    for row in builds["builds"]:
        row["revision"] = "r-" + row["id"]
    native["version"] = "r-native"
    output = tmp_path / "stage"
    index = assets.build("r-env", output, build_index=builds, recipe_index=native)
    cbs, gambit, node = index["envs"]
    assert cbs["requires_builds"] == {"cbs": "r-cbs", "mg5-pythia8": "r-mg5-pythia8", "root": "r-root"}
    assert cbs["requires_recipes"] == "r-native"
    assert gambit["requires_builds"] == {"gambit": "r-gambit", "root": "r-root"}
    assert "requires_recipes" not in gambit and not any(key.startswith("requires_") for key in node)
    custom = tmp_path / "custom"
    custom.mkdir()
    shutil.copyfile(ROOT / "envs/release.json", custom / "release.json")
    (custom / "study.yaml").write_text(
        "kind: environment\nname: study\nprofiles: [ubuntu24]\napps: [gambit]\npackages: [jforge-mg5amc]\n")
    study, = assets.build("r-study", tmp_path / "other", source=custom,
                          build_index=builds, recipe_index=native)["envs"]
    assert study["requires_recipes"] == "r-native" and study["requires_builds"] == gambit["requires_builds"]
    before = tree(output)
    with pytest.raises(FileExistsError):
        assets.build("r-env", output, build_index=builds, recipe_index=native)
    assert tree(output) == before

    setting = Setting(tmp_path, monkeypatch)
    allowed = {env_catalog.INDEX_URL: output / "envs.json"}
    for row in index["envs"]:
        asset = env_catalog.asset_name(row)
        allowed[env_catalog.INDEX_URL.rsplit("/", 1)[0] + "/" + asset] = output / asset
    monkeypatch.setattr(release_catalog, "fetch", lambda url, file, log: shutil.copyfile(allowed[url], file))
    env_catalog.update(setting.home)
    cached = tree(setting.home.root / "envs")
    for bad in (SAMPLE.as_uri(), "https://other.invalid/" + env_catalog.asset_name(cbs)):
        cbs["url"] = bad
        index["revision"] = "changed"
        write_json(output / "envs.json", index)
        with pytest.raises(ForgeError, match="Invalid asset URL"):
            env_catalog.update(setting.home)
        assert tree(setting.home.root / "envs") == cached


@pytest.mark.parametrize("package", ["jforge_mg5amc", "neofetch"])
def test_native_archive_must_match_only_the_consumed_recipes(assets, tmp_path, monkeypatch, package):
    from tools import build_recipe_assets
    from jarvis_forge.storage import read_json

    builds, current = assets.offline_indexes(tmp_path)
    mirror = tmp_path / "other-source"
    source = shutil.copytree(ROOT / "recipes", mirror / "recipes")
    recipe = source / "spack_repo/jforge/packages" / package / "package.py"
    recipe.write_text(recipe.read_text() + "\n# Different source\n")
    with monkeypatch.context() as changed:
        changed.setattr(build_recipe_assets, "__file__", str(mirror / "tools/build_recipe_assets.py"))
        archive = build_recipe_assets.build("different", tmp_path / "published")
    published = read_json(archive.parent / "recipes.json")
    assert published["packages"] == current["packages"]
    output = tmp_path / "stage"
    with pytest.raises(ForgeError, match="--recipe-archive"):
        assets.build("candidate", output, build_index=builds, recipe_index=published)
    with pytest.raises(ForgeError, match="digest"):
        assets.build("candidate", output, build_index=builds, recipe_index=current, recipe_archive=archive)
    assert not output.exists()
    options = dict(build_index=builds, recipe_index=published, recipe_archive=archive)
    if package == "jforge_mg5amc":
        with pytest.raises(ForgeError, match="jforge_mg5amc/package.py"):
            assets.build("candidate", output, **options)
        assert not output.exists()
    else:
        index = assets.build("candidate", output, **options)
        assert index["envs"][0]["requires_recipes"] == "different"


@pytest.mark.parametrize("change, message", [
    ("profile", "supports profiles"), ("version", "does not match"), ("parameter", "has no setting"),
    ("upstream", "root"), ("exclude", "excluded"), ("script", "companion scripts"),
    ("yaml", "differ from the build index"), ("package", "jforge-mg5amc"), ("engine", "incompatible"),
    ("client", "requires Jarvis-Forge"), ("bundle", "has no version"),
    ("id", "Invalid build"), ("platforms", "platform metadata"), ("package-list", "package recipes"),
])
def test_inconsistent_sources_never_create_an_index(assets, tmp_path, change, message):
    builds, native = assets.offline_indexes(tmp_path)
    rows = {row["id"]: row for row in builds["builds"]}
    source = shutil.copytree(ROOT / "envs", tmp_path / "envs")
    file = source / "cbs-analysis.yaml"
    if change == "upstream":
        builds["builds"].remove(rows["root"])
    elif change == "id":
        del rows["root"]["id"]
    elif change == "platforms":
        rows["root"]["platforms"] = ["darwin", "linux"]
    elif change == "package-list":
        native["packages"] = [{}]
    elif change == "script":
        rows["cbs"]["files"][0]["sha256"] = "0" * 64
    elif change == "yaml":
        rows["root"]["sha256"] = "0" * 64
    elif change == "package":
        native["packages"].remove("jforge-mg5amc")
    elif change == "engine":
        native["engine_versions"] = []
    elif change == "client":
        write_json(source / "release.json", {"schema_version": 1, "requires_forge": ">=99"})
    else:
        old, new = {"profile": ("ubuntu24", "ubuntu22"), "version": ("[cbs,", "[cbs@0.1,"),
                    "parameter": ("[cbs,", "[{name: cbs, set: {unknown: true}},"),
                    "bundle": ("mg5-pythia8]", "mg5-pythia8@1.0]"),
                    "exclude": ("variables:", "exclude: [root]\nvariables:")}[change]
        file.write_text(file.read_text().replace(old, new))
    output = tmp_path / "staging"
    with pytest.raises(ForgeError, match=message):
        assets.build("candidate", output, source=source, build_index=builds, recipe_index=native)
    assert not output.exists()


def test_real_build_catalog_supplies_declared_preflight_checks(assets, sample, tmp_path):
    home = ForgeHome(tmp_path / "forge")
    profile = project_profile(home)
    _, native = assets.offline_indexes(tmp_path)
    build_catalog.update(home, (tmp_path / "builds/builds.json").as_uri(), platform="linux")
    write_json(profile.root / "spack/recipes.json", native)
    env_catalog.update(home, sample.as_uri())
    planner = env_plans.Planner(home, profile)
    nodes = {}
    for name in ("cbs-analysis", "gambit-dev"):
        recipe, source = env_catalog.source(home, profile, name)
        choices, _ = planner.solve(env_plans.Target(recipe, source))
        planner.report()
        assert set(choices) == set(source["resources"]["builds"])
        assert all(choice.source.is_relative_to(home.root / "builds/recipes") for choice in choices.values())
        nodes.update({name: choice.node for name, choice in choices.items()})
    assert {name: node["parameters"] for name, node in nodes.items()} == {
        "cbs": {"cxx_standard": 17}, "root": {"cxx_standard": 17}, "gambit": {"cxx_standard": 17}, "mg5-pythia8": {}}
    checks = {name: node["ordered"][0]["with"]["spec"] for name, node in nodes.items()}
    assert all(check["python"]["version"] == ">=3.10" for check in checks.values())
    assert checks["cbs"]["python"]["shared"] and checks["root"]["python"]["development"]
    assert "git" in checks["root"]["tools"]
    assert checks["gambit"]["python"]["modules"]["pybind11"]["cmake"] == "pybind11"
    for app, compatible in (("gambit", {"2.13.6"}), ("cbs", {"2.13.6", "3.0.1", "3.1.0"})):
        binding = checks[app]["python"]["modules"]["pybind11"]
        spec = {"python": {"modules": {"pybind11": binding}}}
        for version in ("2.13.5", "2.13.6", "3.0.1", "3.1.0"):
            report = {"python": {"version": "3.13.15"}, "tools": {},
                      "modules": {"pybind11": {"status": "found", "version": version}}}
            assert (not evaluate(report, spec)) == (version in compatible), (app, version)
    assert "six" in checks["mg5-pythia8"]["python"]["modules"]
    assert "jforge-mg5amc@3.6.3 +pythia8" in env_plans._specs(nodes["mg5-pythia8"])


def test_linux_sample_installation_and_shared_root(sample, tmp_path, monkeypatch, capsys):
    setting = Setting(tmp_path, monkeypatch, libraries={name: ("1.0", {}) for name in ("tree", "redis", "jforge-mg5amc")})
    cli = Commands(setting, capsys)
    cli.data("env", "update", "--source", sample.as_uri())
    cli.data("env", "fetch", "cbs-analysis")
    with pytest.raises(ForgeError) as missing:
        setting.preview("cbs-analysis")
    assert "jforge build update" in missing.value.hint and "jforge apt update" in missing.value.hint
    software = setting.software
    software.publish(software.card("root", "6.40.04"),
                     software.card("cbs", "2.7.0", requires={"root": ">=6"}),
                     software.card("gambit", "2.7.0", requires={"root": ">=6"}),
                     software.bundle("mg5-pythia8", ["jforge-mg5amc"]))
    for row in software.rows.values():
        row["revision"] = "offline-builds"
    software.publish()
    write_json(setting.profile.root / "spack/recipes.json", {"version": "offline-recipes"})
    names = ["cbs-analysis", "gambit-dev"]
    before = tree(setting.profile.root)
    first, second = setting.preview(*names)["plans"]
    assert tree(setting.profile.root) == before
    assert {row["name"] for row in first["apps"]} == {"root", "cbs", "mg5-pythia8"}
    assert {row["name"]: row["action"] for row in second["apps"]} == {"root": "reuse", "gambit": "install"}
    assert [row["name"] for row in setting.install(*names)["committed"]] == names
    assert [row["action"] for row in setting.install(*names)["plans"]] == ["reuse", "reuse"]
    for name in names:
        details = cli.data("env", "show", name)["environment"]
        assert details["origin"]["kind"] == "official" and details["problems"] == []
        assert details["requested"]["variables"] == {"OMP_NUM_THREADS": "8"}
        cli.text("env", "use", name)
        assert cli.data("env", "current")["selected"] == name
        check_python(setting.profile.root / "envs" / name / "activate.sh")
        cli.text("env", "remove", name)
        assert not (setting.profile.root / "envs" / name / "activate.sh").exists()


def test_macos_sample_uses_only_the_formula_catalog(sample, setup_brew):
    cli, prefix, profile, writes = setup_brew
    ForgeHome(profile.root.parents[1]).initialize()
    cli("env", "update", "--source", sample.as_uri())
    assert [row["name"] for row in cli("env", "list", "--available")["environments"]] == ["node-dev"]
    cli("env", "install", "node-dev", "--dry-run")
    assert not writes()
    cli("env", "install", "node-dev")
    assert cli("env", "install", "node-dev")["plans"][0]["action"] == "reuse"
    install, = writes()
    assert "--force-bottle" in install["args"] and any(arg.endswith("node@24") for arg in install["args"])
    entry = profile.root / "envs/node-dev/activate.sh"
    assert "node@24" in entry.read_text()
    cli("env", "use", "node-dev")
    check_python(entry)
    cli("env", "remove", "node-dev")
    assert not entry.exists() and (prefix / "opt/node@24").exists()
