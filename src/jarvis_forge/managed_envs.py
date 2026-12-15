"""Discover and repair the shell entry points owned by a Forge home."""

from pathlib import Path
from subprocess import TimeoutExpired

from . import build_workspace, environment_registry, homebrew_backend, profile_entry
from .unified_profiles import record as profile_record
from .package_operations import _inside
from .shell_hook import repair_startup, startup_files
from .shell_repair import WORKSPACE_HEADER, repair_apt_profile, repair_artifact, repair_file
from .storage import ForgeError, ForgeHome, read_json


def _profile(home, profile, run, failed):
    """Repair the package entry of one profile and every environment installed in it."""
    from . import env_instances, env_transactions

    name = "direct" if profile == home.root else profile.name
    try:
        state = _inside(home, profile / "packages.json")
        if profile != home.root and profile_record(ForgeHome(profile)):
            run("apt", name, profile_entry.repair, home, ForgeHome(profile))
            for environment in env_instances.names(ForgeHome(profile)):
                run("environment", f"{name}/{environment}", env_transactions.repair, home, ForgeHome(profile), environment)
        elif state.is_file():
            record = read_json(state)
            if record.get("homebrew") and record.get("activation"):
                run("apt", name, homebrew_backend.repair, ForgeHome(profile))
            elif record.get("spack") and record.get("activation"):
                run("apt", name, repair_apt_profile, ForgeHome(profile))
    except (ForgeError, OSError, ValueError) as exc:
        failed("apt", name, exc)


def repair_managed(home, *, dry_run=False, install_hook=False, only=None):
    """Repair everything that this Forge home owns, or with `only` what one profile owns."""
    results, errors = [], []
    startup = startup_files()
    if install_hook and not startup:
        raise ForgeError("Shell hook setup requires Bash or Zsh selected through SHELL.")

    def failed(kind, name, exc):
        errors.append({"kind": kind, "name": str(name), "message": str(exc)})

    def run(kind, name, operation, *args, **options):
        try:
            report = operation(*args, dry_run=dry_run, **options)
        except (ForgeError, OSError, ValueError, TimeoutExpired) as exc:
            failed(kind, name, exc)
        else:
            if report is not None:
                results.append({**report, "kind": kind, "name": str(name)})
                # Missing software is not repaired; the profile still cannot be loaded.
                for problem in report.get("problems", ()):
                    failed(kind, name, problem["message"])

    def summary(scope):
        return {"scope": "managed", "dry_run": dry_run, **scope, "targets": results, "errors": errors,
                "changed": sum(result["changed"] for result in results),
                **{key: sum(result[key] for result in results) for key in ("removed", "unchecked", "deferred")}}

    if only is not None:
        _profile(home, only.root, run, failed)
        for path, shell in startup if install_hook else ():
            run("hook", path, repair_startup, home, path, install=True, shell=shell)
        return summary({"profile": only.root.name})

    def owned_by_profile(directory):
        """A workspace entry of a built-in profile is rewritten with that profile's chain."""
        try:
            profile = read_json(directory / "metadata.json").get("profile")
        except ForgeError:
            return False
        return bool(profile) and profile_record(ForgeHome(home.root / "profiles" / profile)) is not None

    candidates = set()
    for path, error in build_workspace.workspace_candidates(home):
        if error:
            failed("workspace record", path, error)
        else:
            candidates.add(path)
    # Existing installations may have had their old run history pruned.
    try:
        cwd = Path.cwd()
        ancestors = (cwd, *cwd.parents)
    except FileNotFoundError:
        ancestors = ()  # A shell can still be sitting in a deleted workspace.
    for path in ancestors:
        if (path / build_workspace.MARKER).is_file():
            candidates.add(path)
            break

    workspace_sources, entries = set(), []
    for directory in sorted(candidates):
        marker = directory / build_workspace.MARKER
        entry = directory / "activate.sh"
        try:
            if directory.resolve() != directory or marker.parent.is_symlink() or marker.is_symlink():
                raise ForgeError(f"Managed workspace paths must not be symbolic links: {directory}")
            if not marker.is_file():
                if not entry.exists() and not entry.is_symlink():
                    workspace_sources.add(entry)
                continue
            record = read_json(marker)
            if record.get("home") != str(home.root):
                continue
            if record.get("schema_version") != 1 or record.get("build") != "build.yaml":
                raise ForgeError(f"Invalid build workspace: {directory}")
            if entry.is_symlink():
                raise ForgeError(f"Managed activation must not be a symbolic link: {entry}")
            workspace_sources.add(entry)
            if owned_by_profile(directory):
                continue
            for script in (entry, *build_workspace.profile_activations(directory)):
                if script.exists():
                    with script.open("rb") as stream:
                        if stream.readline() != WORKSPACE_HEADER.encode():
                            raise ForgeError(f"Unrecognized workspace activation script: {script}")
                    entries.append(script)
        except (ForgeError, OSError, ValueError) as exc:
            failed("workspace", directory, exc)

    for entry in entries:
        run("workspace", entry.parent, repair_file, entry, workspace_sources=workspace_sources, save_unchanged=False)
    for manifest in sorted((home.root / "builds/artifacts").glob("*/manifest.json")):
        try:
            record = read_json(_inside(home, manifest))
            prefix = record.get("prefix")
            if record.get("status") != "ready" or not isinstance(prefix, str):
                continue
            prefix = Path(prefix)
            if not prefix.is_relative_to(home.root / "builds/installs") or not prefix.is_dir():
                continue  # Workspace outputs are handled through the current workspace entry.
            if record.get("artifact_id") != manifest.parent.name or not isinstance(record.get("activation"), str):
                raise ForgeError(f"Invalid activation in build artifact record: {manifest}")
            run("artifact", record["artifact_id"], repair_artifact, home, record, workspace_sources=workspace_sources)
        except (ForgeError, OSError, ValueError) as exc:
            failed("artifact", manifest.parent.name, exc)
    for pointer in sorted((home.root / "environments").glob("*/current.json")):
        try:
            name = read_json(pointer)["name"]
        except (ForgeError, KeyError) as exc:
            failed("named", pointer.parent.name, exc)
            continue
        if name.lower() != "apt":
            run("named", name, environment_registry.repair, home, name,
                workspace_sources=workspace_sources, save_unchanged=False)

    profiles = home.root / "profiles"
    for profile in (home.root, *(sorted(path for path in profiles.iterdir() if path.is_dir()) if profiles.is_dir() else ())):
        _profile(home, profile, run, failed)

    for path, shell in startup:
        run("hook", path, repair_startup, home, path, install=install_hook, shell=shell)

    return summary({})
