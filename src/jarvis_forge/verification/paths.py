"""Project-relative paths. Symlinks may not leave the project root."""

from __future__ import annotations

import os
from pathlib import Path

from .errors import Diagnostics, Location


def relative_parts(value: object) -> tuple[str, ...] | None:
    """Return lexical parts, or None when the text is not a safe relative path."""
    if not isinstance(value, str) or not value or "\x00" in value or "\\" in value or value.startswith("/"):
        return None
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return tuple(parts)


def contained(root: Path, value: str) -> tuple[Path | None, str | None]:
    """Resolve ``value`` under ``root``.

    The result is ``(path, None)`` when the lexical path stays inside the
    project. A symlink is followed only when its target also stays inside.
    Missing tails are allowed. The error code is ``path.invalid`` or
    ``path.symlink``.
    """
    parts = relative_parts(value)
    if parts is None:
        return None, "path.invalid"
    try:
        root_real = root.resolve()
    except OSError:
        return None, "path.invalid"
    current = root
    for part in parts:
        if current.exists() and not current.is_dir():
            return None, "path.invalid"
        current = current / part
        if _link_escapes(current, root_real):
            return None, "path.symlink"
    if _link_escapes(current, root_real):
        return None, "path.symlink"
    return current, None


def reject_path(diagnostics: Diagnostics, root: Path, value: object, location: Location | None,
                *, label: str) -> Path | None:
    if not isinstance(value, str):
        diagnostics.add("path.invalid", f"{label} must be a relative path.", location)
        return None
    path, code = contained(root, value)
    if code == "path.invalid":
        diagnostics.add("path.invalid", f"{label} must stay inside the project: {value!r}.", location)
        return None
    if code == "path.symlink":
        diagnostics.add("path.symlink", f"{label} follows a symlink outside the project: {value!r}.", location)
        return None
    return path


def opens_inside(root: Path, path: Path) -> str | None:
    """Return an error code when following ``path`` would leave ``root``.

    The check uses lexical components and symlink targets. It does not read
    file bytes. A cyclic link is ``path.symlink``. A NUL or an escaped
    component is ``path.invalid``. Missing tails are allowed.
    """
    try:
        text = path.as_posix()
    except ValueError:
        return "path.invalid"
    if "\x00" in text or "\x00" in str(root):
        return "path.invalid"
    try:
        relative = path.absolute().relative_to(root.absolute())
    except (OSError, RuntimeError, ValueError):
        return "path.invalid"
    if any(part in {".."} or "\x00" in part for part in relative.parts):
        return "path.invalid"
    try:
        root_real = root.resolve()
    except (OSError, RuntimeError):
        return "path.invalid"
    current = root
    for part in relative.parts:
        if current.exists() and not current.is_dir() and not current.is_symlink():
            return "path.invalid"
        current = current / part
        if _link_escapes(current, root_real):
            return "path.symlink"
    if current.exists() or current.is_symlink():
        if _link_escapes(current, root_real):
            return "path.symlink"
    return None


def _link_escapes(path: Path, root_real: Path) -> bool:
    """Whether following ``path`` leaves ``root_real`` or loops.

    ``Path.resolve`` without ``strict`` returns a cyclic link unchanged, so a
    cycle has to be detected from link identities before the target is judged.
    A symlink whose final target is missing stays inside when its lexical path
    does.
    """
    if not path.is_symlink() and not path.exists():
        return False
    if _symlink_cycle(path):
        return True
    try:
        target = path.resolve()
    except (OSError, RuntimeError):
        return bool(path.is_symlink())
    try:
        return target != root_real and not target.is_relative_to(root_real)
    except (OSError, RuntimeError, ValueError):
        return True


def _symlink_cycle(path: Path) -> bool:
    seen: set[tuple[int, int]] = set()
    current = path
    while True:
        try:
            is_link = current.is_symlink()
        except OSError:
            return True
        if not is_link:
            return False
        try:
            stat = current.lstat()
        except OSError:
            return True
        key = (stat.st_dev, stat.st_ino)
        if key in seen or len(seen) > 40:
            return True
        seen.add(key)
        try:
            raw = os.readlink(current)
        except OSError:
            return True
        if "\x00" in raw:
            return True
        nxt = Path(raw)
        if not nxt.is_absolute():
            nxt = current.parent / nxt
        current = nxt


def prefix_entry(value: object) -> bool:
    """Whether ``value`` is a relative entry that stays inside its prefix."""
    return relative_parts(value) is not None
