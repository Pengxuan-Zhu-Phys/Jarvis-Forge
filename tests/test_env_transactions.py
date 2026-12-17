"""Install, upgrade, remove and repair environments; interrupt every step in between."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

from env_fixtures import Setting, tree
from jarvis_forge import build_apps, env_catalog, env_instances as instances, env_transactions as envs, unified_profiles as profiles
from jarvis_forge.storage import ForgeError, read_json, write_json, write_text


@pytest.fixture
def setting(tmp_path, monkeypatch):
    return Setting(tmp_path, monkeypatch)


@pytest.fixture
def apps(setting):
    soft = setting.software
    soft.publish(soft.card("base", packages=["liba"], parameters={"mode": "fast"}), soft.card("middle", requires={"base": ">=1"}),
                 soft.card("top", requires={"middle": ">=1"}), soft.card("other", requires={"base": ">=1"}))
    return soft


def refused(function, *args, **options):
    with pytest.raises(ForgeError) as caught:
        function(*args, **options)
    return caught.value


def loaded(entry, *names, before=None):
    """Load one entry in a clean shell and return some of its variables."""
    code = 'source "$1" || exit 9; shift; for name; do printf "%s=%s\\n" "$name" "${!name-unset}"; done'
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c", code, "test", str(entry), *names], capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **(before or {})})
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in result.stdout.splitlines())


def folder(setting, name):
    return setting.profile.root / "envs" / name


def metadata(setting, name):
    return read_json(folder(setting, name) / "metadata.json")


def state(setting, name):
    return instances.describe(setting.home, setting.profile, name)["status"]


def operations(setting, action):
    return sorted((setting.profile.root / "operations").glob("*-" + action))


# --- install --------------------------------------------------------------------


def test_one_command_installs_and_publishes_a_loadable_environment(setting, apps):
    recipe = setting.recipe("demo", packages=["libb"], apps=["middle"], variables={"DEMO_MODE": "on"})
    result = setting.install(recipe)
    assert [row["name"] for row in result["committed"]] == ["demo"] and result["cleanup_error"] is None
    assert sorted(path.name for path in folder(setting, "demo").iterdir()) == ["activate.sh", "env.yaml", "metadata.json"]
    record = metadata(setting, "demo")
    assert record["generation"] == 1 and record["source"]["kind"] == "local"
    assert (folder(setting, "demo") / "env.yaml").read_bytes() == (recipe / "env.yaml").read_bytes()
    assert [(row["name"], row["root"]) for row in record["resolved"]["apps"]] == [("base", False), ("middle", True)]
    assert state(setting, "demo") == "ready"
    values = loaded(result["activation"], "DEMO_MODE", "LIBB_DIR", "CMAKE_PREFIX_PATH", "JFORGE_ENVIRONMENT")
    assert values["DEMO_MODE"] == "on" and values["LIBB_DIR"].endswith("libb-1.0")
    prefixes = values["CMAKE_PREFIX_PATH"]
    assert "middle-1.0" in prefixes and "base-1.0" in prefixes
    operation, = operations(setting, "env-install")
    assert read_json(operation / "result.json")["status"] == "passed" and (operation / "plan.json").is_file()


def test_named_environments_and_default_stay_apart(setting, apps):
    """Software is shared on disk; what a shell sees is not."""
    setting.store.transact(setting.profile, "install", ["unrelated"])
    build_apps.install(setting.home, "other", scope=setting.profile, confirm=lambda plan: None)
    before = loaded(setting.profile.root / "activate.sh", "CMAKE_PREFIX_PATH", "UNRELATED_DIR", "LIBB_DIR")
    setting.install(setting.recipe("first", packages=["libb"], apps=["base"], variables={"ONLY_FIRST": "1"}),
                    setting.recipe("second", apps=["middle"]))
    assert loaded(setting.profile.root / "activate.sh", "CMAKE_PREFIX_PATH", "UNRELATED_DIR", "LIBB_DIR") == before
    first = loaded(folder(setting, "first") / "activate.sh", "CMAKE_PREFIX_PATH", "UNRELATED_DIR", "LIBB_DIR", "ONLY_FIRST")
    assert first["UNRELATED_DIR"] == "unset" and first["LIBB_DIR"] != "unset" and first["ONLY_FIRST"] == "1"
    assert "other-1.0" not in first["CMAKE_PREFIX_PATH"] and "middle-1.0" not in first["CMAKE_PREFIX_PATH"]
    second = loaded(folder(setting, "second") / "activate.sh", "CMAKE_PREFIX_PATH", "LIBB_DIR", "ONLY_FIRST")
    assert second["LIBB_DIR"] == "unset" and second["ONLY_FIRST"] == "unset" and "middle-1.0" in second["CMAKE_PREFIX_PATH"]
    # One build of base serves both environments and the direct app `other`.
    bases = {row["artifact_id"] for name in ("first", "second") for row in metadata(setting, name)["resolved"]["apps"]
             if row["name"] == "base"}
    assert len(bases) == 1 and len(list((setting.home.root / "builds/artifacts").glob("*base*"))) == 1


def test_loading_another_environment_leaves_nothing_of_the_first_one(setting, apps):
    setting.install(setting.recipe("first", packages=["libb"], variables={"ONLY_FIRST": "1"}), setting.recipe("second", apps=["base"]))
    first, second = (folder(setting, name) / "activate.sh" for name in ("first", "second"))
    code = 'source "$1"; source "$2"; printf "%s|%s|%s" "${ONLY_FIRST-unset}" "${LIBB_DIR-unset}" "$CMAKE_PREFIX_PATH"'
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c", code, "test", str(first), str(second)],
                            capture_output=True, text=True, env={"PATH": os.environ["PATH"]}, check=True)
    only, libb, prefixes = result.stdout.split("|")
    assert only == "unset" and libb == "unset" and "libb-1.0" not in prefixes and "base-1.0" in prefixes


def test_bench_requests_use_only_the_named_environment(setting, apps):
    """A package or app outside the environment stays invisible to that environment."""
    from jarvis_forge import bench, build_apps, env_instances

    setting.install(setting.recipe("demo", packages=["libb"], apps=["base"]))
    setting.store.transact(setting.profile, "install", ["unrelated"])
    build_apps.install(setting.home, "other", scope=setting.profile, confirm=lambda plan: None)
    closure = env_instances.software_closure(setting.home, setting.profile, "demo")
    assert "libb" in closure["names"] and "unrelated" not in closure["names"]
    found = bench._resolve_profile_software(
        setting.home, "library", {"package": "libb", "features": []}, closure=closure)
    assert found["label"] == "libb"
    with pytest.raises(ForgeError, match="No compatible installed software for extra"):
        bench._resolve_profile_software(
            setting.home, "extra", {"package": "unrelated", "features": []}, closure=closure)
    other = next(row["artifact_id"] for row in profiles.record(setting.profile)["apps"] if row["name"] == "other")
    assert other not in closure["artifacts"]


def test_environment_software_is_not_a_direct_request(setting, apps):
    write_text(setting.profile.root / "profile.yaml", "kind: profile\npackages: []\napps: []\n")
    setting.install(setting.recipe("demo", packages=["libb"], apps=["top"]))
    packages = read_json(setting.profile.root / "packages.json")["spack"]
    assert set(packages["environment_roots"]) == set(packages["roots"]) >= {"libb", "liba"}
    assert not [row for row in profiles.record(setting.profile)["apps"] if row["enabled"]]
    described = yaml.safe_load((setting.profile.root / "profile.yaml").read_text())
    assert described["packages"] == [] and [row["name"] for row in described["environments"]] == ["demo"]
    assert instances.choice(setting.home)["type"] == "default"


def test_a_new_request_replaces_the_environment_and_names_what_it_released(setting, apps):
    recipe = setting.recipe("demo", packages=["libb"], apps=["middle"])
    setting.install(recipe)
    setting.recipe("demo", packages=["unrelated"], apps=["base"])
    result = setting.install(recipe)
    plan, = result["plans"]
    assert plan["action"] == "refresh"
    assert {(row["kind"], row["name"]) for row in plan["released"]} == {("app", "middle"), ("package", "libb")}
    record = metadata(setting, "demo")
    assert record["generation"] == 2 and [row["name"] for row in record["resolved"]["apps"]] == ["base"]
    assert loaded(folder(setting, "demo") / "activate.sh", "LIBB_DIR", "UNRELATED_DIR")["LIBB_DIR"] == "unset"


def test_reinstalling_by_name_reads_the_accepted_recipe(setting, apps):
    recipe = setting.recipe("demo", apps=["base"])
    setting.install(recipe)
    setting.recipe("demo", apps=["other"])  # Edited, but not installed.
    assert [row["name"] for row in setting.install("demo")["plans"][0]["apps"]] == ["base"]
    assert metadata(setting, "demo")["generation"] == 1


def test_a_package_only_recipe_is_bound_and_used_again(setting, apps):
    apps.publish(apps.bundle("tools", ["tool", "libb"]))
    setting.install(setting.recipe("demo", apps=["tools"]))
    record = metadata(setting, "demo")
    row, = record["resolved"]["bundles"]
    assert row["name"] == "tools" and {node["name"] for node in row["nodes"]} == {"tool", "libb", "libc"}
    assert record["resolved"]["apps"] == [] and state(setting, "demo") == "ready"
    assert loaded(folder(setting, "demo") / "activate.sh", "LIBB_DIR")["LIBB_DIR"] != "unset"
    plan, = setting.preview(setting.recipe("second", apps=["tools"]))["plans"]
    assert plan["apps"][0]["action"] == "reuse"


def test_a_failed_check_leaves_the_previous_environment_in_use(setting, apps):
    recipe = setting.recipe("demo", apps=["base"])
    setting.install(recipe)
    before = tree(folder(setting, "demo"))
    apps.publish(apps.card("bad", check="exit 3"))
    setting.recipe("demo", apps=["base", "bad"])
    error = refused(setting.install, recipe)
    assert error.code == 1 and "bad 1.0 failed" in str(error)
    assert tree(folder(setting, "demo")) == before and state(setting, "demo") == "ready"
    failure = envs.last_failure(setting.profile, "demo", metadata(setting, "demo")["updated_at"])
    assert failure["status"] == "failed" and "bad 1.0 failed" in failure["error"]


def test_a_batch_keeps_what_is_committed_and_continues_later(setting, apps, tmp_path):
    allow = tmp_path / "allow"
    apps.publish(apps.card("gate", check=f"test -e {allow}"))
    references = [setting.recipe("first", apps=["base"]), setting.recipe("second", apps=["gate"]), setting.recipe("third", apps=["other"])]
    error = refused(setting.install, *references)
    assert error.details["committed_envs"] == ["first"] and error.details["pending_envs"] == ["third"]
    assert "already updated: first" in error.hint
    assert instances.names(setting.profile) == ["first"] and state(setting, "first") == "ready"
    allow.touch()
    setting.store.calls.clear()
    result = setting.install(*references)
    assert [row["name"] for row in result["committed"]] == ["second", "third"]
    assert [plan["action"] for plan in result["plans"]] == ["reuse", "install", "install"]


# --- interrupted changes ----------------------------------------------------------


class Stop(BaseException):
    """A process that ends without cleaning up."""


def test_packages_stay_for_the_next_attempt_when_the_process_ends(setting, apps, monkeypatch):
    recipe = setting.recipe("demo", packages=["libb"], apps=["base"])
    with monkeypatch.context() as patch:
        patch.setattr(envs, "_bind", lambda *args: (_ for _ in ()).throw(Stop()))
        with pytest.raises(Stop):
            setting.install(recipe)
    assert not instances.names(setting.profile)
    plan, = setting.preview(recipe)["plans"]
    assert [row["action"] for row in plan["apps"]] == ["reuse"] and {row["action"] for row in plan["packages"]} == {"reuse"}
    setting.install(recipe)
    assert state(setting, "demo") == "ready"


def writes(monkeypatch, stop_at, *, kill):
    """Fail one file operation of a publication; `kill` also prevents every later cleanup."""
    count = {"now": 0, "dead": False}

    def wrap(name):
        real = getattr(envs, name)

        def call(*args, **options):
            if count["dead"]:
                raise Stop()
            count["now"] += 1
            if count["now"] == stop_at:
                count["dead"] = kill
                raise Stop() if kill else ForgeError("disk full")
            return real(*args, **options)
        monkeypatch.setattr(envs, name, call)

    for name in ("write_json", "write_text", "_verify"):
        wrap(name)
    return count


@pytest.mark.parametrize("kill", [False, True], ids=["error", "killed"])
@pytest.mark.parametrize("new", [False, True], ids=["update", "first"])
def test_every_write_of_a_publication_can_fail(setting, apps, kill, new):
    recipe = setting.recipe("demo", apps=["base"])
    if not new:
        setting.install(recipe)
    previous = tree(folder(setting, "demo"))
    # The same software throughout; each attempt changes one variable.
    setting.install(setting.recipe("warm", apps=["base"]))
    reached, states = 0, set()
    for stop_at in range(1, 40):
        setting.recipe("demo", apps=["base"], variables={"STEP": str(stop_at)})
        with pytest.MonkeyPatch.context() as patch:
            count = writes(patch, stop_at, kill=kill)
            try:
                setting.install(recipe)
            except (ForgeError, Stop):
                pass
            else:
                assert count["now"] < stop_at
                break
        reached = stop_at
        if envs.interrupted(setting.profile):
            # A shell never loads half of a change, and a preview only reports it.
            assert kill
            result = subprocess.run(["bash", "-c", 'source "$1"', "test", str(folder(setting, "demo") / "activate.sh")],
                                    capture_output=True, text=True)
            assert result.returncode != 0
            waiting = tree(folder(setting, "demo"))
            preview = setting.preview(recipe)
            assert preview["pending_recovery"] == ["demo"] and preview["skipped"][0]["name"] == "demo" and not preview["plans"]
            assert tree(folder(setting, "demo")) == waiting
            if stop_at % 2:  # The next command recovers as well, and then installs.
                setting.install(recipe)
                previous = tree(folder(setting, "demo"))
                assert state(setting, "demo") == "ready"
                continue
            with build_apps.locked(setting.profile):
                assert envs.recover(setting.home, setting.profile) == ["demo"]
        now = tree(folder(setting, "demo"))
        if now != previous:  # Committed before the failure.
            assert metadata(setting, "demo")["requested"]["variables"] == {"STEP": str(stop_at)}
            assert state(setting, "demo") == "ready"
            previous = now
            states.add("committed")
        else:
            states.add("previous")
        assert not envs.interrupted(setting.profile)
    assert reached >= 8 and "previous" in states
    assert state(setting, "demo") == "ready"
    assert loaded(folder(setting, "demo") / "activate.sh", "STEP")["STEP"] == str(reached + 1)


def test_recovery_keeps_a_file_that_something_else_wrote(setting, apps):
    recipe = setting.recipe("demo", apps=["base"])
    setting.install(recipe)
    setting.recipe("demo", apps=["base"], variables={"STEP": "1"})
    with pytest.MonkeyPatch.context() as patch:
        writes(patch, 9, kill=True)
        with pytest.raises(Stop):
            setting.install(recipe)
    assert envs.interrupted(setting.profile) == ["demo"]
    entry = folder(setting, "demo") / "activate.sh"
    entry.write_text("# mine\n")
    error = refused(setting.install, recipe)
    assert error.code == 1 and "It is kept." in str(error) and entry.read_text() == "# mine\n"


def test_a_replaced_directory_is_never_cleaned(setting, apps):
    recipe = setting.recipe("demo", apps=["base"])
    setting.install(recipe)
    setting.recipe("demo", apps=["base"], variables={"STEP": "1"})
    with pytest.MonkeyPatch.context() as patch:
        writes(patch, 9, kill=True)
        with pytest.raises(Stop):
            setting.install(recipe)
    place = folder(setting, "demo")
    marker = (place / "publishing.json").read_bytes()
    place.rename(place.with_name("moved-away"))
    place.mkdir()
    (place / "publishing.json").write_bytes(marker)
    (place / "notes.txt").write_text("mine")
    error = refused(setting.install, recipe)
    assert "was replaced while environment demo was changed" in str(error) and (place / "notes.txt").read_text() == "mine"


def test_a_failed_cleanup_is_reported_and_not_repeated(setting, apps, monkeypatch):
    recipe = setting.recipe("demo", apps=["base"])
    remove = shutil.rmtree

    def fail(path, *args, **options):
        if Path(path).name == "candidate":
            raise OSError("busy")
        return remove(path, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", fail)
        result = setting.install(recipe)
    assert "busy" in result["cleanup_error"] and result["committed"][0]["name"] == "demo"
    assert state(setting, "demo") == "ready"
    setting.store.calls.clear()
    assert setting.install(recipe)["plans"][0]["action"] == "reuse" and not setting.store.calls


# --- remove -------------------------------------------------------------------------


def remove(setting, *names, **options):
    return envs.remove(setting.home, setting.profile, names, **{"confirm": lambda plan: None, **options})


def test_remove_unregisters_the_environment_and_keeps_software_and_recipe(setting, apps):
    recipe = setting.recipe("demo", packages=["libb"], apps=["middle"])
    setting.install(recipe, setting.recipe("second", apps=["base"]))
    software = tree(setting.home.root / "builds/artifacts", setting.profile.root / "pkg", setting.profile.root / "apps")
    preview = remove(setting, "demo", dry_run=True)
    assert instances.names(setting.profile) == ["demo", "second"]
    result = remove(setting, "demo")
    assert result["plans"] == preview["plans"]
    released = {row["name"]: row["used_by"] for row in result["plans"][0]["released"]}
    assert released == {"base": ["second"], "middle": [], "libb": []}
    assert instances.names(setting.profile) == ["second"] and not folder(setting, "demo").exists()
    assert tree(setting.home.root / "builds/artifacts", setting.profile.root / "pkg", setting.profile.root / "apps") == software
    assert (recipe / "env.yaml").is_file()
    assert sorted(path.name for path in Path(result["committed"][0]["kept"]).iterdir()) == ["activate.sh", "env.yaml", "metadata.json"]
    setting.store.calls.clear()
    assert [row["action"] for row in setting.install(recipe)["plans"][0]["apps"]] == ["reuse", "reuse"]


def test_removing_the_selected_environment_returns_to_default(setting, apps):
    setting.install(setting.recipe("demo", apps=["base"]))
    instances.choose(setting.home, "recipe", "demo")
    assert instances.choice(setting.home)["name"] == "demo"
    result = remove(setting, "demo")
    assert result["reload"] and instances.choice(setting.home)["type"] == "default"


def test_a_failed_selection_write_keeps_the_environment_selected(setting, apps, monkeypatch):
    setting.install(setting.recipe("demo", apps=["base"]))
    instances.choose(setting.home, "recipe", "demo")
    before = tree(folder(setting, "demo"))
    swap = profiles.swap_choices

    def fail(base, rows, *, undo=False):
        if not undo:
            raise ForgeError("disk full")
        return swap(base, rows, undo=undo)

    with monkeypatch.context() as patch:
        patch.setattr(profiles, "swap_choices", fail)
        refused(remove, setting, "demo")
    assert tree(folder(setting, "demo")) == before and instances.choice(setting.home)["name"] == "demo"
    assert state(setting, "demo") == "ready"


def test_an_interrupted_removal_is_undone_with_its_selection(setting, apps):
    setting.install(setting.recipe("demo", apps=["base"]))
    instances.choose(setting.home, "recipe", "demo")
    before = tree(folder(setting, "demo"))
    for stop_at in range(1, 20):
        with pytest.MonkeyPatch.context() as patch:
            writes(patch, stop_at, kill=True)
            try:
                remove(setting, "demo")
            except Stop:
                pass
            else:
                break
        with build_apps.locked(setting.profile):
            envs.recover(setting.home, setting.profile)
        if not instances.names(setting.profile):
            break
        assert tree(folder(setting, "demo")) == before
        assert instances.choice(setting.home)["name"] == "demo"
    assert stop_at > 2
    assert not instances.names(setting.profile) and instances.choice(setting.home)["type"] == "default"


def test_another_host_that_uses_it_stops_the_removal(setting, apps):
    setting.install(setting.recipe("demo", apps=["base"]))
    instances.choose(setting.home, "recipe", "demo")
    file = profiles.selection_path(setting.home)
    data = read_json(file)
    row = next(iter(data["hosts"].values()))
    data["hosts"]["other-host"] = {**row, "host": {**row["host"], "machine": "another-machine"}}
    write_json(file, data)
    error = refused(remove, setting, "demo")
    assert "still selected on another host: other-host" in str(error) and state(setting, "demo") == "ready"


def test_two_removals_at_once_end_with_one_clear_answer(setting, apps):
    setting.install(setting.recipe("demo", apps=["base"]))
    real, seen = envs._collect, []

    def twice(names, find):
        rows = real(names, find)
        if not seen:
            seen.append(1)
        return rows

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(envs, "_collect", twice)
        remove(setting, "demo")
    error = refused(remove, setting, "demo")
    assert "No environment named demo is installed" in str(error)


def test_a_damaged_record_can_still_be_removed(setting, apps):
    setting.install(setting.recipe("demo", apps=["base"]))
    (folder(setting, "demo") / "metadata.json").write_text("{broken")
    assert state(setting, "demo") == "broken"
    result = remove(setting, "demo")
    assert result["plans"][0]["reason"] and not instances.names(setting.profile)


@pytest.mark.parametrize("name", ["default", "apt"])
def test_default_cannot_be_removed(setting, name):
    assert "follows the direct apt and build requests" in str(refused(remove, setting, name))


# --- upgrade ------------------------------------------------------------------------


@pytest.fixture
def release(setting):
    from test_env_catalog import Release

    release = Release(setting.path / "release")
    release.rows.clear()
    return release


def upgrade(setting, *names, **options):
    return envs.upgrade(setting.home, setting.profile, names, **{"confirm": lambda plan: None, **options})


def test_upgrade_takes_the_new_revision_and_newer_apps(setting, apps, release):
    release.add("cbs-analysis", "Analysis", ["ubuntu24"], "apps: [base]")
    env_catalog.update(setting.home, release.index())
    setting.install("cbs-analysis")
    assert upgrade(setting)["plans"][0]["action"] == "reuse"
    apps.publish(apps.card("base", "2.0", packages=["liba"], parameters={"mode": "fast"}))
    assert setting.install("cbs-analysis")["plans"][0]["action"] == "reuse"  # A repeated install never upgrades.
    plan, = upgrade(setting)["plans"]
    assert plan["action"] == "upgrade" and "base 2.0" in plan["reason"]
    release.add("cbs-analysis", "Analysis", ["ubuntu24"], "apps: [base]\npackages: [libb]", revision="2")
    env_catalog.update(setting.home, release.index())
    upgrade(setting, "cbs-analysis")
    record = metadata(setting, "cbs-analysis")
    assert record["source"]["revision"] == "2" and record["resolved"]["apps"][0]["version"] == "2.0"


def test_upgrade_leaves_own_and_withdrawn_recipes_alone(setting, apps, release):
    release.add("cbs-analysis", "Analysis", ["ubuntu24"], "apps: [base]")
    env_catalog.update(setting.home, release.index())
    own = setting.recipe("own", apps=["base"])
    setting.install("cbs-analysis", own)
    release.rows.clear()
    release.add("node-dev", "Node", ["macos"], "packages: [tool]")
    env_catalog.update(setting.home, release.index())
    before = tree(setting.profile.root / "envs")
    result = upgrade(setting)
    assert {row["name"]: row["reason"] for row in result["skipped"]} == {
        "cbs-analysis": "The official catalog no longer lists it. It stays installed.", "own": "Installed from your own recipe."}
    assert tree(setting.profile.root / "envs") == before
    assert f"jforge env install {own}" in refused(upgrade, setting, "own").hint


# --- ownership -------------------------------------------------------------------------


def test_an_edited_managed_recipe_is_kept_and_stops_the_next_install(setting, apps):
    recipe = setting.recipe("demo", apps=["base"])
    setting.install(recipe)
    managed = folder(setting, "demo") / "env.yaml"
    managed.write_text(managed.read_text() + "# my note\n")
    for reference in (recipe, "demo"):
        error = refused(setting.install, reference)
        assert "was edited" in str(error) and "Copy it to a directory of your own" in error.hint
    assert managed.read_text().endswith("# my note\n")


def test_a_name_belongs_to_its_source(setting, apps):
    setting.install(setting.recipe("demo", apps=["base"]))
    other = setting.path / "elsewhere"
    other.mkdir()
    shutil.copy(setting.path / "projects/demo/env.yaml", other)
    error = refused(setting.install, other)
    assert "is installed from" in str(error) and "jforge env remove demo" in error.hint


def test_files_without_an_owner_stop_a_new_environment(setting, apps):
    place = folder(setting, "demo")
    place.mkdir(parents=True)
    (place / "notes.txt").write_text("mine")
    error = refused(setting.install, setting.recipe("demo", apps=["base"]))
    assert "no environment owns" in str(error) and (place / "notes.txt").read_text() == "mine"


# --- states and repair --------------------------------------------------------------------


def loaded_from(text, path):
    file = path / "entry-under-test.sh"
    file.write_text(text)
    return loaded(file, "DEMO", "LIBB_DIR", "JFORGE_ENVIRONMENT")


def repair(setting, name, **options):
    return envs.repair(setting.home, setting.profile, name, **options)


def test_repair_writes_the_entry_again_without_any_installation(setting, apps):
    setting.install(setting.recipe("demo", packages=["libb"], apps=["base"], variables={"DEMO": "1"}))
    entry = folder(setting, "demo") / "activate.sh"
    before, record = entry.read_text(), metadata(setting, "demo")
    entry.write_text("echo changed\n")
    (folder(setting, "demo") / "env.yaml").unlink()
    assert state(setting, "demo") == "broken"
    setting.store.calls.clear()
    preview = repair(setting, "demo", dry_run=True)
    assert preview["changed"] and entry.read_text() == "echo changed\n"
    values = loaded_from(before, setting.path), repair(setting, "demo")["changed"] and loaded_from(entry.read_text(), setting.path)
    assert values[0] == values[1]
    assert state(setting, "demo") == "ready" and metadata(setting, "demo") == record and not setting.store.calls
    assert not repair(setting, "demo")["changed"]


def test_lost_software_makes_it_stale_and_install_prepares_it_again(setting, apps):
    recipe = setting.recipe("demo", packages=["libb"])
    setting.install(recipe)
    shutil.rmtree(setting.profile.root / "pkg/libb-1.0")
    row = instances.describe(setting.home, setting.profile, "demo")
    assert row["status"] == "stale" and "libb" in row["reason"]
    report = repair(setting, "demo")
    assert report["problems"] and state(setting, "demo") == "stale"  # Repair never installs.
    assert setting.install("demo")["plans"][0]["action"] == "refresh"
    assert state(setting, "demo") == "ready"
