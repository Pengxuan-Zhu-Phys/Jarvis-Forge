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


def real_profile(tmp_path, *, prepare_tools=False):
    """A selected ubuntu24 profile whose package backend is real Spack."""
    base = ForgeHome(tmp_path / "forge")
    scope = project_profile(base, "ubuntu24", select=False, real_compiler=True)
    # Drop the stand-in engine and package state; bootstrap installs the pinned ones.
    shutil.rmtree(base.root / "spack")
    shutil.rmtree(scope.root / "spack")
    (scope.root / "packages.json").unlink()
    if prepare_tools:
        tools = ForgeHome(scope.root / "tools")
        b.bootstrap(tools, extensions=False)
        shared = scope.root / "bootstrap"
        before = {file: (file.stat().st_ino, file.stat().st_mtime_ns) for file in shared.rglob("*")
                  if file.is_file() and (file.name == "patch" or file.name == "spec.json")}
    b.bootstrap(scope, extensions=False)
    if prepare_tools:
        assert all((file.stat().st_ino, file.stat().st_mtime_ns) == stamp for file, stamp in before.items())
        assert (shared / f"spack-{b.ENGINE_VERSION}/store").is_dir()
        for home in (tools, scope):
            assert not (b.root(home) / "bootstrap/store").exists()
        assert b.store_root(tools) != b.store_root(scope)
        assert b._process_environment(tools)["SPACK_GNUPGHOME"] != b._process_environment(scope)["SPACK_GNUPGHOME"]
    config = b.root(scope) / "config/repos.yaml"
    repos = yaml.safe_load(config.read_text())["repos"]
    config.write_text(yaml.safe_dump({"repos": {"forge_test": str(REPO.resolve()), **repos}}))
    profiles.refresh_activation(scope)
    profiles.set_default(base, "ubuntu24")
    return base, scope


def names(rows):
    return {row["name"] for row in rows}


def test_real_plan_keeps_build_tools_out_of_the_runtime(tmp_path):
    base, home = real_profile(tmp_path, prepare_tools=True)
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


@pytest.mark.parametrize("order", [("forge-app", "forge-app@=1.0"), ("forge-app@=1.0", "forge-app")])
def test_real_batch_replays_the_joint_root_from_step_one(tmp_path, order):
    from jarvis_forge import dependency_planning
    _, profile = real_profile(tmp_path)
    requirements = [(order[0], "first"), (order[1], "second"), ("forge-builder", "second")]
    batch = dependency_planning.solve(profile, requirements, scoped=True)
    batch.check_order(profile, [[order[0]], [order[1], "forge-builder"]], scoped=True)
    chosen = next(r["hash"] for r in batch.lock["roots"] if r["spec"] == "forge-app")
    assert batch.lock["concrete_specs"][chosen]["version"] == "1.0"
    with batch.executing():
        first = b.transact(profile, "install", [order[0]], scoped=True, select=True, confirm=accept)
        assert first["selection"]["requests"][0]["hash"] == chosen
        assert batch.can_resume(profile, [order[0]], first["selection"], scoped=True)
        # The same graph still needs a transaction to acquire direct ownership.
        assert not batch.can_resume(profile, [order[0]], first["selection"], scoped=False)
        assert names(first["packages"]) == {"forge-app", "forge-lib"}
        assert not list((profile.root / "pkg").glob("forge-builder-*"))
        second = b.transact(profile, "install", [order[1], "forge-builder"],
                            scoped=True, select=True, confirm=accept)
        assert second["selection"]["requests"][0]["hash"] == chosen
        assert names(second["packages"]) == {"forge-app", "forge-builder", "forge-lib"}
        assert batch.can_resume(profile, [order[0]], first["selection"], scoped=True)
        wrong = {**first["selection"]["requests"][0], "hash": "another-build"}
        assert not batch.can_resume(profile, [order[0]], {"requests": [wrong]}, scoped=True)
    assert not dependency_planning.current()


def test_real_reselection_preserves_old_build_and_unrelated_roots(tmp_path):
    from jarvis_forge import dependency_planning
    _, profile = real_profile(tmp_path)
    initial = b.transact(profile, "install", ["forge-app", "forge-builder"], scoped=True,
                         select=True, confirm=accept)
    old = {row["name"]: row for row in initial["packages"]}
    want = "1.0" if old["forge-app"]["version"] != "1.0" else "2.0"
    spec = "forge-app@=" + want
    before = (profile.root / "spack/spack.lock").read_bytes()
    with pytest.raises(ForgeError) as error:
        dependency_planning.solve(profile, [(spec, "client")], scoped=True)
    difference, = error.value.details["locked_differences"]
    assert difference["request"] == spec and difference["differences"]
    assert error.value.details["comparison"]["status"] == "planned"
    batch = dependency_planning.solve(profile, [(spec, "client")], scoped=True, reselect=["forge-app"])
    batch.check_order(profile, [[spec]], scoped=True)
    assert (profile.root / "spack/spack.lock").read_bytes() == before
    with batch.executing():
        result = b.transact(profile, "install", [spec], scoped=True, select=True, confirm=accept)
    now = {row["name"]: row for row in result["packages"]}
    assert now["forge-app"]["version"] == want
    assert now["forge-builder"]["hash"] == old["forge-builder"]["hash"]
    for app in (old["forge-app"], now["forge-app"]):
        assert subprocess.check_output([Path(app["prefix"]) / "bin/forge-fixture"]) == b"fixture-ok\n"

    # A failed producer may leave an environment-only root without a receipt.
    request = spec + "+extra"
    batch = dependency_planning.solve(profile, [(request, "client")], scoped=True, reselect=["forge-app"])
    assert [node["name"] for node in batch.result["changes"]["rebuild"]] == ["forge-app"]
    with batch.executing():
        result = b.transact(profile, "install", [request], scoped=True, select=True, confirm=accept)
    updated = next(row for row in result["packages"] if row["name"] == "forge-app")
    assert updated["hash"] != now["forge-app"]["hash"] and updated["prefix"] == now["forge-app"]["prefix"]
    assert subprocess.check_output([Path(updated["prefix"]) / "bin/forge-fixture"]) == b"fixture-ok\n"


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
