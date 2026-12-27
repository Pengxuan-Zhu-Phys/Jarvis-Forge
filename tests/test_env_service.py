"""Use environments the way a verification project does: through functions, never through a shell."""

import os
import signal
import subprocess
import sys

import pytest

from env_fixtures import Setting, tree
from jarvis_forge import build_apps, env_instances as instances, env_pins, env_service as service, env_transactions as envs
from jarvis_forge.package_lifecycle import protect_apps
from jarvis_forge.storage import ForgeError, read_json, write_json


@pytest.fixture
def setting(tmp_path, monkeypatch):
    return Setting(tmp_path, monkeypatch)


@pytest.fixture
def apps(setting):
    soft = setting.software
    soft.publish(soft.card("base", packages=["liba"], parameters={"mode": "fast"}), soft.card("top", requires={"base": ">=1"}),
                 soft.bundle("tools", ["tool"]))
    return soft


def declared(setting, name="demo-smoke", file="bin/demo.yaml", **needs):
    return service.declare(name, setting.path / file, **needs)


def refused(function, *args, **options):
    with pytest.raises(ForgeError) as caught:
        function(*args, **options)
    return caught.value


def ready(setting, target, **options):
    return service.prepare(setting.home, setting.profile, target, confirm=lambda plan: None, **options)


def test_a_project_prepares_and_uses_what_it_declares(setting, apps, monkeypatch):
    target = declared(setting, packages=["libb"], apps=["top"], variables={"OMP_NUM_THREADS": 4})
    before = tree(setting.profile.root)
    assert service.inspect(setting.home, setting.profile, target) == {
        "name": "demo-smoke", "profile": "default", "installed": False, "status": None, "ready": False, "problems": []}
    plan, = service.plan(setting.home, setting.profile, [target])["plans"]
    assert {row["name"]: row["action"] for row in plan["apps"]} == {"base": "install", "top": "install"}
    assert tree(setting.profile.root) == before
    result = ready(setting, target)
    assert result["report"]["committed"][0]["name"] == "demo-smoke"
    assert instances.choice(setting.home)["type"] == "default"  # The shell of the user loads what it loaded before.
    monkeypatch.setenv("LIBB_DIR", "/from/the/caller")
    with service.use(setting.home, setting.profile, result["binding"], "run 0001") as variables:
        assert variables["OMP_NUM_THREADS"] == "4" and variables["LIBB_DIR"].endswith("libb-1.0")
        assert "top-1.0" in variables["CMAKE_PREFIX_PATH"]
    assert os.environ["LIBB_DIR"] == "/from/the/caller"


def test_a_ready_environment_is_used_without_any_installation(setting, apps):
    target = declared(setting, packages=["libb"])
    error = refused(ready, setting, target, install=False)
    assert "may not install software" in str(error) and not instances.names(setting.profile)
    first = ready(setting, target)
    setting.store.calls.clear()
    before = tree(setting.profile.root / "envs")
    for install in (False, True):
        assert ready(setting, target, install=install)["binding"] == first["binding"]
    assert tree(setting.profile.root / "envs") == before and not setting.store.calls
    other = declared(setting, packages=["libb", "unrelated"])
    row = service.inspect(setting.home, setting.profile, other)
    assert row["status"] == "ready" and not row["ready"]
    assert "asks for other software" in str(refused(ready, setting, other, install=False))


def test_declarations_name_the_field_of_the_project_file(setting):
    error = refused(declared, setting, packages=[""], variables={"LD_LIBRARY_PATH": "/x"})
    assert str(setting.path / "bin/demo.yaml") in str(error) and "variables.LD_LIBRARY_PATH" in str(error)
    assert {row["line"] for row in error.details["problems"]} == {None}
    assert "Unknown environment field: software" in str(refused(declared, setting, software=["root"]))


