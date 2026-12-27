"""Builds see one verified set of dependencies, whatever the calling shell has loaded."""
import json
import os
from pathlib import Path
import shutil

import pytest
import yaml

from jarvis_forge import build_apps, builds, cmake, unified_profiles as profiles
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json
from profile_fixtures import project_profile
from test_app_dependencies import home, scope, store
from test_project_builds import save

PROBE = r'''cmake_minimum_required(VERSION 3.20)
project(Consumer LANGUAGES CXX)
find_package(Shared CONFIG QUIET)
find_package(Extra CONFIG QUIET)
find_program(VALUE_TOOL value-tool)
find_program(EXTRA_TOOL extra-tool)
find_library(VALUE_LIBRARY value REQUIRED)
find_library(EXTRA_LIBRARY extra)
find_path(VALUE_INCLUDE value.h REQUIRED)
execute_process(COMMAND pkg-config --variable=owner value OUTPUT_VARIABLE PC OUTPUT_STRIP_TRAILING_WHITESPACE)
execute_process(COMMAND pkg-config --exists extra RESULT_VARIABLE EXTRA_PC)
file(WRITE "${CMAKE_BINARY_DIR}/found.txt" "shared=${SHARED_OWNER}\nextra=${EXTRA_OWNER}\ntool=${VALUE_TOOL}\nextra_tool=${EXTRA_TOOL}\nlibrary=${VALUE_LIBRARY}\nextra_library=${EXTRA_LIBRARY}\ninclude=${VALUE_INCLUDE}\npc=${PC}\nextra_pc=${EXTRA_PC}\npath=$ENV{PATH}\nuser=$ENV{USER_TOOL_PATH}\n")
add_executable(consumer main.cpp)
target_include_directories(consumer PRIVATE "${VALUE_INCLUDE}")
target_link_libraries(consumer PRIVATE "${VALUE_LIBRARY}")
install(TARGETS consumer DESTINATION bin)
install(FILES "${CMAKE_BINARY_DIR}/found.txt" DESTINATION share)
'''


def library(tmp_path, name, value, *, extra=False, requires=None):
    """One small app; every app provides the same library, header, command and package names."""
    if not shutil.which("cmake") or not shutil.which("pkg-config"):
        pytest.skip("CMake or pkg-config not installed")
    source = tmp_path / (name + "-src")
    source.mkdir()
    (source / "value.h").write_text("extern int value();\n")
    (source / "value.cpp").write_text(f"int value(){{return {value};}}\n")
    names = ["value", "extra"] if extra else ["value"]
    lines = ["cmake_minimum_required(VERSION 3.20)", f"project({name} LANGUAGES CXX)"]
    for item in names:
        package = {"value": "Shared", "extra": "Extra"}[item]
        (source / f"{item}-tool").write_text(f"#!/bin/sh\necho {name}\n")
        (source / f"{item}.pc").write_text(f"owner={name}\nName: {item}\nDescription: {item}\nVersion: 1\n")
        (source / f"{package}Config.cmake").write_text(f"set({package.upper()}_OWNER {name})\n")
        lines += [f"add_library({item} SHARED value.cpp)", f"install(TARGETS {item} DESTINATION lib)",
                  f"install(PROGRAMS {item}-tool DESTINATION bin)", f"install(FILES {item}.pc DESTINATION lib/pkgconfig)",
                  f"install(FILES {package}Config.cmake DESTINATION lib/cmake/{package})"]
    (source / "CMakeLists.txt").write_text("\n".join([*lines, "install(FILES value.h DESTINATION include)"]) + "\n")
    return save(
        tmp_path / f"{name}.yaml", id=name, sources={"src": {"path": str(source)}},
        **({"requires": requires} if requires else {}),
        steps=[{"id": "lib", "uses": "cmake.project", "with": {
            "source": "${sources.src}", **({"dependencies": ["requires." + alias for alias in requires]} if requires else {}),
            "export": {"package": name.capitalize(), "version": "1.0", "paths": {
                "PATH": ["bin"], "PKG_CONFIG_PATH": ["lib/pkgconfig"], "CPATH": ["include"],
                "LIBRARY_PATH": ["lib"], "LD_LIBRARY_PATH": ["lib"], "DYLD_LIBRARY_PATH": ["lib"]}}}}],
        outputs={"installation": {"step": "lib", "publish_after": ["lib"]}})


