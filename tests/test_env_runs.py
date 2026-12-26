"""Run the actual consumers against an isolated managed environment."""

from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from env_fixtures import Setting
from jarvis_forge import bench, bench_exec, checker, cmake, env_pins
from jarvis_forge import playlist_bench, playlist_jobs, test_discovery, testing_run
from jarvis_forge.package_lifecycle import protect_apps
from jarvis_forge.storage import ForgeError, read_json
from test_env_consumers import queued


@pytest.fixture
def setting(tmp_path, monkeypatch):
    value = Setting(tmp_path, monkeypatch)
    value.install(value.recipe("study", packages=["libb"]))
    monkeypatch.setattr(testing_run, "probe_packages", lambda *a, **k: ("packages", []))
    return value


def probe(setting, name="study"):
    """Check the OS lock from the child, independently of the controller."""
    return f"""
from pathlib import Path
import fcntl, json
owners = []
for pin in Path({str(setting.profile.root / 'locks/runs')!r}).glob('*-run.json'):
    with pin.open() as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            row = json.load(stream)
            if row['environment'] == {name!r}:
                owners.append(row['owner'])
assert len(owners) == 1, owners
Path({str(setting.path / 'observed')!r}).write_text(owners[0])
"""


def checked(setting, consumer):
    assert not env_pins.active(setting.profile)
    assert not list((setting.profile.root / "locks/runs").glob("*-run.json"))
    assert consumer in (setting.path / "observed").read_text().lower()


def card(setting, code, kind="test"):
    path = setting.path / "checks.yaml"
    data = {"schema_version": 1, "kind": "checker", "id": "study", "environment": {"name": "study"}}
    if kind != "checker":
        data.update(schema_version=2, profiles={"daily": ["probe"]}, default_profile="daily")
    if kind == "discovery":
        (setting.path / "test_sample.py").write_text(code + "\ndef test_one(): pass\n")
        data["groups"] = [{"id": "probe", "match": ["test_sample.py"], "inputs": ["test_sample.py"]}]
    else:
        data["checks"] = [{"id": "probe", "cache": False, "argv": [sys.executable, "-c", code]}]
    path.write_text(yaml.safe_dump(data))
    return path


@pytest.mark.parametrize("kind", ["test", "test-default", "checker", "discovery", "playlist", "playlist-test"])
def test_workers_hold_the_binding_until_the_child_finishes(setting, monkeypatch, kind):
    code = probe(setting)
    if kind == "test-default":
        setting.store.transact(setting.profile, "install", ["liba"])
        path = card(setting, probe(setting, "default"))
        assert testing_run.run(setting.home, path, environment_name="default")["status"] == "passed"
    elif kind in {"test", "checker", "discovery"}:
        path = card(setting, code, kind)
        if kind == "discovery":
            assert test_discovery.discover_card(setting.home, path)["confirmed"]
        else:
            runner = checker if kind == "checker" else testing_run
            assert runner.run(setting.home, path)["status"] == "passed"
    else:
        work, unit = queued(setting, monkeypatch, "command" if kind == "playlist" else "test",
                            argv=[sys.executable, "-c", code])
        assert not env_pins.active(setting.profile)
        (setting.path / "run.py").write_text(code + """
import sys
Path(sys.argv[2], 'result.json').write_text(json.dumps({'cases':[{'id':'sample','status':'passed'}]}))
""")
        assert playlist_jobs._steps(setting.home, work, unit, False, 1)["sample"]["status"] == "passed"
    checked(setting, kind.split("-")[0])


def test_bench_run_verify_and_array_task_hold_only_during_execution(setting, monkeypatch):
    path = setting.path / "bench.yaml"
    code = probe(setting)
    path.write_text(yaml.safe_dump({
        "kind": "bench", "name": "study", "environment": "study",
        "cases": {"matrix": {"n": [1]}, "name": "run-${n}"},
        "steps": [{"name": "compute", "reuse": True,
                   "commands": [[sys.executable, "-c", code + "\nPath('data').touch()"]],
                   "verify": [sys.executable, "-c", code], "outputs": {"data": "data"}}]}))
    bench.plan(setting.home, path)
    assert not (setting.profile.root / "locks/runs").exists()
    result = bench.run(setting.home, path)
    assert result["status"] == "reported"
    checked(setting, "bench")
    (setting.path / "observed").unlink()
    assert bench.verify(setting.home, path, step="compute")["checked"] == 1
    checked(setting, "bench")
    (setting.path / "observed").unlink()
    directory = setting.home.run_path(result["run_id"])

    def repeat(*args):
        subprocess.run([sys.executable, "-c", code], check=True)
        return "passed"

    monkeypatch.setattr(bench, "_run_repeat", repeat)
    bench_exec.exec_task(directory, "run-1/compute/0")
    checked(setting, "bench")


def test_concurrent_removal_keeps_only_the_running_closure(setting):
    setting.store.transact(setting.profile, "install", ["unrelated"])
    command = probe(setting) + f"""
import sys
sys.path.insert(0, {str(Path(env_pins.__file__).resolve().parents[1])!r})
from jarvis_forge import env_transactions
from jarvis_forge.storage import ForgeHome, ForgeError
from jarvis_forge.package_lifecycle import protect_apps
base = ForgeHome(Path({str(setting.home.root)!r}))
profile = ForgeHome(Path({str(setting.profile.root)!r}))
result = env_transactions.remove(base, profile, ['study'], confirm=lambda plan: None)
assert owners[0] in result['plans'][0]['released'][0]['used_by']
protect_apps(profile, {{'remove': [{setting.store.row(setting.profile, 'unrelated')!r}]}})
try:
    protect_apps(profile, {{'remove': [{setting.store.row(setting.profile, 'libb')!r}]}})
except ForgeError as exc:
    assert owners[0] in str(exc)
else:
    raise AssertionError('The bound library was no longer protected.')
Path({str(setting.path / 'removed')!r}).touch()
raise SystemExit(1)
"""
    result = testing_run.run(setting.home, card(setting, command))
    assert result["status"] == "failed" and (setting.path / "removed").is_file()
    checked(setting, "test")
    protect_apps(setting.profile, {"remove": [setting.store.row(setting.profile, "libb")]})


