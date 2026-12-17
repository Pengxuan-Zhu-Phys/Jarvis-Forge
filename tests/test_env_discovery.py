"""Collect tests in a named environment and notice when that environment changes."""

from pathlib import Path
import subprocess

import pytest
import yaml

from env_fixtures import Setting
from jarvis_forge import (checker, environment_registry, env_runtime, playlist_collections, playlist_jobs,
                          playlist_library, test_discovery as discovery, test_report_api as api, testing,
                          testing_run, unified_profiles)
from jarvis_forge.storage import ForgeError, fingerprint, read_json


@pytest.fixture
def card(tmp_path):
    # No Git checkout: the queued card's own digest must catch edits.
    project = tmp_path / "repo"
    (project / "tests").mkdir(parents=True)
    (project / "tests/test_a.py").write_text("def test_a(): pass\n")
    path = project / "checks.yaml"
    path.write_text(yaml.safe_dump({
        "schema_version": 2, "kind": "checker", "id": "demo", "profiles": {"daily": ["unit"]},
        "default_profile": "daily",
        "groups": [{"id": "unit", "match": ["tests/test_*.py"], "inputs": ["tests/*.py"], "skip_allow": []}]}))
    return path


@pytest.fixture
def library(card, tmp_path, monkeypatch):
    folder = tmp_path / "library"
    folder.mkdir()
    (folder / "library.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "kind": "playlist-library", "id": "reports", "title": "Reports",
        "shelves": [{"id": "main", "title": "Main"}],
        "projects": [{"id": "demo", "title": "Demo", "root": "../repo", "shelf": "main",
                      "sources": [{"id": "tests", "kind": "test", "path": card.name}]}]}))
    popen = subprocess.Popen

    def defer(argv, *args, **kwargs):
        if any(worker in argv for worker in ("jarvis_forge.test_discovery", "jarvis_forge.playlist_jobs")):
            return
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", defer)
    return playlist_library.load(folder)


@pytest.fixture
def setting(tmp_path, monkeypatch):
    setting = Setting(tmp_path, monkeypatch)
    setting.install(setting.recipe("study", packages=["libb"], variables={"MODE": "1"}))
    # Editable installs in the developer's interpreter can change independently of the fixture.
    monkeypatch.setattr(testing_run, "probe_packages", lambda *args: ("packages", []))
    return setting


def _change_recipe(setting):
    setting.install(setting.recipe("study", packages=["libb"], variables={"MODE": "2"}))


def _change_default(setting):
    setting.store.transact(setting.profile, "install", ["unrelated"])


def _change_script(setting):
    (setting.path / "own.sh").write_text("export OWN=2\n")
    environment_registry.add(setting.home, "own", setting.path / "own.sh", replace=True)


@pytest.mark.parametrize(("name", "change"), [("study", _change_recipe), ("default", _change_default), ("own", _change_script)])
def test_discovery_follows_each_kind_of_environment(setting, card, name, change):
    if name == "default":
        setting.store.transact(setting.profile, "install", ["liba"])
    (setting.path / "own.sh").write_text("export OWN=1\n")
    environment_registry.add(setting.home, "own", setting.path / "own.sh")
    found = discovery.discover_card(setting.home, card, environment_name=name)
    assert len(found["items"]) == 1 and found["environment"] == name
    watch = read_json(Path(found["inventory_path"]))["environment_watch"]
    assert discovery.watch_matches(watch) and watch["complete"]
    change(setting)
    assert not discovery.watch_matches(watch)


def test_prose_and_unrelated_packages_keep_a_discovery(setting, card):
    watch = discovery.discover_card(setting.home, card, environment_name="study")["environment_watch"]
    setting.install(setting.recipe("study", description="Only words", packages=["libb"], variables={"MODE": "1"}))
    setting.store.transact(setting.profile, "install", ["unrelated"])
    assert discovery.watch_matches(watch)


def test_a_queued_discovery_rejects_a_replaced_environment(setting, card):
    queued = env_runtime.queued_binding(setting.home, "study", {}, card.parent)
    discovery.discover_card(setting.home, card, environment_name="study", expected_binding=fingerprint(queued))
    _change_recipe(setting)
    with pytest.raises(ForgeError, match="changed after the task was prepared"):
        discovery.discover_card(setting.home, card, environment_name="study", expected_binding=fingerprint(queued))


@pytest.mark.parametrize("edit", ["# comment\n", "environment: {shell: late.sh}\n"], ids=["comment", "new-shell"])
def test_queued_discovery_rejects_card_edits(setting, card, library, edit):
    marker = card.parent / "sourced"
    (card.parent / "late.sh").write_text(f'touch "{marker}"\n')
    ident = discovery.submit(setting.home, library, {"steps": ["demo/tests/unit"]})["id"]
    card.write_text(card.read_text() + edit)
    discovery.execute(setting.home, ident)
    result = discovery.get(setting.home, library, ident)
    assert not marker.exists()
    assert result["status"] == "failed" and "card changed" in result["error"]["message"]