def program(tmp_path, requires, *, value, environment=None, gate=None, cache=None, name="consumer"):
    source = tmp_path / (name + "-src")
    source.mkdir(exist_ok=True)
    (source / "main.cpp").write_text(f"#include <value.h>\nint main(){{return value()=={value}?0:1;}}\n")
    (source / "CMakeLists.txt").write_text(PROBE)
    aliases = ["requires." + alias for alias in requires]
    steps = [{"id": "program", "uses": "cmake.project", "with": {
        "source": "${sources.src}", "dependencies": aliases, "export": {"package": "Program", "version": "1.0"},
        **({"cache": cache} if cache else {})}},
        {"id": "run", "uses": "command", "needs": ["program"], "with": {
            "argv": ["${steps.program.prefix}/bin/consumer"], "dependencies": ["program"]}}]
    if gate:
        steps.insert(0, {"id": "gate", "uses": "command", "with": {"argv": ["test", "-f", str(gate)]}})
        steps[1]["needs"] = ["gate"]
    return save(tmp_path / f"{name}.yaml", id=name, sources={"src": {"path": str(source)}},
                requires={alias: {"build": str(path), "output": "installation"} for alias, path in requires.items()},
                **({"environment": environment} if environment else {}), steps=steps,
                outputs={"installation": {"step": "program", "publish_after": ["run"]}})


def install(home, recipe, **options):
    result = build_apps.install(home, str(recipe), confirm=lambda plan: None, **options)
    assert result["status"] == "passed", result
    return result


@pytest.fixture
def shell(home, scope, monkeypatch, tmp_path):
    """Load a profile the way a terminal does, then add one directory of the user's own."""
    user = tmp_path / "user-bin"
    user.mkdir()

    def load(profile=scope):
        for key, value in cmake.capture(profile.root / "activate.sh").items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("PATH", f"{user}:{os.environ['PATH']}")
        return dict(os.environ)

    load.user = user
    return load


def found(home, name="consumer"):
    row, = [row for row in build_apps.installed(home) if row["name"] == name]
    text = (Path(row["prefix"]) / "share/found.txt").read_text()
    return dict(line.split("=", 1) for line in text.splitlines())


@pytest.mark.parametrize("excluded", [False, True])
@pytest.mark.parametrize("resumed", [False, True])
def test_build_loads_only_its_own_dependencies(home, scope, shell, tmp_path, excluded, resumed):
    right = library(tmp_path, "right", 42)
    install(home, right)
    install(home, library(tmp_path, "unrelated", 7, extra=True))
    install(home, library(tmp_path, "excluded", 8))
    caller = shell()
    assert "unrelated-1.0/bin" in caller["PATH"] and "excluded-1.0/bin" in caller["PATH"]
    gate = tmp_path / "gate"
    recipe = program(tmp_path, {"right": right}, value=42, gate=gate,
                     environment={"outputs_off": ["excluded"]} if excluded else None)
    if resumed:
        stopped = build_apps.install(home, str(recipe), confirm=lambda plan: None)
        assert stopped["status"] == "failed" and stopped["runs"][0]["failed_step"]["id"] == "gate"
        gate.touch()
        result = install(home, recipe)
        assert result["runs"][0]["run_id"] == stopped["runs"][0]["run_id"]
    else:
        gate.touch()
        result = install(home, recipe)

    prefix = str(scope.root / "apps/right-1.0")
    seen = found(home)
    assert seen["shared"] == "right" and seen["pc"] == "right" and seen["extra"] == ""
    assert seen["tool"] == prefix + "/bin/value-tool" and seen["extra_tool"] == "EXTRA_TOOL-NOTFOUND"
    assert seen["library"].startswith(prefix) and seen["extra_library"] == "EXTRA_LIBRARY-NOTFOUND"
    assert seen["include"] == prefix + "/include" and seen["extra_pc"] != "0"
    # The user's own directory stays; every directory of another app is gone.
    path = seen["path"].split(":")
    assert str(shell.user) in path and not [item for item in path if "/unrelated-1.0" in item or "/excluded-1.0" in item]
    logs = Path(result["runs"][0]["attempt"])
    cache = read_json(next(logs.rglob("cmake-cache.json")))
    assert not [key for key, value in cache.items() if "/unrelated-1.0" in value or "/excluded-1.0" in value]
    # The calling shell and the app switches are as before.
    assert dict(os.environ) == caller
    assert {row["name"]: row["enabled"] for row in build_apps.installed(home)} == {
        "right": True, "unrelated": True, "excluded": True, "consumer": True}


def test_build_works_from_a_shell_that_loaded_another_profile(home, scope, shell, tmp_path):
    right = library(tmp_path, "right", 42)
    install(home, right)
    other = project_profile(home, "second", select=False)
    install(home, library(tmp_path, "foreign", 7, extra=True), scope=other)
    caller = shell(other)
    assert caller["JFORGE_PROFILE_INSTANCE"] == "second" and "foreign-1.0" in caller["PATH"]
    install(home, program(tmp_path, {"right": right}, value=42), scope=scope)
    seen = found(home)
    assert seen["shared"] == "right" and seen["extra"] == "" and "foreign-1.0" not in seen["path"]
    assert os.environ["JFORGE_PROFILE_INSTANCE"] == "second"


