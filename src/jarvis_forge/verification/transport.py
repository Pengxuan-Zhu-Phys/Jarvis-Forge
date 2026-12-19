"""Digest-checked project inputs. Only acquire() can fetch or expand an input."""

from __future__ import annotations

from pathlib import Path
import os
import shutil
import tempfile
from urllib.parse import urlparse

from .. import downloads
from ..package_operations import verified_archive
from ..paths import directory_lock, sequence
from ..storage import ForgeError, read_json, write_json
from .identity import file_digest
from .paths import contained


def _root(project):
    for path in (project / ".jforge", project / ".jforge/inputs"):
        if path.is_symlink() or path.exists() and not path.is_dir():
            raise ForgeError(f"Invalid project input directory: {path}")
    return project / ".jforge/inputs"


def _source(resource, project):
    form = resource["form"]
    value = resource[form]
    expected = resource.get("sha256")
    if form == "url":
        if not expected or urlparse(value).scheme not in {"https", "file"}:
            raise ForgeError("Remote inputs require HTTPS or a local file URI and a SHA-256 digest.")
        return None, expected
    path, code = contained(project, value)
    if code or not path or not path.is_file():
        raise ForgeError(f"Input {value!r} is missing from the project.")
    if form == "asset":
        manifest = project / "delivery.json"
        if manifest.is_symlink() or not manifest.is_file():
            raise ForgeError(f"Asset {value!r} needs the project delivery manifest.")
        published = read_json(manifest).get("assets", {}).get(value)
        if not published or expected and expected != published:
            raise ForgeError(f"Asset {value!r} does not match the delivery manifest.")
        expected = published
    _verify_source(path, expected, resource)
    return path, expected or file_digest(path)


def _verify_source(path, expected, resource):
    if path.is_symlink() or not path.is_file():
        raise ForgeError(f"Invalid file for input {resource['id']}.")
    if expected and file_digest(path) != expected:
        raise ForgeError(f"SHA-256 mismatch for input {resource['id']}.")
    if "size" in resource and path.stat().st_size != resource["size"]:
        raise ForgeError(f"Size mismatch for input {resource['id']}.")


def _cached(project, resource, source, expected):
    from .binding import _content_identity

    tree = resource.get("unpack", False)
    if source and not tree:
        return source, expected, source.stat().st_size
    for path in sorted(_root(project).glob("*-input")):
        marker = path / "metadata.json"
        if path.is_symlink() or marker.is_symlink() or not marker.is_file():
            continue
        data = read_json(marker)
        if (data.get("source_digest"), data.get("unpack")) != (expected, tree):
            continue
        raw = path / "original"
        _verify_source(raw, expected, resource)
        if not tree:
            return raw, expected, raw.stat().st_size
        directory = path / "content"
        if directory.is_symlink() or not directory.is_dir():
            raise ForgeError(f"Missing extracted input {resource['id']}.")
        digest, size = _content_identity(directory, "tree")
        if digest != data.get("digest"):
            raise ForgeError(f"Extracted input {resource['id']} changed.")
        return directory, digest, size
    return None


def inspect(resource, project):
    """Return a binding or an actionable gap without even opening a lock for writing."""
    body = {"id": resource["id"], "kind": resource["kind"], "form": resource["form"], "status": "blocked"}
    try:
        source, expected = _source(resource, project)
        hit = _cached(project, resource, source, expected)
        if not hit:
            return {**body, "code": "resource.download", "message": f"Prepare input {resource['id']} before running."}
        path, digest, size = hit
        artifact = {"uri": "input://" + resource["id"], "kind": resource["kind"], "size": size,
                    "sha256": digest, "path": path.relative_to(project).as_posix()}
        if resource.get("media_type"):
            artifact["media_type"] = resource["media_type"]
        return {**body, "status": "verified", "digest": digest, "source_digest": expected, "artifact": artifact}
    except (ForgeError, OSError, ValueError, TypeError, AttributeError) as exc:
        return {**body, "code": "resource.digest", "message": str(exc)}


def acquire(home, project, resource):
    """Publish a complete verified input atomically. Pending directories never count as evidence."""
    from .binding import _content_identity

    source, expected = _source(resource, project)
    root = _root(project)
    with directory_lock(root, ".inputs.lock"):
        if _cached(project, resource, source, expected):
            return False
        with tempfile.TemporaryDirectory(dir=root, prefix=".prepare-") as tmp:
            folder = Path(tmp)
            raw = folder / "original"
            if source is None:
                source = verified_archive(home, {"url": resource["url"], "sha256": expected,
                                                "name": "input-" + resource["id"]}, folder / "fetch")
            shutil.copyfile(source, raw)
            _verify_source(raw, expected, resource)
            tree = resource.get("unpack", False)
            digest = expected
            if tree:
                downloads.unpack(raw, folder / "content")
                digest, _ = _content_identity(folder / "content", "tree")
            write_json(folder / "metadata.json", {"schema_version": 1, "kind": "verification-input",
                       "name": resource["id"], "source_digest": expected, "unpack": tree, "digest": digest})
            os.rename(folder, root / sequence(root, "input"))
            return True


def prepare_inputs(home, project, drafts):
    from .binding import _bind_resource

    changed = False
    for draft in drafts:
        for item in draft.get("resources", []):
            result = _bind_resource(item, project)
            if result.get("code") == "resource.download":
                changed |= acquire(home, project, item)
                result = _bind_resource(item, project)
            if result["status"] != "verified":
                raise ForgeError(result["message"])
    return changed
