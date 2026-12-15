"""Regression tests for app ownership, activation and per-step dependencies."""

import contextlib
import io
import json
from pathlib import Path
import subprocess

import pytest
import yaml

from jarvis_forge import (
    app_dependencies,
    bench,
    build_apps,
    build_workspace,
    profile_entry,
    spack_backend,
)
from jarvis_forge import unified_profiles as profiles
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome
from profile_fixtures import NativeStore, project_profile, spack_runtime
from test_app_dependencies import (
    LIBRARIES,
    edit,
    linked,
    loads,
    preview,
    request,
    state,
)
from test_bench import _write
from test_build_apps import interrupt, tool
from test_homebrew_backend import setup_brew
from test_project_builds import projects


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    for key in ("HOME", "ZDOTDIR", "XDG_CONFIG_HOME", "TMPDIR"):
        private = tmp_path / key
        private.mkdir()
        monkeypatch.setenv(key, str(private))
    monkeypatch.setenv("JFORGE_HOME", str(tmp_path / "forge"))
    monkeypatch.setenv("SHELL", "/bin/bash")
    monkeypatch.delenv("JFORGE_CONFIG_HOME", raising=False)
    monkeypatch.delenv("JFORGE_CONTROLLER_LAUNCHER", raising=False)


@pytest.fixture
def home(tmp_path):
    base = ForgeHome(tmp_path / "forge")
    profile = project_profile(base, "ubuntu24")
    spack_runtime(profile, [])
    return base


@pytest.fixture
def scope(home):
    return build_apps.selected(home)


def install(home, recipe, **options):
    result = build_apps.install(home, str(recipe), confirm=lambda plan: None, **options)
    assert result["status"] == "passed", result.get("error")
    return result


def cli(home, *args):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        status = main(["--home", str(home.root), "--json", *args])
    return status, json.loads(output.getvalue())


@pytest.fixture
def external(home, tmp_path, tool):
    workspace = build_apps.fetch(home, str(tool.recipe), tmp_path / "external")
    install(home, workspace)
    return workspace


@pytest.mark.parametrize("folder", ["build", "install"])
def test_old_receipt_cannot_claim_replaced_directory(home, external, folder):
    directory = external / folder
    # Keep the original alive. Its inode cannot be reused by the new directory.
    old = external / ("old-" + folder)
    directory.rename(old)
    directory.mkdir()
    assert directory.stat().st_ino != old.stat().st_ino
    note = directory / "notes.txt"
    note.write_text("private")
    results = []
    for flag in ("--dry-run", "--yes"):
        rc, report = cli(home, "build", "install", str(external), "--rebuild", flag)
        results.append((rc, str(directory) in json.dumps(report.get("error"))))
    assert note.is_file() and note.read_text() == "private", results
    assert results == [(2, True), (2, True)]


def test_recovery_cannot_overwrite_user_script(home, external):
    script = external / "my-activate-local.sh"
    script.write_text("# before\n")
    interrupt(home, external)
    script.write_text("# user edit after interruption\n")
    build_apps._recover(home, external)
    assert not (external / build_apps.JOURNAL).exists()
    assert script.read_text() == "# user edit after interruption\n"


def test_repair_preserves_foreign_workspace_entry(home, external):
    entry = external / "activate.sh"
    entry.rename(external / "saved-entry")
    contents = "export MY_SITE_FLAG=1\n"
    entry.write_text(contents)
    for options in (["--dry-run"], [], []):
        rc, result = cli(home, "env", "repair", *options)
        assert rc and str(entry) in json.dumps(result["errors"])
        assert entry.read_text() == contents


def test_repair_recreates_missing_managed_workspace_entry(home, external):
    entry = external / "activate.sh"
    expected = entry.read_bytes()
    entry.rename(external / "saved-entry")
    rc, result = cli(home, "env", "repair", "--dry-run")
    assert rc == 0 and str(entry) in json.dumps(result) and not entry.exists()
    rc, result = cli(home, "env", "repair")
    assert rc == 0 and entry.is_file(), result.get("errors")
    assert entry.read_bytes() == expected and build_workspace.owns(external, entry)
    previous = entry.stat().st_ino
    assert cli(home, "env", "repair")[0] == 0 and entry.stat().st_ino == previous


