"""Locate a playlist, a record file or a short record name.

An explicit path does not walk upward. A short name walks from the working
directory to the nearest ``jarvis.forge.yaml`` and stops at a Git or HEP
project boundary. Jarvis-Books Docs/Jarvis-Forge/RECORD_DESIGN.md section 2.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .errors import Diagnostics, Location
from .paths import opens_inside


@dataclass(frozen=True)
class Target:
    kind: str
    root: Path
    path: Path
    logical: str


def locate(target: str | Path, cwd: Path | None, diagnostics: Diagnostics) -> Target | None:
    """Resolve ``target``. Returns ``None`` when a diagnostic was recorded."""
    base = Path.cwd() if cwd is None else Path(cwd)
    text = str(target)
    if _is_short_name(text):
        return _short_name(text, base, diagnostics)
    raw = Path(text)
    if not raw.is_absolute():
        raw = base / raw
    if "\x00" in text:
        diagnostics.add("path.invalid", "Path is not usable.", _here("path"))
        return None
    try:
        lexical = raw.absolute()
    except (OSError, ValueError):
        diagnostics.add("path.invalid", "Path is not usable.", _here(text))
        return None
    try:
        is_directory = lexical.is_dir()
        is_file = lexical.is_file()
    except (OSError, ValueError):
        diagnostics.add("path.invalid", "Path is not usable.", _here(lexical.name))
        return None
    if lexical.is_symlink():
        # A cyclic link is not a file. Classify it before reporting a read error.
        root, logical, message = _file_owner(lexical)
        if _outside(root, lexical, diagnostics, message, logical):
            return None
    if is_directory:
        return _directory(lexical, diagnostics)
    if lexical.name == "jarvis.forge.yaml":
        if not is_file:
            diagnostics.add("project.missing", "jarvis.forge.yaml is not a file.", _here("jarvis.forge.yaml"))
            return None
        root = lexical.parent
        if _outside(root, lexical, diagnostics, "Playlist symlink leaves the project.", "jarvis.forge.yaml"):
            return None
        return Target("playlist", root, lexical, "jarvis.forge.yaml")
    if not is_file:
        diagnostics.add("yaml.read", f"Cannot read YAML file: {lexical.name}.", _here(lexical.name))
        return None
    root, logical, message = _file_owner(lexical)
    if _outside(root, lexical, diagnostics, message, logical):
        return None
    return Target("record", root, lexical, logical)


def _file_owner(lexical: Path) -> tuple[Path, str, str]:
    if lexical.name == "jarvis.forge.yaml":
        return lexical.parent, "jarvis.forge.yaml", "Playlist symlink leaves the project."
    if lexical.parent.name == "bin":
        return lexical.parent.parent, f"bin/{lexical.name}", "Record symlink leaves the project."
    return lexical.parent, lexical.name, "Record symlink leaves the project."


def _directory(path: Path, diagnostics: Diagnostics) -> Target | None:
    playlist = path / "jarvis.forge.yaml"
    hep = path / "jarvis.project.yaml"
    if playlist.is_symlink() or playlist.is_file():
        if _outside(path, playlist, diagnostics, "Playlist symlink leaves the project.", "jarvis.forge.yaml"):
            return None
    if playlist.is_file():
        return Target("playlist", path, playlist, "jarvis.forge.yaml")
    if hep.is_file():
        diagnostics.add(
            "project.hep",
            "This directory has a HEP project file and no jarvis.forge.yaml.",
            _here("jarvis.project.yaml"),
        )
        return None
    diagnostics.add("project.missing", "No jarvis.forge.yaml in this directory.", _here("jarvis.forge.yaml"))
    return None


def _short_name(name: str, cwd: Path, diagnostics: Diagnostics) -> Target | None:
    if not cwd.is_dir():
        diagnostics.add("project.missing", "The working directory is not a directory.", _here(name))
        return None
    found = _walk(cwd)
    if found is None:
        diagnostics.add("project.missing", "No jarvis.forge.yaml above the working directory.", _here(name))
        return None
    root, reason = found
    if reason == "hep":
        diagnostics.add(
            "project.hep",
            "Search stopped at a HEP project that has no jarvis.forge.yaml.",
            _here("jarvis.project.yaml"),
        )
        return None
    if reason != "forge":
        diagnostics.add("project.missing", "Search stopped at a repository boundary.", _here(name))
        return None
    filename = name if name.endswith(".yaml") else f"{name}.yaml"
    path = root / "bin" / filename
    logical = f"bin/{filename}"
    if path.is_symlink() and _outside(root, path, diagnostics, "Record symlink leaves the project.", logical):
        return None
    if not path.is_file():
        diagnostics.add("project.short-name", f"No record named {filename!r} under bin/.", _here(logical))
        return None
    if _outside(root, path, diagnostics, "Record symlink leaves the project.", logical):
        return None
    return Target("record", root, path, logical)


def _walk(start: Path) -> tuple[Path, str] | None:
    current = start.absolute()
    for directory in [current, *current.parents]:
        if (directory / "jarvis.forge.yaml").is_file():
            return directory, "forge"
        if (directory / "jarvis.project.yaml").is_file():
            return directory, "hep"
        if (directory / ".git").exists():
            return directory, "git"
    return None


def _is_short_name(text: str) -> bool:
    if not text or "/" in text or text.startswith("."):
        return False
    # The playlist file is a project entry, not a record under bin/.
    if text == "jarvis.forge.yaml":
        return False
    return True


def _outside(root: Path, path: Path, diagnostics: Diagnostics, symlink_message: str, logical: str) -> bool:
    code = opens_inside(root, path)
    if code is None:
        return False
    if code == "path.symlink":
        diagnostics.add("path.symlink", symlink_message, _here(logical))
    else:
        diagnostics.add("path.invalid", "Path is not inside the project.", _here(logical))
    return True


def _here(path: str) -> Location:
    return Location(path, 1, 1)
