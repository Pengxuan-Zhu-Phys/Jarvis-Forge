"""Contracts for YAML invocations and shared option parsing."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
import typer
import yaml

from jarvis_forge import cli, cli_request
from jarvis_forge.storage import ForgeHome


@pytest.fixture
def invoke(tmp_path, capsys):
    home = tmp_path / "forge"
    def call(*args, code=0):
        rc = cli.main(["--json", "--home", str(home), *map(str, args)])
        output = capsys.readouterr()
        assert rc == code, (output.out, output.err)
        return json.loads(output.out)
    return call


def config(tmp_path, command, *args, **options):
    path = tmp_path / "study options.yaml"
    path.write_text(yaml.safe_dump(dict(command=command, args=list(args), options=options)))
    return path


@pytest.mark.parametrize("command", ["test run", "test accept", "suite run", "bench run",
                                     "project fetch", "env add", "init", "dashboard start",
                                     "playlist cancel", "project executor add"])
def test_preview_rejected_before_callbacks(invoke, tmp_path, command, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("reached backend during preview")
    monkeypatch.setattr(ForgeHome, "resolve", forbidden)
    for argv in (["--dry-run", *command.split()], [*command.split(), "--dry-run"],
                 ["--dry-run", "--", *command.split()],
                 ["--config", config(tmp_path, command, dry_run=True)]):
        error = invoke(*argv, code=2)["error"]
        assert "dry" in error["message"]
    assert not (tmp_path / "forge").exists()


def test_project_preview_and_selection(tmp_path, invoke, monkeypatch):
    root = tmp_path / "example"
    shutil.copytree(Path(__file__).parents[1] / "examples/forge-validation", root,
                    ignore=shutil.ignore_patterns(".jforge"))
    monkeypatch.chdir(root)
    card = Path("bin/arithmetic.yaml")
    data = yaml.safe_load(card.read_text())
    data["cases"]["second"] = {"title": "A second check", "target": "verify"}
    data["plans"]["acceptance"] = ["verify", "second"]
    card.write_text(json.dumps(data))
    config_file = config(tmp_path, "run", str(card), plan="acceptance", case=["verify", "second"], no_install=True)
    preview = invoke("--config", config_file, "--dry-run", "--plan", "daily", "--case", "verify")
    assert preview["dry_run"] and not preview["performed"] and not (root / ".jforge").exists()
    params = preview["invocation"]["parameters"]["run"]
    assert params["plan"] == "daily" and params["case"] == ["verify"] and params["no-install"]
    assert params["dry-run"] is True
    direct = invoke("run", card, "--case", "verify", "--plan", "daily", "--no-install", "--dry-run")
    assert preview["records"] == direct["records"] and "invocation" not in direct
    preview = invoke("--config", config_file, "--dry-run", "--no-install=false")
    assert preview["invocation"]["parameters"]["run"]["no-install"] is False
    result = invoke("run", "--config", config_file, "--case", "verify")
    assert result["status"] == "passed" and not result["accepted"]
    stored = result["invocation"]
    assert stored["sha256"] == hashlib.sha256(config_file.read_bytes()).hexdigest()
    config_file.unlink()
    assert invoke("show", result["run_id"])["invocation"] == stored
    assert invoke("status", card, code=1)["accepted"] is False


def test_suite_replay_and_output_mode(tmp_path, capsys):
    home = tmp_path / "a home"
    ForgeHome(home).initialize()
    suite = tmp_path / "sample.yaml"
    suite.write_text("schema_version: 1\nid: ok-step\nsteps:\n  - id: ok\n    script: echo done\n")
    source = config(tmp_path, "suite run", str(suite), json=True, home=str(home))
    assert cli.main([f"--config={source}"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "passed"
    path = home / "runs" / result["run_id"]
    assert json.loads((path / "invocation.json").read_text()) == result["invocation"]
    assert cli.main(["--home", str(home), "show", result["run_id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["invocation"] == result["invocation"]


def test_profiles_and_aliases(tmp_path, invoke):
    assert invoke("profile", "current")["profile"] is None
    assert invoke("profile", "list")["instances"] == invoke("profile", "show")["instances"]
    check = str(Path(__file__).with_name("checker.yaml"))
    path = config(tmp_path, "test plan", check, plan="daily", profile="ubuntu24")
    result = invoke("--config", path)
    params = result.pop("invocation")["parameters"]
    assert params["test plan"]["plan"] == "daily"
    assert params["global"]["profile"] == "ubuntu24"
    assert result == invoke("test", "plan", check, "--profile", "daily")
    assert result == invoke("test", "plan", check, "--plan", "daily")
    assert "--plan" in invoke("--profile", "daily", "test", "plan", check, code=2)["error"]["hint"]


@pytest.mark.parametrize("body", [
    "command: run\noptions: {dry-run: 'false'}",
    "command: run\noptions: {dry_run: false, dry-run: true}",
    "command: run\noptions: {case: [a], case: [b]}",
    "command: run\noptions: {redo: true, full: false}",
    "command: run\noptions: {plan: [a, b]}",
    "command: run\noptions: {unsupported: x}",
    "command: run\noptions: {config: more.yaml}",
    "command: project exec-task", "command: playlist", "command: nonsense",
    "command: run\noptions: {case: &x [*x]}",
    "command: run\nargs: [--dry-run, --help]",
    "command: run\nargs: invalid",
    "command: run\nother: true", "command: run\ncommand: check",
    "command: run\noptions: !unknown {}",
    "command: test run\noptions: {jobs: 0}",
])
def test_invalid_invocations_fail_closed(invoke, tmp_path, body):
    path = tmp_path / "bad.yaml"
    path.write_text(body)
    assert not invoke("--config", path, code=2)["ok"]
    assert not (tmp_path / "forge").exists()


def test_config_boundaries(tmp_path, invoke, capsys):
    source = config(tmp_path, "run", dry_run=True)
    invoke("check", "--config", source, code=2)
    invoke("--config", source, "--config", source, code=2)
    invoke("--config", tmp_path / "absent", code=2)
    for pair in (("--dry-run=false", "--dry-run=true"), ("--dry-run", "--dry-run=false"),
                 ("--dry-run=true", "--dry-run=false")):
        assert "Conflicting" in invoke("--config", source, *pair, code=2)["error"]["message"]
    aliases = config(tmp_path, "run", redo=True)
    assert "Conflicting" in invoke("--config", aliases, "--redo=false", "--full", code=2)["error"]["message"]
    invoke("validate", "--", "--config", "nonexistent", code=2)
    assert cli.main(["--config", str(source), "--help"]) == 0
    assert "Usage:" in capsys.readouterr().out
    assert cli_request.current.get() is None
    assert not (tmp_path / "forge").exists()


def test_environment_install_uses_frozen_options(tmp_path, invoke, monkeypatch):
    from jarvis_forge import env_cli, env_transactions
    from jarvis_forge.apt_profiles import PROFILE_OVERRIDE

    calls = []
    def install(home, profile, references, **options):
        calls.append((PROFILE_OVERRIDE.get(), references, options["reselect"], options["dry_run"]))
        return {"status": "planned", "dry_run": True}

    monkeypatch.setattr(env_cli, "_needed", lambda ctx: ctx.obj.home)
    monkeypatch.setattr(env_transactions, "install", install)
    request = config(tmp_path, "env install", "./env with spaces.yaml", "other",
                     profile="ubuntu24", reselect=["a", "b"], dry_run=True)
    invoke("--config", request)
    invoke("env", "install", "--config", request, "replacement", "--reselect", "c", "--profile", "ubuntu22")
    assert calls == [
        ("ubuntu24", ["./env with spaces.yaml", "other"], ["a", "b"], True),
        ("ubuntu22", ["replacement"], ["c"], True),
    ]
    assert not (tmp_path / "forge").exists()


def test_all_registered_options_bind_to_their_parameters():
    tree = typer.main.get_command(cli.app)
    def walk(node, path):
        if hasattr(node, "commands"):
            for name, child in node.commands.items():
                if not child.hidden:
                    walk(child, [*path, name])
            return
        for param in node.params:
            if not param.opts[0].startswith("--") or param.hidden:
                continue
            key = param.opts[0][2:]
            value = True if param.is_flag else ["1", "2"] if param.multiple else "1"
            source = cli_request.Request("config.yaml", "", {"command": " ".join(path), "options": {key: value}})
            defaults = cli_request.defaults(tree, path, source)
            for part in path:
                defaults = defaults[part]
            assert defaults[param.name] == value, (path, key)
    walk(tree, [])
