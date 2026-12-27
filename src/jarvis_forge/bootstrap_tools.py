"""Only host bootstrap tools may cross the boundary between profile stores."""

from contextlib import contextmanager
import os
from pathlib import Path
import sys
import sysconfig

from .package_operations import _inside
from .paths import directory_lock, object_path, semantic_name
from .scope_cleanup import owned
from .scope_locks import owner_root
from .storage import ForgeError, ForgeHome, digest, file_record, read_json, unchanged, write_json
from .unified_profiles import host


def profile(scope):
    """Resolve a registered scope without treating an arbitrary tools/ as shared."""
    root = owner_root(scope)
    if root.parent.name != "profiles":
        return None
    base = ForgeHome(root.parent.parent)
    owner = ForgeHome(root)
    _inside(base, scope.root)
    if owned(base, owner) and (scope == owner or owned(base, scope)):
        return owner
    return None


def _controller():
    return {
        "executable": sys.executable,
        "sha256": digest(Path(sys.executable)),
        "prefix": sys.prefix,
        "base_prefix": sys.base_prefix,
        "version": list(sys.version_info[:3]),
        "abi": sysconfig.get_config_var("SOABI"),
    }


@contextmanager
def provision(owner, source):
    """Hold one lock from input validation through installation and publication."""
    parent = _inside(owner, owner.root / "bootstrap")
    name = source["name"]
    with directory_lock(parent, f".{name}.lock"):
        identity = {"source": source, "version": source["version"], "controller": _controller(), "host": host()}
        _inside(owner, parent / semantic_name(name, source["version"]) / "metadata.json")
        yield object_path(parent, name, identity, create=True)


def _payload(store):
    """Include native receipts and loadable files, excluding mutable Spack DB state."""
    if not store.is_dir():
        return
    for prefix in store.iterdir():
        if prefix.name.startswith("."):
            continue
        if prefix.is_symlink():
            raise ForgeError(f"Bootstrap prefix must not be a symbolic link: {prefix}")
        for item in (".spack/spec.json", "bin", "lib", "lib64", "libexec"):
            root = prefix / item
            if root.is_symlink() or root.is_file():
                yield root
            elif root.is_dir():
                for path in root.rglob("*"):
                    if "__pycache__" not in path.parts and (path.is_symlink() or path.is_file()):
                        yield path


def _inventory(store, saved):
    files = {}
    for path in _payload(store):
        name = str(path.relative_to(store))
        previous = saved.get(name)
        if path.is_symlink():
            current = {"link": os.readlink(path)}
        elif previous and "sha256" in previous and unchanged(path, previous):
            current = previous
        else:
            current = file_record(path)
        if previous is not None and current != previous:
            raise ForgeError(f"Bootstrap tool changed: {path}")
        files[name] = current
    if missing := saved.keys() - files.keys():
        raise ForgeError(f"Missing bootstrap tool: {store / min(missing)}")
    return files


@contextmanager
def solver_store(owner, engine):
    """Validate existing payloads before Spack can load them, then seal additions."""
    with provision(owner, engine) as directory:
        store = _inside(owner, directory / "store")
        receipt = _inside(owner, directory / "files.json")
        saved = read_json(receipt) if receipt.exists() else {}
        if extra := _inventory(store, saved).keys() - saved.keys():
            raise ForgeError(f"Unexpected bootstrap tool: {store / min(extra)}")
        yield store
        files = _inventory(store, saved)
        if files != saved or not receipt.exists():
            write_json(receipt, files)
