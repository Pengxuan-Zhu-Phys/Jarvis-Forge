"""Project preparation through the real env service, with a local native store."""

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from env_fixtures import Setting
from test_env_catalog import Release
from test_verification_integrity import _write
from jarvis_forge import env_catalog, env_service, unified_profiles
from jarvis_forge.cli import main
from jarvis_forge.verification import commands
from jarvis_forge.verification.delivery import create_project


@pytest.fixture
def site(tmp_path, monkeypatch):
    site = Setting(tmp_path, monkeypatch)
    site.project = create_project(tmp_path / "demo")
    site.card = site.project / "bin/arithmetic.yaml"
    site.example = yaml.safe_load(site.card.read_text())
    site.example["plans"]["acceptance"] = ["addition"]
    return site


def _card(site, environment, *, name="arithmetic", flag=None):
    path = site.project / "bin" / (name + ".yaml")
    data = {**site.example, "environment": environment, "name": name}
    if flag:
        data["modules"] = {**data["modules"], "sum": {
            "type": "python.call", "uses": {"python": "subject"},
            "inputs": {"function": "os.getenv", "args": ["RUN_MODE"]}}}
        data["parameters"] = {**data["parameters"], "expected": flag}
    _write(path, data)
    return path


def _call(site, action="run", *, target=None, **options):
    return getattr(commands, action + "_command")(target or site.card, cwd=site.project, home=site.home, **options)


def _ok(outcome):
    assert outcome["exit"] == 0, outcome
    return outcome["payload"]


def test_fixed_environment_reads_real_receipts_and_transitive_packages(site):
    """Reuse the actual manifest prefix, allowing linked libraries without treating them as extra roots."""
    site.software.publish(site.software.card("sample"))
    site.install(site.recipe("study", packages=["liba"], apps=["sample"]))
    _card(site, {"packages": ["liba"], "apps": ["sample"]})
    result = _ok(_call(site, dry_run=True, env="study"))
    app = next(row for row in result["actions"] if row["kind"] == "app")
    assert Path(app["binding"]["receipt"]).is_file()
    assert Path(app["binding"]["root"]).is_dir()
    assert _ok(_call(site, no_install=True, env="study"))["status"] == "passed"
    Path(app["binding"]["receipt"]).write_text("{}")
    assert _call(site, dry_run=True, env="study")["exit"] == 1


def test_environment_bundle_needs_verified_members_not_an_app_prefix(site):
    """A checked package set can be an environment requirement without an executable."""
    site.software.publish(site.software.bundle("utilities", ["tool", "libb"]))
    catalog = Release(site.path / "release")
    catalog.add("study", "Example", ["ubuntu24"], "apps: [utilities]")
    env_catalog.update(site.home, catalog.index())
    site.install("study")
    _card(site, {"recipe": "study", "revision": "1"})
    actions = _ok(_call(site, env="study", dry_run=True))["actions"]
    binding = next(a["binding"] for a in actions if a["kind"] == "app" and a["name"] == "utilities")
    assert "root" not in binding and binding["run_id"] and binding["recipe_sha256"]
    assert set(binding["packages"]) == {"tool", "libb"}
    assert _ok(_call(site, env="study", no_install=True))["status"] == "passed"
    _card(site, {"apps": ["utilities"]})
    assert _ok(_call(site))["status"] == "passed"
    assert _ok(_call(site, no_install=True))["status"] == "passed"
    row = env_service.inspect(site.home, site.profile, "study")
    bundle, = row["resolved"]["bundles"]
    directory = Path(next(node["prefix"] for node in bundle["nodes"] if node["name"] == "tool"))
    directory.rename(directory.with_name("missing"))
    assert _call(site, env="study", dry_run=True)["exit"] == 1


def test_selection_constraints_and_unhealthy_current_profile(site):
    """Check profile-only and fixed requests even for pure Python, refusing implicit fallback on damage."""
    site.install(site.recipe("study", variables={"RUN_MODE": "from-env"}))
    profile = site.profile.root.name
    assert _ok(_call(site, env="study", dry_run=True))["profile"]["name"] == profile
    _card(site, {"profiles": ["macos"]})
    assert _call(site, dry_run=True)["exit"] == 1
    _card(site, {"profiles": ["ubuntu24"]})
    assert _ok(_call(site, dry_run=True))["profile"]["name"] == profile
    from profile_fixtures import project_profile
    project_profile(site.home, "other", select=False)
    tools = site.profile.root / "tools/metadata.json"
    data = json.loads(tools.read_text())
    data["toolchain"]["fingerprints"] = {"/missing/compiler": "changed"}
    tools.write_text(json.dumps(data))
    assert _call(site, dry_run=True)["exit"] == 1
    assert _ok(_call(site, dry_run=True, profile="other"))["profile"]["name"] == "other"
    _card(site, {})
    assert _ok(_call(site, dry_run=True))["profile"]["status"] == "unneeded"


