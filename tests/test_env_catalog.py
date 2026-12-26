"""Use a local stand-in for the env Release: index, cache, editable copies and sources."""

import hashlib
import json
import os
from pathlib import Path
import threading

import pytest

from jarvis_forge import env_catalog, env_instances, env_recipes, unified_profiles as profiles
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json
from profile_fixtures import project_profile


RECIPES = {
    "cbs-analysis": ("ColliderBit analysis", ["ubuntu24", "ubuntu26"], "apps: [cbs]"),
    "node-dev": ("Node development", ["macos"], 'packages: ["node@24"]'),
}


class Release:
    """Write recipe assets and one index, as the maintainer's publisher would."""

    def __init__(self, directory):
        self.directory, self.revision, self.rows = directory, 1, {}
        directory.mkdir()
        for name, (text, supported, body) in RECIPES.items():
            self.add(name, text, supported, body)

    def add(self, name, description, supported, body, *, revision="1", **extra):
        content = (f"kind: environment\nname: {name}\ndescription: {description}\n"
                   f"profiles: [{', '.join(supported)}]\n{body}\n").encode()
        sha256 = hashlib.sha256(content).hexdigest()
        asset = self.directory / f"{name}-{revision}-{sha256[:12]}.yaml"
        asset.write_bytes(content)
        self.rows[name] = {"id": name, "revision": revision, "url": asset.as_uri(), "sha256": sha256,
                           "profiles": supported, "description": description, **extra}
        return asset

    def index(self, *, bump=True, **changes):
        value = {"schema_version": 1, "revision": f"2026.{self.revision}", "requires_forge": ">=1.2",
                 "envs": list(self.rows.values()), **changes}
        self.revision += bump
        path = self.directory / "envs.json"
        path.write_text(json.dumps(value))
        return path.as_uri()


@pytest.fixture
def release(tmp_path):
    return Release(tmp_path / "release")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, "host", lambda: {"platform": "linux", "system": "ubuntu", "version": "24.04",
                                                   "machine": "x86_64", "libc": "glibc 2.39"})
    home = ForgeHome(tmp_path / "forge")
    home.initialize()
    return home


@pytest.fixture
def scope(home):
    return project_profile(home)


@pytest.fixture
def offline(monkeypatch):
    """Any download fails the test from now on."""
    from jarvis_forge import release_catalog

    def block():
        monkeypatch.setattr(release_catalog, "fetch", lambda *a, **k: pytest.fail("A query opened a connection."))

    return block


def tree(path):
    return {str(file): file.read_bytes() for file in sorted(path.rglob("*")) if file.is_file()}


def test_update_keeps_the_full_index_and_reads_it_per_host(home, release, monkeypatch, offline):
    result = env_catalog.update(home, release.index())
    assert result["added"] == ["cbs-analysis", "node-dev"] and result["changed"]
    assert result["excluded"] == {"node-dev": ["macos"]}
    offline()
    assert [row["id"] for row in env_catalog.visible(home)] == ["cbs-analysis"]
    monkeypatch.setattr(profiles, "host", lambda: {"platform": "darwin"})
    assert [row["id"] for row in env_catalog.visible(home)] == ["node-dev"]
    assert {row["id"] for row in env_catalog.entries(home)} == {"cbs-analysis", "node-dev"}
    assert [row["id"] for row in env_catalog.search(home, "NODE")] == ["node-dev"]


def test_the_profile_filters_before_the_host_does(home, scope, release):
    env_catalog.update(home, release.index())
    assert [row["id"] for row in env_catalog.visible(home, scope)] == ["cbs-analysis"]
    with pytest.raises(ForgeError, match="supports profiles macos. The selected profile is ubuntu24") as caught:
        env_catalog.entry(home, "node-dev", scope)
    assert caught.value.details["supported_profiles"] == ["macos"]


def test_first_acquire_downloads_once_and_then_works_offline(home, release, monkeypatch, offline):
    monkeypatch.setattr(env_catalog, "update", lambda target, update=env_catalog.update: update(target, release.index()))
    recipe, row = env_catalog.acquire(home, "cbs-analysis")
    assert recipe.name == "cbs-analysis" and row["revision"] == "1"
    offline()
    assert env_catalog.acquire(home, "cbs-analysis")[0].identity == recipe.identity


def test_queries_never_connect_or_create_directories(home, offline):
    offline()
    before = sorted(home.root.rglob("*"))
    assert env_catalog.index(home) is None and env_catalog.visible(home) == [] and env_catalog.search(home, "x") == []
    with pytest.raises(ForgeError) as caught:
        env_catalog.entry(home, "cbs-analysis")
    assert caught.value.hint == "jforge env update"
    assert sorted(home.root.rglob("*")) == before


