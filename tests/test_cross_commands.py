"""One Forge home through a sequence of package, app and shell commands.

The package engine is the deterministic stand-in; the apps are real CMake builds,
and each step is checked by files, processes and exit codes, in text and JSON.
"""
import json
import subprocess
from pathlib import Path

import pytest

from jarvis_forge import spack_backend
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeHome
from profile_fixtures import NativeStore, project_profile
from test_app_dependencies import LIBRARIES, edit, request
from test_app_reuse import replace
from test_project_builds import projects


@pytest.fixture
def base(tmp_path, monkeypatch):
    for name in ("HOME", "ZDOTDIR"):
        monkeypatch.setenv(name, str(tmp_path / "user"))
    monkeypatch.setenv("SHELL", "/bin/bash")
    monkeypatch.delenv("JFORGE_CONTROLLER_LAUNCHER", raising=False)
    base = ForgeHome(tmp_path / "forge")
    project_profile(base, "ubuntu24")
    return base


@pytest.fixture
def store(monkeypatch):
    store = NativeStore(LIBRARIES)
    monkeypatch.setattr(spack_backend, "transact", store.transact)
    return store


def cli(base, capsys, *argv, as_json=True):
    code = main(["--home", str(base.root), *(["--json"] if as_json else []), *argv])
    captured = capsys.readouterr()
    return code, (json.loads(captured.out) if as_json else captured.out + captured.err)


def entry(base, capsys):
    code = main(["--home", str(base.root), "env", "current", "--path"])
    return code, capsys.readouterr().out.strip()


def runs_consumer(path):
    """A new shell sources the entry and runs the installed program by name."""
    result = subprocess.run(["bash", "--noprofile", "--norc", "-c", 'source "$1" && consumer', "bash", path],
                            capture_output=True, text=True)
    return result.returncode == 0


def plan(base, capsys):
    code, shown = cli(base, capsys, "build", "install", "consumer", "--dry-run")
    assert code == 0
    code, text = cli(base, capsys, "build", "install", "consumer", "--dry-run", as_json=False)
    assert code == 0
    rows = [(row["name"], row["action"]) for row in shown["apps"]]
    for name, action in rows:  # The table shows the same action for each app.
        assert any(line.split()[:3] == [name, "1.0", action] for line in text.splitlines())
    for row in shown["apps"]:
        assert row["reason"] is None or row["reason"] in " ".join(text.split())
    return shown["apps"]


def test_one_home_through_install_change_failure_and_reload(base, store, projects, capsys, tmp_path):
    scope = ForgeHome(base.root / "profiles/ubuntu24")
    producer, consumer = projects
    request(producer, "liba")
    edit(consumer, lambda config: config["steps"][0]["with"]["export"].update(paths={"PATH": ["bin"]}))

    # The first install builds the producer, then the consumer, and a new shell runs it.
    code, first = cli(base, capsys, "build", "install", str(consumer))
    assert code == 0 and first["status"] == "passed"
    assert [run["suite_id"] for run in first["runs"]] == ["tiny-build", "consumer-build"]
    assert [row["name"] for row in first["apps"]] == ["tiny", "consumer"]
    code, path = entry(base, capsys)
    assert code == 0 and Path(path) == scope.root / "activate.sh" and runs_consumer(path)
    program = scope.root / "apps/consumer-1.0/bin/consumer"
    built = program.stat().st_ino

    # The same request builds nothing.
    code, again = cli(base, capsys, "build", "install", str(consumer))
    assert code == 0 and again["actions"] == ["reused"] and again["runs"] == []
    assert program.stat().st_ino == built

    # An unrelated package leaves both apps in use.
    assert cli(base, capsys, "apt", "install", "unrelated")[0] == 0
    assert [(row["name"], row["action"], row["reason"]) for row in plan(base, capsys)] == [
        ("tiny", "reuse", None), ("consumer", "reuse", None)]
    assert cli(base, capsys, "build", "install", "consumer")[1]["runs"] == []

    # A package that an app uses cannot be removed; both forms name the path and the next command.
    code, refused = cli(base, capsys, "apt", "remove", "liba")
    assert code == 2
    assert {tuple(row["dependency_path"]) for row in refused["error"]["blocked_by"]} == {
        ("consumer 1.0", "tiny 1.0", "liba 1.0"), ("tiny 1.0", "liba 1.0")}
    assert "jforge build show" in refused["error"]["hint"] and "--profile ubuntu24" in refused["error"]["hint"]
    code, text = cli(base, capsys, "apt", "remove", "liba", as_json=False)
    assert code == 2 and "consumer 1.0 → tiny 1.0 → liba 1.0" in text
    assert cli(base, capsys, "apt", "remove", "unrelated")[0] == 0
    assert runs_consumer(entry(base, capsys)[1])

    # A failed build of a changed consumer keeps the working version in the shell.
    source = tmp_path / "consumer-src/main.cpp"
    working = source.read_text()
    source.write_text("int main( {\n")
    code, failed = cli(base, capsys, "build", "install", str(consumer))
    assert code != 0
    assert program.stat().st_ino == built
    code, path = entry(base, capsys)
    assert code == 0 and runs_consumer(path)
    code, shown = cli(base, capsys, "build", "show", "consumer")
    assert shown["app"]["status"] == "ready" and shown["app"]["last_attempt"]["status"] == "failed"
    source.write_text(working)
    code, fixed = cli(base, capsys, "build", "install", str(consumer))
    assert code == 0 and fixed["status"] == "passed"

    # A rebuilt package makes both apps stale: the shell loads nothing until one
    # install rebuilds them in dependency order.
    replace(store, scope, "liba")
    code, path = entry(base, capsys)
    assert code == 2 and path == ""
    code, text = cli(base, capsys, "profile", "show", "ubuntu24", "--path", as_json=False)
    assert code == 2 and "jforge build install tiny" in text
    code, refused = cli(base, capsys, "profile", "use", "ubuntu24")
    assert code == 2 and {(row["part"], row["hint"]) for row in refused["error"]["problems"]} == {
        ("app", "jforge build install tiny"), ("app", "jforge build install consumer")}
    rows = plan(base, capsys)
    assert [(row["name"], row["action"]) for row in rows] == [("tiny", "rebuild"), ("consumer", "rebuild")]
    assert "liba@1.0" in rows[0]["reason"] and "tiny-build@1.0" in rows[1]["reason"]
    code, rebuilt = cli(base, capsys, "build", "install", "consumer")
    assert code == 0 and [run["suite_id"] for run in rebuilt["runs"]] == ["tiny-build", "consumer-build"]
    assert [(row["name"], row["status"]) for row in rebuilt["apps"]] == [("tiny", "ready"), ("consumer", "ready")]
    code, path = entry(base, capsys)
    assert code == 0 and runs_consumer(path)
