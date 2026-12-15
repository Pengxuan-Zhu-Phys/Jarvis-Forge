"""Native package replacement and rollback in the original absolute prefixes."""

from pathlib import Path
import shutil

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
        write_json(
            self.backup / "metadata.json",
            {
                "schema_version": 1,
                "kind": "rollback",
                "operation": str(op),
                "status": "prepared",
                "database_checkpoint": str(checkpoint),
                "prefixes": [],
            },
        )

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
        hashes = list(dict.fromkeys(row["hash"] for row in rows))
        # A retry can register the same hash again; detach each observed native
        # record, while retaining the single original filesystem backup.
        self.bridge({"action": "detach", "hashes": hashes})
        self.detached.update(hashes)
        for row in rows:
            prefix = Path(row["prefix"])
            if prefix.exists():
                if self._partial(prefix):
                    shutil.rmtree(prefix)
                else:
                    destination = self.backup / prefix.name
                    prefix.rename(destination)
                    self.moved[str(prefix)] = str(destination)
            self.current_inventory.pop(str(prefix), None)
        write_json(
            self.backup / "metadata.json",
            {
                "schema_version": 1,
                "kind": "rollback",
                "operation": str(self.op),
                "status": "installing",
                "database_checkpoint": str(self.checkpoint),
                "prefixes": self.moved,
            },
        )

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

    def finish(self):
        shutil.rmtree(self.backup)

    def rollback(self):
        for prefix in set(self.moved) | self.new_prefixes:
            path = Path(prefix)
            if path.is_symlink():
                path.unlink()
            elif path.exists():
                shutil.rmtree(path)
        for prefix, backup in self.moved.items():
            if Path(backup).exists():
                Path(backup).rename(prefix)
        for folder in (
            self.home.root / "spack/runtime",
            self.home.root / "spack/.jforge-config",
        ):
            if folder.is_dir():
                shutil.rmtree(folder)
        database_error = None
        if self.started and self.checkpoint.is_file():
            try:
                self.bridge({"action": "restore", "checkpoint": str(self.checkpoint)})
            except BaseException as exc:
                database_error = exc
        for file, data in self.original.items():
            if data is None:
                file.unlink(missing_ok=True)
            else:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(data)
        if database_error is not None:
            raise ForgeError(
                "Package files and activation were restored, but the native database restore failed.",
                code=1,
                hint=f"Preserved database checkpoint: {self.checkpoint}\nRollback journal: {self.backup}",
            ) from database_error
        shutil.rmtree(self.backup)
