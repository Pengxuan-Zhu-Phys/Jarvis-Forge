"""Editable Release workspaces; project files stay outside the shared package store."""

import os
from pathlib import Path
import shlex
import stat

from .shell_repair import WORKSPACE_HEADER
from .paths import record_path
from .storage import ForgeError, digest, read_json, write_json, write_text

MARKER = "metadata.json"
OUTPUTS = ".jforge-outputs.json"
JOURNAL = ".jforge-rebuild.json"


def identity(path):
    """Type and file-system identity of one path, without following a link."""
    info = path.lstat()
    kind = ("directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode)
            else "link" if stat.S_ISLNK(info.st_mode) else "other")
    result = {"type": kind, "device": info.st_dev, "inode": info.st_ino}
    if kind == "file":
        result["sha256"] = digest(path)
    return result


def _outputs(workspace):
    file = Path(workspace) / OUTPUTS
    if file.is_symlink():
        raise ForgeError(f"Invalid output record: {file}")
    if not file.is_file():
        return {}
    data = read_json(file)
    if data.get("schema_version") != 1 or data.get("kind") != "app-outputs" or not isinstance(data.get("paths"), dict):
        raise ForgeError(f"Invalid output record: {file}")
    return data["paths"]


def _save_outputs(workspace, paths):
    write_json(Path(workspace) / OUTPUTS, {"schema_version": 1, "kind": "app-outputs", "paths": paths})


def record_output(workspace, path, staged=None):
    """Note that Forge has just created this path for the workspace.

    `staged` is the directory about to be renamed to `path`. It keeps its identity.
    """
    paths = _outputs(workspace)
    paths[str(path)] = identity(Path(staged or path))
    _save_outputs(workspace, paths)


def forget_outputs(workspace, paths):
    recorded = _outputs(workspace)
    kept = {key: value for key, value in recorded.items() if key not in {str(path) for path in paths}}
    if kept != recorded:
        _save_outputs(workspace, kept)


def prune_outputs(workspace):
    """Drop entries whose path is gone or holds another object."""
    recorded = _outputs(workspace)
    kept = {key: value for key, value in recorded.items() if owns(workspace, Path(key), recorded)}
    if kept != recorded:
        _save_outputs(workspace, kept)


def owns(workspace, path, recorded=None):
    """True when the object at path is the one Forge created and recorded for the workspace."""
    entry = (_outputs(workspace) if recorded is None else recorded).get(str(path))
    if not entry or not (path.exists() or path.is_symlink()):
        return False
    return identity(path) == entry


def owned(home, workspace, path, *, prefix=False):
    """Receipts describe past installations. Only the recorded directory can be reused."""
    return workspace is not None and path.is_dir() and not path.is_symlink() and owns(workspace, path)


def scripts(workspace):
    """Only activation outputs recorded for this workspace, including missing files."""
    for key in _outputs(workspace):
        path = Path(key)
        if path.parent == workspace and (path.name == "activate.sh" or path.name.endswith("-activate.sh")):
            yield path


def check_script(workspace, path):
    """Never write through a link or overwrite a file edited outside Forge."""
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1
                                               or not owns(workspace, path))):
        raise ForgeError(f"Unrecognized workspace script is preserved: {path}",
                         hint="Move the file aside before regenerating the workspace entry.")


def unowned_error(path):
    return ForgeError(
        f"Unregistered app directory is preserved: {path}",
        hint="Choose a fresh app workspace or remove the conflicting directory yourself.",
    )


def claim_directory(home, workspace, path, *, prefix=False):
    """Create an output directory of the workspace, or keep one that it owns."""
    path = Path(path)
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_dir() or not owned(home, workspace, path, prefix=prefix):
            raise unowned_error(path)
        return
    path.mkdir(parents=True)
    try:
        record_output(workspace, path)
    except BaseException:
        path.rmdir()  # An unrecorded directory would stop every later attempt.
        raise


def workspace_candidates(home):
    """Read the workspace index and the requests created by older clients."""
    from .package_operations import _inside

    for directory, pattern in (
        ("builds/workspaces", "*/workspace.json"),
        ("runs", "*/request.json"),
    ):
        for record in sorted((home.root / directory).glob(pattern)):
            try:
                value = read_json(_inside(home, record))
                if directory == "runs" and value.get("kind") != "build":
                    continue
                workspace = value.get("workspace")
                if workspace is None and directory == "runs":
                    continue
                if not isinstance(workspace, str) or not Path(workspace).is_absolute():
                    raise ForgeError(f"Invalid workspace path in {record}")
                yield Path(os.path.normpath(workspace)), None
            except ForgeError as exc:
                yield record, exc