def test_invalid_tool_entry_must_not_pass_handoff_and_repair(home, scope):
    entry = scope.root / "tools/activate.sh"
    entry.write_text(profile_entry.tools_text(profiles.tools_record(scope)))

    def load():
        return subprocess.run(
            ["bash", "-c", 'source "$1"', "probe", str(scope.root / "activate.sh")],
            capture_output=True,
        ).returncode

    assert load() == 0
    entry.write_text("return 9\n")
    rc, report = cli(home, "profile", "check", scope.root.name)
    assert "blocked" in json.dumps(report)
    for args in (
        ("profile", "show", scope.root.name, "--path"),
        ("env", "current", "--path"),
    ):
        with contextlib.redirect_stdout(io.StringIO()):
            assert main(["--home", str(home.root), *args]) == 2
    declined, _ = cli(home, "env", "repair", "--dry-run")
    assert not declined and entry.read_text() == "return 9\n"
    refused, _ = cli(home, "profile", "use", scope.root.name)
    repaired, _ = cli(home, "env", "repair")
    assert (refused, repaired, load()) == (2, 0, 0)


def test_undeclared_native_prefix_cannot_escape_dependency_checks(home, scope, tool):
    store = NativeStore(LIBRARIES)
    store.transact(scope, "install", ["liba"])
    prefix = store.row(scope, "liba")["prefix"]
    cmake = tool.source / "CMakeLists.txt"
    cmake.write_text(
        cmake.read_text()
        + """
find_path(LIBA_DIR liba.h PATHS "${MY_PACKAGE_DIR}/include" NO_DEFAULT_PATH REQUIRED)
target_include_directories(tool PRIVATE "${LIBA_DIR}")
"""
    )
    (tool.source / "main.cpp").write_text(
        '#include "liba.h"\n#include <cstdio>\nint main(){puts(LIBA_BUILD);return 0;}\n'
    )

    def add_cache(config):
        config["steps"][0]["with"]["cache"] = {
            "MY_PACKAGE_DIR": {"type": "PATH", "value": prefix}
        }

    edit(tool.recipe, add_cache)
    for preview_only in (True, False):
        with pytest.raises(ForgeError) as failure:
            build_apps.install(
                home, str(tool.recipe), dry_run=preview_only, confirm=lambda _: None
            )
        assert prefix in str(failure.value)
    assert not build_apps.installed(home)


@pytest.fixture
def aliased_library(monkeypatch):
    deposit = NativeStore.deposit

    def with_alias(store, profile, name):
        deposit(store, profile, name)
        prefix = Path(store.row(profile, name)["prefix"])
        (prefix / "lib").rename(prefix / "lib.real")
        (prefix / "lib").symlink_to("lib.real", target_is_directory=True)

    monkeypatch.setattr(NativeStore, "deposit", with_alias)


@pytest.mark.usefixtures("aliased_library")
def test_loader_link_under_symlinked_lib_stops_reuse(home, linked):
    lib, program, _, soname, _ = linked
    assert loads(program)
    (app,) = build_apps.installed(home)
    manifest = json.loads(Path(app["metadata"]).read_text())
    (node,) = app_dependencies.load(home, manifest)["native"]["packages"]
    assert node["library_directories"]["lib"]["target"] == "lib.real"
    old = dict(node)
    old.pop("library_directories")
    with pytest.raises(app_dependencies.Unusable, match="not recorded"):
        app_dependencies.check_package(old)
    (lib / soname).rename(lib / "saved-link")
    assert not loads(program)
    broken = state(home)[0], preview(home)
    (lib / "saved-link").rename(lib / soname)
    assert loads(program) and state(home)[0] == "ready"
    assert broken[0] != "ready" and broken[1] != "reuse", broken
    lib.rename(lib.with_name("previous"))
    lib.symlink_to("./lib.real", target_is_directory=True)
    assert state(home)[0] == "broken" and preview(home) != "reuse"
    lib.unlink()
    lib.with_name("previous").rename(lib)
    assert state(home)[0] == "ready" and preview(home) == "reuse"


