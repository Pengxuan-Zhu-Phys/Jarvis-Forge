"""Undo a Homebrew change whose process was killed. The Cellar is shared by several profiles."""

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import textwrap
import time

import pytest

from jarvis_forge import build_apps, homebrew_backend as brew, unified_profiles
from jarvis_forge.cli import main
from jarvis_forge.package_operations import locked
from jarvis_forge.storage import ForgeError, read_json, write_json
from disk_fixtures import disk  # noqa: F401
from test_homebrew_backend import references, setup_brew  # noqa: F401  The local executable is a fixture.

REBUILD, UPGRADE = ("install", "--rebuild", "gsl", "--yes"), ("upgrade", "gsl", "--yes")


def killed(action):
    """Run an action in a child that dies without any handler."""
    child = os.fork()
    if not child:
        try:
            action(lambda *_, **__: os._exit(9))
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9


def apt(home, *args):
    main(["--home", str(home.root.parent.parent), "--json", "apt", *args])


def stop_at(point, prefix, die):
    """Patch one step of the transaction. The patches exist only in the child."""
    run = brew._brew_transaction
    if point == "backup":
        brew.shutil.copytree = die
    elif point in {"half", "done"}:
        def install(config, verb, names, audited, *, preview=False, **options):
            before = (prefix / "installed.json").read_text()
            output = run(config, verb, names, audited, preview=preview, **options)
            if not preview:
                if point == "half":
                    (prefix / "opt/gsl").resolve().joinpath("INSTALL_RECEIPT.json").unlink()
                    if verb == "upgrade":
                        (prefix / "installed.json").write_text(before)
                die()
            return output
        brew._brew_transaction = install
    elif point == "publish":  # packages.json and the references are new, the entry is not.
        unified_profiles.refresh_activation = die
    elif point == "commit":
        brew._Native.commit = die


def kill_change(home, prefix, point, command=REBUILD):
    def change(die):
        stop_at(point, prefix, die)
        apt(home, *command)
    killed(change)


def profile_files(home):
    return brew._profile_files(home)


def shared(prefix):
    table = read_json(prefix / "var/jarvis-forge/metadata.json")
    kegs = {str(path): path.read_bytes() for path in (prefix / "Cellar/gsl/1.0").rglob("*") if path.is_file()}
    return kegs, os.readlink(prefix / "opt/gsl"), brew._owned_kegs(table).get(str(prefix / "Cellar/gsl/1.0")), table["references"]


def journals(prefix):
    return [read_json(file) for file in sorted((prefix / brew.ROLLBACK).glob("*/metadata.json"))]


def finish(home, prefix):
    """Take both locks, as each command that changes packages does."""
    with locked(home), brew._prefix_lock(read_json(home.root / "homebrew.json")):
        pass
    assert not list((prefix / brew.ROLLBACK).glob("*"))


@pytest.fixture
def gsl(setup_brew):
    """A profile with one package that Forge installed."""
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    (prefix / "Cellar/gsl/1.0/original").write_text("keep")
    return cli, prefix, home


def offer(prefix, version="2.0"):
    (prefix / "available.json").write_text(json.dumps({"gsl": version}))


@pytest.mark.parametrize(("command", "point"), [
    (REBUILD, "backup"),  # An upgrade leaves the old keg in place and copies nothing.
    *((command, point) for command in (REBUILD, UPGRADE) for point in ("half", "done", "publish", "commit")),
], ids=lambda value: value if isinstance(value, str) else value[0])
def test_killed_change_is_undone_by_the_next_command(gsl, capsys, command, point):
    cli, prefix, home = gsl
    if command is UPGRADE:
        offer(prefix)
    earlier = profile_files(home), shared(prefix)
    kill_change(home, prefix, point, command)
    assert journals(prefix)
    capsys.readouterr()
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier
    message = capsys.readouterr().err
    assert ("Undid an interrupted Homebrew change." in message) == (point != "backup")
    assert ("Restored gsl 1.0." in message) == (point != "backup" and command is REBUILD)
    assert Path(brew.environment_path(home)).is_file()
    offer(prefix, "1.0")
    cli("apt", *REBUILD)
    assert not (prefix / "Cellar/gsl/1.0/original").exists()


