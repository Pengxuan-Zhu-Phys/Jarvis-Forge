"""Readable SSH results without losing detailed or machine-readable evidence."""

import io
import json

import pytest
from rich.console import Console

from jarvis_forge import spack_backend
from jarvis_forge.cli import main
from jarvis_forge.presentation import render


def displayed(command, values, width=80):
    stream = io.StringIO()
    render(Console(file=stream, width=width, color_system=None), command, values)
    return stream.getvalue()


def installed(name, *, automatic=False, version="1.0"):
    return dict(name=name, version=version, active=True, automatic=automatic,
                install_id="a" * 32, prefix="/store/__spack_path_placeholder__/" + name)


def test_installed_list_has_one_row_per_instance_and_no_metadata_dump():
    packages = [installed(f"package-{i:02}", automatic=i >= 8) for i in range(96)]
    output = displayed("apt list", dict(backend="spack", packages=packages))
    assert "96 packages · 8 requested · 88 dependencies" in output
    assert len(output.splitlines()) < 106
    assert output.index("package-07") < output.index("package-08")
    for item in packages:
        assert output.count(item["name"]) == 1
    for hidden in ("Instance:", "Prefix:", "Automatic:", "__spack_path_placeholder__", "a" * 32):
        assert hidden not in output
    assert "Details: jforge apt show <package>" in output
    assert "\x1b[" not in output


def test_narrow_list_preserves_long_names_versions_and_all_instances():
    name = "a-package-name-longer-than-the-terminal-width"
    version = "2026.11.05-with-a-long-version"
    packages = [installed(name, version=version), installed(name, version="2.0")]
    output = displayed("apt list", dict(packages=packages), width=24)
    assert f"{name} {version}" in output
    assert f"{name} 2.0" in output
    assert output.count(name) == 2
    assert "..." not in output


@pytest.mark.parametrize("command", ["apt list", "apt search"])
def test_available_and_installed_search_results_have_unambiguous_states(command):
    output = displayed(command, dict(packages=[dict(name="eigen", status="available"),
                       {**installed("glibc", automatic=True), "external": True},
                       {**installed("sqlite"), "archived": True, "active": False}]))
    assert "available" in output and "active, external" in output and "archived" in output


def test_env_list_names_the_command_for_each_section():
    row = {"profile": "ubuntu24", "status": "ready", "revision": None, "reason": None, "selected": False, "description": ""}
    output = displayed("env list", {
        "view": "installed", "profile": "ubuntu24", "selected": "cbs-analysis", "detached": False, "problem": None,
        "environments": [
            {**row, "kind": "default", "name": "default", "source": "builtin"},
            {**row, "kind": "recipe", "name": "cbs-analysis", "source": "official", "revision": "3", "selected": True,
             "status": "stale", "reason": "cbs 1.2 is no longer installed.", "available_revision": "4"},
            {**row, "kind": "script", "name": "site", "source": "script", "profile": None, "revision": "r1",
             "description": "Modules of the cluster"}],
    })
    assert output.index("Environments · ubuntu24") < output.index("default") < output.index("Registered scripts") < output.index("site")
    assert "cbs-analysis  ubuntu24  stale  official 3" in output
    assert "cbs 1.2 is no longer installed." in output and "Modules of the cluster" in output
    assert "Selected for new shells: cbs-analysis" in output
    assert "jforge env upgrade cbs-analysis" in output and "jforge env use NAME" in output


def test_env_metadata_lists_attached_and_omitted_builds():
    output = displayed("env metadata", {
        "path": "/forge/env/apt/env.json", "name": "default", "kind": "default",
        "metadata": {
            "name": "apt", "kind": "apt", "description": "Active user-local packages + ROOT",
            "revision": "op-1", "profile": "spack-default",
            "backend_activation": "/forge/revisions/op-1/activate.sh",
            "activation": "/forge/env/apt/activate.sh",
            "builds": [{"build_id": "root-build", "output": "installation", "artifact_id": "root-1",
                        "activation": "/forge/root/activate.sh"}],
            "omitted_builds": [],
        },
    })
    assert "default [default]" in output
    assert "spack-default" in output
    assert "root · installation" in output
    assert "artifact root-1" in output
    assert "/forge/env/apt/env.json" in output
    assert "Omitted (0):" in output and "none" in output
    omitted = displayed("env metadata", {
        "path": "/forge/env/apt/env.json", "name": "default", "kind": "default",
        "metadata": {"name": "apt", "kind": "apt", "description": "Active user-local packages",
                     "builds": [], "omitted_builds": ["root-build"], "activation": "/forge/env/apt/activate.sh"},
    })
    assert "Builds (0):" in omitted and "root" in omitted