def test_bench_plan_can_check_local_build_recipe(home, tmp_path, tool):
    card = _write(tmp_path / "bench")
    data = yaml.safe_load(card.read_text())

    def action(policy):
        data["software"]["cbs"] = {"build": str(tool.recipe), "rebuild": policy}
        card.write_text(yaml.safe_dump(data))
        return next(
            row["action"]
            for row in bench.plan(home, card)["software"]
            if row["name"] == "cbs"
        )

    assert action("auto") == "build"
    with pytest.raises(ForgeError, match="No compatible"):
        action("never")
    install(home, tool.recipe)
    assert action("auto") == action("never") == "reuse"
    tool.revision("new input")
    assert action("auto") == "build"
    with pytest.raises(ForgeError, match="No compatible"):
        action("never")


@pytest.mark.parametrize("identity", ["absent", "empty", "replaced"])
def test_pre_identity_keg_record_does_not_authorize_uninstalling_new_user_copy(
    setup_brew, identity
):
    brew, prefix, _, writes = setup_brew
    brew("apt", "install", "gsl")
    keg = prefix / "Cellar/gsl/1.0"
    registry = prefix / "var/jarvis-forge/metadata.json"
    legacy = json.loads(registry.read_text())
    # Reproduce the registration format written by the previously released client.
    if identity == "absent":
        legacy["owned"][str(keg)].pop("identity")
    elif identity == "empty":
        legacy["owned"][str(keg)]["identity"] = None
    registry.write_text(json.dumps(legacy))
    keg.rename(prefix / "old-keg")
    (keg / "lib").mkdir(parents=True)
    (keg / "INSTALL_RECEIPT.json").write_text('{"new_installation":true}')
    before = len(writes())
    brew("apt", "install", "--rebuild", "gsl", "--yes", status=2)
    brew("apt", "upgrade", "gsl", "--yes", status=2)
    assert len(writes()) == before
    assert brew("apt", "remove", "gsl", "--yes")["preserved_kegs"] == [str(keg)]
    brew("apt", "autoremove", "--yes")
    assert keg.is_dir(), writes()[before:]
    assert not [c for c in writes()[before:] if c["args"][0] == "uninstall"]


def test_recovery_respects_a_later_explicit_drop(home, scope, projects):
    from jarvis_forge import env_entries

    producer, _ = projects
    install(home, producer)
    workspace = Path(build_apps.installed(home)[0]["workspace"])
    interrupt(home, workspace, after_build=True)
    edit(
        producer,
        lambda config: config["steps"][0]["with"]["export"].update(version="1.2"),
    )
    install(home, producer)
    env_entries.drop_build(home, scope, "tiny")

    def selection():
        return {
            row["version"]: row["enabled"]
            for row in build_apps.registered(scope)
            if row["name"] == "tiny"
        }

    assert selection() == {"1.0": False, "1.2": False}
    # Recovery itself must not count as an explicit install or version selection.
    build_apps._recover(home, workspace)
    assert selection() == {"1.0": False, "1.2": False}


def test_missing_proof_and_replaced_internal_paths_stop_remove(home, scope, tool):
    install(home, tool.recipe)
    workspace = Path(build_apps.installed(home)[0]["workspace"])
    proof = workspace / build_workspace.OUTPUTS
    proof.rename(workspace / "saved-proof")
    with pytest.raises(ForgeError, match="Unregistered"):
        build_apps.remove(home, ["tool"], dry_run=True)
    (workspace / "saved-proof").rename(proof)
    output = scope.root / "apps/tool-1.0"
    output.rename(scope.root / "saved-tool")
    output.mkdir()
    (output / "notes").write_text("mine")
    for flag in ("--dry-run", "--yes"):
        status, report = cli(home, "build", "remove", "tool", flag)
        assert status == 2 and str(output) in json.dumps(report["error"])
        assert (output / "notes").read_text() == "mine"


def test_edited_generated_script_survives_recovery_and_retry(home, external):
    interrupt(home, external, after_build=True)
    script = external / "tool-activate.sh"
    script.write_text("# user changes\n")
    for command in (["install", str(external), "--yes"], ["remove", "tool", "--yes"]):
        rc, result = cli(home, "build", *command)
        assert rc and str(script) in json.dumps(result["error"])
        assert script.read_text() == "# user changes\n"
    script.rename(external / "edited-script")
    build_apps._recover(home, external)
    for path in (
        script,
        external / "install",
        external / "build",
        external / "activate.sh",
    ):
        assert build_workspace.owns(external, path)
    install(home, external, rebuild=True)
    assert (external / "edited-script").read_text() == "# user changes\n"