def test_capture_failure_releases_the_pin(setting, monkeypatch):
    def fail(*args, **kwargs):
        assert env_pins.active(setting.profile)
        raise ForgeError("activation stopped")

    monkeypatch.setattr(cmake, "capture", fail)
    result, = testing_run.run(setting.home, card(setting, "pass"))["runs"]
    assert result["status"] == "failed" and "activation stopped" in result["error"]
    assert not env_pins.active(setting.profile)


def test_inherited_shell_is_protected_without_reactivation(setting, monkeypatch):
    active = cmake.capture(setting.profile.root / "envs/study/activate.sh")
    for key in ("JFORGE_PROFILE_INSTANCE", "JFORGE_ENV_NAME", "JFORGE_ENV_REVISION", "_JFORGE_PROFILE_BUILD_ENV"):
        monkeypatch.setenv(key, active[key])
    path = card(setting, probe(setting))
    data = yaml.safe_load(path.read_text())
    del data["environment"]
    path.write_text(yaml.safe_dump(data))
    assert testing_run.run(setting.home, path)["status"] == "passed"
    checked(setting, "test")
    setting.install(setting.recipe("study", packages=["libb"], variables={"LEVEL": 2}))
    assert testing_run.run(setting.home, path)["status"] == "failed"
    assert not env_pins.active(setting.profile)


@pytest.mark.parametrize("source", ["package", "build"])
def test_direct_bench_software_pins_the_selected_roots(setting, monkeypatch, source):
    from jarvis_forge import apt_profiles, build_apps

    setting.store.transact(setting.profile, "install", ["liba", "unrelated"])
    monkeypatch.setattr(apt_profiles, "validate_active", lambda profile: None)
    if source == "build":
        setting.software.publish(setting.software.card("solver", packages=["liba"]))
        build_apps.install(setting.home, "solver", scope=setting.profile, confirm=lambda plan: None)
    reference = {"build": "solver"} if source == "build" else {"package": "liba"}
    path = setting.path / "direct.yaml"
    path.write_text(yaml.safe_dump({
        "kind": "bench", "name": "direct", "software": {"lib": reference},
        "cases": {"matrix": {"n": [1]}, "name": "case-${n}"},
        "steps": [{"name": "use", "software": ["lib"], "commands": [["true"]]}]}))

    def removal(name):
        protect_apps(setting.profile, {"remove": [setting.store.row(setting.profile, name)]})

    def check(*args, **kwargs):
        pin, = env_pins.active(setting.profile)
        if source == "build":
            assert pin["resolved"]["apps"][0]["name"] == "solver"
            with pytest.raises(ForgeError, match="bench"):
                build_apps.install(setting.home, "solver", scope=setting.profile, rebuild=True, confirm=lambda plan: None)
        else:
            with pytest.raises(ForgeError, match="bench"):
                removal("liba")
        removal("unrelated")
        (setting.path / "observed").write_text(pin["name"])

    monkeypatch.setattr(bench, "_run_chain", check)
    result = bench.run(setting.home, path)
    checked(setting, "bench")
    if source == "package":
        request = read_json(setting.home.run_path(result["run_id"]) / "bench.json")
        setting.store.catalog["liba"]["build"] = "b"
        setting.store.transact(setting.profile, "install", ["liba"])
        with pytest.raises(ForgeError, match="changed"):
            bench._prepare_saved(setting.home, request)


def test_queued_bench_rechecks_the_submitted_binding_inside_the_worker(setting, monkeypatch):
    from jarvis_forge import env_runtime
    from jarvis_forge.storage import fingerprint

    prior = env_runtime.queued_binding(setting.home, "study", {}, None)
    path = setting.path / "bench.yaml"
    path.write_text(yaml.safe_dump({
        "kind": "bench", "name": "queued", "environment": "study",
        "cases": {"matrix": {"n": [1]}, "name": "case-${n}"},
        "steps": [{"name": "use", "commands": [[sys.executable, "-c", probe(setting)]]}]}))
    unit = {"root": str(setting.path), "source": {"kind": "bench", "path": path.name},
            "environment": None, "cases": ["lab/demo/case-1"], "environment_binding": prior}
    unit.update(playlist_bench.freeze(unit))
    work = setting.path / "job-1/unit-0"
    work.mkdir(parents=True)
    assert not env_pins.active(setting.profile)
    assert playlist_jobs._steps(setting.home, work, unit, False, 1)["case-1"]["status"] == "passed"
    checked(setting, "playlist")
    setting.install(setting.recipe("study", packages=["libb"], variables={"MODE": 2}))
    monkeypatch.setenv("_JFORGE_PLAYLIST_BENCH_BINDING", fingerprint(prior))
    monkeypatch.setattr(cmake, "capture", lambda *a, **k: pytest.fail("Loaded another environment"))
    with pytest.raises(ForgeError, match="changed"):
        bench.run(setting.home, path)
