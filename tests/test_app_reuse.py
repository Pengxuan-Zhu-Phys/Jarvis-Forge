"""Decide what one install request needs: reuse, enable, resume or rebuild."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

from jarvis_forge import build_apps, builds, cmake, unified_profiles as profiles
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json, write_text
from test_app_dependencies import edit, home, install, request, scope, store
from test_project_builds import projects, save


@pytest.fixture
def tool(tmp_path):
    """A program that prints the identity of the `liba` header it was compiled with."""
    if not shutil.which("cmake"):
        pytest.skip("CMake not installed")
    source = tmp_path / "tool-src"
    source.mkdir()
    (source / "main.cpp").write_text('#include <liba.h>\n#include <cstdio>\nint main(){puts(LIBA_BUILD);return 0;}\n')
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(Tool LANGUAGES CXX)\nadd_executable(tool main.cpp)\n"
        "target_include_directories(tool PRIVATE ${LIBA}/include)\ninstall(TARGETS tool DESTINATION bin)\n")
    gate = tmp_path / "gate"
    recipe = save(
        tmp_path / "tool.yaml", id="tool", sources={"tool": {"path": str(source)}},
        steps=[{"id": "deps", "uses": "apt.install", "with": {"specs": ["liba"]}},
               {"id": "tool", "uses": "cmake.project", "needs": ["deps"], "with": {
                   "source": "${sources.tool}", "dependencies": ["deps"],
                   "cache": {"LIBA": {"type": "PATH", "value": "${packages.liba.prefix}"}},
                   "export": {"package": "Tool", "version": "1.0"}}},
               {"id": "gate", "uses": "command", "needs": ["tool"], "with": {"argv": ["test", "-f", str(gate)]}}],
        outputs={"installation": {"step": "tool", "publish_after": ["gate"]}})
    gate.touch()

    class Tool:
        path = recipe

        def close(self):
            gate.unlink()

        def open(self):
            gate.touch()

        def run(self, prefix):
            return subprocess.run([str(Path(prefix) / "bin/tool")], text=True, capture_output=True, check=True).stdout.strip()

    return Tool()


def never(plan):
    pytest.fail("This request must not change packages or rebuild an app.")


def again(home, reference, **options):
    return build_apps.install(home, str(reference), confirm=never, **options)


def row(home, name, version=None):
    found, = [row for row in build_apps.installed(home) if row["name"] == name and version in (None, row["version"])]
    return found


def replace(store, scope, name):
    """Install another build of a package at the same prefix, with an old timestamp."""
    store.catalog[name]["build"] = "b"
    store.deposit(scope, name)
    header = Path(store.row(scope, name)["prefix"]) / "include" / f"{name}.h"
    os.utime(header, (1, 1))


def command(home, capsys, *argv):
    code = main(["--home", str(home.root), "--json", *argv])
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("change", ["package", "app", "activation", "description"])
def test_unrelated_changes_reuse_the_installed_app(home, scope, store, projects, tool, change):
    install(home, tool.path)
    workspace = Path(row(home, "tool")["workspace"])
    if change == "package":
        store.transact(scope, "install", ["unrelated"])
    elif change == "app":
        install(home, projects[0])
    elif change == "activation":
        with (scope.root / "spack/runtime/activate.sh").open("a") as stream:
            stream.write("# republished\n")
        profiles.refresh_activation(scope)
    else:
        edit(workspace / "build.yaml", lambda config: config.update(description="A better text"))
    calls = list(store.calls)
    result = again(home, "tool")
    assert result["status"] == "passed" and result["action"] == "reused" and not result["runs"]
    assert store.calls == calls and row(home, "tool")["status"] == "ready"
    planned = build_apps.install(home, "tool", dry_run=True)
    assert [(item["name"], item["action"]) for item in planned["apps"]] == [("tool", "reuse")]
    assert store.calls == calls


def test_disabled_intact_version_is_enabled_again_after_other_commits(home, scope, store, tool):
    install(home, tool.path)
    edit(tool.path, lambda config: config["steps"][1]["with"]["export"].update(version="2.0"))
    install(home, tool.path)
    store.transact(scope, "install", ["unrelated"])
    assert [item["enabled"] for item in build_apps.installed(home)] == [False, True]
    planned = build_apps.install(home, "tool@1.0", dry_run=True)
    assert planned["apps"][0]["action"] == "enable"
    result = again(home, "tool@1.0")
    assert result["action"] == "enabled" and not result["runs"]
    assert row(home, "tool", "1.0")["enabled"] and not row(home, "tool", "2.0")["enabled"]


@pytest.mark.parametrize("change,state,reason", [
    ("package", "stale", "liba@1.0 .*replaced by another build"),
    ("library", "broken", "liba@1.0 is missing or modified"),
    ("program", "broken", "missing or modified: .*bin/tool"),
    ("python", "stale", "built for Python"),
    ("record", "broken", "dependency record .* is missing"),
])
def test_unusable_app_is_reported_and_never_handed_over(home, scope, store, tool, capsys, change, state, reason):
    import re
    install(home, tool.path)
    item = row(home, "tool")
    if change == "package":
        replace(store, scope, "liba")
    elif change == "library":
        (Path(store.row(scope, "liba")["prefix"]) / "lib/libliba.so").write_text("overwritten")
    elif change == "program":
        (Path(item["prefix"]) / "bin/tool").write_text("overwritten")
    elif change == "python":
        data = read_json(scope.root / "metadata.json")
        data["python"]["base_prefix"] = "/another/python"
        write_json(scope.root / "metadata.json", data)
    else:
        (home.root / "builds/artifacts" / item["artifact_id"] / "dependencies.json").unlink()
    item, = build_apps.installed(home, scope)
    assert item["status"] == state and re.search(reason, item["reason"]) and item["enabled"]
    if change == "python":
        return  # The profile itself refuses another interpreter before any command.
    code, listed = command(home, capsys, "build", "list")
    assert code == 0 and listed["builds"][0]["status"] == state and re.search(reason, listed["builds"][0]["reason"])
    assert main(["--home", str(home.root), "build", "show", "tool", "--path"]) == 2
    output = capsys.readouterr()
    assert output.out == "" and state in output.err


def test_broken_dependency_is_rebuilt_before_its_consumer(home, scope, store, projects):
    producer, consumer = projects
    request(producer, "liba")
    install(home, consumer)
    before = row(home, "tiny")["artifact_id"], row(home, "consumer")["artifact_id"]
    replace(store, scope, "liba")
    planned = build_apps.install(home, "consumer", dry_run=True)
    assert [(item["name"], item["action"]) for item in planned["apps"]] == [("tiny", "rebuild"), ("consumer", "rebuild")]
    assert "liba@1.0" in planned["apps"][0]["reason"] and "tiny" in planned["apps"][1]["reason"]
    result = install(home, "consumer")
    assert result["action"] == "installed"
    assert {item["name"]: item["status"] for item in build_apps.installed(home)} == {"tiny": "ready", "consumer": "ready"}
    assert again(home, "consumer")["action"] == "reused"
    # A consumer that still works keeps protecting the app it was built with.
    with pytest.raises(ForgeError, match="consumer"):
        build_apps.install(home, "tiny", rebuild=True, confirm=lambda plan: None)


def preset_apps(tmp_path):
    """Two programs in one shared checkout; their presets write the same build directory."""
    source = tmp_path / "shared"
    source.mkdir()
    (source / "main.cpp").write_text("int main(){return 0;}\n")
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(Shared LANGUAGES CXX)\nadd_executable(${PROGRAM} main.cpp)\n")
    (source / "CMakePresets.json").write_text(json.dumps({"version": 3, "configurePresets": [
        {"name": name, "generator": "Unix Makefiles", "binaryDir": "${sourceDir}/build", "cacheVariables": {"PROGRAM": name}}
        for name in ("one", "two")]}))
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    (source / ".gitignore").write_text("build/\n")
    subprocess.run(["git", "-C", str(source), "add", "."], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "x"], check=True)
    for name in ("one", "two"):
        save(tmp_path / f"{name}.yaml", id=name, sources={"shared": {"path": str(source)}}, steps=[
            {"id": name, "uses": "cmake.project", "with": {
                "source": "${sources.shared}", "in_place": True, "configure_preset": name, "binary_dir": "preset",
                "lock": "source", "targets": [name], "phases": ["configure", "build"], "required_files": [f"build/{name}"],
                "export": {"package": name, "version": "1.0"}}}],
            outputs={"installation": {"step": name, "publish_after": [name]}})
    return source


def test_switching_a_shared_preset_keeps_programs_that_did_not_change(home, scope, store, tmp_path):
    if not shutil.which("cmake") or not shutil.which("make") or not shutil.which("git"):
        pytest.skip("CMake, make and git are required")
    source = preset_apps(tmp_path)
    install(home, tmp_path / "one.yaml")
    install(home, tmp_path / "two.yaml")
    assert row(home, "one")["status"] == "ready" and row(home, "two")["status"] == "ready"
    result = again(home, "one")
    assert result["action"] == "reused" and not result["runs"]
    (source / "build/one").write_text("built by hand")
    assert row(home, "one")["status"] == "broken" and row(home, "two")["status"] == "ready"
    install(home, "one")
    assert row(home, "one")["status"] == "ready"


def test_failed_install_resumes_after_an_unrelated_package_commit(home, scope, store, tool):
    tool.close()
    failed = build_apps.install(home, str(tool.path), confirm=lambda plan: None)
    assert failed["status"] == "failed"
    store.transact(scope, "install", ["unrelated"])
    calls = len(store.calls)
    planned = build_apps.install(home, "tool", dry_run=True)
    assert planned["apps"][0]["action"] == "resume"
    tool.open()
    result = install(home, "tool")
    assert result["runs"][0]["run_id"] == failed["runs"][0]["run_id"]
    assert [call for call in store.calls[calls:] if call[0] != "plan"] in ([], [("install", ["liba"])])
    built = [item for item in Path(result["runs"][0]["attempt"]).rglob("command-*.json")
             if "-S" in read_json(item)["requested_argv"]]
    assert not built, "An intact configuration is not repeated."


@pytest.mark.parametrize("change", ["package", "compiler"])
def test_resume_starts_again_at_the_first_step_that_no_longer_holds(home, scope, store, tool, monkeypatch, change):
    tool.close()
    failed = build_apps.install(home, str(tool.path), confirm=lambda plan: None)
    assert failed["status"] == "failed"
    if change == "package":
        replace(store, scope, "liba")
    else:
        original = cmake.tools

        def tools(environment):
            found = original(environment)
            found["CXX"] = {**found["CXX"], "version": "another release"}
            return found

        monkeypatch.setattr(builds.cmake, "tools", tools)
    tool.open()
    result = install(home, "tool")
    assert result["runs"][0]["run_id"] == failed["runs"][0]["run_id"]
    item = row(home, "tool")
    # An incremental build would miss the replaced header: its timestamp is old.
    assert item["status"] == "ready" and tool.run(item["prefix"]) == store.hash("liba")
    assert again(home, "tool")["action"] == "reused"


def test_killed_install_is_interrupted_and_resumes(home, scope, store, tool, monkeypatch):
    step = builds._step
    child = os.fork()
    if not child:
        def killed(home, current, *args, **options):
            if current["id"] == "gate":
                os._exit(9)
            return step(home, current, *args, **options)
        builds._step = killed
        try:
            build_apps.install(home, str(tool.path), confirm=lambda plan: None)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
    unfinished, = build_apps.unfinished(home, scope)
    assert unfinished["name"] == "tool" and unfinished["last_attempt"]["status"] == "interrupted"
    result = install(home, "tool")
    assert result["runs"][0]["run_id"] == unfinished["last_attempt"]["run_id"]
    assert not build_apps.unfinished(home, scope)


def test_failed_rebuild_keeps_the_app_and_reports_the_last_failure(home, scope, store, tool, capsys):
    install(home, tool.path)
    tool.close()
    failed = build_apps.install(home, "tool", rebuild=True, confirm=lambda plan: None)
    assert failed["status"] == "failed"
    item = row(home, "tool")
    assert item["status"] == "ready" and item["enabled"]
    assert item["last_attempt"]["status"] == "failed" and item["last_attempt"]["run_id"] == failed["runs"][0]["run_id"]
    assert item["last_attempt"]["step"] == "gate" and item["last_attempt"]["reason"]
    assert main(["--home", str(home.root), "build", "list"]) == 0
    text = capsys.readouterr().out
    assert "ready" in text and "Last build failed at step gate." in text
    assert again(home, "tool")["action"] == "reused"
    tool.open()
    build_apps.install(home, "tool", rebuild=True, confirm=lambda plan: None)
    assert row(home, "tool")["last_attempt"]["status"] == "passed"


def test_running_build_is_shown_as_building_and_cannot_start_twice(home, scope, store, tool):
    install(home, tool.path)
    item = row(home, "tool")
    result = home.root / "runs" / item["last_attempt"]["run_id"] / "result.json"
    write_json(result, {**read_json(result), "status": "running"})
    assert row(home, "tool")["last_attempt"]["status"] == "interrupted"
    with (scope.root / "locks/apps.lock").open("a+") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        item = row(home, "tool")
        assert item["status"] == "building" and item["last_attempt"]["status"] == "building"
        with pytest.raises(ForgeError, match="Another app operation"):
            build_apps.install(home, "tool", confirm=lambda plan: None)
    assert row(home, "tool")["status"] == "ready"


def test_requested_parameters_stay_until_they_are_changed(home, scope, store, projects, monkeypatch):
    producer, _ = projects
    monkeypatch.setattr(build_apps.build_catalog, "acquire", lambda *args, **options: producer)
    install(home, producer, parameters={"cxx_standard": 20})
    assert again(home, "tiny")["action"] == "reused"
    assert build_apps.upgrade(home, dry_run=True)["apps"] == []
    planned = build_apps.install(home, "tiny", parameters={"cxx_standard": 17}, dry_run=True)
    assert planned["apps"][0]["action"] == "rebuild" and "parameters" in planned["apps"][0]["reason"]
    result = install(home, "tiny", parameters={"cxx_standard": 17})
    assert result["runs"] and again(home, "tiny")["action"] == "reused"
    assert builds.artifact(home, row(home, "tiny")["artifact_id"])["context"]["cxx_standard"] == "17"


def test_changed_source_is_a_new_request_for_a_healthy_app(home, scope, store, projects, tmp_path):
    producer, _ = projects
    install(home, producer)
    (tmp_path / "producer-src/tiny.cpp").write_text("int forge_value(){return 43;}\n")
    assert row(home, "tiny")["status"] == "ready"
    planned = build_apps.install(home, "tiny", dry_run=True)
    assert planned["apps"][0]["action"] == "rebuild" and "sources" in planned["apps"][0]["reason"]
    assert install(home, "tiny")["runs"]


def test_upstream_recipe_refresh_does_not_rebuild_its_consumer(home, scope, store, projects):
    producer, consumer = projects
    install(home, consumer)
    edit(Path(row(home, "tiny")["workspace"]) / "build.yaml",
         lambda config: config["steps"][0]["with"].update(required_files=["include/value.h"]))
    result = again(home, "consumer")
    assert result["action"] == "reused" and not result["runs"]


@pytest.mark.parametrize("external", [False, True])
def test_removed_app_can_be_installed_again(home, scope, store, projects, tmp_path, external):
    producer, _ = projects
    if external:
        workspace = build_apps.fetch(home, str(producer), tmp_path / "mine")
        install(home, workspace)
    else:
        workspace = producer
        install(home, producer)
    build_apps.remove(home, ["tiny"], confirm=lambda plan: None)
    result = install(home, workspace)
    assert row(home, "tiny")["status"] == "ready"
    commands = [item for run in result["runs"] for item in Path(run["attempt"]).rglob("command-*.json")]
    assert bool(commands) is not external, "The files kept in a user workspace are still valid."


def test_publication_failure_after_the_build_is_the_last_attempt(home, scope, store, tool, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(profiles, "sync_definition", lambda scope: (_ for _ in ()).throw(ForgeError("disk full")))
        with pytest.raises(ForgeError, match="disk full"):
            store_transact = build_apps.install(home, str(tool.path), confirm=lambda plan: None)
            raise ForgeError(store_transact.get("error") or "not reported")
    unfinished, = build_apps.unfinished(home, scope)
    assert unfinished["last_attempt"]["status"] == "failed" and "disk full" in unfinished["last_attempt"]["reason"]
    assert install(home, "tool")["status"] == "passed"


def test_show_explains_relations_and_the_last_attempt(home, scope, store, projects, capsys):
    producer, consumer = projects
    request(producer, "liba")
    install(home, consumer)
    _, shown = command(home, capsys, "build", "show", "consumer")
    assert [item["name"] for item in shown["app"]["requires"]] == ["tiny"]
    _, shown = command(home, capsys, "build", "show", "tiny")
    assert shown["app"]["required_by"] == ["consumer 1.0"]
    assert [item["name"] for item in shown["app"]["packages"]] == ["liba", "libc"]
    replace(store, scope, "liba")
    _, shown = command(home, capsys, "build", "show", "consumer")
    assert shown["app"]["status"] == "stale" and shown["app"]["dependency_path"] == ["tiny-build@1.0", "liba@1.0"]
    assert main(["--home", str(home.root), "build", "show", "consumer"]) == 0
    assert "liba@1.0" in capsys.readouterr().out