@pytest.mark.parametrize("link", [True, False])
def test_repair_preserves_replacement_tool_scripts(home, scope, link):
    entry = scope.root / "tools/activate.sh"
    entry.rename(entry.with_name("original"))
    candidate = entry.with_name("local") if link else entry
    candidate.write_text("export USER_TOOLS=1\n")
    if link:
        entry.symlink_to(candidate)
    for args in (["--dry-run"], []):
        rc, report = cli(home, "env", "repair", *args)
        assert rc and str(entry) in json.dumps(report["errors"])
        assert (
            entry.is_symlink() == link and entry.read_text() == "export USER_TOOLS=1\n"
        )


@pytest.mark.parametrize("destination", ["outside", "loop"])
def test_library_directory_cannot_escape_prefix(tmp_path, destination):
    prefix = tmp_path / "pkg"
    prefix.mkdir()
    (prefix / "lib64").symlink_to(tmp_path if destination == "outside" else "lib64")
    with pytest.raises(app_dependencies.Unusable, match="lib64"):
        app_dependencies._libraries(
            {"prefix": str(prefix), "name": "example", "version": "1"}
        )


def test_package_paths_are_scoped_to_the_consuming_step(home, scope, tool, monkeypatch):
    store = NativeStore(LIBRARIES)
    monkeypatch.setattr(spack_backend, "transact", store.transact)
    store.transact(scope, "install", ["liba", "unrelated"])
    request(tool.recipe, "liba")

    def select(package):
        path = store.row(scope, package)["prefix"]
        edit(
            tool.recipe,
            lambda data: data["steps"][-1]["with"].update(
                paths={"CMAKE_PREFIX_PATH": [path]}
            ),
        )
        return path

    foreign = select("unrelated")
    with pytest.raises(ForgeError) as failure:
        build_apps.install(home, str(tool.recipe), dry_run=True)
    assert foreign in str(failure.value)
    select("libc")  # liba requires libc on a link edge.
    install(home, tool.recipe)
    assert app_dependencies.usage(scope).of(store.row(scope, "libc"))
    assert not app_dependencies.usage(scope).of(store.row(scope, "unrelated"))


@pytest.mark.parametrize("resume", [False, True])
def test_cmake_discovery_and_saved_cache_reject_undeclared_packages(
    home, scope, tool, resume
):
    store = NativeStore(LIBRARIES)
    store.transact(scope, "install", ["liba"])
    prefix = store.row(scope, "liba")["prefix"]
    if resume:
        main = tool.source / "main.cpp"
        main.write_text("invalid C++")
        failed = build_apps.install(home, str(tool.recipe), confirm=lambda _: None)
        assert failed["status"] == "failed"
        cache = next((scope.root / "build").rglob("CMakeCache.txt"))
        with cache.open("a") as stream:
            stream.write(f"\nEXTRA_PACKAGE:PATH={prefix}\n")
    else:
        project = tool.source / "CMakeLists.txt"
        with project.open("a") as stream:
            stream.write(
                f'find_path(EXTRA_PACKAGE liba.h PATHS "{prefix}/include" NO_DEFAULT_PATH REQUIRED)\n'
            )
    rc, result = cli(home, "build", "install", str(tool.recipe), "--yes")
    assert rc == 1 and prefix in result["error"]["message"]
    assert "EXTRA_PACKAGE" in result["error"]["message"]
    assert "dependencies" in result["error"]["hint"]


def test_failed_brew_reinstall_restores_ownership_for_retry(setup_brew, monkeypatch):
    brew, prefix, _, writes = setup_brew
    brew("apt", "install", "gsl")
    keg = prefix / "Cellar/gsl/1.0"
    registry = prefix / "var/jarvis-forge/metadata.json"
    before = json.loads(registry.read_text())["owned"][str(keg)]
    monkeypatch.setenv("FAKE_BREW_FAIL", "1")
    brew("apt", "install", "--rebuild", "gsl", "--yes", status=1)
    assert json.loads(registry.read_text())["owned"][str(keg)] == before
    monkeypatch.delenv("FAKE_BREW_FAIL")
    brew("apt", "install", "--rebuild", "gsl", "--yes")
    assert writes()[-1]["args"][0] == "reinstall"