def test_build_environment_drops_an_app_that_was_sourced_alone(home, scope, shell, tmp_path, monkeypatch):
    """An external workspace has its own entry and leaves no profile snapshot behind."""
    right = library(tmp_path, "right", 42)
    install(home, right)
    workspace = build_apps.fetch(home, str(library(tmp_path, "outside", 7, extra=True)), tmp_path / "work")
    install(home, workspace)
    monkeypatch.setenv("JFORGE_PROFILE_INSTANCE", profiles.record(scope)["id"])
    for key, value in cmake.capture(workspace / "activate.sh").items():
        monkeypatch.setenv(key, value)
    assert str(workspace / "install/bin") in os.environ["PATH"]
    install(home, program(tmp_path, {"right": right}, value=42))
    seen = found(home)
    assert seen["shared"] == "right" and seen["extra"] == "" and str(workspace) not in seen["path"]


@pytest.mark.parametrize("source", ["script", "variables", "cache", "paths"])
def test_explicit_settings_cannot_bring_in_another_app(home, scope, tmp_path, source):
    right = library(tmp_path, "right", 42)
    install(home, right)
    install(home, library(tmp_path, "unrelated", 7, extra=True))
    foreign = str(scope.root / "apps/unrelated-1.0")
    environment = cache = None
    if source == "script":
        (tmp_path / "env.sh").write_text(f"export PKG_CONFIG_PATH={foreign}/lib/pkgconfig\n")
        environment, expected = {"shell": "env.sh"}, ("env.sh", "PKG_CONFIG_PATH")
    elif source == "variables":
        environment, expected = {"variables": {"EXTRA_ROOT": foreign}}, ("environment.variables", "EXTRA_ROOT")
    elif source == "cache":
        cache, expected = {"Extra_DIR": {"type": "PATH", "value": foreign + "/lib/cmake/Extra"}}, ("cache", "Extra_DIR")
    recipe = program(tmp_path, {"right": right}, value=42, environment=environment, cache=cache)
    if source == "paths":
        config = yaml.safe_load(recipe.read_text())
        config["steps"][0]["with"]["paths"] = {"CMAKE_PREFIX_PATH": [foreign]}
        recipe.write_text(yaml.safe_dump(config))
        expected = ("paths", "CMAKE_PREFIX_PATH")
    if source == "script":
        result = build_apps.install(home, str(recipe), confirm=lambda plan: None)
        assert result["status"] == "failed", result
        message = result["error"]
    else:  # The recipe itself shows the conflict, so nothing runs at all.
        runs = sorted((home.root / "runs").iterdir())
        with pytest.raises(ForgeError) as error:
            build_apps.install(home, str(recipe), confirm=lambda plan: None)
        message = str(error.value)
        assert sorted((home.root / "runs").iterdir()) == runs
        direct = builds.execute(home, recipe)
        assert direct["status"] == "failed" and direct["error"] == message
    for part in (*expected, "unrelated 1.0", foreign):
        assert part in message, message
    assert not (scope.root / "apps/consumer-1.0").exists()
    assert {row["name"] for row in build_apps.installed(home)} == {"right", "unrelated"}


def test_named_profile_environment_does_not_load_every_app(home, scope, tmp_path):
    right = library(tmp_path, "right", 42)
    install(home, right)
    install(home, library(tmp_path, "unrelated", 7, extra=True))
    install(home, program(tmp_path, {"right": right}, value=42, environment={"name": "apt"}))
    seen = found(home)
    assert seen["shared"] == "right" and seen["extra"] == "" and "unrelated-1.0" not in seen["path"]


def test_packages_of_the_profile_are_declared_not_sourced(home, scope, store, tmp_path):
    store.transact(scope, "install", ["liba"])
    prefix = store.row(scope, "liba")["prefix"]
    (tmp_path / "env.sh").write_text(f"export CMAKE_PREFIX_PATH={prefix}\n")
    recipe = save(tmp_path / "tool.yaml", id="tool", environment={"shell": "env.sh"},
                  steps=[{"id": "x", "uses": "command", "with": {"argv": ["true"]}}])
    result = builds.execute(home, recipe)
    assert result["status"] == "failed" and prefix in result["error"] and "CMAKE_PREFIX_PATH" in result["error"]
    assert "dependencies" in result["hint"]