def locate(recipe):
    recipe = Path(recipe).resolve()
    directory = recipe if recipe.is_dir() else recipe.parent
    marker = directory / MARKER
    if not marker.is_file():
        return None
    metadata = read_json(marker)
    if metadata.get("kind") != "workspace":
        return None
    if metadata.get("schema_version") != 1 or metadata.get("build") != "build.yaml":
        raise ForgeError(f"Invalid build workspace: {directory}")
    return directory if recipe.is_dir() or recipe.name == "build.yaml" else None


def require_free(directory):
    """Refuse a directory that already holds something a workspace would write."""
    if directory.exists() and not directory.is_dir():
        raise ForgeError(f"Workspace path is not a directory: {directory}")
    for reserved in (
        "metadata.json",
        "build.yaml",
        ".jforge",
        "instances",
        "runs",
        "activate.sh",
        "src",
        "build",
        "install",
    ):
        path = directory / reserved
        if path.exists() or path.is_symlink():
            raise ForgeError(
                f"Workspace destination already contains {path}",
                hint="Choose a new directory.",
            )


def create(home, source, directory):
    from .build_catalog import copy_bundle, entries, cached_recipe
    from .builds import load

    directory = directory.expanduser().resolve()
    require_free(directory)
    output = copy_bundle(source, directory / "build.yaml", home=home)
    release = next(
        (row for row in entries(home) if source == cached_recipe(home, row)), None
    )
    write_json(
        directory / MARKER,
        {
            "schema_version": 1,
            "kind": "workspace",
            "build": "build.yaml",
            "origin": str(source),
            "sha256": digest(source),
            "release": release,
            "home": str(home.root),
            "resource_hashes": {
                row["path"]: row["sha256"]
                for row in load(source, home=home)["card_sources"]
                if {"path", "content", "sha256"}.issubset(row)
            },
        },
    )
    from .package_operations import _inside

    record = record_path(
        _inside(home, home.root / "builds/workspaces"),
        "workspace",
        {"workspace": str(directory)},
        create=True,
    )
    registration = record / "workspace.json"
    write_json(registration, {"workspace": str(directory)})
    return output


def link_run(directory, run):
    target = directory / "runs" / run.name
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink() and target.resolve() == run.resolve():
        return
    if target.exists() or target.is_symlink():
        raise ForgeError(f"Workspace run path already exists: {target}")
    target.symlink_to(run.resolve(), target_is_directory=True)


def activation_output(outputs):
    return outputs.get("installation") or (
        next(iter(outputs.values())) if len(outputs) == 1 else None
    )


def profile_activations(directory):
    profiles = directory / ".jforge/profiles"
    if profiles.is_symlink():
        raise ForgeError(
            f"Managed profile directory must not be a symbolic link: {profiles}"
        )
    for entry in sorted(profiles.glob("*/activate.sh")):
        if entry.is_symlink() or entry.parent.is_symlink():
            raise ForgeError(
                f"Managed profile activation must not use symbolic links: {entry}"
            )
        yield entry


def entry_text(directory, scope, managed, selected=None):
    """The workspace entry: its profile's chain without this app's enabled copy, then this output."""
    from .cmake import runtime_activation
    from .profile_entry import scripts, text

    if selected is None:
        from .app_dependencies import receipt_path
        from .unified_profiles import base_home

        recorded = read_json(directory / "metadata.json")
        selected = read_json(receipt_path(base_home(scope), recorded["artifact_id"]))
    found = scripts(scope, managed, exclude=selected["artifact_id"])
    found.append(runtime_activation(Path(selected["activation"])))
    return WORKSPACE_HEADER + text(scope, managed, found, directory / "activate.sh")


def publish(directory, result):
    from .cmake import runtime_activation

    selected = activation_output(result.get("outputs", {}))
    if not selected:
        return
    data = read_json(directory / "metadata.json")
    profile = result.get("profile_instance")
    prefix = Path(selected["prefix"])
    if profile:
        from .unified_profiles import base_home, record
        from .storage import ForgeHome

        base = base_home(ForgeHome(Path(data["home"])))
        scope = ForgeHome(base.root / "profiles" / profile)
        text = entry_text(directory, scope, record(scope), selected)
    else:
        text = WORKSPACE_HEADER + "source " + shlex.quote(str(runtime_activation(Path(selected["activation"])))) + " || return $?\n"
    entry = directory / "activate.sh"
    check_script(directory, entry)
    write_text(entry, text)
    record_output(directory, entry)
    data.update(
        profile=profile,
        run_id=result["run_id"],
        artifact_id=selected["artifact_id"],
        prefix=str(prefix),
        activation=str(directory / "activate.sh"),
        status="ready",
    )
    write_json(directory / "metadata.json", data)
