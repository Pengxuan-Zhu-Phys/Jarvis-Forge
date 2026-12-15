"""Real Spack transactions in one disposable profile.

Opt in with JFORGE_SPACK_INTEGRATION=1. The first two tests download the pinned
Spack engine and builtin repository into a temporary Forge home and build the
small recipes in tests/fixtures/spack_repo. The profile uses the host's cc and
c++ records; no compiler is bootstrapped. The solver test needs local paths only.
"""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
import yaml

from jarvis_forge import spack_backend as b, unified_profiles as profiles
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome, read_json
from profile_fixtures import enabled_app, project_profile

pytestmark = pytest.mark.skipif(
    os.environ.get("JFORGE_SPACK_INTEGRATION") != "1",
    reason="real Spack acceptance is explicitly opt-in",
)

REPO = Path(__file__).parent / "fixtures/spack_repo/forge_test"


def accept(plan):
    """Agree to a displayed plan, as the command line does."""


def real_profile(tmp_path):
    """A selected ubuntu24 profile whose package backend is real Spack."""
    base = ForgeHome(tmp_path / "forge")
    scope = project_profile(base, "ubuntu24", select=False)
    # Drop the stand-in engine and package state; bootstrap installs the pinned ones.
    shutil.rmtree(base.root / "spack")
    shutil.rmtree(scope.root / "spack")
    (scope.root / "packages.json").unlink()
    b.bootstrap(scope, extensions=False)
    config = b.root(scope) / "config/repos.yaml"
    repos = yaml.safe_load(config.read_text())["repos"]
    config.write_text(yaml.safe_dump({"repos": {"forge_test": str(REPO.resolve()), **repos}}))
    profiles.refresh_activation(scope)
    profiles.set_default(base, "ubuntu24")
    return base, scope


def names(rows):
    return {row["name"] for row in rows}


def test_real_plan_keeps_build_tools_out_of_the_runtime(tmp_path):
    base, home = real_profile(tmp_path)
    result = b.transact(home, "install", ["forge-builder"], timeout=600, confirm=accept)
    assert result["state_committed"]
    assert names(read_json(Path(result["path"]) / "plan.json")["packages"]) == {"forge-builder", "forge-lib"}
    assert names(result["packages"]) == {"forge-builder"}
    for row in result["packages"]:
        prefix = Path(row["prefix"])
        assert prefix.name == f"{row['name']}-{row['version']}" and prefix.is_dir()
    assert (Path(result["packages"][0]["prefix"]) / "share/built").is_file()

    # A check plans and commits nothing; a runtime dependency of another root stays.
    state = (home.root / "packages.json").read_bytes()
    check = b.transact(home, "check", ["forge-app"], cache="only", timeout=120)
    assert not check["state_committed"] and not check["builds_executed"]
    assert names(check["packages"]) == {"forge-builder", "forge-app", "forge-lib"}
    assert (home.root / "packages.json").read_bytes() == state

    # Rebuilding an installed root makes its build dependencies required again.
    rebuilt = b.transact(home, "reinstall", ["forge-builder"], cache="never", timeout=600, confirm=accept)
    assert names(read_json(Path(rebuilt["path"]) / "plan.json")["packages"]) == {"forge-builder", "forge-lib"}
    assert names(rebuilt["packages"]) == {"forge-builder"}


def test_real_install_activation_rollback_and_app_protection(tmp_path, capsys):
    base, home = real_profile(tmp_path)
    first = b.transact(home, "install", ["forge-app@=1.0", "forge-lib"], cache="never", timeout=600,
                       confirm=accept)
    assert names(first["packages"]) == {"forge-app", "forge-lib"}
    rows = {row["name"]: row for row in first["packages"]}

    # A new shell loads the profile entry and unloads it again.
    assert main(["--home", str(base.root), "env", "current", "--path"]) == 0
    entry = capsys.readouterr().out.strip()
    assert Path(entry) == home.root / "activate.sh"
    script = """export FORGE_FIXTURE=before
source "$1" || exit
forge-fixture || exit
[ "$FORGE_FIXTURE" = "$2" ] || exit 10
export PATH="/user/added:$PATH"
_jforge_env_restore
[ "$FORGE_FIXTURE" = before ] || exit 11
case "$PATH" in /user/added:*) ;; *) exit 12 ;; esac
case "$PATH" in *forge-app*) exit 13 ;; esac
"""
    for shell in ("bash", "zsh"):
        if not shutil.which(shell):
            continue
        result = subprocess.run([shell, "-c", script, shell, entry, rows["forge-lib"]["prefix"]],
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "fixture-ok\n"

    # A failed transaction leaves the committed record, entry and prefixes.
    state, loaded = (home.root / "packages.json").read_bytes(), Path(entry).read_bytes()
    with pytest.raises(ForgeError):
        b.transact(home, "install", ["no-such-jforge-fixture-package"], cache="never", timeout=120,
                   confirm=accept)
    assert (home.root / "packages.json").read_bytes() == state and Path(entry).read_bytes() == loaded
    assert all(Path(row["prefix"]).is_dir() for row in first["packages"])

    # An enabled app that records forge-lib stops its removal with the dependency path.
    enabled_app(base, home, "consumer", packages=[rows["forge-lib"]])
    with pytest.raises(ForgeError, match="consumer 1.0 → forge-lib 1.0") as caught:
        b.transact(home, "remove", ["forge-lib"], timeout=120, confirm=accept)
    assert caught.value.details["blocked_by"][0]["dependency_path"] == ["consumer 1.0", "forge-lib 1.0"]
    assert (home.root / "packages.json").read_bytes() == state
    assert Path(rows["forge-lib"]["prefix"]).is_dir()

    # A package that no app records can go; the recorded library stays selected.
    removed = b.transact(home, "remove", ["forge-app"], timeout=120, confirm=accept)
    assert names(removed["packages"]) == {"forge-lib"}
    assert "forge-app" in names(removed["removed"])
    assert Path(rows["forge-lib"]["prefix"]).is_dir()


def test_real_incremental_build_tool_reuse(tmp_path):
    """Solver-only; supply engine, builtin repo and prebuilt clingo via env paths."""
    names = ('JFORGE_SPACK_ENGINE', 'JFORGE_SPACK_BUILTIN_REPO', 'JFORGE_SPACK_SOLVER_PATH')
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        pytest.skip('solver fixture paths required: ' + ', '.join(missing))
    probe = Path(__file__).with_name('spack_reuse_probe.py')
    environment = dict(os.environ)
    environment['PYTHONPATH'] = str(Path(__file__).parents[1] / 'src')
    process = subprocess.run([sys.executable, str(probe), *(os.environ[n] for n in names),
                              str(tmp_path / 'solver')], env=environment, capture_output=True, text=True, timeout=240)
    assert process.returncode == 0, process.stdout + process.stderr
    result = json.loads(process.stdout.splitlines()[-1])
    assert result['status'] == 'passed' and result['historical'] != result['native']
