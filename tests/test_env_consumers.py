"""Run against local recipe bindings and the real consumers, without touching host packages."""

import os
import subprocess
import sys

import pytest
import yaml

from env_fixtures import Setting
from jarvis_forge import bench, checker, cmake, playlist_jobs as jobs, playlist_library, testing_run
from jarvis_forge.storage import ForgeError, read_json


@pytest.fixture
def setting(tmp_path, monkeypatch):
    instance = Setting(tmp_path, monkeypatch)
    instance.install(instance.recipe("study", packages=["libb"], variables={"OMP_NUM_THREADS": 8}))
    return instance


def test_bench_step_keeps_only_bound_packages(setting, monkeypatch):
    setting.store.transact(setting.profile, "install", ["unrelated"])
    setting.install(setting.recipe("other", packages=["unrelated"], variables={"OTHER_MODE": 1}))
    active = cmake.capture(setting.profile.root / "envs/other/activate.sh")
    for key, value in active.items():
        if os.environ.get(key) != value:
            monkeypatch.setenv(key, value)
    card = setting.path / "bench.yaml"
    card.write_text(yaml.safe_dump({
        "kind": "bench", "name": "demo", "software": {"library": {"package": "libb"}},
        "cases": {"matrix": {"seed_value": [1]}, "name": "run-${seed_value}"},
        "steps": [{"name": "use", "software": ["library"],
                   "commands": [[sys.executable, "-c",
                                 "import os; from pathlib import Path; "
                                 "assert os.environ['LIBB_DIR']; assert os.environ['OMP_NUM_THREADS']=='8'; "
                                 "assert 'UNRELATED_DIR' not in os.environ and 'OTHER_MODE' not in os.environ; "
                                 "Path('ok').touch()"]], "outputs": {"result": "ok"}}]}))
    result = bench.run(setting.home, card, environment_name="study")
    # No comparison was requested. The step passes and the case is report-only.
    assert result["status"] == "reported", result
    assert result["cases"][0]["steps"][0]["status"] == "passed"
    assert os.environ["OTHER_MODE"] == "1"


def test_recipe_exports_reach_test_process_without_caller_secrets(setting, monkeypatch):
    monkeypatch.setenv("UNRELATED_SECRET", "private-token")
    monkeypatch.setenv("OMP_NUM_THREADS", "8")
    card = setting.path / "checks.yaml"
    card.write_text(yaml.safe_dump({
        "schema_version": 2, "kind": "checker", "id": "runtime", "profiles": {"daily": ["probe"]},
        "default_profile": "daily", "environment": {"name": "study"},
        "checks": [{"id": "probe", "cache": False, "argv": [sys.executable, "-c",
                    "import os; assert os.environ['OMP_NUM_THREADS']=='8'; assert os.environ['LIBB_DIR']; "
                    "assert 'UNRELATED_SECRET' not in os.environ"]}]}))
    result = testing_run.run(setting.home, card)
    run, = result["runs"]
    assert run["status"] == "passed", run
    work = setting.home.run_path(run["run_id"])
    assert "private-token" not in (work / "environment.json").read_text()
    assert "private-token" not in (work / "environment.sh").read_text()
    before = read_json(work / "environment.json")["source"]
    env, _, after, _, _ = checker.prepare_environment(setting.home, None, {"name": "study"}, setting.path)
    assert before == after and before["kind"] == "recipe"
    probe = ["python3", "-I", "-c", "import sys; print(sys.executable, sys.prefix, sys.base_prefix)"]
    assert subprocess.check_output(probe, env=env) == subprocess.check_output(probe)