def test_install_check_run_and_resume_share_one_binding(site, monkeypatch, capsys):
    """Use the CLI to install once, verify child activation, and invalidate stale status and resume."""
    _card(site, {"packages": ["liba"], "variables": {"RUN_MODE": "first"}}, flag="first")
    monkeypatch.chdir(site.project)
    monkeypatch.setenv("RUN_MODE", "outside")
    before = unified_profiles.selection_path(site.home).read_bytes()
    args = ["--home", str(site.home.root), "--json", "project", "install", "arithmetic.yaml", "--plan", "check"]
    assert main([*args, "--dry-run"]) == 0
    assert not json.loads(capsys.readouterr().out)["performed"]
    assert not env_service.inspect(site.home, site.profile, "arithmetic-check")["installed"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["performed"]
    assert not (site.project / ".jforge/runs").exists()
    with patch.object(env_service, "prepare_many", side_effect=AssertionError("redundant installation")):
        assert not _ok(_call(site, "install", plan="check"))["performed"]
        run = _ok(commands.check_target(site.card, cwd=site.project, home=site.home))
        _ok(_call(site, no_install=True, plan="check"))
        assert not _ok(commands.run_command(cwd=site.project, home=site.home, resume=run["run_id"]))["resumed"]
    plan = json.loads((site.project / run["directory"] / "plan.json").read_text())
    assert plan["environment"]["managed"]["name"] == "arithmetic-check"
    assert "outside" not in json.dumps(plan)
    assert os.environ["RUN_MODE"] == "outside"
    assert unified_profiles.selection_path(site.home).read_bytes() == before
    assert commands.status_target(site.card, cwd=site.project, home=site.home, plan="check")["exit"] == 0
    (site.profile.root / "envs/arithmetic-check/activate.sh").write_text("return 0\n")
    status = commands.status_target(site.card, cwd=site.project, home=site.home, plan="check")
    assert status["exit"] == 1 and status["payload"]["reasons"][0]["code"] == "identity.environment"
    assert commands.run_command(cwd=site.project, home=site.home, resume=run["run_id"])["exit"] == 1


def test_playlist_isolates_variables_and_shares_builds(site):
    """Plan shared apps once while keeping exclusions and activated variables private to each record."""
    site.software.publish(site.software.card("base"), site.software.card("extension", requires={"base": ">=1"}))
    _card(site, {"apps": ["base"], "exclude": ["extension"], "variables": {"RUN_MODE": "one"}}, flag="one")
    _card(site, {"apps": ["extension"], "variables": {"RUN_MODE": "two"}}, name="other", flag="two")
    playlist = site.project / "jarvis.forge.yaml"
    playlist.write_text(playlist.read_text() + "  - card: bin/other.yaml\n    plan: daily\n")
    assert _ok(_call(site, target=playlist))["status"] == "passed"
    a, b = [env_service.inspect(site.home, site.profile, name + "-daily") for name in ("arithmetic", "other")]
    apps = lambda row: {app["name"]: app["artifact_id"] for app in row["resolved"]["apps"]}
    assert apps(a) == {"base": apps(b)["base"]} and "extension" in apps(b)
    assert _ok(_call(site, target=playlist, no_install=True))["status"] == "passed"


def test_failed_refresh_keeps_previous_entry_and_other_owners_out(site):
    """Reject another workspace and preserve a previously ready binding across an unsuccessful build."""
    _card(site, {"packages": ["liba"]})
    _ok(_call(site, "install"))
    old = env_service.bind(site.home, site.profile, "arithmetic-daily")
    foreign = create_project(site.path / "other")
    other = foreign / "bin/arithmetic.yaml"
    other.write_bytes(site.card.read_bytes())
    assert commands.install_command(other, cwd=foreign, home=site.home)["exit"] == 1
    site.software.publish(site.software.card("unready", check="exit 1"))
    _card(site, {"packages": ["liba"], "apps": ["unready"]})
    preview = _ok(_call(site, dry_run=True))
    assert any(row["action"] == "build" for row in preview["actions"])
    assert _call(site)["exit"] == 1
    assert env_service.bind(site.home, site.profile, "arithmetic-daily") == old
    assert not (site.project / ".jforge/runs").exists()


def test_official_revision_and_offline_reuse(site):
    """Check the official revision and keep repeat runs independent of the network and solver."""
    catalog = Release(site.path / "release")
    catalog.add("sample", "Example", ["ubuntu24"], "packages: [liba]")
    env_catalog.update(site.home, catalog.index())
    _card(site, {"recipe": "sample", "revision": "2"})
    assert _call(site)["exit"] == 1
    _card(site, {"recipe": "sample", "revision": "1"})
    assert _call(site, no_install=True)["exit"] == 1
    assert _ok(_call(site))["status"] == "passed"
    with patch.object(env_catalog, "acquire", side_effect=AssertionError), patch.object(env_service, "plan", side_effect=AssertionError):
        assert _ok(_call(site, no_install=True))["status"] == "passed"
        assert _call(site, env="default")["exit"] == 1


def test_guard_software_versions_and_nested_changes(site):
    """Reject a mismatched solver version and nested removal before mutating an existing profile."""
    from jarvis_forge.storage import ForgeError
    from jarvis_forge.verification.preparation import check_changes
    data = site.example
    data["subject"] = {"kind": "package", "name": "liba", "id": "target", "version": ">=2"}
    data["modules"] = {
        "probe": {"type": "package.inspect", "uses": {"package": "subject"}, "inputs": {}},
        "check": {"type": "assert.equal", "inputs": {"actual": "${probe.matched}", "expected": True}},
    }
    data["cases"] = {"addition": {"title": "Check package", "target": "check"}}
    _write(site.card, data)
    with patch.object(env_service, "prepare_many", side_effect=AssertionError):
        for dry in (True, False):
            result = _call(site, "install", dry_run=dry)
            assert result["exit"] == 1 and "does not satisfy" in str(result), result
    with pytest.raises(ForgeError, match="remove"):
        check_changes({"remove": [{"name": "liba"}]}, [])
    assert not env_service.inspect(site.home, site.profile, "arithmetic-daily")["installed"]
    data["subject"]["version"] = ">=1"
    _write(site.card, data)
    assert _ok(_call(site))["status"] == "passed"
