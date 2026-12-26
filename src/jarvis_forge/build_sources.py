"""Profile-owned source archives shared by application presets."""

import os
from pathlib import Path
import shutil

from .downloads import unpack
from .paths import directory_lock, semantic_name, temporary_directory
from .storage import ForgeError, digest, now, read_json, write_json


def location(scope, source):
    shared = source["shared"]
    return scope.root / "sources" / semantic_name(shared["name"], shared["version"])


def archive_paths(source):
    """Names are relative to a managed source tree, never to the caller."""
    archives = source.get("archives", {})
    if archives and not source.get("shared"):
        raise ForgeError("Nested archives require a shared source.")
    for name in archives:
        path = Path(name)
        if (not path.name or path.is_absolute() or ".." in path.parts or "\\" in name
                or str(path) != name or path.parts[0] == "metadata.json"
                or any(str(parent) in archives for parent in path.parents)):
            raise ForgeError(f"Invalid nested archive path: {name}")
    return archives


def _missing(target, source):
    for name, archive in archive_paths(source).items():
        file = target / name
        part = target
        for segment in Path(name).parts:
            part = part / segment
            if part.is_symlink() or (part != file and part.exists() and not part.is_dir()):
                raise ForgeError(f"Invalid nested archive destination: {part}")
        if not file.exists():
            yield file, archive
        elif not file.is_file() or digest(file) != archive["sha256"]:
            raise ForgeError(f"Preserving a conflicting nested archive: {file}")


def _prepare(target, source, download):
    # Recheck the cached bytes after copying. The build system may delete its
    # private copy, so never hard-link it to the shared download cache.
    for file, archive in list(_missing(target, source)):
        cached = download({**archive, "timeout_seconds": source.get("timeout_seconds", 300)})
        file.parent.mkdir(parents=True, exist_ok=True)
        with temporary_directory(file.parent, "stage-archive") as work:
            staged = work / "archive"
            shutil.copyfile(cached, staged)
            if digest(staged) != archive["sha256"]:
                raise ForgeError(f"SHA-256 mismatch for nested archive: {file.name}")
            try:
                os.link(staged, file)
            except FileExistsError as exc:
                raise ForgeError(f"Nested archive destination changed: {file}") from exc


def preview(scope, source):
    """Report local conflicts without creating the tree or fetching archives."""
    target = location(scope, source)
    if target.parent.is_symlink() or target.is_symlink():
        raise ForgeError(f"Shared source must not be a symbolic link: {target}")
    if target.exists():
        _check(scope, source, target)
        list(_missing(target, source))


def _identity(source):
    return {key: source.get(key, "") for key in ("url", "sha256", "subdir", "shared")}


def _check(scope, source, target):
    marker = target / "metadata.json"
    if not marker.is_file() or marker.is_symlink():
        raise ForgeError(f"Unregistered shared source directory is preserved: {target}")
    saved = read_json(marker)
    if (saved.get("kind") != "shared-source" or saved.get("status") != "ready"
            or saved.get("profile") != str(scope.root) or saved.get("source") != _identity(source)):
        raise ForgeError(f"Shared source identity differs from the recipe: {target}")


def acquire(scope, source, download):
    """Publish one complete extraction; incomplete downloads leave no source tree."""
    target = location(scope, source)
    identity = _identity(source)
    with directory_lock(scope.root / "locks/sources", target.name + ".lock"):
        if target.parent.is_symlink() or target.is_symlink():
            raise ForgeError(f"Shared source must not be a symbolic link: {target}")
        if target.exists():
            _check(scope, source, target)
            _prepare(target, source, download)
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        archive = download({**source, **source["shared"]})
        with temporary_directory(target.parent / "work", "extract") as work:
            payload = work / "source"
            unpack(archive, payload, strip_prefix=source.get("subdir", ""))
            if not any(payload.iterdir()):
                raise ForgeError(f"Source archive has no files at {source.get('subdir', '')}")
            if (payload / "metadata.json").exists() or (payload / "metadata.json").is_symlink():
                raise ForgeError("Shared source archive contains reserved metadata.json")
            _prepare(payload, source, download)
            write_json(payload / "metadata.json", {
                "schema_version": 1, "kind": "shared-source", "status": "ready",
                **source["shared"], "profile": str(scope.root), "source": identity, "created_at": now(),
            })
            payload.rename(target)
        return target