def test_one_name_never_serves_two_project_files(setting):
    ready(setting, declared(setting, packages=["libb"]))
    error = refused(ready, setting, declared(setting, file="other/demo.yaml", packages=["libb"]))
    assert "is installed from" in str(error) and "bin/demo.yaml" in str(error)
    row = service.inspect(setting.home, setting.profile, declared(setting, file="other/demo.yaml", packages=["libb"]))
    assert not row["ready"] and row["problems"][0]["part"] == "source"


def test_two_declarations_share_packages_and_stay_apart(setting):
    first = ready(setting, declared(setting, "first", packages=["libb"]))
    second = ready(setting, declared(setting, "second", packages=["libb", "unrelated"]))
    assert [row["name"] for row in second["report"]["changes"]["install"]] == ["unrelated"]
    with service.use(setting.home, setting.profile, first["binding"], "run 0001") as variables:
        assert "UNRELATED_DIR" not in variables and variables["LIBB_DIR"]


def test_a_changed_environment_is_refused_at_the_start_of_a_run(setting):
    binding = ready(setting, declared(setting, packages=["libb"]))["binding"]
    ready(setting, declared(setting, packages=["libb"], variables={"MODE": "2"}))
    error = refused(service.use(setting.home, setting.profile, binding, "run 0001").__enter__)
    assert "changed after the task was prepared" in str(error) and not env_pins.active(setting.profile)


def test_a_run_keeps_its_software_after_the_environment_is_gone(setting, apps):
    binding = ready(setting, declared(setting, packages=["libb"], apps=["base"]))["binding"]
    liba = setting.store.row(setting.profile, "liba")
    with service.use(setting.home, setting.profile, binding, "run 0007"):
        assert [row["name"] for row in env_pins.active(setting.profile)] == ["run 0007"]
        plan, = envs.remove(setting.home, setting.profile, ["demo-smoke"], confirm=lambda plan: None)["plans"]
        assert {row["name"]: row["used_by"] for row in plan["released"]}["libb"] == ["run 0007"]
        error = refused(protect_apps, setting.profile, {"remove": [liba]})
        assert "run 0007 → base 1.0 → liba 1.0" in str(error) and "Wait until this run ends: run 0007" in error.hint
        error = refused(build_apps.remove, setting.home, ["base"], scope=setting.profile, confirm=lambda plan: None)
        assert "run 0007 → base 1.0" in str(error)
    protect_apps(setting.profile, {"remove": [liba]})
    assert not list((setting.profile.root / "locks/runs").glob("*-run.json"))


def test_the_default_environment_can_be_held_as_well(setting):
    setting.store.transact(setting.profile, "install", ["libb"])
    binding = service.bind(setting.home, setting.profile, "default")
    assert ready(setting, "default")["binding"] == binding
    with service.use(setting.home, setting.profile, binding, "run 0001"):
        assert "run 0001 → libb 1.0" in str(refused(
            protect_apps, setting.profile, {"remove": [setting.store.row(setting.profile, "libb")]}))


def test_a_killed_run_blocks_nothing(setting):
    binding = ready(setting, declared(setting, packages=["libb"]))["binding"]
    record = setting.path / "binding.json"
    write_json(record, binding)
    code = ("import sys, time\nfrom pathlib import Path\nfrom jarvis_forge import env_service\n"
            "from jarvis_forge.storage import ForgeHome, read_json\n"
            "home = ForgeHome(Path(sys.argv[1])); profile = ForgeHome(home.root / 'profiles/default')\n"
            "with env_service.use(home, profile, read_json(Path(sys.argv[2])), 'run 0009'):\n"
            "    print('ready', flush=True); time.sleep(60)\n")
    process = subprocess.Popen([sys.executable, "-c", code, str(setting.home.root), str(record)], stdout=subprocess.PIPE, text=True)
    try:
        assert process.stdout.readline().strip() == "ready"
        assert [row["name"] for row in env_pins.active(setting.profile)] == ["run 0009"]
    finally:
        os.kill(process.pid, signal.SIGKILL)
        process.wait()
        process.stdout.close()
    assert not env_pins.active(setting.profile)
    assert list((setting.profile.root / "locks/runs").glob("*-run.json"))
    with build_apps.locked(setting.profile):
        envs.recover(setting.home, setting.profile)
    assert not list((setting.profile.root / "locks/runs").glob("*-run.json"))


