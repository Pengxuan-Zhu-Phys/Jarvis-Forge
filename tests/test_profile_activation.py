"""Checks, handoff and repair read one activation chain of a profile."""
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from jarvis_forge import unified_profiles as profiles
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeHome, read_json, write_json, write_text
from profile_fixtures import project_profile, spack_runtime

LOAD = '''export PATH="/user/extra:/user/extra:$PATH"
before=$(command -v python3)
source "$1" || exit 9
printf '%s\\n%s\\n%s\\n' "$PATH" "${ROOTSYS-unset}" "$before $(command -v python3)"
'''


def load(shell, entry):
    if not shutil.which(shell):
        pytest.skip(f"{shell} unavailable")
    result = subprocess.run([shell, "-c", LOAD, "load", str(entry)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    path, rootsys, python = result.stdout.splitlines()
    before, after = python.split()
    assert before == after
    assert path.startswith("/user/extra:/user/extra:") or ":/user/extra:/user/extra:" in path
    return path.split(":"), rootsys


def files(root):
    # Lock files hold the last holder's process id; they are not profile content.
    return {path: path.read_bytes() for path in root.rglob("*")
            if path.is_file() and path.parent.name != "locks" and not path.name.endswith(".lock")}


def command(capsys, base, *argv):
    code = main(["--home", str(base.root), *argv])
    out = capsys.readouterr().out
    return code, out


def run(capsys, base, *argv):
    code, out = command(capsys, base, *argv, "--json")
    return code, json.loads(out) if out.strip() else None


@pytest.fixture
def stale(tmp_path, monkeypatch):
    monkeypatch.delenv("JFORGE_CONTROLLER_LAUNCHER", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setenv("ZDOTDIR", str(tmp_path / "user"))
    base = ForgeHome(tmp_path / "forge")
    other = project_profile(base, "ubuntu26")
    scope = project_profile(base, "ubuntu24")
    live, gone = tmp_path / "live bin", tmp_path / "gone"
    live.mkdir()
    spack_runtime(other, [])
    spack_runtime(scope, [
        {"type": "PrependPath", "name": "PATH", "value": str(gone)},
        {"type": "PrependPath", "name": "PATH", "value": str(live)},
        {"type": "SetEnv", "name": "ROOTSYS", "value": str(gone)},
    ])
    return base, scope, live, gone


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_repair_reaches_the_stable_entry_and_survives_refresh(stale, capsys, shell):
    base, scope, live, gone = stale
    entry = scope.root / "activate.sh"
    path, rootsys = load(shell, entry)
    assert str(gone) in path and rootsys == str(gone)
    code, report = run(capsys, base, "env", "repair")
    assert code == 0, report
    target = next(item for item in report["targets"] if item["name"] == "ubuntu24")
    assert target["changed"] and target["removed"] == 2
    for _ in range(2):
        path, rootsys = load(shell, entry)
        assert str(gone) not in path and str(live) in path and rootsys == "unset"
        profiles.refresh_activation(scope)  # Any later app or package commit rewrites the entry.
    assert command(capsys, base, "env", "current", "--path") == (0, f"{entry}\n")
    before = files(base.root)
    code, report = run(capsys, base, "env", "repair")
    assert code == 0 and not next(item for item in report["targets"] if item["name"] == "ubuntu24")["changed"]
    assert files(base.root) == before


def test_repair_preview_writes_nothing(stale, capsys):
    base, scope, _, gone = stale
    before = files(base.root)
    code, report = run(capsys, base, "env", "repair", "--dry-run")
    target = next(item for item in report["targets"] if item["name"] == "ubuntu24")
    assert code == 0 and target["changed"] and target["removed"] == 2
    code, report = run(capsys, base, "env", "repair", "default", "--dry-run")
    assert code == 0 and report["changed"]
    assert files(base.root) == before


def break_part(base, scope, part, capsys):
    if part == "entry":
        (scope.root / "activate.sh").rename(scope.root / "moved.sh")
    elif part == "tools":
        (scope.root / "tools/activate.sh").rename(scope.root / "tools/moved.sh")
    else:
        assert run(capsys, base, "env", "repair")[0] == 0
        state = read_json(scope.root / "packages.json")
        copy = Path(state["activation"]).parent / "repairs" / state["activation_repair"]["id"] / "activate.sh"
        copy.write_text(copy.read_text() + "export PATH=/tampered${PATH:+:$PATH}\n")


@pytest.mark.parametrize("part", ["entry", "tools", "repair"])
def test_every_handoff_refuses_an_entry_that_cannot_load(stale, capsys, part):
    base, scope, live, gone = stale
    break_part(base, scope, part, capsys)
    selection = base.root / "profiles/selection.json"
    assert command(capsys, base, "env", "current", "--path") == (2, "")
    assert command(capsys, base, "profile", "show", "ubuntu24", "--path")[0] == 2
    assert command(capsys, base, "profile", "use", "ubuntu26")[0] == 0
    chosen = selection.read_bytes()
    code, result = run(capsys, base, "profile", "use", "ubuntu24")
    assert code == 2 and selection.read_bytes() == chosen
    reported = {"entry": "entry", "tools": "tools", "repair": "packages"}[part]
    assert {row["part"] for row in result["error"]["problems"]} == {reported}
    code, result = run(capsys, base, "profile", "check", "ubuntu24")
    row = next(row for row in result["profiles"] if row["name"] == "ubuntu24")
    assert row["status"] == "blocked" and [item["part"] for item in row["problems"]] == [reported]
    assert row["problems"][0]["hint"] == "jforge env repair"
    code, report = run(capsys, base, "env", "repair")
    assert code == 0, report
    assert command(capsys, base, "profile", "use", "ubuntu24")[0] == 0
    path, _ = load("bash", scope.root / "activate.sh")
    assert str(gone) not in path and "/tampered" not in path and str(live) in path


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_profile_entry_loads_each_app_once(tmp_path, shell):
    base = ForgeHome(tmp_path / "forge")
    scope = project_profile(base, "ubuntu24")
    first, second = tmp_path / "first.sh", tmp_path / "second.sh"
    write_text(first, "export PATH=/opt/first/bin${PATH:+:$PATH}\n")
    write_text(second, f"source {first} || return $?\nexport PATH=/opt/second/bin${{PATH:+:$PATH}}\n")
    data = profiles.record(scope)
    data["apps"] = [{"name": name, "activation": str(script), "enabled": True}
                    for name, script in (("first", first), ("second", second))]
    write_json(scope.root / "metadata.json", data)
    profiles.refresh_activation(scope)
    path, _ = load(shell, scope.root / "activate.sh")
    assert path.count("/opt/first/bin") == 1 and path.index("/opt/second/bin") < path.index("/opt/first/bin")


def test_missing_app_file_is_reported_and_its_entry_is_kept(stale, capsys, tmp_path):
    from test_build_environment import install, library
    base, scope, live, gone = stale
    install(base, library(tmp_path, "tiny", 1))
    app, = [row for row in profiles.record(scope)["apps"] if row["name"] == "tiny"]
    for library_file in (Path(app["prefix"]) / "lib").glob("libvalue*"):
        library_file.unlink()
    code, result = run(capsys, base, "profile", "use", "ubuntu24")
    assert code == 2 and [row["part"] for row in result["error"]["problems"]] == ["app"]
    assert result["error"]["problems"][0]["hint"] == "jforge build install tiny"
    code, report = run(capsys, base, "env", "repair")
    assert code == 1 and any("tiny" in row["message"] for row in report["errors"])
    target = next(item for item in report["targets"] if item["name"] == "ubuntu24")
    assert target["removed"] == 2  # The dead directories are repaired all the same.
    assert f"source {app['activation']}" in (scope.root / "activate.sh").read_text()
    assert command(capsys, base, "env", "current", "--path") == (2, "")


def test_workspace_entry_follows_the_repaired_packages(stale, capsys, tmp_path):
    from test_build_environment import install, library
    base, scope, live, gone = stale
    install(base, library(tmp_path, "tiny", 1))
    app, = [row for row in profiles.record(scope)["apps"] if row["name"] == "tiny"]
    entry = Path(app["workspace"]) / "activate.sh"
    assert str(gone) in load("bash", entry)[0]
    assert run(capsys, base, "env", "repair")[0] == 0
    path, _ = load("bash", entry)
    assert str(gone) not in path and str(live) in path and str(Path(app["prefix"]) / "bin") in path


def test_failed_repair_keeps_the_previous_record_and_entries(stale, capsys, monkeypatch):
    from jarvis_forge import profile_entry
    base, scope, _, _ = stale
    before = {path: path.read_bytes() for path in (scope.root / "packages.json", scope.root / "activate.sh")}
    def full(*args, **kwargs):
        raise OSError("No space left on device")
    monkeypatch.setattr(profile_entry, "text", full)
    code, report = run(capsys, base, "env", "repair")
    assert code == 1 and "No space left" in report["errors"][0]["message"]
    assert all(path.read_bytes() == content for path, content in before.items())
    code, result = run(capsys, base, "env", "repair", "default")
    assert code == 1 and all(path.read_bytes() == content for path, content in before.items())


def test_repair_of_earlier_package_settings_is_not_used(stale, capsys):
    base, scope, live, gone = stale
    assert run(capsys, base, "env", "repair")[0] == 0
    settings = scope.root / "spack/runtime/modifications.json"
    rows = json.loads(settings.read_text())
    settings.write_text(json.dumps(rows[1:]))  # Settings of a later commit; the record stayed behind.
    code, result = run(capsys, base, "profile", "use", "ubuntu24")
    assert code == 2 and "earlier package settings" in result["error"]["message"]
    assert run(capsys, base, "env", "repair")[0] == 0
    path, rootsys = load("bash", scope.root / "activate.sh")
    assert str(gone) not in path and rootsys == "unset"


LOAD_VALUE = '''before=$(command -v python3)
source "$1" || exit 9
printf '%s\\n%s %s\\n' "${JF_DEMO-unset}" "$before" "$(command -v python3)"
'''


def loaded(shell, entry):
    if not shutil.which(shell):
        pytest.skip(f"{shell} unavailable")
    result = subprocess.run([shell, "-c", LOAD_VALUE, "load", str(entry)], capture_output=True, text=True)
    if result.returncode:
        return None
    value, python = result.stdout.splitlines()
    before, after = python.split()
    assert before == after  # The entry never changes the selected Python.
    return value


@pytest.fixture
def chain(tmp_path, monkeypatch):
    """A healthy Spack entry whose settings have no dead directory."""
    monkeypatch.delenv("JFORGE_CONTROLLER_LAUNCHER", raising=False)
    for name in ("HOME", "ZDOTDIR"):
        monkeypatch.setenv(name, str(tmp_path / "user"))
    monkeypatch.setenv("SHELL", "/bin/zsh")
    base = ForgeHome(tmp_path / "forge")
    other = project_profile(base, "ubuntu26")
    scope = project_profile(base, "ubuntu24")
    live = tmp_path / "live"
    live.mkdir()
    spack_runtime(other, [])
    runtime = spack_runtime(scope, [{"type": "SetEnv", "name": "JF_DEMO", "value": str(live)}])
    return base, scope, runtime, live


def adapter_problem(result):
    row = next(row for row in result["profiles"] if row["name"] == "ubuntu24")
    return row["status"], row["problems"]


@pytest.mark.parametrize("selected", ["ubuntu24", "ubuntu26"])
def test_a_missing_spack_adapter_stops_every_handoff_and_repair_rebuilds_it(chain, capsys, selected):
    base, scope, runtime, live = chain
    entry = scope.root / "activate.sh"
    for shell in ("bash", "zsh"):
        assert loaded(shell, entry) == str(live)
    assert command(capsys, base, "profile", "use", selected)[0] == 0
    adapter = runtime / "spack-environment.sh"
    adapter.unlink()
    assert loaded("bash", entry) is None  # A new shell cannot load the entry any more.
    selection = base.root / "profiles/selection.json"
    chosen = selection.read_bytes()
    code, result = run(capsys, base, "profile", "check", "ubuntu24")
    status, found = adapter_problem(result)
    assert status == "blocked" and [row["part"] for row in found] == ["packages"]
    assert str(adapter) in found[0]["message"] and found[0]["hint"] == "jforge env repair" and found[0]["repairable"]
    code, result = run(capsys, base, "profile", "use", "ubuntu24")
    assert code == 2 and selection.read_bytes() == chosen
    assert command(capsys, base, "profile", "show", "ubuntu24", "--path")[0] == 2
    if selected == "ubuntu24":
        assert command(capsys, base, "env", "current", "--path") == (2, "")
        assert command(capsys, base, "env", "switch", "apt")[0] == 2
    # A preview changes nothing.
    before = files(base.root)
    code, report = run(capsys, base, "env", "repair", "--dry-run")
    assert code == 0 and next(t for t in report["targets"] if t["name"] == "ubuntu24")["changed"]
    assert files(base.root) == before
    code, report = run(capsys, base, "env", "repair")
    assert code == 0, report
    assert command(capsys, base, "profile", "use", "ubuntu24")[0] == 0
    assert command(capsys, base, "env", "current", "--path") == (0, f"{entry}\n")
    for shell in ("bash", "zsh"):
        assert loaded(shell, entry) == str(live)
    before = files(base.root)
    code, report = run(capsys, base, "env", "repair")
    assert code == 0 and not next(t for t in report["targets"] if t["name"] == "ubuntu24")["changed"]
    assert files(base.root) == before
    # The repaired copy stays in use; it never falls back to the broken original.
    state = read_json(scope.root / "packages.json")
    assert state["activation_repair"] and not adapter.exists()
    copy = runtime / "repairs" / state["activation_repair"]["id"] / "spack-environment.sh"
    copy.unlink()
    code, result = run(capsys, base, "profile", "check", "ubuntu24")
    assert adapter_problem(result)[0] == "blocked"
    assert run(capsys, base, "env", "repair")[0] == 0
    assert loaded("bash", entry) == str(live)


@pytest.mark.parametrize("lost", ["spack_bridge.py", "modifications.json"])
def test_a_missing_spack_input_is_reported_with_its_recovery_command(chain, capsys, lost):
    base, scope, runtime, live = chain
    (runtime / "spack-environment.sh").unlink()
    (runtime / lost).unlink()
    code, result = run(capsys, base, "profile", "check", "ubuntu24")
    status, found = adapter_problem(result)
    assert status == "blocked" and str(runtime / lost) in found[0]["message"]
    assert not found[0]["repairable"] and "jforge profile remove ubuntu24 --yes" in found[0]["hint"]
    before = files(base.root)
    code, report = run(capsys, base, "env", "repair")
    assert code == 1
    assert str(runtime / lost) in json.dumps(report)
    assert files(base.root) == before


def test_a_failed_repair_write_keeps_the_previous_records(chain, capsys, monkeypatch):
    from jarvis_forge import spack_backend
    base, scope, runtime, live = chain
    (runtime / "spack-environment.sh").unlink()
    before = files(base.root)
    monkeypatch.setattr(spack_backend, "_adapter_script", lambda *a, **k: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    code, report = run(capsys, base, "env", "repair")
    assert code == 1 and "No space left" in json.dumps(report)
    # Not even an unfinished copy is left; only the name counter moved on.
    assert {path: data for path, data in files(base.root).items() if path.name != ".sequence.json"} == before