def queued(setting, monkeypatch, kind, *, argv=None):
    root = setting.path
    folder = root / "library"
    folder.mkdir()
    (root / "checks.yaml").write_text("""schema_version: 2
kind: checker
id: queued
environment: {name: study}
profiles: {daily: [sample]}
default_profile: daily
checks:
  - {id: sample, argv: [echo, ok], cache: false}
""")
    if argv:
        card = root / "checks.yaml"
        config = yaml.safe_load(card.read_text())
        config["checks"][0]["argv"] = argv
        card.write_text(yaml.safe_dump(config))
    source = {"id": "demo", "kind": kind}
    if kind == "test":
        source["path"] = "checks.yaml"
    else:
        source.update(list=[sys.executable, "-c", 'print(\'{"cases":[{"id":"sample","title":"Sample"}]}\')'],
                      run=[sys.executable, "run.py", "${request}", "${result_dir}"])
    (folder / "library.yaml").write_text(yaml.safe_dump({
        "schema_version": 1, "kind": "playlist-library", "id": "lab", "title": "Lab",
        "shelves": [{"id": "main", "title": "Main"}],
        "projects": [{"id": "work", "title": "Work", "root": "..", "shelf": "main", "sources": [source]}]}))
    library = playlist_library.load(folder)
    popen = jobs.subprocess.Popen

    def defer(argv, *args, **kwargs):
        if "jarvis_forge.playlist_jobs" not in argv:
            return popen(argv, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(jobs.subprocess, "Popen", defer)
        job = jobs.submit(setting.home, library, cases=["work/demo/sample"],
                          environment="study" if kind == "command" else None)
    directory = jobs._directory(setting.home, library, job["id"])
    unit, = read_json(directory / "request.json")["units"]
    work = directory / "unit-0"
    work.mkdir(exist_ok=True)
    return work, unit


@pytest.mark.parametrize("kind", ["command", "test"])
def test_queued_environment_cannot_be_rebound(setting, monkeypatch, kind):
    work, unit = queued(setting, monkeypatch, kind)
    setting.install(setting.recipe("study", packages=["libb"], variables={"OMP_NUM_THREADS": 2}))
    monkeypatch.setattr(jobs, "_invoke", lambda *a, **k: pytest.fail("launched under a different binding"))
    with pytest.raises(ForgeError, match="changed"):
        jobs._steps(setting.home, work, unit, False, 1)


@pytest.mark.parametrize("kind", ["command", "test"])
def test_queued_environment_accepts_unrelated_updates(setting, monkeypatch, kind):
    work, unit = queued(setting, monkeypatch, kind)
    binding = unit["environment_binding"]
    assert binding["name"] == "study" and binding["identity"]
    setting.store.transact(setting.profile, "install", ["unrelated"])
    setting.install(setting.recipe("study", packages=["libb"], variables={"OMP_NUM_THREADS": 8},
                                   description="Updated documentation"))
    (setting.path / "run.py").write_text(
        "import json,os,sys,pathlib\n"
        "assert os.environ['OMP_NUM_THREADS']=='8' and 'UNRELATED_DIR' not in os.environ\n"
        "pathlib.Path(sys.argv[2], 'result.json').write_text(json.dumps("
        "{'cases':[{'id':'sample','status':'passed'}]}))\n")
    result = jobs._steps(setting.home, work, unit, False, 1)
    assert result["sample"]["status"] == "passed"


def test_bench_reuse_and_remote_worker_check_the_effective_binding(setting, monkeypatch):
    card = setting.path / "reuse.yaml"
    card.write_text(yaml.safe_dump({
        "kind": "bench", "name": "reuse", "environment": "study",
        "cases": {"matrix": {"variant": [1]}, "name": "run-${variant}"},
        "steps": [{"name": "compute", "reuse": True,
                   "commands": [[sys.executable, "-c", "from pathlib import Path; Path('data').write_text('ok')"]],
                   "verify": [sys.executable, "-c", "import os; assert os.environ['OMP_NUM_THREADS']=='8'"],
                   "outputs": {"data": "data"}}]}))
    result = bench.run(setting.home, card)
    assert result["status"] == "reported", result
    request = read_json(setting.home.run_path(result["run_id"]) / "bench.json")
    assert request["environment_binding"]["identity"]
    setting.install(setting.recipe("study", packages=["libb"], variables={"OMP_NUM_THREADS": 8},
                                   description="Only the title changed"))
    assert bench._prepare_saved(setting.home, request)["units"][0]["action"] == "reuse"
    assert bench.verify(setting.home, card, step="compute") == {"step": "compute", "checked": 1, "failed": 0}
    setting.install(setting.recipe("study", packages=["libb"], variables={"OMP_NUM_THREADS": 3}))
    monkeypatch.setattr(cmake, "capture", lambda *a, **k: pytest.fail("loaded a replacement entry"))
    with pytest.raises(ForgeError, match="changed"):
        bench._prepare_saved(setting.home, request)
    with pytest.raises(ForgeError, match="changed"):
        bench.verify(setting.home, card, step="compute")
    with pytest.raises(ForgeError, match="environment"):
        bench.plan(setting.home, card)


def test_default_binding_ignores_named_only_installs(setting):
    before = checker.prepare_environment(setting.home, None, {}, setting.path, "default")[2]
    assert before["kind"] == "default"
    setting.install(setting.recipe("second", packages=["unrelated"]))
    assert checker.prepare_environment(setting.home, None, {}, setting.path, "default")[2] == before
    setting.store.transact(setting.profile, "install", ["unrelated"])
    assert checker.prepare_environment(setting.home, None, {}, setting.path, "default")[2] != before


def test_bound_bench_never_auto_builds_outside_the_recipe(setting, monkeypatch):
    from jarvis_forge import builds

    setting.software.publish(setting.software.card("base"), setting.software.card("extra"))
    setting.install(setting.recipe("with-base", apps=["base"]))
    selected = bench._environment(setting.home, "with-base")
    closure = bench._software_closure(setting.home, selected)
    monkeypatch.setattr(builds, "execute", lambda *a, **k: pytest.fail("used the default build path"))
    spec = {"build": "base", "rebuild": "auto", "set": {}}
    item = bench._resolve_build(setting.home, {}, "bound", spec, intent="run", closure=closure)
    assert item["artifact"] in closure["artifacts"] and item["action"] == "reuse"
    for intent in ("plan", "run"):
        with pytest.raises(ForgeError, match="selected environment"):
            bench._resolve_build(setting.home, {}, "missing", dict(spec, build="extra"), intent=intent, closure=closure)


def test_worker_rechecks_before_activating_a_replaced_recipe(setting, monkeypatch):
    from jarvis_forge.storage import fingerprint

    _, unit = queued(setting, monkeypatch, "test")
    setting.install(setting.recipe("study", packages=["libb"], variables={"OMP_NUM_THREADS": 4}))
    monkeypatch.setattr(cmake, "capture", lambda *a, **k: pytest.fail("loaded a replacement entry"))
    with pytest.raises(ForgeError, match="changed"):
        checker.prepare_environment(setting.home, None, {"name": "study"}, setting.path,
                                    expected_binding=fingerprint(unit["environment_binding"]))


def test_rerun_rejects_changed_binding_before_activation(setting, monkeypatch):
    card = setting.path / "retry.yaml"
    card.write_text(yaml.safe_dump({
        "schema_version": 2, "kind": "checker", "id": "retry", "profiles": {"daily": ["probe"]},
        "default_profile": "daily", "environment": {"name": "study"},
        "checks": [{"id": "probe", "cache": False, "argv": [sys.executable, "-c", "raise SystemExit(1)"]}]}))
    first, = testing_run.run(setting.home, card)["runs"]
    assert first["status"] == "failed" and first["steps"][0]["status"] == "failed"
    setting.install(setting.recipe("study", packages=["libb"], variables={"OMP_NUM_THREADS": 6}))
    monkeypatch.setattr(cmake, "capture", lambda *a, **k: pytest.fail("loaded a replacement entry"))
    retry, = testing_run.run(setting.home, card, rerun_failed=first["run_id"])["runs"]
    assert retry["status"] == "failed" and "environment changed" in retry["error"]
    assert not retry["steps"]