def test_a_fixed_environment_is_compared_with_the_declaration(setting, apps):
    setting.install(setting.recipe("study", packages=["libb"], apps=["top", "tools"], variables={"MODE": "1"}))
    check = lambda **needs: service.unmet(setting.home, setting.profile, "study", declared(setting, **needs))
    assert check(packages=["libb"], apps=["top", "tools"], variables={"MODE": "1"}) == []
    assert check(apps=[{"name": "tools", "set": {"mode": "fast"}}]) == [
        "tools in study was built with mode=None, not fast."]
    assert check(packages=["libb@1.0"], apps=["base@1.0", {"name": "base", "set": {"mode": "fast"}}][:1]) == []
    rows = check(packages=["unrelated", "libb@2"], apps=["missing", "top@2.0", {"name": "base", "set": {"mode": "slow"}}],
                 exclude=["tools"], variables={"MODE": "2"})
    assert rows == ["study does not contain package unrelated.", "Package libb@2 is not proven in study.",
                    "study does not contain app missing.", "study contains top 1.0, not 2.0.",
                    "base in study was built with mode=fast, not slow.",
                    "study contains tools, which this declaration excludes.", "study does not set MODE=2."]
    assert service.unmet(setting.home, setting.profile, "nothing", declared(setting, packages=["libb"])) == [
        "Environment nothing is not installed in profile default."]


def test_upgrade_leaves_the_environment_of_a_project_to_the_project(setting):
    ready(setting, declared(setting, packages=["libb"]))
    run = lambda *names: envs.upgrade(setting.home, setting.profile, names, confirm=lambda plan: None)
    assert run()["skipped"] == [{"name": "demo-smoke", "reason": "Its verification project updates it.", "hint": None}]
    assert "belongs to a verification project" in str(refused(run, "demo-smoke"))
    assert read_json(setting.profile.root / "envs/demo-smoke/metadata.json")["source"]["kind"] == "project"


def test_a_run_also_blocks_rebuilds_and_replacements(setting, apps):
    binding = ready(setting, declared(setting, packages=["libb"], apps=["base"]))["binding"]
    libb = setting.store.row(setting.profile, "libb")
    with service.use(setting.home, setting.profile, binding, "run 0003"):
        envs.remove(setting.home, setting.profile, ["demo-smoke"], confirm=lambda plan: None)
        error = refused(build_apps.install, setting.home, "base", scope=setting.profile, rebuild=True, confirm=lambda plan: None)
        assert "run 0003" in str(error)
        for change in ("rebuild", "remove"):
            error = refused(protect_apps, setting.profile, {change: [libb]})
            assert "run 0003 → libb 1.0" in str(error)
    build_apps.install(setting.home, "base", scope=setting.profile, rebuild=True, confirm=lambda plan: None)


def test_asking_for_a_package_directly_makes_it_a_request_of_the_user(setting):
    ready(setting, declared(setting, packages=["libb"]))
    state = lambda: read_json(setting.profile.root / "packages.json")["spack"]
    assert "libb" in state()["environment_roots"]
    setting.store.transact(setting.profile, "install", ["libb"])
    assert "libb" in state()["roots"] and "libb" not in state().get("environment_roots", [])


def test_an_unreadable_run_record_stops_changes(setting):
    """Nothing proves that the run ended, so its software stays until someone looks."""
    ready(setting, declared(setting, packages=["libb"]))
    runs = setting.profile.root / "locks/runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / "0001-run.json").symlink_to(setting.path / "elsewhere.json")
    error = refused(protect_apps, setting.profile, {"remove": [setting.store.row(setting.profile, "unrelated") or
                                                              setting.store.row(setting.profile, "libb")]})
    assert "record of a run in progress cannot be read" in str(error)
    assert (runs / "0001-run.json").is_symlink()