def test_discovery_rechecks_inherited_environment(setting, library, monkeypatch):
    home = setting.home
    request = {"steps": ["demo/tests/unit"]}
    ident = discovery.submit(home, library, request)["id"]
    discovery.execute(home, ident)
    assert discovery.get(home, library, ident)["freshness"] == "fresh"

    # Simulate a different environment reaching the loader after the worker's first check.
    ident = discovery.submit(home, library, request)["id"]
    prepare = checker.prepare_environment

    def changed(home, work, config, directory, name, **options):
        return prepare(home, work, config, directory, "study", **options)

    monkeypatch.setattr(checker, "prepare_environment", changed)
    monkeypatch.setattr(env_runtime, "capture", lambda *a, **kw: pytest.fail("Loaded a replacement"))
    discovery.execute(home, ident)
    result = discovery.get(home, library, ident)
    assert result["status"] == "failed" and "environment changed" in result["error"]["message"]


def test_discovery_respects_retained_script_revision(setting, card):
    home = setting.home
    script = setting.path / "own.sh"
    script.write_text("export OWN=1\n")
    environment_registry.add(home, "own", script)
    record = environment_registry.show(home, "own")
    card.write_text(card.read_text() + yaml.safe_dump({
        "environment": {"name": "script:own", "revision": record["revision"]}}))
    watch = discovery.discover_card(home, card)["environment_watch"]
    _change_script(setting)
    assert discovery.watch_matches(watch)
    Path(record["activation"]).unlink()
    assert not discovery.watch_matches(watch)


@pytest.mark.parametrize("name", ["study", "default", "own"])
def test_discovery_status_is_read_only(setting, library, name, monkeypatch):
    home = setting.home
    if name == "own":
        _change_script(setting)
    ident = discovery.submit(home, library, {"playlist": "library@daily", "env": name})["id"]
    discovery.execute(home, ident)
    if name == "own":
        entry = Path(environment_registry.show(home, name)["entry"])
        entry.unlink()
    monkeypatch.setattr(unified_profiles, "_python", lambda *a: pytest.fail("Probed Python during GET"))
    result = discovery.get(home, library, ident)
    assert result["status"] == "completed", result.get("error")
    if name == "own":
        assert not entry.exists()
        assert result["freshness"] == "stale"
    else:
        assert result["freshness"] == "fresh"


def test_script_reference_across_playlist_and_catalog(setting, library, card):
    home, ref = setting.home, "script:own"
    _change_script(setting)
    path = Path(library["path"])
    config = yaml.safe_load(path.read_text())
    project = config["projects"][0]
    project["environment"] = project["sources"][0]["env"] = ref
    path.write_text(yaml.safe_dump(config))
    selected = playlist_library.load(path.parent)
    playlist_collections.create(home, selected, "saved", title="Saved", entries=[{"case": "demo/tests/unit"}],
                                environment=ref)
    response = api.dispatch(home, selected, "POST", "/api/test-discoveries", {}, {"playlist": "saved", "env": ref})
    ident = response["discovery"]["id"]
    discovery.execute(home, ident)
    href = response["discovery"]["href"]
    assert api.dispatch(home, selected, "GET", href, {}, None)["discovery"]["freshness"] == "fresh"
    assert api.dispatch(home, selected, "GET", href + "/test-cases", {}, None)["total"] == 1
    job = playlist_jobs.submit(home, selected, name="saved", environment=ref)
    work = playlist_jobs._directory(home, selected, job["id"])
    unit, = read_json(work / "request.json")["units"]
    assert unit["environment_binding"]["name"] == ref
    directory = work / "unit-0"
    directory.mkdir(exist_ok=True)
    rows = playlist_jobs._steps(home, directory, unit, False, 1)
    assert rows["unit"]["status"] == "passed", rows
    catalog = card.with_name("catalog.yaml")
    catalog.write_text(yaml.safe_dump({"schema_version": 2, "kind": "test-catalog", "id": "all",
                                       "cards": [{"id": "foo", "path": card.name, "env": ref}]}))
    assert testing.load_catalog(catalog)["entries"][0]["env"] == ref


def test_script_reference_keeps_identifier_boundaries(setting, library):
    for invalid in ("script:", "script:../own", "script:script:own", "other:own", 1):
        with pytest.raises(ForgeError):
            discovery.submit(setting.home, library, {"playlist": "library@daily", "env": invalid})
        with pytest.raises(ForgeError):
            checker.validate_environment({"name": invalid})
    path = Path(library["path"])
    config = yaml.safe_load(path.read_text())
    config["projects"][0]["sources"][0].update(kind="bench", profile="script:own")
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ForgeError, match="Invalid identifier"):
        playlist_library.load(path.parent)