@pytest.mark.parametrize("point", ["half", "done", "commit"])
def test_new_keg_of_a_killed_upgrade(gsl, capsys, point):
    """An incomplete keg is removed. A complete one stays, but nothing proves that Forge installed it."""
    _, prefix, home = gsl
    offer(prefix)
    kill_change(home, prefix, point, UPGRADE)
    capsys.readouterr()
    finish(home, prefix)
    keg = prefix / "Cellar/gsl/2.0"
    owned = brew._owned_kegs(read_json(prefix / "var/jarvis-forge/metadata.json"))
    assert keg.is_dir() == (point != "half")
    assert (str(keg) in owned) == (point == "commit")  # Registered before the process died.
    assert ("gsl 2.0 stays installed" in capsys.readouterr().err) == (point == "done")


def test_killed_removal_keeps_the_package_selected(gsl):
    _, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    kill_change(home, prefix, "publish", ("remove", "gsl", "--yes"))
    assert references(prefix)[str(home.root)] == []
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier


def test_another_profile_restores_the_cellar_but_not_the_files(gsl):
    """The files of a profile need the lock of that profile."""
    cli, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    other = cli.in_home("other-forge")
    other("profile", "create", "macos")
    other("profile", "use", "macos")
    kill_change(home, prefix, "publish")
    half = profile_files(home)
    assert half != earlier[0]
    other("apt", "install", "eigen")
    record, = journals(prefix)
    assert record["status"] == "profile" and profile_files(home) == half
    assert not (prefix / brew.ROLLBACK / "0001-packages/gsl").exists()
    kegs, link, owner, users = shared(prefix)
    assert (kegs, link, owner) == earlier[1][:3] and users[str(home.root)] == [str(prefix / "Cellar/gsl/1.0")]
    finish(home, prefix)
    assert profile_files(home) == earlier[0]


@pytest.mark.parametrize("point", ["removed", "moved", "owner", "references", "files", "cleanup"])
def test_killed_recovery_can_run_again(gsl, point):
    _, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    kill_change(home, prefix, "publish")

    def recover(die):
        rename, write, restore = os.rename, brew.write_json, brew._restore_files
        if point == "removed":
            brew.os.rename = die
        elif point == "moved":
            brew.os.rename = lambda *names: (rename(*names), die())
        elif point in {"owner", "references"}:
            count = [1 if point == "owner" else 2]

            def table(path, value):
                write(path, value)
                if Path(path).parent.name == "jarvis-forge":
                    count[0] -= 1
                    if not count[0]:
                        die()
            brew.write_json = table
        elif point == "files":
            brew._restore_files = lambda *args: (restore(*args), die())
        else:
            brew._discard = die
        with locked(home):
            pass

    killed(recover)
    assert journals(prefix)
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier


@pytest.mark.parametrize("point", ["files", "moved"])
def test_killed_rollback_is_finished_by_the_next_command(gsl, point):
    """The command had already failed and was putting the package back."""
    _, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)

    def change(die):
        def failed(*_):
            raise OSError("No space left on device")
        unified_profiles.sync_definition = failed
        if point == "files":
            brew._restore_files = die
        else:
            rename = os.rename
            brew.os.rename = lambda *names: (rename(*names), die())
        apt(home, *REBUILD)

    killed(change)
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier


def test_kill_after_the_commit_keeps_the_new_package(gsl):
    _, prefix, home = gsl

    def change(die):
        def partly(backup):
            shutil.rmtree(backup / "gsl")
            die()
        brew._discard = partly
        apt(home, *REBUILD)

    killed(change)
    current = profile_files(home), shared(prefix)
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == current and not (prefix / "Cellar/gsl/1.0/original").exists()


