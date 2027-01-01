"""Native package replacement and rollback in the original absolute prefixes."""

from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
import sys

from .paths import semantic_name, sequence
from .storage import ForgeError, digest, read_json, write_json


def reverse_dependents(packages, names):
    selected = set(names)
    changed = True
    while changed:
        changed = False
        for row in packages:
            dependencies = row.get("node", {}).get("dependencies", [])
            if row["name"] not in selected and any(
                dep["name"] in selected for dep in dependencies
            ):
                selected.add(row["name"])
                changed = True
    return selected


def protect_apps(home, changes):
    """Stop before a package that an enabled app or an environment loads is rebuilt or removed.

    `changes` holds the packages on disk now, not their planned replacements. Both
    the preview and the transaction call this with the complete set they would touch.
    """
    from . import app_dependencies

    affected = [
        (action, row)
        for action in ("rebuild", "remove")
        for row in changes.get(action, [])
        if not row.get("external")
    ]
    if not affected:
        return
    usage = app_dependencies.usage(home)
    blocked = [
        record
        for action, row in affected
        for record in app_dependencies.blocking(
            usage.of(row), action=action, package=_identity(row)
        )
    ]
    if blocked:
        raise app_dependencies.blocked(
            home, blocked, "Enabled apps load packages that this command would change."
        )
    if usage.unknown_packages:
        raise app_dependencies.unverified(home, usage.unknown_packages, "packages")


def _identity(row):
    return {key: row.get(key) for key in ("name", "version", "hash", "prefix")}


def split_unused(home, packages):
    """Keep what enabled apps and environments still load; everything else may go."""
    from . import app_dependencies

    usage = app_dependencies.usage(home)
    kept, free = [], []
    for row in packages:
        users = usage.of(row)
        kept += app_dependencies.blocking(users, package=_identity(row))
        if not users:
            free.append(row)
    return free, kept


def history(home, action, candidate, result):
    folder = home.root / "history" / sequence(home.root / "history", action)
    folder.mkdir()
    for name in ("spack.yaml", "spack.lock"):
        if (candidate / name).is_file():
            shutil.copy2(candidate / name, folder / name)
    result.update(history=folder.name.split("-")[0], history_path=str(folder))
    write_json(
        folder / "result.json",
        {
            **result,
            "manifest_sha256": digest(folder / "spack.yaml"),
            "lock_sha256": digest(folder / "spack.lock")
            if (folder / "spack.lock").is_file()
            else None,
        },
    )
    return folder


def historical(home, number):
    if not str(number).isdigit():
        raise ForgeError("History selection must be a numeric sequence.")
    choices = list((home.root / "history").glob(f"{int(number):04d}-*"))
    if len(choices) != 1:
        raise ForgeError(f"No unique profile history matches {number}.")
    folder = choices[0]
    record = read_json(folder / "result.json")
    for name, key in [("spack.yaml", "manifest_sha256"), ("spack.lock", "lock_sha256")]:
        if not (folder / name).is_file() or digest(folder / name) != record.get(key):
            raise ForgeError(f"History is incomplete or changed: {folder / name}")
    return folder, record


def _validate(home, row):
    if row["external"]:
        return
    from .package_operations import _inside

    prefix = _inside(home, Path(row["prefix"]))
    if prefix.parent != home.root / "pkg" or prefix.name != semantic_name(
        row["name"], row["version"]
    ):
        raise ForgeError(f"Unexpected package prefix: {prefix}")


def _by_prefix(home, inventory):
    for row in inventory:
        _validate(home, row)
    return {row["prefix"]: row for row in inventory if not row["external"]}


def replaced(home, inventory, plan, overwrite=(), *, partial=lambda prefix: False):
    """List the installed packages whose directories a plan would write again."""
    result = []
    for row in plan["packages"]:
        _validate(home, row)
        if row["external"]:
            continue
        prefix = Path(row["prefix"])
        previous = inventory.get(str(prefix))
        if previous and (previous["hash"] != row["hash"] or row["name"] in overwrite):
            result.append(previous)
        elif prefix.exists() and previous is None and not partial(prefix):
            raise ForgeError(
                f"Unregistered package directory occupies {prefix}; its files are preserved."
            )
    return result


