"""Download, verify and cache the files of one Release catalog.

The build and the environment catalogs have their own index, cache and rules.
They share only these steps, so that both treat a download the same way.
"""

from __future__ import annotations

from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from . import __version__
from .downloads import fetch
from .storage import ForgeError, digest, read_json

SHA256 = re.compile("[a-f0-9]{64}")


def download_index(url, file, log, *, rows, kind, command):
    """Download an index and check that this client may use it."""
    fetch(url, file, log)
    index = read_json(file)
    return check_index(index, rows=rows, kind=kind, command=command)


def check_index(index, *, rows, kind, command):
    """Apply the same compatibility rules to staged and downloaded catalogs."""
    if type(index.get("schema_version")) is not int or index["schema_version"] != 1 or not isinstance(index.get(rows), list):
        raise ForgeError(f"Invalid {kind} Release index.")
    requirement = index.get("requires_forge", "")
    if not isinstance(requirement, str):
        raise ForgeError(f"Invalid requires_forge in {kind} Release index.")
    try:
        supported = SpecifierSet(requirement)
    except (InvalidSpecifier, TypeError) as exc:
        raise ForgeError(f"Invalid requires_forge in {kind} Release index.") from exc
    if Version(__version__) not in supported:
        raise ForgeError(
            f"This {kind} catalog requires Jarvis-Forge {requirement}; installed version is {__version__}.",
            hint=f"Upgrade Jarvis-Forge in your selected Python environment and retry {command}.",
        )
    return index


def download_asset(url, file, log, sha256, label):
    """Download one file and compare it with the digest in the index."""
    fetch(url, file, log)
    if digest(file) != sha256:
        raise ForgeError(f"{label[0]} SHA-256 mismatch: {label[1]}", code=1)
    return file


def cache_asset(source, destination, sha256, kind):
    """Put a verified file into the immutable cache; an existing copy must be the same."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ForgeError(f"The {kind} cache must not be a symbolic link: {destination}")
    if destination.exists():
        if digest(destination) != sha256:
            raise ForgeError(f"Modified {kind} cache: {destination}")
        return
    with NamedTemporaryFile(dir=destination.parent, delete=False) as stream:
        staged = Path(stream.name)
    try:
        shutil.copyfile(source, staged)
        if digest(staged) != sha256:
            raise ForgeError(f"{kind.capitalize()} cache copy SHA-256 mismatch: {destination}")
        staged.replace(destination)
    finally:
        staged.unlink(missing_ok=True)


def meets(actual, required):
    """Compare two revisions: dotted numbers by value, anything else only by equality."""
    number = re.compile(r"\d+(?:\.\d+)*")
    actual, required = str(actual), str(required)
    if not (number.fullmatch(actual) and number.fullmatch(required)):
        return actual == required
    left, right = ([int(part) for part in text.split(".")] for text in (actual, required))
    length = max(len(left), len(right))
    return left + [0] * (length - len(left)) >= right + [0] * (length - len(right))