def test_later_use_of_brew_is_kept(gsl, capsys):
    """Homebrew belongs to the user, who may have changed the selection before the next jforge command."""
    _, prefix, home = gsl
    offer(prefix)
    kill_change(home, prefix, "done", UPGRADE)
    newer = prefix / "Cellar/gsl/3.0"
    newer.mkdir()
    (newer / "INSTALL_RECEIPT.json").write_text("{}")
    (prefix / "opt/gsl").unlink()
    (prefix / "opt/gsl").symlink_to(newer)
    capsys.readouterr()
    finish(home, prefix)
    assert (prefix / "opt/gsl").resolve() == newer.resolve() and (newer / "INSTALL_RECEIPT.json").is_file()
    assert "Kept the later selection of gsl." in capsys.readouterr().err


def test_leftovers_of_a_killed_reinstall(gsl, capsys):
    """Homebrew unlinks the old keg, renames it and does not put it back when it is killed."""
    _, prefix, home = gsl
    earlier = shared(prefix)
    linked = prefix / "var/homebrew/linked/gsl"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(prefix / "Cellar/gsl/1.0")

    def change(die):
        def moved(config, verb, *args, preview=False, **options):
            if not preview:
                linked.unlink()
                (prefix / "Cellar/gsl/1.0").rename(prefix / "Cellar/gsl/1.0.reinstall")
                die()
        brew._brew_transaction = moved
        apt(home, *REBUILD)

    killed(change)
    capsys.readouterr()
    finish(home, prefix)
    assert shared(prefix) == earlier and [path.name for path in (prefix / "Cellar/gsl").iterdir()] == ["1.0"]
    assert "run brew link gsl." in capsys.readouterr().err


def test_previews_stop_and_env_repair_restores(gsl):
    cli, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    kill_change(home, prefix, "publish")
    left = profile_files(home), journals(prefix)
    for command in (("install", "eigen"), ("upgrade", "gsl"), ("autoremove",)):
        refused = cli("apt", *command, "--dry-run", status=1)["error"]
        assert "interrupted" in refused["message"] and "jforge env repair" in refused["hint"]
    assert (profile_files(home), journals(prefix)) == left
    cli("env", "repair", "default")
    assert shared(prefix) == earlier[1] and not journals(prefix)
    assert Path(brew.environment_path(home)).is_file()


def test_app_changes_start_after_the_recovery(gsl):
    _, prefix, home = gsl
    earlier = profile_files(home)
    kill_change(home, prefix, "publish")
    with build_apps.locked(home):
        assert profile_files(home) == earlier and not journals(prefix)


def test_failed_recovery_keeps_the_backup_and_is_repeated(gsl, monkeypatch):
    cli, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    kill_change(home, prefix, "half")
    remove = brew._remove

    def busy(path):
        if path == prefix / "Cellar/gsl/1.0":
            raise OSError("Device or resource busy")
        remove(path)
    monkeypatch.setattr(brew, "_remove", busy)
    for _ in range(2):
        error = cli("apt", "install", "eigen", status=1)["error"]
        assert "resource busy" in error["message"] and "0001-packages" in error["hint"]
        assert (prefix / brew.ROLLBACK / "0001-packages/gsl/1.0/original").is_file()
    monkeypatch.setattr(brew, "_remove", remove)
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier


def fill_at(point, disk, monkeypatch, **options):
    """Fill the disk at one step of the next change."""
    if point == "backup":
        copy = shutil.copytree
        monkeypatch.setattr(brew.shutil, "copytree", lambda *args, **kw: (disk.fill(**options), copy(*args, **kw))[1])
    elif point == "install":
        run = brew._brew_transaction

        def install(*args, preview=False, **kw):
            output = run(*args, preview=preview, **kw)
            if not preview:
                disk.fill(**options)
            return output
        monkeypatch.setattr(brew, "_brew_transaction", install)
    elif point == "publish":
        refresh = unified_profiles.refresh_activation
        monkeypatch.setattr(unified_profiles, "refresh_activation", lambda *args: (disk.fill(**options), refresh(*args)))
    else:
        commit = brew._Native.commit
        monkeypatch.setattr(brew._Native, "commit", lambda native: (disk.fill(**options), commit(native)))