def planned(home, inventory, plan, overwrite=()):
    """The same answer for a preview, which opens no transaction."""
    return replaced(home, _by_prefix(home, plan.get("inventory", inventory)), plan, overwrite)


class Transaction:
    def __init__(self, home, op, inventory, bridge, checkpoint):
        self.home, self.op, self.inventory, self.bridge = home, op, inventory, bridge
        self.checkpoint = checkpoint
        self.current_inventory = _by_prefix(home, inventory)
        from . import app_dependencies

        usage = app_dependencies.usage(home)
        self.guarded = [(row, users) for row in inventory if (users := usage.of(row))]
        self.moved = {}
        self.detached = set()
        self.started = False
        self.original = {}
        for folder in (home.root / "spack/runtime", home.root / "spack/.jforge-config"):
            if folder.is_dir():
                for file in folder.rglob("*"):
                    if file.is_file():
                        self.original[file] = file.read_bytes()
        from .env_instances import DEFAULT_FILES

        for name in (
            *DEFAULT_FILES,
            "spack/spack.yaml",
            "spack/spack.lock",
            "spack/build-tool-reuse.json",
            "packages.json",
            "activate.sh",
            "profile.yaml",
            "metadata.json",
        ):
            file = home.root / name
            self.original[file] = file.read_bytes() if file.is_file() else None
        for row in inventory:
            if not row["external"]:
                file = Path(row["prefix"]) / "metadata.json"
                self.original[file] = file.read_bytes() if file.is_file() else None
        self.before_prefixes = {
            row["prefix"] for row in inventory if not row["external"]
        }
        self.new_prefixes = set()
        self.backup = (
            home.root
            / "pkg/rollback"
            / sequence(home.root / "pkg/rollback", "packages")
        )
        self.backup.mkdir()
        try:
            self._note("prepared")
            # The rollback writes the native database and these files again.
            reserve_space(self.backup, Path(checkpoint).stat().st_size + sum(len(data or b"") for data in self.original.values()))
        except BaseException:
            shutil.rmtree(self.backup, ignore_errors=True)
            raise

    def _note(self, status, pending=()):
        """Write the journal before the step it names, so a stopped process can be undone."""
        record = {
            "schema_version": SCHEMA,
            "kind": "rollback",
            "operation": str(self.op),
            "status": status,
            "database_checkpoint": str(self.checkpoint),
            "prefixes": {**self.moved, **dict(pending)},
            "new_prefixes": sorted(self.new_prefixes),
        }
        write_json(self.backup / "metadata.json", record)
        self.record = record  # A step that could not be written has not started.

    def _partial(self, prefix):
        """A failed attempt of this transaction left these files, not somebody else."""
        return str(prefix) in self.moved or str(prefix) in self.new_prefixes

    def changes(self, plan, overwrite=()):
        if "inventory" in plan:
            self.current_inventory = _by_prefix(self.home, plan["inventory"])
        return replaced(
            self.home, self.current_inventory, plan, overwrite, partial=self._partial
        )

    def move(self, rows, action="remove"):
        rows = [row for row in rows if not row["external"]]
        for row in rows:
            _validate(self.home, row)
        if not rows:
            return
        # Every plan of a transaction passes here, including those resolved again
        # after a failed binary install. Nothing is detached before this check.
        protect_apps(self.home, {action: rows})
        self.started = True
        pending = {
            row["prefix"]: str(self.backup / Path(row["prefix"]).name)
            for row in rows
            if Path(row["prefix"]).exists() and not self._partial(row["prefix"])
        }
        self._note("installing", pending)
        hashes = list(dict.fromkeys(row["hash"] for row in rows))
        # A retry can register the same hash again; detach each observed native
        # record, while retaining the single original filesystem backup.
        self.bridge({"action": "detach", "hashes": hashes})
        self.detached.update(hashes)
        for row in rows:
            prefix = Path(row["prefix"])
            if str(prefix) in pending:
                prefix.rename(pending[str(prefix)])
                self.moved[str(prefix)] = pending[str(prefix)]
            elif prefix.exists():
                shutil.rmtree(prefix)
            self.current_inventory.pop(str(prefix), None)

    def prepare(self, plan, overwrite=()):
        replacements = self.changes(plan, overwrite)
        self.move(replacements, "rebuild")
        self.started = True
        for row in plan["packages"]:
            prefix = Path(row["prefix"])
            if (
                not row["external"]
                and self._partial(prefix)
                and str(prefix) not in self.current_inventory
                and prefix.exists()
            ):
                shutil.rmtree(prefix)
        self.new_prefixes.update(
            row["prefix"]
            for row in plan["packages"]
            if not row["external"] and row["prefix"] not in self.before_prefixes
        )
        self._note("installing")

    def replan(self, plan, overwrite, confirm):
        """Check and confirm what a plan resolved again replaces beyond the first one."""
        extra = [
            row
            for row in self.changes(plan, overwrite)
            if row["prefix"] in self.before_prefixes and row["prefix"] not in self.moved
        ]
        protect_apps(self.home, {"rebuild": extra})
        if extra:
            if confirm is None:
                raise ForgeError(
                    "Building from source also replaces "
                    + ", ".join(f"{row['name']} {row['version']}" for row in extra)
                    + ". Confirm the new plan."
                )
            confirm({"install": [], "rebuild": extra, "remove": []})
        self.prepare(plan, overwrite)

    def verify(self, inventory):
        """Check the final store once more; an app must not lose what it was built with."""
        from . import app_dependencies

        present = {(row["hash"], row["prefix"]) for row in inventory}
        lost = [
            record
            for row, users in self.guarded
            if (row["hash"], row["prefix"]) not in present or not Path(row["prefix"]).is_dir()
            for record in app_dependencies.blocking(users, action="remove", package=_identity(row))
        ]
        if lost:
            raise app_dependencies.blocked(
                self.home, lost, "The package installation dropped packages that enabled apps load."
            )

    def publish(self):
        """Save the profile files before the first of them changes."""
        from .build_apps import _pack

        write_json(
            self.backup / FILES,
            {file.relative_to(self.home.root).as_posix(): _pack(data) for file, data in self.original.items()},
        )
        self._note("publishing")

    def commit(self):
        """From here on an interruption keeps the new packages and drops the backup."""
        self._note("committed")

    def finish(self):
        with suppress(OSError):  # The change is complete. A later command removes the rest.
            _discard(self.backup)

    def rollback(self):
        cause = str(sys.exc_info()[1] or "")
        release_space(self.backup)
        try:
            _undo(self.home, self.backup, self.record, self.original, self.bridge)
        except OSError as exc:
            raise ForgeError(
                (cause + "\n" if cause else "") + f"The earlier packages are not back yet: {exc}",
                code=1,
                hint="If the disk is full, free some space. The next command that changes this profile "
                f"finishes the rollback.\nRollback journal: {self.backup}",
            ) from exc
        with suppress(OSError):  # The next command does it again or removes the rest.
            _close(self.backup, self.record)


