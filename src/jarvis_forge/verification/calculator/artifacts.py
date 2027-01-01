"""Private Calculator materialization and immutable run-relative snapshots."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

from ..binding import _content_identity
from ..checkpoint import checked_file
from ..identity import canonical, digest_text, file_digest, strict_loads
from ..paths import contained


def local(root, name):
    if root.is_symlink() or root.resolve() != root:
        raise ValueError("Workspace root was replaced")
    if name == ".":
        return root
    path, error = contained(root, name)
    if error or path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Unsafe path {name!r}")
    return path


def internal_target(root, link):
    """Follow file aliases without traversing outside the snapshot, even temporarily."""
    seen = set()
    target = link
    while target.is_symlink():
        raw = target.readlink()
        if raw.is_absolute() or target in seen:
            raise ValueError(f"Absolute or cyclic link: {link.name}")
        seen.add(target)
        target = target.parent
        for part in raw.parts:
            if target.is_symlink() or not target.is_dir() or (part == ".." and target == root):
                raise ValueError(f"Unsafe internal link: {link.name}")
            target = target.parent if part == ".." else target / part
    if not target.is_file():
        raise ValueError(f"Expected an internal file link: {link.name}")
    return target.relative_to(root).as_posix()


def members(path, kind, *, links=None):
    if path.is_symlink() or not (path.is_dir() if kind == "tree" else path.is_file()):
        raise ValueError(f"Expected {kind} at {path.name}")
    yield path
    if kind == "tree":
        for p in sorted(path.rglob("*")):
            if links is not None and p.is_symlink():
                # Never archive a live link. Flatten internal chains to regular files.
                links[p.relative_to(path).as_posix()] = internal_target(path, p)
                continue
            if p.is_symlink() or not (p.is_dir() or p.is_file()):
                raise ValueError(f"Non-regular tree member {p.name}")
            yield p


def member_type(item):
    if item.is_dir():
        return "dir"
    return "exec" if item.stat().st_mode & 0o100 else "file"


def layout_digest(path, kind, *, links=None):
    """Include exactly the metadata preserved by private materialization."""
    return digest_text(
        canonical({p.relative_to(path).as_posix(): member_type(p) for p in members(path, kind, links=links)})
    )


def linked_identity(content, links):
    digest, size = content
    if links:
        digest = digest_text(canonical({"content": digest, "links": links}))
    return digest, size


def restore_links(root, links):
    # Both names are rooted at the private copy. Targets must already be regular files.
    for name, target in links.items():
        dest = local(root, name)
        src = local(root, target)
        if not src.is_file() or not dest.parent.is_dir() or dest.exists():
            raise ValueError(f"Invalid internal link: {name}")
        dest.symlink_to(os.path.relpath(src, dest.parent))


def copy(src, dest, kind, *, writable=True, links=None):
    """Copy regular files. Optionally collect internal output links as inert metadata."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    for item in members(src, kind, links=links):
        target = dest / item.relative_to(src)
        if item.is_dir():
            target.mkdir()
        else:
            with item.open("rb") as reader, target.open("xb") as writer:
                shutil.copyfileobj(reader, writer)
            target.chmod((0o600 if writable else 0o400) | (item.stat().st_mode & 0o100))