def test_switch_says_when_this_shell_stays_unchanged():
    output = displayed("env use", {"selected": "default", "path": "/forge/env/apt/activate.sh",
                                      "description": "Active user-local packages", "shell": "unchanged"})
    assert "Selected environment: default" in output
    assert "This shell is unchanged" in output
    assert "shell-init" in output
    pending = displayed("env drop", {"build_id": "root-build", "path": "/forge/env/apt/activate.sh",
                                     "description": "Active user-local packages", "shell": "pending"})
    assert "Removed from the default environment: root" in pending
    assert "when the command returns" in pending


def test_empty_query_is_short_and_clear():
    output = displayed("apt search", dict(backend="spack", packages=[]))
    assert "0 packages" in output and "No matching packages." in output
    assert "Details:" not in output


@pytest.mark.parametrize("command", ["install", "reinstall", "upgrade", "full-upgrade", "satisfy", "remove"])
def test_transactions_summarize_roots_and_preserve_copyable_paths(command):
    packages = [installed("sqlite"), installed("readline", automatic=True)]
    log = "/very/long/" * 12 + "operations/apt-operation"
    activation = log + "/activate.sh"
    output = displayed("apt " + command, dict(status="passed", roots=["sqlite"], packages=packages,
                       path=log, activation=activation, lockfile=log + "/spack.lock"), width=50)
    assert "2 packages · 1 requested · 1 dependency" in output
    assert "sqlite" in output and "readline" not in output
    assert log + "\n" in output and activation + "\n" in output
    assert "spack.lock" not in output


def test_check_shows_complete_plan_including_uninstalled_dependencies():
    output = displayed("apt check", dict(packages=[dict(name="sqlite", version="3.53", root=True),
                       dict(name="readline", version="8.3", root=False)], status="passed"))
    assert "sqlite" in output and "readline" in output and "planned" in output
    assert "no packages built or activated" in output
    assert "list --installed" not in output


def test_transaction_prefers_stable_activation_and_prints_the_short_command():
    backend = "/forge/environments/apt/revisions/apt-long-operation-id/activate.sh"
    short = "/forge/env/apt/activate.sh"
    command = 'source "$(jforge profile show --path)"'
    output = displayed("apt install", {"status": "passed", "activation": backend,
                       "environment_activation": short, "source_command": command}, width=24)
    assert short + "\n" in output
    assert command + "\n" in output
    assert backend not in output


def test_public_list_json_and_show_keep_full_metadata(tmp_path, monkeypatch, capsys, linux_apt):
    package = installed("eigen", version="5.0.1")
    monkeypatch.setattr(spack_backend, "current", lambda home: dict(packages=[package]))
    from profile_fixtures import project_profile
    from jarvis_forge.storage import ForgeHome
    scope=project_profile(ForgeHome(tmp_path/"absent"))
    monkeypatch.setattr(ForgeHome,"packages",lambda home:[package] if home.root==scope.root else [])
    monkeypatch.setattr(spack_backend, "read_details", lambda home, name: dict(name=name))
    common = ["--home", str(tmp_path / "absent"), "apt"]
    assert main([*common, "list"]) == 0
    assert "Prefix:" not in capsys.readouterr().out
    assert main([*common, "list", "--json"]) == 0
    listed, = json.loads(capsys.readouterr().out)["packages"]
    assert {key:listed[key] for key in package} == package
    assert listed["category"] == "application" and listed["sources"] == ["apt"]
    assert "category" not in package
    assert main([*common, "show", "eigen"]) == 0
    details = capsys.readouterr().out
    assert package["prefix"] in details
    assert main([*common,"show","eigen","--json"])==0
    assert json.loads(capsys.readouterr().out)["installed_instances"][0]["install_id"]==package["install_id"]
    assert not list((scope.root / "operations").iterdir())


def test_profile_commands_name_the_environments_they_affect():
    removed = {"name": "ubuntu24", "dry_run": True, "environments": [{"name": "study"}], "selected_by": ["workstation"]}
    text = displayed("profile remove", removed)
    assert "Environments: study" in text and "Selected by: workstation" in text and "would remove" in text
    broken = {"name": "study", "status": "broken", "reason": "The entry is missing.",
              "problems": [{"message": "The entry is missing.", "hint": "jforge env repair study"}]}
    profile = {"name": "ubuntu24", "status": "ready", "reason": None, "problems": [], "environment": broken}
    host = {"system": "ubuntu", "version": "24.04", "machine": "x86_64"}
    text = displayed("profile check", {"host": host, "profiles": [profile], "default": "ubuntu24"})
    assert "ubuntu24 · ready" in text and "Selected environment study · broken" in text
    assert "Try: jforge env repair study" in text
