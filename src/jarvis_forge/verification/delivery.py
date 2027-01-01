"""Create and fetch a portable verification project.

The official catalog used here is a local directory. This module does not
contact the network, and it does not write run history, credentials, or
machine paths into the published tree.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tarfile
import tempfile

from .errors import Diagnostic, Diagnostics, Location, VerificationError
from .identity import file_digest, strict_loads
from .paths import contained, relative_parts
from .planning import compile_target
from .schemaio import validate_document
from .yamlutil import load_yaml
from .scaffold import create_local_project


_NAME = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
_ABS = re.compile(r"(/(?:Users|home|root|private|tmp|var|remote|Volumes|mnt|opt|scratch)/|[A-Za-z]:\\)")
_SECRET = {".netrc", "id_rsa", "credentials.json"}
_ROOTS = {"bin", "modules", "data", "deps"}


def create_project(directory) -> Path:
    """Create a runnable project. The directory name is the playlist name."""
    target = Path(directory)
    name = target.name
    if _NAME.fullmatch(name) is None:
        raise VerificationError([Diagnostic(
            "project.name",
            f"Project name {name!r} is not a lowercase playlist name.",
            Location(name, 1, 1),
        )])
    created = create_local_project(target)
    if name != "validation":
        playlist = created / "jarvis.forge.yaml"
        text = playlist.read_text(encoding="utf-8")
        playlist.write_text(text.replace("name: validation\n", f"name: {name}\n", 1), encoding="utf-8")
    return created


def list_project(directory) -> dict:
    """List records in a project. This does not create directories."""
    root = Path(directory)
    playlist = root / "jarvis.forge.yaml"
    if not playlist.is_file():
        raise VerificationError([Diagnostic(
            "project.missing", "jarvis.forge.yaml is not in this directory.", Location(root.name, 1, 1),
        )])
    data = _document(root, "jarvis.forge.yaml", "playlist")
    members = {item["card"] for item in data["records"]}
    records = []
    for path in sorted((root / "bin").glob("*.yaml")):
        logical = f"bin/{path.name}"
        card = _document(root, logical, "record")
        records.append({
            "card": logical, "name": card["name"], "plans": list(card["plans"]), "listed": logical in members,
        })
    return {"playlist": data["name"], "records": records}


def _reject(code, message, name):
    raise VerificationError([Diagnostic(f"catalog.{code}", message, Location(name, 1, 1))])


def _document(root, name, kind):
    path, code = contained(root, name)
    if code or not path:
        _reject("escape", "Document is outside the project.", name)
    doc = load_yaml(path, logical_path=name)
    diagnostics = Diagnostics()
    validate_document(doc, kind, diagnostics)
    diagnostics.raise_if_any()
    return doc.data


def list_catalog(catalog) -> list[dict]:
    """List one local official catalog. Duplicate names are a conflict."""
    index = _index(Path(catalog))
    return [{key: item[key] for key in ("name", "revision", "digest", "origin")} for item in index]


def fetch_project(name: str, destination, catalog) -> Path:
    """Stage one catalog archive, check it, and publish it by rename.

    An existing destination is left untouched. A partial download resumes
    when its origin and digest still match the catalog entry.
    """
    if _NAME.fullmatch(name) is None:
        raise VerificationError([Diagnostic(
            "project.name", f"Project name {name!r} is not a catalog name.", Location(name, 1, 1),
        )])
    target = Path(destination)
    if target.exists() or target.is_symlink():
        raise VerificationError([Diagnostic(
            "project.exists",
            f"Refusing to overwrite existing directory {target.name!r}.",
            Location(str(target.name), 1, 1),
        )])
    root = Path(catalog)
    entry = _entry(root, name)
    archive = _contained_file(root, entry["archive"])
    manifest_path = _contained_file(root, entry["manifest"])
    digest = file_digest(archive)
    if digest != entry["digest"]:
        raise VerificationError([Diagnostic(
            "catalog.digest",
            f"Archive for {name!r} does not match the catalog digest.",
            Location(entry["archive"], 1, 1),
        )])
    partial = target.parent / f"{target.name}.partial"
    if partial.is_symlink() or (partial.exists() and not partial.is_dir()):
        _reject("escape", "Expected a local staging directory.", partial.name)
    partial.mkdir(parents=True, exist_ok=True)
    for path in (partial / "payload.tar", partial / "fetch.json"):
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
            _reject("escape", "Invalid partial download file.", path.name)
    payload = partial / "payload.tar"
    _copy_resume(archive, payload, partial / "fetch.json", entry["origin"], digest)
    with tempfile.TemporaryDirectory(dir=partial) as stage:
        tree = Path(stage) / "tree"
        tree.mkdir()
        try:
            _extract(payload, tree)
        except (OSError, tarfile.TarError, EOFError) as exc:
            _reject("invalid", f"Cannot extract project: {exc}", entry["archive"])
        files = _load_manifest(manifest_path)
        _verify_tree(tree, files)
        _validate_tree(tree, entry)
        (tree / "delivery.json").write_text(json.dumps({
            "schema": "jforge.delivery/1",
            "assets": {row["path"]: row["sha256"] for row in files},
            "name": entry["name"],
            "revision": entry["revision"],
            "origin": entry["origin"],
            "digest": digest,
        }, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        if target.exists() or target.is_symlink():
            _reject("conflict", "The destination is already in use.", target.name)
        os.rename(tree, target)
    payload.unlink()
    (partial / "fetch.json").unlink()
    if not any(partial.iterdir()):
        partial.rmdir()
    return target


def pack_tree(source, destination) -> dict:
    """Write a catalog archive and manifest for one local project tree.

    Tests use this to build a fixture. It refuses secrets, links, and
    machine paths instead of publishing them.
    """
    root = Path(source)
    files = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        _reject_relative(relative)
        if path.is_symlink():
            raise VerificationError([Diagnostic(
                "catalog.escape", f"Refusing to pack symlink {relative!r}.", Location(relative, 1, 1),
            )])
        if path.is_dir():
            continue
        if not path.is_file():
            _reject("escape", "Expected a regular file.", relative)
        payload = path.read_bytes()
        _reject_text(relative, payload)
        files.append({"path": relative, "size": len(payload), "sha256": file_digest(path)})
    _validate_tree(root)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(destination, "w") as archive:
        for item in files:
            # Make archive pins independent of the builder's uid, umask and clock.
            path = root / item["path"]
            info = tarfile.TarInfo(item["path"])
            info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
            info.size = item["size"]
            with path.open("rb") as stream:
                archive.addfile(info, stream)
    manifest = destination.with_suffix(destination.suffix + ".manifest.json")
    manifest.write_text(json.dumps({"files": files}, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return {"archive": destination.name, "manifest": manifest.name, "digest": file_digest(destination), "files": files}


def _validate_tree(root, entry=None):
    """Apply the same contract to the source and to the extracted bytes."""
    root = root.absolute()
    playlist = _document(root, "jarvis.forge.yaml", "playlist")
    if entry and any(playlist[k] != entry[k] for k in ("name", "revision")):
        _reject("revision", "The catalog and playlist identities differ.", "jarvis.forge.yaml")
    draft = compile_target(root, cwd=root)
    if not draft["ok"]:
        _reject("invalid", "The playlist contains missing or invalid records.", "jarvis.forge.yaml")
    # Presentation travels with the catalog, outside the executable input tree.
    allowed = {"jarvis.forge.yaml"}
    if (root / "report.yaml").is_file():
        _contained_file(root, "report.yaml")
        allowed.add("report.yaml")
    covers = [playlist.get("cover")]
    for path in (root / "bin").glob("*.yaml"):
        card = _document(root, f"bin/{path.name}", "record")
        covers.append(card.get("cover"))
        for plan in card["plans"]:
            compile_target(path, plan=plan, cwd=root)
    for cover in filter(None, covers):
        _contained_file(root, cover)
        allowed.add(cover)
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if relative.as_posix() not in allowed and relative.parts[0] not in _ROOTS:
            if path.is_dir() and any(name.startswith(relative.as_posix() + "/") for name in allowed):
                continue
            _reject("escape", "Undeclared file in the project.", relative.as_posix())


def _index(catalog: Path) -> list[dict]:
    path = catalog / "index.json"
    if not path.is_file():
        raise VerificationError([Diagnostic(
            "catalog.missing", "The local catalog has no index.json.", Location(str(catalog.name), 1, 1),
        )])
    try:
        document = strict_loads(path.read_text(encoding="utf-8"))
        projects = document["projects"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise VerificationError([Diagnostic(
            "catalog.invalid", f"Catalog index is not usable: {exc}", Location("index.json", 1, 1),
        )]) from exc
    if not isinstance(projects, list):
        _reject("invalid", "Catalog projects must be a list.", "index.json")
    seen = set()
    for item in projects:
        fields = ("name", "origin", "revision", "digest", "archive", "manifest")
        if (not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k] for k in fields)
                or not _NAME.fullmatch(item["name"])):
            _reject("invalid", "Invalid catalog entry.", "index.json")
        name = item.get("name")
        if name in seen:
            raise VerificationError([Diagnostic(
                "catalog.conflict",
                f"Catalog name {name!r} is published more than once.",
                Location("index.json", 1, 1),
            )])
        seen.add(name)
    return projects


def _entry(catalog: Path, name: str) -> dict:
    matches = [item for item in _index(catalog) if item.get("name") == name]
    if not matches:
        raise VerificationError([Diagnostic(
            "catalog.missing", f"Catalog has no project {name!r}.", Location("index.json", 1, 1),
        )])
    return matches[-1]


def _contained_file(root: Path, relative: str) -> Path:
    parts = relative_parts(relative)
    if parts is None:
        raise VerificationError([Diagnostic(
            "catalog.escape", f"Catalog path {relative!r} leaves the catalog.", Location(relative, 1, 1),
        )])
    path, code = contained(root, relative)
    if code or path is None:
        _reject("escape", "Catalog file is outside its root.", relative)
    if not path.is_file() or path.is_symlink():
        raise VerificationError([Diagnostic(
            "catalog.missing", f"Catalog file {relative!r} is missing.", Location(relative, 1, 1),
        )])
    return path


def _copy_resume(source: Path, target: Path, state_path: Path, origin: str, digest: str) -> None:
    received = 0
    if state_path.is_file():
        try:
            state = strict_loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise VerificationError([Diagnostic(
                "catalog.origin", f"Partial download state is not usable: {exc}", Location(state_path.name, 1, 1),
            )]) from exc
        if not isinstance(state, dict) or type(state.get("received")) is not int or state["received"] < 0:
            _reject("invalid", "Invalid partial download state.", state_path.name)
        if state.get("digest") != digest or state.get("origin") != origin:
            raise VerificationError([Diagnostic(
                "catalog.origin",
                "The partial download belongs to a different catalog origin.",
                Location(state_path.name, 1, 1),
            )])
        received = int(state.get("received") or 0)
    elif target.exists():
        raise VerificationError([Diagnostic(
            "catalog.origin",
            "A partial payload has no matching download state.",
            Location(target.name, 1, 1),
        )])
    total = source.stat().st_size
    if received > total or not target.is_file() or target.stat().st_size < received:
        received = 0
    with source.open("rb") as incoming, target.open("r+b" if target.is_file() else "wb") as outgoing:
        offset = 0
        while offset < received:
            size = min(received - offset, 1024 * 1024)
            if incoming.read(size) != outgoing.read(size):
                received = 0
                break
            offset += size
        outgoing.truncate(received)
        incoming.seek(received)
        outgoing.seek(received)
        while True:
            chunk = incoming.read(1024 * 1024)
            if not chunk:
                break
            outgoing.write(chunk)
            outgoing.flush()
            received += len(chunk)
            _write_fetch(state_path, received, digest, origin)
    if file_digest(target) != digest:
        raise VerificationError([Diagnostic(
            "catalog.digest", "Downloaded bytes do not match the catalog digest.", Location(target.name, 1, 1),
        )])


def _write_fetch(path: Path, received: int, digest: str, origin: str) -> None:
    path.write_text(json.dumps({
        "received": received, "digest": digest, "origin": origin,
    }, sort_keys=True) + "\n", encoding="utf-8")


def _extract(payload: Path, tree: Path) -> None:
    with tarfile.open(payload) as archive:
        for member in archive.getmembers():
            name = member.name[2:] if member.name.startswith("./") else member.name
            if member.issym() or member.islnk() or not member.isfile() and not member.isdir():
                raise VerificationError([Diagnostic(
                    "catalog.escape", f"Archive member {member.name!r} is not a regular file.", Location(member.name, 1, 1),
                )])
            if member.isdir() or not name or name.endswith("/"):
                _reject_relative(name.rstrip("/"))
                if name:
                    (tree / name).mkdir(parents=True, exist_ok=True)
                continue
            _reject_relative(name)
            source = archive.extractfile(member)
            if source is None:
                raise VerificationError([Diagnostic(
                    "catalog.escape", f"Archive member {name!r} has no content.", Location(name, 1, 1),
                )])
            data = source.read()
            _reject_text(name, data)
            destination = tree / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                _reject("invalid", "Duplicate archive file.", name)
            destination.write_bytes(data)


def _verify_tree(tree: Path, files: list[dict]) -> None:
    actual = {}
    for path in tree.rglob("*"):
        if path.is_symlink():
            raise VerificationError([Diagnostic(
                "catalog.escape", "The extracted tree contains a symlink.", Location(path.name, 1, 1),
            )])
        if path.is_file():
            actual[path.relative_to(tree).as_posix()] = file_digest(path)
    expected = {item["path"]: item["sha256"] for item in files}
    if actual != expected:
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        raise VerificationError([Diagnostic(
            "catalog.digest",
            f"Extracted tree does not match its manifest. missing={missing} extra={extra}",
            Location("manifest.json", 1, 1),
        )])


def _load_manifest(path: Path) -> list[dict]:
    try:
        document = strict_loads(path.read_text(encoding="utf-8"))
        files = document["files"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise VerificationError([Diagnostic(
            "catalog.invalid", f"Catalog manifest is not usable: {exc}", Location(path.name, 1, 1),
        )]) from exc
    if (not isinstance(files, list) or not all(isinstance(item, dict) and relative_parts(item.get("path"))
            and isinstance(item.get("sha256"), str) for item in files)
            or len({item["path"] for item in files}) != len(files)):
        _reject("invalid", "Invalid catalog manifest entries.", path.name)
    return files


def _reject_relative(name: str) -> None:
    parts = relative_parts(name) if name else ()
    if name and parts is None:
        raise VerificationError([Diagnostic(
            "catalog.escape", f"Archive path {name!r} leaves the project.", Location(name or "/", 1, 1),
        )])
    if parts and any(p in {".jforge", "runs", "history", ".git", ".ssh"} for p in parts):
        raise VerificationError([Diagnostic(
            "catalog.escape", f"Archive path {name!r} would publish local history.", Location(name, 1, 1),
        )])
    base = parts[-1] if parts else ""
    base = base.lower()
    if base in _SECRET or base.startswith(".env") or base.endswith((".pem", ".key", ".env")):
        raise VerificationError([Diagnostic(
            "catalog.secret", f"Archive path {name!r} looks like a credential.", Location(name, 1, 1),
        )])


def _reject_text(name: str, payload: bytes) -> None:
    if b"\x00" in payload:
        return
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return
    if _ABS.search(text):
        raise VerificationError([Diagnostic(
            "catalog.absolute",
            f"File {name!r} contains a machine path and cannot be published.",
            Location(name, 1, 1),
        )])