def test_a_path_that_cmake_found_in_another_app_stops_the_build(home, scope, tmp_path):
    right = library(tmp_path, "right", 42)
    install(home, right)
    install(home, library(tmp_path, "unrelated", 7, extra=True))
    foreign = scope.root / "apps/unrelated-1.0/lib"
    recipe = program(tmp_path, {"right": right}, value=42)
    lists = tmp_path / "consumer-src/CMakeLists.txt"
    lists.write_text(lists.read_text().replace("find_library(EXTRA_LIBRARY extra)",
                                               f'find_library(EXTRA_LIBRARY extra HINTS "{foreign}")'))
    result = build_apps.install(home, str(recipe), confirm=lambda plan: None)
    assert result["status"] == "failed"
    assert "EXTRA_LIBRARY" in result["error"] and "unrelated 1.0" in result["error"] and str(foreign) in result["error"]


def test_dependencies_cannot_replace_the_profile_compilers(home, scope, tmp_path, store, monkeypatch):
    from test_app_dependencies import request, receipts

    drivers = profiles.record(scope)["toolchain"]["drivers"]
    original = store.settings
    monkeypatch.setattr(store, "settings", lambda *args: original(*args) + [
        {"type": "SetEnv", "name": "CC", "value": "/foreign/bin/cc"},
        {"type": "UnsetEnv", "name": "CXX"},
        {"type": "SetEnv", "name": "APP_RESOURCE", "value": "kept"},
    ])
    recipe = library(tmp_path, "native", 42)
    request(recipe, "liba")
    install(home, recipe)
    app = Path(receipts(home)["native"]["activation"])
    loaded = cmake.capture(app, environment=cmake.capture(scope.root / "activate.sh"))
    assert loaded["APP_RESOURCE"] == "kept"
    assert {key: loaded.get(key) for key in drivers} == drivers


def test_nested_configure_inherits_pinned_compilers_after_app_scripts(home, scope, tmp_path):
    from test_app_dependencies import edit

    recipe = library(tmp_path, "provider", 42)
    source = tmp_path / "provider-src"
    (source / "provider.sh").write_text("export CC=/foreign/cc\nunset CXX\nexport PROVIDER_CONFIG=loaded\n")
    with (source / "CMakeLists.txt").open("a") as stream:
        stream.write("install(FILES provider.sh DESTINATION share)\n")
    edit(recipe, lambda card: card["steps"][0]["with"]["export"].update(activation="share/provider.sh"))
    install(home, recipe)
    consumer = program(tmp_path, {"provider": recipe}, value=42)
    cmakelists = tmp_path / "consumer-src/CMakeLists.txt"
    # Observe the inherited environment before project() can fill it from its own cache.
    probe = tmp_path / "inherited.txt"
    cmakelists.write_text('file(WRITE "' + str(probe) + '" "$ENV{CC}\\n$ENV{CXX}\\n$ENV{PROVIDER_CONFIG}\\n")\n'
                         + cmakelists.read_text())
    install(home, consumer)
    drivers = profiles.record(scope)["toolchain"]["drivers"]
    assert probe.read_text().splitlines() == [drivers["CC"], drivers["CXX"], "loaded"]


def test_caller_tools_do_not_decide_whether_a_dependency_fits(home, scope, tmp_path, monkeypatch):
    """Only compilers, Python and the C++ standard are part of the binary interface."""
    right = library(tmp_path, "right", 42)
    first = install(home, right)
    wrapper = tmp_path / "wrapper/pkg-config"
    wrapper.parent.mkdir()
    wrapper.write_text(f'#!/bin/sh\nif [ "$1" = --version ]; then echo 99; else exec {shutil.which("pkg-config")} "$@"; fi\n')
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrapper.parent}:{os.environ['PATH']}")
    result = install(home, program(tmp_path, {"right": right}, value=42))
    used = [row for row in result["runs"][0]["nodes"].values() if row["status"] == "reused"]
    assert [row["outputs"]["installation"]["artifact_id"] for row in used] == [first["apps"][0]["artifact_id"]]


def test_user_python_and_cache_settings_survive(home, scope, shell, tmp_path, monkeypatch):
    shell()
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("SITE_SETTING", "kept for explicit scripts")
    (tmp_path / "env.sh").write_text('test "$SITE_SETTING" = "kept for explicit scripts"\n')
    recipe = save(tmp_path / "show.yaml", id="show", environment={"shell": "env.sh"}, steps=[
        {"id": "show", "uses": "command", "with": {"argv": ["${python}", "-c", "import json,os,sys;print(json.dumps([sys.executable,dict(os.environ)]))"]}}])
    result = builds.execute(home, recipe)
    assert result["status"] == "passed", result
    executable, seen = json.loads(next(Path(result["attempt"]).rglob("command-1.stdout.log")).read_text())
    assert executable == profiles.record(scope)["python"]["executable"]
    assert seen["XDG_CACHE_HOME"] == str(tmp_path / "cache") and "SITE_SETTING" not in seen
    assert not [key for key in seen if key.startswith("_JFORGE_")]