@pytest.mark.parametrize(("command", "point"), [
    *((REBUILD, point) for point in ("backup", "install", "publish", "commit")),
    *((UPGRADE, point) for point in ("install", "publish", "commit")),  # The old keg stays, so nothing is copied.
])
def test_full_disk_is_undone_by_the_same_command(gsl, disk, monkeypatch, command, point):
    cli, prefix, home = gsl
    if command == UPGRADE:
        offer(prefix)
    earlier = profile_files(home), shared(prefix)
    with monkeypatch.context() as patch:
        fill_at(point, disk, patch)
        assert "No space left on device" in cli("apt", *command, status=1)["error"]["message"]
    assert (profile_files(home), shared(prefix)) == earlier and not journals(prefix)
    disk.free()
    assert cli("apt", "install", "eigen")["state_committed"]


@pytest.mark.parametrize("point", ["install", "publish", "commit"])
def test_rollback_without_any_space_is_finished_by_the_next_command(gsl, disk, monkeypatch, point):
    cli, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    with monkeypatch.context() as patch:
        fill_at(point, disk, patch, for_good=True)
        assert "No space left on device" in cli("apt", *REBUILD, status=1)["error"]["message"]
    assert all(profile_files(home).values()), "a profile file is empty"
    assert (prefix / brew.ROLLBACK / "0001-packages/gsl/1.0/original").is_file()
    disk.free()
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier


def test_recovery_of_a_killed_change_uses_the_kept_space(gsl, disk):
    _, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    kill_change(home, prefix, "publish")
    disk.fill()
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier


def test_journal_stays_until_the_profile_files_are_back(gsl, disk, monkeypatch):
    """Removing the new keg can free enough space for the old one after the profile files failed."""
    cli, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    with monkeypatch.context() as patch:
        fill_at("publish", disk, patch, for_good=True)
        restore = brew._Native.restore
        patch.setattr(brew._Native, "restore", lambda native, **options: (disk.free(), restore(native, **options))[1])
        error = cli("apt", *REBUILD, status=1)["error"]
    assert "The profile files are not back yet" in error["message"] and "0001-packages" in error["hint"]
    assert shared(prefix)[:3] == earlier[1][:3] and profile_files(home) != earlier[0] and journals(prefix)
    finish(home, prefix)
    assert (profile_files(home), shared(prefix)) == earlier


def test_new_kegs_are_recorded_on_a_full_disk(gsl, disk, monkeypatch):
    """They stay installed after a failure, so Forge must know that it can remove them."""
    cli, prefix, home = gsl
    with monkeypatch.context() as patch:
        fill_at("install", disk, patch)
        assert "No space left on device" in cli("apt", "install", "fftw", status=1)["error"]["message"]
    disk.free()
    assert (prefix / "Cellar/fftw/1.0").is_dir() and not journals(prefix)
    cli("apt", "autoremove", "--yes")
    assert not (prefix / "Cellar/fftw").exists() and (prefix / "Cellar/gsl/1.0/original").is_file()


def test_a_change_starts_only_with_space_for_its_rollback(gsl, monkeypatch):
    cli, prefix, home = gsl
    earlier, calls = (profile_files(home), shared(prefix)), prefix / "calls.jsonl"
    calls.unlink()

    def full(size):
        raise OSError(28, "No space left on device")
    with monkeypatch.context() as patch:
        patch.setattr("jarvis_forge.package_lifecycle.os.urandom", full)
        error = cli("apt", *REBUILD, status=1)["error"]
    assert "Cannot keep disk space for a rollback" in error["message"] and "No package changed" in error["hint"]
    assert (profile_files(home), shared(prefix)) == earlier and not journals(prefix)
    commands = [json.loads(line)["args"] for line in calls.read_text().splitlines()]
    assert not [args for args in commands if args[0] == "reinstall" and "--dry-run" not in args]


def test_recovery_that_cannot_close_its_journal_stops_the_command(gsl, monkeypatch):
    """A later recovery would otherwise undo the changes of this command."""
    cli, prefix, home = gsl
    earlier = profile_files(home), shared(prefix)
    kill_change(home, prefix, "half")
    write = brew.write_json

    def full(path, value):
        if value.get("status") == "restored":
            raise OSError(28, "No space left on device")
        write(path, value)
    with monkeypatch.context() as patch:
        patch.setattr(brew, "write_json", full)
        error = cli("apt", *REBUILD, status=1)["error"]
    assert "No space left" in error["message"] and error["hint"] == "Free some space, then repeat the command."
    assert journals(prefix) and (profile_files(home), shared(prefix)) == earlier
    cli("apt", *REBUILD)
    assert not (prefix / "Cellar/gsl/1.0/original").exists() and not journals(prefix)


