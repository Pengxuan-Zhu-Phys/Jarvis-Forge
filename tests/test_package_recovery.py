"""Undo a package change whose process was killed, before anything else uses the profile."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from jarvis_forge import build_apps, package_lifecycle as lifecycle, package_operations, spack_backend as backend, unified_profiles
from jarvis_forge.cli import main
from jarvis_forge.package_operations import locked
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json
from disk_fixtures import disk  # noqa: F401
from profile_fixtures import project_profile
from test_profile_transactions import native  # noqa: F401  The deterministic engine is a fixture.

OLD, NEW, OTHER = ["lib@1.0"], ["lib@1.0 +shared"], ["other@1.0"]


@pytest.fixture
def killed(native, tmp_path):
    """Run an action in a child that dies without any handler, and keep its native database."""
    db, file = native[1], tmp_path / "native-database.json"

    def die(*_, **__):
        file.write_text(json.dumps(db))
        os._exit(9)

    def run(action):
        child = os.fork()
        if not child:
            try:
                action(die)
            finally:
                os._exit(1)
        assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
        db.clear()
        db.update(json.loads(file.read_text()))

    return run


def before(function, label, die):
    """Stop in front of the engine call with this label."""
    def run(scope, args, op, name, **options):
        if name == label:
            die()
        return function(scope, args, op, name, **options)
    return run


def stop_at(point, home, die):
    """Patch one step of the transaction. The patches exist only in the child."""
    run, rename = backend.run, Path.rename
    if point == "detach":
        backend.run = before(run, "database-detach", die)
    elif point == "first move":  # The native record is gone, the directory is still there.
        Path.rename = lambda path, target: die() if path.parent == home.root / "pkg" else rename(path, target)
    elif point == "moved":
        def moved(path, target):
            rename(path, target)
            if path.parent == home.root / "pkg":
                die()
        Path.rename = moved
    elif point == "install":
        def install(scope, args, op, label, **options):
            if args[0] == "install":
                for row in read_json(options["envdir"] / "spack.lock")["packages"]:
                    Path(row["prefix"]).mkdir()
                    (Path(row["prefix"]) / "half").write_text("half")
                die()
            return run(scope, args, op, label, **options)
        backend.run = install
    elif point == "publish":  # New files and packages.json are written, the entry is not.
        unified_profiles.refresh_activation = die
    elif point == "commit":
        lifecycle.Transaction.commit = die


def state(home, db):
    files = {name: (home.root / name).read_bytes() for name in ("packages.json", "spack/spack.yaml", "spack/spack.lock")}
    runtime = {str(path): path.read_bytes() for path in (home.root / "spack/runtime").rglob("*") if path.is_file()}
    packages = {str(path): path.read_bytes() for path in (home.root / "pkg").glob("[a-z]*/**/*")
                if path.is_file() and "rollback" not in path.parts}
    return files, runtime, packages, dict(db)


def backups(home):
    return list((home.root / "pkg/rollback").glob("[0-9]*"))


@pytest.mark.parametrize("point", ["detach", "first move", "moved", "install", "publish", "commit"])
def test_killed_replacement_is_undone_by_the_next_command(native, killed, capsys, point):
    home, db, _, _, install = native
    install(OLD)
    earlier = state(home, db)

    def change(die):
        stop_at(point, home, die)
        install([*NEW, "extra@1.0"], confirm=lambda plan: None)

    killed(change)
    assert backups(home)
    with locked(home):
        assert state(home, db) == earlier
    assert not backups(home) and not (home.root / "pkg/extra-1.0").exists()
    assert "Undid an interrupted package change." in capsys.readouterr().err
    assert [read_json(file)["status"] for file in sorted((home.root / "history").glob("*/result.json"))] == ["passed", "interrupted"]
    install(OTHER)
    assert {row["name"] for row in db.values()} == {"lib", "other"}
    install(NEW, confirm=lambda plan: None)
    assert (home.root / "pkg/lib-1.0/payload").read_text() == "lib-1.0-shared"


@pytest.mark.parametrize("point", ["packages", "database", "cleanup"])
def test_killed_recovery_can_run_again(native, killed, point):
    home, db, _, _, install = native
    install(OLD)
    earlier = state(home, db)

    def change(die):
        stop_at("publish", home, die)
        install(NEW, confirm=lambda plan: None)

    def recover(die):
        if point == "packages":
            rename = Path.rename

            def back(path, target):
                rename(path, target)
                die()
            Path.rename = back
        elif point == "database":
            backend.run = before(backend.run, "database-restore", die)
        else:
            lifecycle._discard = die
        with locked(home):
            pass

    killed(change)
    killed(recover)
    with locked(home):
        assert state(home, db) == earlier
    assert not backups(home)


@pytest.mark.parametrize("point", ["files", "database"])
@pytest.mark.parametrize("stage", ["install", "publish"])
def test_killed_rollback_is_finished_by_the_next_command(native, killed, stage, point):
    """The command had already failed and was putting the packages back."""
    home, db, _, fail, install = native
    install(OLD)
    earlier = state(home, db)

    def change(die):
        def failed(*_, **__):
            raise ForgeError("cannot publish")

        if stage == "install":
            fail["install"] = True
        else:
            unified_profiles.refresh_activation = failed
        undo = lifecycle._undo

        def rollback(scope, backup, record, original, bridge):
            if point == "files":
                write = Path.write_bytes

                def last(path, data):
                    write(path, data)
                    die()
                Path.write_bytes, bridge = last, die
            undo(scope, backup, record, original, die if point == "database" else bridge)
        lifecycle._undo = rollback
        install(NEW, confirm=lambda plan: None)

    killed(change)
    assert backups(home)
    with locked(home):
        assert state(home, db) == earlier
    assert not backups(home)


def test_kill_after_the_commit_keeps_the_new_package(native, killed):
    home, db, _, _, install = native
    install(OLD)

    def change(die):
        def partly(backup):
            lifecycle._remove(backup / "lib-1.0")
            die()
        lifecycle._discard = partly
        install(NEW, confirm=lambda plan: None)

    killed(change)
    current = state(home, db)
    with locked(home):
        assert state(home, db) == current
    assert (home.root / "pkg/lib-1.0/payload").read_text() == "lib-1.0-shared" and not backups(home)


def test_killed_autoremove_puts_the_packages_back(native, killed):
    home, db, _, _, install = native
    install(OLD)
    install(["lib@2.0"])
    earlier = state(home, db)

    def change(die):
        stop_at("moved", home, die)
        backend.autoremove(home, confirm=lambda plan: None)

    killed(change)
    assert not (home.root / "pkg/lib-1.0").exists()
    with pytest.raises(ForgeError, match="interrupted") as refused:
        backend.autoremove(home, dry_run=True)
    assert "jforge env repair" in refused.value.hint
    with locked(home):
        assert state(home, db) == earlier
    backend.autoremove(home, confirm=lambda plan: None)
    assert not (home.root / "pkg/lib-1.0").exists() and (home.root / "pkg/lib-2.0").is_dir()


def test_preview_changes_nothing_and_names_the_repair(native, killed):
    home, db, _, _, install = native
    install(OLD)

    def change(die):
        stop_at("install", home, die)
        install(NEW, confirm=lambda plan: None)

    killed(change)
    left = state(home, db)
    with pytest.raises(ForgeError, match="interrupted") as refused:
        install(OTHER, dry_run=True)
    assert "jforge env repair" in refused.value.hint and state(home, db) == left and backups(home)


def test_failed_recovery_keeps_the_journal_and_names_the_evidence(native, killed):
    home, db, _, _, install = native
    install(OLD)
    earlier = state(home, db)

    def change(die):
        stop_at("install", home, die)
        install(NEW, confirm=lambda plan: None)

    killed(change)
    backup, = backups(home)
    checkpoint = Path(read_json(backup / "metadata.json")["database_checkpoint"])
    kept = checkpoint.rename(checkpoint.with_name("kept.json"))
    for _ in range(2):
        with pytest.raises(ForgeError, match="database restore failed") as failed:
            install(OTHER)
        assert str(checkpoint) in failed.value.hint and str(backup) in failed.value.hint
        assert (home.root / "pkg/lib-1.0/payload").read_text() == "lib-1.0-plain"
    kept.rename(checkpoint)
    with locked(home):
        assert state(home, db) == earlier


@pytest.mark.parametrize("change", ["outside", "older format"])
def test_unusable_journals_never_delete_files(native, change):
    home, _, _, _, install = native
    install(OLD)
    outside = home.root / "keep"
    outside.mkdir()
    backup = home.root / "pkg/rollback/0009-packages"
    (backup / "lib-1.0").mkdir(parents=True)
    record = {"schema_version": 2, "kind": "rollback", "operation": "x", "status": "installing",
              "database_checkpoint": "x", "prefixes": {}, "new_prefixes": [str(outside)]}
    if change == "older format":
        record.update(schema_version=1, prefixes={str(home.root / "pkg/lib-1.0"): str(backup / "lib-1.0")})
    write_json(backup / "metadata.json", record)
    if change == "outside":
        with pytest.raises(ForgeError, match="outside this profile"):
            install(OTHER)
    else:
        install(OTHER)
        assert (home.root / "pkg/lib-1.0/payload").is_file()
    assert outside.is_dir() and (backup / "lib-1.0").is_dir()


def fill_at(point, disk, monkeypatch, **options):
    """Fill the disk at one step of the next change."""
    run = backend.run
    if point == "install":
        def install(scope, args, op, label, **kwargs):
            output = run(scope, args, op, label, **kwargs)
            if args[0] == "install":
                disk.fill(**options)
                raise ForgeError("Package command failed: No space left on device", code=1)
            return output
        monkeypatch.setattr(backend, "run", install)
    elif point == "publish":
        refresh = unified_profiles.refresh_activation
        monkeypatch.setattr(unified_profiles, "refresh_activation", lambda *args: (disk.fill(**options), refresh(*args)))
    else:
        commit = lifecycle.Transaction.commit
        monkeypatch.setattr(lifecycle.Transaction, "commit", lambda change: (disk.fill(**options), commit(change)))


def statuses(home):
    return [read_json(file)["status"] for file in sorted((home.root / "history").glob("*/result.json"))]


@pytest.mark.parametrize("point", ["install", "publish", "commit"])
def test_full_disk_is_undone_by_the_same_command(native, disk, monkeypatch, point):
    home, db, _, _, install = native
    install(OLD)
    earlier = state(home, db)
    with monkeypatch.context() as patch:
        fill_at(point, disk, patch)
        with pytest.raises((ForgeError, OSError), match="No space left on device"):
            install([*NEW, "extra@1.0"], confirm=lambda plan: None)
    assert state(home, db) == earlier and not backups(home) and not (home.root / "pkg/extra-1.0").exists()
    assert statuses(home) == ["passed", "failed"]
    disk.free()
    install(NEW, confirm=lambda plan: None)
    assert (home.root / "pkg/lib-1.0/payload").read_text() == "lib-1.0-shared"


@pytest.mark.parametrize("point", ["install", "publish", "commit"])
def test_rollback_without_any_space_is_finished_by_the_next_command(native, disk, monkeypatch, capsys, point):
    home, db, _, _, install = native
    install(OLD)
    earlier = state(home, db)
    with monkeypatch.context() as patch:
        fill_at(point, disk, patch, for_good=True)
        with pytest.raises(ForgeError, match="No space left on device[^\n]*\nThe earlier packages are not back yet") as failed:
            install(NEW, confirm=lambda plan: None)
    backup, = backups(home)
    assert str(backup) in failed.value.hint and "free some space" in failed.value.hint
    assert all(state(home, db)[0].values()), "a profile file is empty"
    with pytest.raises(OSError):  # The disk is still full, and the only copy stays.
        with locked(home):
            pass
    assert (backup / "lib-1.0/payload").read_text() == "lib-1.0-plain"
    disk.free()
    with locked(home):
        assert state(home, db) == earlier and not backups(home)
    assert "Undid an interrupted package change." in capsys.readouterr().err


def test_recovery_of_a_killed_change_uses_the_kept_space(native, killed, disk):
    home, db, _, _, install = native
    install(OLD)
    earlier = state(home, db)

    def change(die):
        stop_at("publish", home, die)
        install(NEW, confirm=lambda plan: None)
    killed(change)
    disk.fill()
    with locked(home):
        assert state(home, db) == earlier and not backups(home)


def test_a_change_starts_only_with_space_for_its_rollback(native, monkeypatch):
    home, db, calls, _, install = native
    install(OLD)
    earlier = state(home, db)
    calls.clear()

    def full(size):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle.os, "urandom", full)
        with pytest.raises(ForgeError, match="Cannot keep disk space for a rollback") as refused:
            install(NEW, confirm=lambda plan: None)
    assert "No package changed" in refused.value.hint
    assert state(home, db) == earlier and not backups(home)
    assert not {"database-detach", "install"} & set(calls)


def test_recovery_that_cannot_close_its_journal_stops_the_command(native, killed, monkeypatch):
    """A later recovery would otherwise undo the changes of this command."""
    home, db, _, _, install = native
    install(OLD)
    earlier = state(home, db)

    def change(die):
        stop_at("install", home, die)
        install(NEW, confirm=lambda plan: None)
    killed(change)
    write = lifecycle.write_json

    def full(path, value):
        if value.get("status") == "restored":
            raise OSError(28, "No space left on device")
        write(path, value)
    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "write_json", full)
        with pytest.raises(OSError, match="No space left"):
            install(NEW, confirm=lambda plan: None)
    assert backups(home) and state(home, db) == earlier
    install(NEW, confirm=lambda plan: None)
    assert (home.root / "pkg/lib-1.0/payload").read_text() == "lib-1.0-shared" and not backups(home)


def test_failed_autoremove_is_not_recorded_as_done(native, disk, monkeypatch):
    home, db, _, _, install = native
    install(OLD)
    install(["lib@2.0"])
    earlier = state(home, db)
    with monkeypatch.context() as patch:
        fill_at("commit", disk, patch)
        with pytest.raises(OSError, match="No space left"):
            backend.autoremove(home, confirm=lambda plan: None)
    assert state(home, db) == earlier and statuses(home)[-1] == "failed"
    disk.free()
    backend.autoremove(home, confirm=lambda plan: None)
    assert not (home.root / "pkg/lib-1.0").exists() and statuses(home)[-1] == "passed"


@pytest.mark.parametrize("fault", ["log", "record"])
def test_full_disk_does_not_hide_why_a_command_stopped(tmp_path, monkeypatch, fault):
    script = tmp_path / "environment.sh"
    script.write_text("")
    write = package_operations.write_json

    def record(path, value):
        if value["status"] != "running":
            raise OSError(28, "No space left on device")
        write(path, value)

    def output(process, *_, **__):
        raise OSError(28, "No space left on device")
        yield
    if fault == "log":
        monkeypatch.setattr(package_operations, "stream_output", output)
        expected = "Stopped the package command, because its output could not be saved: .*No space left"
    else:
        monkeypatch.setattr(package_operations, "write_json", record)
        expected = "Package command failed with exit 3"
    with pytest.raises(ForgeError, match=expected):
        package_operations.run_command(["sh", "-c", "exit 3"], tmp_path, script, tmp_path, "install", 30)
    # A command that Forge stopped must not count as a cache miss, which would start a source build.
    assert not backend._completed_install_failure(tmp_path, "install")


@pytest.fixture
def profile(tmp_path, monkeypatch):
    """A registered profile with a change that stopped while it was publishing."""
    base = ForgeHome(tmp_path / "forge")
    scope = project_profile(base)
    prefix = scope.root / "pkg/lib-1.0"
    prefix.mkdir(parents=True)
    (prefix / "payload").write_text("old")
    row = {"name": "lib", "version": "1.0", "hash": "old", "prefix": str(prefix), "external": False, "node": {}}
    checkpoint = tmp_path / "database.json"
    checkpoint.write_text("{}")
    calls = []
    monkeypatch.setattr(backend, "run", lambda home, args, op, label, **_: calls.append(label) or "{}")
    transaction = lifecycle.Transaction(scope, tmp_path / "operation", [row], lambda options: None, checkpoint)
    transaction.prepare({"packages": [{**row, "hash": "new"}]})
    transaction.publish()
    prefix.mkdir()
    write_json(scope.root / "packages.json", {"half": "published"})
    return base, scope, prefix, calls


def test_app_changes_start_after_the_package_recovery(profile):
    """A later recovery would put back the old profile record and lose the app of this change."""
    base, scope, prefix, calls = profile
    with build_apps.locked(scope):
        assert (prefix / "payload").read_text() == "old" and "spack" in read_json(scope.root / "packages.json")
        data = read_json(scope.root / "metadata.json")
        write_json(scope.root / "metadata.json", {**data, "apps": ["registered now"]})
    with build_apps.locked(scope), locked(scope):
        assert read_json(scope.root / "metadata.json")["apps"] == ["registered now"]
    assert calls == ["database-restore"]


def test_env_repair_restores_the_packages(profile, capsys):
    base, scope, prefix, calls = profile
    main(["--home", str(base.root), "env", "repair", "--dry-run", "--json"])
    assert not calls and not (prefix / "payload").exists()
    main(["--home", str(base.root), "env", "repair", "--json"])
    assert calls == ["database-restore"] and (prefix / "payload").read_text() == "old"
    assert "Restored lib-1.0." in capsys.readouterr().err


def test_profile_removal_does_not_need_the_recovery(profile):
    base, scope, _, calls = profile
    unified_profiles.remove(base, scope.root.name)
    assert not scope.root.exists() and not calls


def test_engine_that_outlives_forge_keeps_the_package_lock(tmp_path):
    """Recovery must not delete a prefix that the orphaned engine still writes."""
    home, stop = ForgeHome(tmp_path / "profile"), tmp_path / "stop"
    home.initialize()
    (tmp_path / "logs").mkdir()
    (tmp_path / "empty.sh").write_text("")
    script = textwrap.dedent("""
        import sys
        from pathlib import Path
        from jarvis_forge.package_operations import locked, run_command
        from jarvis_forge.storage import ForgeHome
        root = Path(sys.argv[1])
        with locked(ForgeHome(root / "profile")):
            run_command(["sh", "-c", 'echo $$ > "$1/engine"; while [ ! -e "$1/stop" ]; do sleep 0.05; done', "sh", str(root)],
                        root, root / "empty.sh", root / "logs", "engine", 60)
    """)
    forge = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)], stderr=subprocess.DEVNULL,
                             env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "engine").exists():
            assert time.monotonic() < deadline and forge.poll() is None
            time.sleep(0.02)
        forge.send_signal(signal.SIGKILL)
        forge.wait()
        with pytest.raises(ForgeError, match="Another package operation") as busy:
            with locked(home):
                pass
        assert "still stopping" in busy.value.hint
    finally:
        stop.touch()
    while True:
        try:
            with locked(home):
                break
        except ForgeError:
            assert time.monotonic() < deadline
            time.sleep(0.02)