def test_unchanged_update_reports_no_change_and_downloads_no_recipe(home, release, monkeypatch):
    from jarvis_forge import release_catalog

    url = release.index(bump=False)
    env_catalog.update(home, url)
    seen = []
    fetch = release_catalog.fetch
    monkeypatch.setattr(release_catalog, "fetch", lambda url, *args: seen.append(url) or fetch(url, *args))
    result = env_catalog.update(home, url)
    assert not result["changed"] and seen == [url]
    assert result["added"] == result["updated"] == result["removed"] == []


def test_a_new_revision_is_cached_next_to_the_old_one(home, release):
    env_catalog.update(home, release.index())
    release.add("cbs-analysis", "ColliderBit analysis", ["ubuntu24"], "apps: [cbs, root]", revision="2")
    del release.rows["node-dev"]
    result = env_catalog.update(home, release.index())
    assert result["updated"] == ["cbs-analysis"] and result["removed"] == ["node-dev"]
    assert (home.root / "envs/recipes/cbs-analysis-1/env.yaml").is_file()
    assert (home.root / "envs/recipes/cbs-analysis-2/env.yaml").is_file()


@pytest.mark.parametrize("failure", ["client", "digest", "missing", "identity", "profiles", "same-revision", "same-catalog",
                                     "schema", "name", "unsafe-revision"])
def test_a_failed_update_keeps_the_previous_catalog(home, release, failure):
    env_catalog.update(home, release.index())
    before = tree(home.root / "envs")
    changes, words = {}, ""
    if failure == "client":
        changes, words = {"requires_forge": ">=99"}, "requires Jarvis-Forge >=99"
    elif failure == "schema":
        changes, words = {"schema_version": 2}, "Invalid environment Release index"
    elif failure == "same-revision":
        release.add("cbs-analysis", "ColliderBit analysis", ["ubuntu24"], "apps: [gambit]")
        words = "without a new revision"
    elif failure == "same-catalog":
        release.add("cbs-analysis", "ColliderBit analysis", ["ubuntu24"], "apps: [gambit]", revision="2")
        release.revision -= 1
        words = "without a new revision"
    elif failure == "unsafe-revision":
        release.add("other", "Other", ["ubuntu24"], "apps: [gambit]")
        release.rows["other"]["revision"] = "../../x"
        words = "Invalid managed directory name"
    else:
        asset = release.add("other", "Other", ["ubuntu24"], "apps: [gambit]")
        row = release.rows["other"]
        if failure == "digest":
            asset.write_text("changed")
            words = "Environment SHA-256 mismatch: other"
        elif failure == "missing":
            asset.unlink()
            words = "is not a file"
        elif failure == "identity":
            second = {**row, "id": "second"}
            target = release.directory / env_catalog.asset_name(second)
            target.write_bytes(asset.read_bytes())
            release.rows["second"] = {**second, "url": target.as_uri()}
            words = "does not describe environment second"
        elif failure == "profiles":
            row["profiles"] = ["ubuntu26"]
            words = "does not describe environment other"
        elif failure == "name":
            row["id"] = "../other"
            words = "Invalid environment name"
    with pytest.raises(ForgeError, match=words.replace("(", r"\(")):
        env_catalog.update(home, release.index(**changes))
    assert tree(home.root / "envs") == before
    assert env_catalog.acquire(home, "cbs-analysis")[0].apps[0]["name"] == "cbs"


def test_a_damaged_cache_is_refused_and_then_repaired_by_update(home, release):
    url = release.index(bump=False)
    env_catalog.update(home, url)
    cached = home.root / "envs/recipes/cbs-analysis-1/env.yaml"
    original = cached.read_bytes()
    cached.write_text("changed")
    with pytest.raises(ForgeError, match="missing or modified") as caught:
        env_catalog.acquire(home, "cbs-analysis")
    assert caught.value.hint == "jforge env update"
    env_catalog.update(home, url)
    assert cached.read_bytes() == original


@pytest.mark.parametrize("change", ["profiles", "description", "client", "origin", "requirements",
                                    "malformed-url", "malformed-name", "duplicate-profile", "empty-revision"])