class Workspace:
    def __init__(self, call):
        self.directory = Path(call["directory"]).resolve()
        self.work = self.directory / "work"
        self.work.mkdir()
        self.project = Path(call["project"]).resolve()
        self.run = Path(call["run_dir"]).resolve()
        self.resources = call.get("resources", {})
        self.manifest = {}
        self.bound = {}
        self.readonly = {}

    def materialize(self, handle, target=None, *, writable=False):
        uri = handle["uri"]
        key = canonical(handle)
        if handle.get("kind") not in ("file", "tree"):
            raise ValueError("Unknown handle kind")
        if uri.startswith("input://"):
            if handle != self.resources.get(("inputs", uri[len("input://") :])):
                raise ValueError("Unbound project artifact")
            root = self.project
        elif uri == "artifact://" + handle["path"]:
            if not handle["path"].startswith("modules/"):
                raise ValueError("Invalid producer artifact")
            root = self.run
        else:
            raise ValueError("Unknown artifact origin")
        if target is None and key in self.bound:
            return self.bound[key]
        src = local(root, handle["path"])
        if target is None:
            target = f".bindings/{len(self.bound)}/{src.name}"
        dest = local(self.work, target)
        kind = handle["kind"]
        copy(src, dest, kind, writable=writable)
        expected = (handle["sha256"], handle["size"])
        links = handle.get("links", {})
        if not isinstance(links, dict) or (links and kind != "tree"):
            raise ValueError("Invalid tree link map")
        if linked_identity(_content_identity(dest, kind), links) != expected:
            raise ValueError(f"Artifact changed: {uri}")
        layout = layout_digest(dest, kind)
        if layout != handle.get("layout_sha256", layout):
            raise ValueError(f"Artifact layout changed: {uri}")
        if links:
            restore_links(dest, links)
        if not writable:
            self.readonly[target] = (kind, expected, layout, links)
            self.bound[key] = target
        return target

    def check_readonly(self):
        for name, (kind, expected, layout, links) in self.readonly.items():
            path = local(self.work, name)
            actual = {} if links else None
            if (
                layout_digest(path, kind, links=actual) != layout
                or (actual or {}) != links
                or linked_identity(_content_identity(path, kind, links=links), links) != expected
            ):
                raise ValueError(f"Read-only input changed: {name}")

    def bind_data(self, value):
        if isinstance(value, list):
            return [self.bind_data(x) for x in value]
        if isinstance(value, dict):
            if (
                str(value.get("uri", "")).startswith(("input://", "artifact://"))
                and {"path", "sha256", "size", "kind"} <= value.keys()
            ):
                return self.materialize(value)
            return {k: self.bind_data(v) for k, v in value.items()}
        return value

    def freeze(self, side, slot):
        kind = slot.get("kind", "file")
        source = local(self.work, slot["path"])
        for part in slot.get("require", []):
            if not local(source, part).exists():
                raise ValueError(f"Missing required entry {part}")
        target = local(self.directory, f"saved/{side}/{slot['name']}/{source.name}")
        links = {} if slot.get("links") == "internal" else None
        copy(source, target, kind, links=links)
        digest, size = linked_identity(_content_identity(target, kind), links)
        for item in members(target, kind):
            relative = item.relative_to(self.directory).as_posix()
            self.manifest[relative] = member_type(item)
        path = target.relative_to(self.run).as_posix()
        return {
            "uri": "artifact://" + path,
            "path": path,
            "kind": kind,
            "size": size,
            "sha256": digest,
            "layout_sha256": layout_digest(target, kind),
            **({"links": links} if links else {}),
        }


def restore_saved(old, folder, archived, outputs, call):
    """Recover directory structure and executable bits only from sealed producer evidence."""
    artifacts = {}
    folder = folder.resolve(strict=True)
    prefix = old.relative_to(archived[0])
    files = strict_loads(checked_file(old, "outcome.json").read_text())["files"]
    target = Path(call["directory"]).relative_to(call["run_dir"])

    def restore_file(name):
        src = checked_file(old, name)
        if (prefix / name).as_posix() not in archived[1]:
            raise ValueError("Unarchived source file")
        expected = files[name]
        dest = local(folder, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
        if file_digest(dest) != expected:
            raise ValueError("Producer evidence changed")
        artifacts[name] = expected
        return dest

    if "bindings.json" in files:
        restore_file("bindings.json")
    manifest = strict_loads(restore_file("saved.json").read_text())
    for name, kind in sorted(manifest.items()):
        if not name.startswith("saved/"):
            raise ValueError("Unexpected snapshot path")
        if kind == "dir":
            local(folder, name).mkdir(parents=True, exist_ok=True)
        else:
            restore_file(name).chmod(0o700 if kind == "exec" else 0o600)

    def rebase(value):
        if isinstance(value, list):
            return [rebase(v) for v in value]
        if not isinstance(value, dict):
            return value
        if str(value.get("uri", "")).startswith("artifact://") and "path" in value:
            name = Path(value["path"]).relative_to(prefix).as_posix()
            if name not in manifest:
                raise ValueError("Unknown producer artifact")
            path = (target / name).as_posix()
            return {**value, "path": path, "uri": "artifact://" + path}
        return {k: rebase(v) for k, v in value.items()}

    return rebase(outputs), artifacts