@pytest.mark.parametrize("field", ["kegs", "planned", "links"])
def test_unusable_journal_never_deletes_files(gsl, field):
    cli, prefix, home = gsl
    outside = prefix / "keep"
    outside.mkdir()
    folder = prefix / brew.ROLLBACK / "0004-packages"
    (folder / "gsl/1.0").mkdir(parents=True)
    record = {"schema_version": 1, "kind": "homebrew-rollback", "status": "installing", "profile": str(home.root),
              "kegs": {}, "owners": {}, "links": {}, "linked": [], "planned": {}, "references": None}
    record[field] = {str(outside): {"kegs": str(folder / "gsl/1.0"), "planned": False, "links": "gone"}[field]}
    write_json(folder / "metadata.json", record)
    error = cli("apt", "install", "eigen", status=1)["error"]
    assert "outside this Homebrew installation" in error["message"]
    assert outside.is_dir() and (folder / "gsl/1.0").is_dir()


def test_backup_without_a_journal_is_left_alone(gsl):
    cli, prefix, home = gsl
    old = prefix / brew.ROLLBACK / "gsl-1.0-abcd/keg"
    old.mkdir(parents=True)
    cli("apt", *REBUILD)
    assert old.is_dir()


@pytest.mark.parametrize("released", [True, False])
def test_removed_profile_takes_its_files_out_of_the_journal(gsl, monkeypatch, released):
    """The kegs are still restored, but a new profile at the same path must not get the old files."""
    cli, prefix, home = gsl
    earlier = shared(prefix)[:3]
    kill_change(home, prefix, "publish")
    def busy(*_):
        raise ForgeError("Another Forge operation is using Homebrew.")

    with monkeypatch.context() as patch:
        if not released:  # The removal could not reach the shared installation.
            patch.setattr(brew, "release", busy)
        cli("profile", "remove", "macos", "--yes")
    assert not home.root.exists() and (journals(prefix)[0]["profile"] is None) == released
    cli("profile", "create", "macos")
    assert journals(prefix)[0]["profile"] is None and str(home.root) not in references(prefix)
    cli("profile", "use", "macos")
    cli("apt", "install", "eigen")
    assert shared(prefix)[:3] == earlier and not journals(prefix)
    assert brew.current(home)["roots"] == ["eigen"]
    assert references(prefix)[str(home.root)] == [str(prefix / "Cellar/eigen/1.0")]


def test_homebrew_that_outlives_forge_keeps_the_prefix_lock(tmp_path):
    """Recovery must not touch a keg that the orphaned Homebrew still writes."""
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    config = {"prefix": str(prefix), "cellar": str(prefix / "Cellar"), "brew": "sh"}
    script = textwrap.dedent("""
        import json, sys
        from jarvis_forge import homebrew_backend as brew
        with brew._prefix_lock(json.loads(sys.argv[2])):
            brew._invoke("sh", ["-c", 'echo $$ > "$1/engine"; while [ ! -e "$1/stop" ]; do sleep 0.05; done', "sh", sys.argv[1]])
    """)
    forge = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), json.dumps(config)], stderr=subprocess.DEVNULL,
                             env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
    try:
        deadline = time.monotonic() + 30
        while not (tmp_path / "engine").exists():
            assert time.monotonic() < deadline and forge.poll() is None
            time.sleep(0.02)
        forge.send_signal(signal.SIGKILL)
        forge.wait()
        with pytest.raises(ForgeError, match="Another Forge operation") as busy:
            with brew._prefix_lock(config):
                pass
        assert "still stopping" in busy.value.hint
    finally:
        (tmp_path / "stop").touch()
    while True:
        try:
            with brew._prefix_lock(config):
                break
        except ForgeError:
            assert time.monotonic() < deadline
            time.sleep(0.02)