SCHEMA = 2  # Version 1 did not name a package before its directory moved, so it cannot be undone.
FILES = "files.json"
RESERVE = "reserve"


def reserve_space(backup, size=0):
    """Keep disk space for the rollback. A full disk can refuse even to rename a directory."""
    size += 8 << 20
    try:
        with (backup / RESERVE).open("wb") as stream:
            while size > 0:  # Random data, so that a file system cannot compress it.
                size -= stream.write(os.urandom(min(size, 1 << 20)))
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise ForgeError(f"Cannot keep disk space for a rollback: {exc}", code=1,
                         hint="No package changed. Free some space, then repeat the command.") from exc


def release_space(backup):
    """Give the space back before the first write of a rollback."""
    with suppress(OSError):
        (backup / RESERVE).unlink(missing_ok=True)


def _discard(backup):
    """The journal goes last: a backup without it could not be told from the only copy."""
    for item in list(backup.iterdir()):
        if item.name != "metadata.json":
            _remove(item)
    shutil.rmtree(backup)


def _remove(path):
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def _undo(home, backup, record, original, bridge):
    """Put back packages, profile files and native records. Every step can run again."""
    from .build_apps import _put

    for prefix in record["new_prefixes"]:
        _remove(Path(prefix))
    for prefix, saved in record["prefixes"].items():
        # Without a backup the package never moved, or it is already back.
        if Path(saved).exists():
            _remove(Path(prefix))
            Path(saved).rename(prefix)
    if original is not None:
        # Touch only what differs. Before publication nothing does, and the journal holds no copy yet.
        for name in ("spack/runtime", "spack/.jforge-config"):
            for item in list((home.root / name).rglob("*")):
                if item not in original and (item.is_symlink() or item.is_file()):
                    item.unlink()
        for file, data in original.items():
            _put(file, data)
    if record["status"] in {"installing", "publishing"}:
        try:
            if not Path(record["database_checkpoint"]).is_file():
                raise ForgeError("The database checkpoint is missing.")
            bridge({"action": "restore", "checkpoint": record["database_checkpoint"]})
        except BaseException as exc:
            raise ForgeError(
                "Package files and activation were restored, but the native database restore failed.",
                code=1,
                hint=f"The next command that changes this profile tries again.\n"
                f"Preserved database checkpoint: {record['database_checkpoint']}\nRollback journal: {backup}",
            ) from exc


