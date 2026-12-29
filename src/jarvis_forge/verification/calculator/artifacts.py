"""Private Calculator materialization and immutable run-relative snapshots."""

from __future__ import annotations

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


def members(path, kind):
    if path.is_symlink() or not (path.is_dir() if kind == "tree" else path.is_file()):
        raise ValueError(f"Expected {kind} at {path.name}")
    yield path
    if kind == "tree":
        for p in sorted(path.rglob("*")):
            if p.is_symlink() or not (p.is_dir() or p.is_file()):
                raise ValueError(f"Non-regular tree member {p.name}")
            yield p


def member_type(item):
    if item.is_dir():
        return "dir"
    return "exec" if item.stat().st_mode & 0o100 else "file"


def layout_digest(path, kind):
    """Include exactly the metadata preserved by private materialization."""
    return digest_text(
        canonical({p.relative_to(path).as_posix(): member_type(p) for p in members(path, kind)})
    )


def copy(src, dest, kind, *, writable=True):
    """Never link an input into a runnable directory. Reject links and special files."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    for item in members(src, kind):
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
        if _content_identity(dest, kind) != expected:
            raise ValueError(f"Artifact changed: {uri}")
        layout = layout_digest(dest, kind)
        if layout != handle.get("layout_sha256", layout):
            raise ValueError(f"Artifact layout changed: {uri}")
        if not writable:
            self.readonly[target] = (kind, expected, layout)
            self.bound[key] = target
        return target

    def check_readonly(self):
        for name, (kind, expected, layout) in self.readonly.items():
            path = local(self.work, name)
            if layout_digest(path, kind) != layout or _content_identity(path, kind) != expected:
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
        copy(source, target, kind)
        digest, size = _content_identity(target, kind)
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
