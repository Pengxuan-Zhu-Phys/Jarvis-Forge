"""Read one distribution without importing its modules or changing Python.

The controller starts this file in the current interpreter and passes a
project prefix on stdin. Only files owned by a distribution at that prefix are considered.
"""

from __future__ import annotations

import ast
import hashlib
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.metadata import distributions
import json
from pathlib import Path
import sys
from urllib.parse import unquote, urlparse


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _owned(prefix, dist, names):
    """Prefer RECORD. Legacy distributions may only have top_level.txt."""
    if dist.files is not None:
        paths = [Path(dist.locate_file(f)) for f in dist.files]
    else:
        paths = []
        for name in names:
            if name.isidentifier():
                paths.append(prefix / f"{name}.py")
                paths.extend((prefix / name).rglob("*"))
    modules, rows = {}, []
    for path in sorted(set(paths)):
        if not path.is_file() or path.suffix == ".pyc" or "__pycache__" in path.parts:
            continue
        if not path.resolve().is_relative_to(prefix) or ".." in path.parts:
            continue  # Generated launchers may be outside site-packages.
        relative = path.relative_to(prefix)
        rows.append((relative.as_posix(), _digest(path)))
        for suffix in [".py", *EXTENSION_SUFFIXES]:
            if path.name.endswith(suffix):
                parts = [*relative.parts[:-1], path.name[:-len(suffix)]]
                if parts[-1] == "__init__":
                    parts.pop()
                if parts and all(part.isidentifier() for part in parts):
                    modules[".".join(parts)] = path
                break
    return modules, rows


def _entry_exists(entry, modules):
    path = modules.get(entry.module)
    if not path or not entry.attr:
        return False
    if path.suffix != ".py":
        return True
    # Check the exported root without importing potentially executable code.
    root = entry.attr.split(".", 1)[0]
    for node in ast.parse(path.read_bytes()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == root:
            return True
        if isinstance(node, (ast.ImportFrom, ast.Import)):
            if any((alias.asname or alias.name.split(".")[0]) == root for alias in node.names):
                return True
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == root for t in node.targets):
            return True
    return False


def probe(request: dict) -> dict:
    prefix = Path(request["prefix"]).resolve()
    matches = list(distributions(name=request["name"], path=[str(prefix)]))
    if len(matches) != 1:
        return {"found": False, "message": "Expected exactly one matching local distribution."}
    dist = matches[0]
    raw = dist.read_text("direct_url.json")
    direct = json.loads(raw) if raw else {}
    editable = bool((direct.get("dir_info") or {}).get("editable"))
    url = direct.get("url") or ""
    outside = False
    if url.startswith("file:"):
        target = Path(unquote(urlparse(url).path))
        try:
            outside = not target.resolve().is_relative_to(prefix.resolve())
        except (OSError, ValueError):
            outside = True
    names = (dist.read_text("top_level.txt") or "").split()
    owned, rows = _owned(prefix, dist, names)
    modules = sorted(owned)
    entries = sorted(item.name for item in dist.entry_points
                     if item.group == "console_scripts" and _entry_exists(item, owned))
    metadata = {file: dist.read_text(file) for file in (
        "METADATA", "top_level.txt", "entry_points.txt", "direct_url.json", "RECORD",
    )}
    digest = hashlib.sha256(json.dumps([rows, metadata], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    origin = Path(str(dist.locate_file(""))).resolve()
    try:
        relative = origin.relative_to(prefix.resolve()).as_posix()
    except ValueError:
        relative = ""
        outside = True
    return {
        "found": True,
        "name": dist.metadata["Name"],
        "version": dist.version,
        "editable": editable,
        "entries": entries,
        "modules": modules,
        "origin": relative,
        "digest": digest,
        "direct_url": url,
        "outside": outside,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(probe(json.load(sys.stdin))))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