def _close(backup, record):
    """Drop the journal after everything it names is back."""
    write_json(backup / "metadata.json", {**record, "status": "restored"})
    with suppress(OSError):  # A later command removes the rest.
        _discard(backup)


def unfinished(home):
    """Journals that a stopped process left behind, or that a running one still uses."""
    rows = []
    for file in sorted((home.root / "pkg/rollback").glob("*-packages/metadata.json"), reverse=True):
        if file.is_symlink() or file.parent.is_symlink():
            continue
        record = read_json(file)
        if record.get("kind") == "rollback" and record.get("schema_version") == SCHEMA:
            rows.append((file.parent, record))
    return rows


def interrupted(home):
    """Whether a stopped command left a package change of this profile behind."""
    from . import homebrew_backend

    return bool(unfinished(home) or homebrew_backend.unfinished(home))


def recover(home, *, preview=False):
    """Settle interrupted package changes. The caller holds the package lock."""
    from . import homebrew_backend

    homebrew_backend.recover(home, preview=preview)
    for backup, record in unfinished(home):
        if record["status"] in {"committed", "restored"}:
            if not preview:
                shutil.rmtree(backup, ignore_errors=True)
            continue
        if record["status"] == "prepared":  # Nothing changed yet.
            if not preview:
                _discard(backup)
            continue
        if preview:
            raise ForgeError(
                "An earlier package change was interrupted, so a preview would start from incomplete packages.",
                code=1,
                hint="Run jforge env repair to restore the earlier packages, then repeat the preview.",
            )
        _recover(home, backup, record)


def _recover(home, backup, record):
    from . import install_log, spack_backend
    from .build_apps import _unpack
    from .package_operations import _inside, operation

    store = home.root / "pkg"
    moved = record["prefixes"]
    if any(Path(prefix).parent != store or Path(prefix).name == ".." for prefix in (*moved, *record["new_prefixes"])) or any(
        Path(saved) != backup / Path(prefix).name for prefix, saved in moved.items()
    ):
        raise ForgeError(f"The rollback journal names files outside this profile: {backup}", code=1,
                         hint="Forge keeps the files as they are.")
    release_space(backup)
    original = None
    if record["status"] == "publishing":
        original = {_inside(home, home.root / name): _unpack(data)
                    for name, data in read_json(backup / FILES).items()}
    with operation(home, "restore", {"interrupted": record["operation"], "prefixes": sorted(moved)}) as (op, result):
        def bridge(options):
            script = Path(__file__).with_name("spack_bridge.py")
            return spack_backend.run(home, ["python", str(script), "database", json.dumps(options)], op, "database-restore")

        _undo(home, backup, record, original, bridge)
        # An open journal would undo the changes of this command later, so a failure stops here.
        _close(backup, record)
        result.update(restored=sorted(moved), removed=record["new_prefixes"])
    for file in (home.root / "history").glob("*/result.json"):
        saved = read_json(file)
        if saved.get("status") == "installing" and saved.get("path") == record["operation"]:
            write_json(file, {**saved, "status": "interrupted"})
    names = ", ".join(sorted(Path(prefix).name for prefix in moved))
    message = "Undid an interrupted package change." + (f" Restored {names}." if names else "")
    install_log.note(message)
    print(message, file=sys.stderr, flush=True)