def test_cached_assets_cannot_bypass_release_checks(home, release, change):
    env_catalog.update(home, release.index())
    before = tree(home.root / "envs")
    row = release.rows["cbs-analysis"]
    if change == "client":
        release.revision -= 1
        url = release.index(requires_forge=">=1.0")
    else:
        row.update({"profiles": {"profiles": ["ubuntu22"]},
                    "description": {"description": "different"},
                    "origin": {"url": (release.directory.parent / "other.yaml").as_uri()},
                    "malformed-url": {"url": "file://["},
                    "malformed-name": {"requires_builds": {"../root": "2"}},
                    "duplicate-profile": {"profiles": ["ubuntu24", "ubuntu24"]},
                    "empty-revision": {"requires_recipes": " "},
                    "requirements": {"requires_builds": {"root": "2"}}}[change])
        url = release.index()
    with pytest.raises(ForgeError):
        env_catalog.update(home, url)
    assert tree(home.root / "envs") == before


def test_fetched_revision_retains_its_catalog_requirements(home, scope, release):
    release.add("app", "One app", ["ubuntu24"], "apps: [cbs]", requires_builds={"cbs": "2"})
    env_catalog.update(home, release.index())
    env_catalog.fetch(home, scope, "app")
    del release.rows["app"]
    env_catalog.update(home, release.index())
    with pytest.raises(ForgeError, match="build recipe cbs 2"):
        env_catalog.source(home, scope, "app")
    write_json(home.root / "builds/catalog/index.json", {"builds": [{"id": "cbs", "revision": "3"}]})
    assert env_catalog.source(home, scope, "app")[1]["resources"]["builds"] == {"cbs": "3"}


def test_parallel_updates_leave_one_complete_catalog(home, release):
    url, errors = release.index(), []

    def run():
        try:
            env_catalog.update(home, url)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]
    assert not errors
    assert {row["id"] for row in env_catalog.entries(home)} == set(RECIPES)
    assert env_catalog.acquire(home, "cbs-analysis")[0].name == "cbs-analysis"


def test_fetch_gives_the_profile_an_editable_copy_once(home, scope, release):
    env_catalog.update(home, release.index())
    first = env_catalog.fetch(home, scope, "cbs-analysis")
    file = scope.root / "src/envs/cbs-analysis/env.yaml"
    assert first["path"] == str(file) and first["changed"] and first["revision"] == "1"
    assert first["next"] == "jforge env install cbs-analysis --profile default"
    again = env_catalog.fetch(home, scope, "cbs-analysis")
    assert not again["changed"]
    file.write_text(file.read_text() + "# my note\n")
    edited = file.read_bytes()
    with pytest.raises(ForgeError, match="Your file is kept") as caught:
        env_catalog.fetch(home, scope, "cbs-analysis")
    assert "jforge env fetch cbs-analysis ./cbs-analysis-new" in caught.value.hint
    assert file.read_bytes() == edited


def test_fetch_into_a_project_writes_exactly_one_file(home, scope, release, tmp_path):
    env_catalog.update(home, release.index())
    project = tmp_path / "project"
    project.mkdir()
    (project / "notes.txt").write_text("mine")
    result = env_catalog.fetch(home, scope, "cbs-analysis", project)
    assert sorted(path.name for path in project.iterdir()) == ["env.yaml", "notes.txt"]
    assert result["path"] == str(project / "env.yaml") and str(project) in result["next"]
    assert not env_catalog.fetch(home, scope, "cbs-analysis", project)["changed"]
    assert not env_instances.names(scope) and not (scope.root / "envs/cbs-analysis").exists()


@pytest.mark.parametrize("obstacle", ["different", "symlink", "dangling", "directory", "managed", "file"])
def test_fetch_refuses_every_unsafe_target(home, scope, release, tmp_path, obstacle):
    env_catalog.update(home, release.index())
    project, other = tmp_path / "project", tmp_path / "other.yaml"
    project.mkdir()
    other.write_text("mine")
    target = project / "env.yaml"
    if obstacle == "different":
        target.write_text("mine")
    elif obstacle == "symlink":
        target.symlink_to(other)
    elif obstacle == "dangling":
        target.symlink_to(tmp_path / "nowhere")
    elif obstacle == "directory":
        target.mkdir()
    elif obstacle == "managed":
        project = scope.root / "envs/cbs-analysis"
    else:
        project = other
    with pytest.raises(ForgeError):
        env_catalog.fetch(home, scope, "cbs-analysis", project)
    assert other.read_text() == "mine" and not (tmp_path / "nowhere").exists()
    assert not env_instances.names(scope) and not (scope.root / "envs/cbs-analysis").exists()


def test_fetch_preview_checks_conflicts_without_a_copy(home, scope, release, tmp_path):
    env_catalog.update(home, release.index())
    result = env_catalog.fetch(home, scope, "cbs-analysis", tmp_path / "new", dry_run=True)
    assert result["changed"] and result["dry_run"] and not (tmp_path / "new").exists()
    env_catalog.fetch(home, scope, "cbs-analysis", dry_run=True)
    assert not (scope.root / "src/envs").exists()


def test_a_symlinked_internal_area_is_never_followed(home, scope, release, tmp_path):
    env_catalog.update(home, release.index())
    (tmp_path / "elsewhere").mkdir()
    (scope.root / "src").mkdir(exist_ok=True)
    (scope.root / "src/envs").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ForgeError):
        env_catalog.fetch(home, scope, "cbs-analysis")
    assert not list((tmp_path / "elsewhere").iterdir())


def test_install_sources_follow_one_rule(home, scope, release, tmp_path, monkeypatch):
    env_catalog.update(home, release.index())
    # A file with the same name in the current directory never answers a plain name.
    (tmp_path / "cbs-analysis").mkdir()
    (tmp_path / "cbs-analysis/env.yaml").write_text("kind: environment\nname: cbs-analysis\napps: [root]\n")
    monkeypatch.chdir(tmp_path)
    recipe, source = env_catalog.source(home, scope, "cbs-analysis")
    assert source["kind"] == "official" and source["revision"] == "1" and recipe.apps[0]["name"] == "cbs"
    recipe, source = env_catalog.source(home, scope, "./cbs-analysis")
    assert source == {"kind": "local", "path": str(tmp_path / "cbs-analysis/env.yaml")}
    env_catalog.fetch(home, scope, "cbs-analysis")
    copy = scope.root / "src/envs/cbs-analysis/env.yaml"
    assert env_catalog.source(home, scope, "cbs-analysis")[1]["kind"] == "official"
    copy.write_text(copy.read_text().replace("[cbs]", "[cbs, root]"))
    recipe, source = env_catalog.source(home, scope, "cbs-analysis")
    assert source == {"kind": "local", "path": str(copy)} and len(recipe.apps) == 2
    copy.write_text(copy.read_text().replace("name: cbs-analysis", "name: mine"))
    with pytest.raises(ForgeError, match="now has the name mine") as caught:
        env_catalog.source(home, scope, "cbs-analysis")
    assert caught.value.hint == f"jforge env install {copy.parent}"
    assert env_catalog.source(home, scope, str(copy))[0].name == "mine"


def test_a_missing_path_never_becomes_a_catalog_name(home, scope, release):
    env_catalog.update(home, release.index())
    with pytest.raises(ForgeError, match="No env.yaml"):
        env_catalog.source(home, scope, "./cbs-analysis")


def test_official_recipes_can_require_newer_catalogs(home, scope, release):
    release.add("needs-new", "Needs newer recipes", ["ubuntu24"], "apps: [cbs]",
                requires_builds={"cbs": "10"}, requires_recipes="2026.10")
    env_catalog.update(home, release.index())
    write_json(home.root / "builds/catalog/index.json", {"builds": [{"id": "cbs", "revision": "9"}]})
    write_json(scope.root / "spack/recipes.json", {"version": "2026.9"})
    with pytest.raises(ForgeError, match=r"cbs 10 \(cached: 9\) and package recipes 2026.10 \(cached: 2026.9\)") as caught:
        env_catalog.source(home, scope, "needs-new")
    assert caught.value.hint == "jforge build update\njforge apt update"
    write_json(home.root / "builds/catalog/index.json", {"builds": [{"id": "cbs", "revision": "10.0"}]})
    write_json(scope.root / "spack/recipes.json", {"version": "2026.10.1"})
    assert env_catalog.source(home, scope, "needs-new")[1]["resources"] == {"builds": {"cbs": "10.0"}, "recipes": "2026.10.1"}


@pytest.mark.parametrize("actual, required, accepted", [
    ("10", "9", True), ("9", "10", False), ("1.2", "1.2.0", True), ("2026.10", "2026.9", True),
    ("r5", "r5", True), ("r6", "r5", False), ("5", "r5", False)])
def test_revisions_compare_by_number_or_exactly(actual, required, accepted):
    from jarvis_forge.release_catalog import meets

    assert meets(actual, required) is accepted


def test_index_files_stay_regular_and_records_name_their_origin(home, scope, release, tmp_path):
    env_catalog.update(home, release.index())
    env_catalog.fetch(home, scope, "cbs-analysis")
    record = read_json(scope.root / "src/envs/cbs-analysis/metadata.json")
    assert record["kind"] == "environment-source" and record["source"]["revision"] == "1"
    file = home.root / "envs/catalog/index.json"
    file.rename(tmp_path / "index.json")
    os.symlink(tmp_path / "index.json", file)
    with pytest.raises(ForgeError, match="symbolic link"):
        env_catalog.entries(home)
    assert env_recipes.FILE == "env.yaml" and Path(file).is_symlink()
