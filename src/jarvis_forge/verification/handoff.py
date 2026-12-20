"""Static project inventory, reviewed copies and portable CI pins. Never import test code."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from .. import testing
from ..storage import ForgeError
from .identity import canonical, file_digest, seal

_CACHE = {".git", ".jforge", ".forge-home", "node_modules", ".pytest_cache", ".ruff_cache", ".mypy_cache", "__pycache__", ".venv"}
_CONFIG = {"pyproject.toml", "setup.cfg", "setup.py", "tox.ini", "pytest.ini", "MANIFEST.in",
           "Pipfile", "Jenkinsfile", ".gitlab-ci.yml", ".pre-commit-config.yaml"}


def _kind(path):
    if path.name.endswith((".pyc", ".pyo")) or path.name == ".DS_Store":
        return None
    if path.parts[:2] == (".github", "workflows") or path.name in {"Jenkinsfile", ".gitlab-ci.yml"}:
        return "ci"
    if path.name in _CONFIG:
        return "packaging"
    if path.suffix == ".lock" or path.name.startswith(("requirements", "constraints")):
        return "dependencies"
    if path.name == "conftest.py":
        return "fixture"
    if len(path.parts) > 1 and path.parts[0] not in {"tests", "test"}:
        return None
    if path.match("test_*.py") or path.match("*_test.py"):
        return "test"
    if "tests" in path.parts or "test" in path.parts:
        return "helper" if path.suffix == ".py" else "input"
    return None


def _git(root, *args):
    p = subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args],
                       capture_output=True, timeout=60)
    if p.returncode:
        raise ForgeError(f"Cannot inventory Git checkout {root}.")
    return p.stdout.decode("utf-8")


def _inspect(path):
    tree = ast.parse(path.read_bytes(), filename=path.name)
    names, imports, keys, checks = [], set(), set(), []
    for item in ast.walk(tree):
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_"):
            names.append(item.name)
        if isinstance(item, ast.ImportFrom):
            imports.add("." * item.level + (item.module or ""))
        if isinstance(item, ast.Import):
            imports.update(alias.name for alias in item.names)
        if isinstance(item, ast.Assert):
            checks.append(item.lineno)
        if isinstance(item, ast.Call):
            name = ast.unparse(item.func)
            if name in {"pytest.raises", "pytest.warns", "unittest.expectedFailure"} or ".assert" in name:
                checks.append(item.lineno)
            if name in {"os.getenv", "os.environ.get", "environ.get"} and item.args:
                key = item.args[0]
                if isinstance(key, ast.Constant) and isinstance(key.value, str):
                    keys.add(key.value)
        if isinstance(item, ast.Subscript) and ast.unparse(item.value) in {"os.environ", "environ"}:
            if isinstance(item.slice, ast.Constant) and isinstance(item.slice.value, str):
                keys.add(item.slice.value)
    return {"functions": names, "imports": sorted(imports), "environment_keys": sorted(keys),
            "assertion_lines": sorted(checks)}


def _files(root):
    for base, folders, files in os.walk(root, onerror=_failed_walk):
        here = Path(base)
        for name in sorted(folders[:]):
            if name in _CACHE or (here == root and name not in {"test", "tests", ".github"}):
                folders.remove(name)
            elif (here / name).is_symlink():
                folders.remove(name)
                yield here / name
        for name in files:
            yield here / name


def _failed_walk(error):
    raise error


def inventory(root):
    root = Path(root).resolve()
    if not root.is_dir():
        raise ForgeError(f"Choose an existing source directory: {root}.")
    tracked, changed, commit = set(), set(), None
    if (root / ".git").exists():
        tracked = set(_git(root, "ls-files", "-z").split("\0"))
        commit = _git(root, "rev-parse", "HEAD").strip()
        changed = set(_git(root, "diff", "--no-ext-diff", "--name-only", "-z", "HEAD").split("\0"))
    issues, files, cards, covered = [], {}, [], set()
    for candidate in ("tests/checker.yaml", "tests/jforge-tests.yaml"):
        path = root / candidate
        if not path.exists() or path.is_symlink() or path.parent.is_symlink():
            continue
        try:
            card = testing.load_card(path)
            if Path(card["project"]) != root:
                raise ForgeError("Review the external subject separately.")
            gate = testing.select(card, profile="acceptance")["ids"]
            groups = {k: {"files": testing.group_files(card, g), "skip_allow": g.get("skip_allow", []),
                          "markers": g.get("markers")} for k, g in card["groups"].items()}
            covered.update(f for k in gate if k in groups for f in groups[k]["files"])
            cards.append({"file": candidate, "id": card["id"], "profiles": card["profiles"],
                          "groups": groups, "acceptance": gate, "checks": list(card["checks"])})
            testing.validate(path)
        except (ForgeError, ValueError, OSError) as exc:
            issues.append(f"{candidate}: {exc}")
    if not cards:
        issues.append("No complete acceptance selection was found.")
    for path in sorted(_files(root)):
        rel = path.relative_to(root)
        kind = _kind(rel)
        name = rel.as_posix()
        if not kind and not (path.is_symlink() and rel.parts[0] in {"test", "tests", ".github"}):
            continue
        if path.is_symlink() or not path.is_file():
            issues.append(f"Review linked or special input: {name}.")
            continue
        state = "unversioned" if not commit else "local" if name not in tracked else (
            "modified" if name in changed else "tracked")
        info = {"kind": kind, "state": state, "sha256": file_digest(path)}
        if path.suffix == ".py" and kind in {"test", "fixture", "helper"}:
            try:
                info.update(_inspect(path))
            except (ValueError, SyntaxError, UnicodeError):
                issues.append(f"Review unparsed source: {name}.")
        if kind == "test" and name not in covered:
            issues.append(f"Outside the acceptance groups: {name}.")
        if kind in {"ci", "packaging"}:
            info["references"] = [i for i, s in enumerate(path.read_text(errors="replace").splitlines(), 1)
                                  if any(k in s for k in ("pytest", "jforge test", "tests/", "jforge bench"))]
        files[name] = info
    for name in sorted(tracked - set(files)):
        if (name and ("/" not in name or name.startswith(("tests/", "test/", ".github/")))
                and _kind(Path(name)) and not (root / name).exists()):
            issues.append(f"Tracked file missing: {name}.")
    return seal({"schema": "jforge.handoff/1", "source": root.name, "commit": commit,
                 "files": files, "cards": cards, "review": issues, "accepted": False})


def audit(root, *, out=None, expected=None):
    """Only copy an explicitly reviewed snapshot, never publish it in place."""
    root = Path(root).resolve()
    data = inventory(root)
    if expected is not None and expected != data["digest"]:
        raise ForgeError("Source inventory changed. Review the current digest.")
    if out is None:
        return data
    if not expected:
        raise ForgeError("Review the source inventory first. Pass its --digest to save a copy.")
    dest = Path(out).absolute()
    if dest.exists() or dest.is_symlink() or dest.resolve().is_relative_to(root):
        raise ForgeError("Use a new external directory outside the source checkout.")
    if any("linked or special input" in item or "Tracked file missing" in item for item in data["review"]):
        raise ForgeError("Review missing inputs and links before saving a copy.")
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "snapshot"
        stage.mkdir(mode=0o700)
        for name, item in data["files"].items():
            target = stage / "source" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            source = root / name
            if source.resolve() != source or not source.is_file():
                raise ForgeError(f"Source path changed: {name}.")
            shutil.copy2(source, target)
            if file_digest(target) != item["sha256"]:
                raise ForgeError(f"Changed during copy: {name}.")
        if inventory(root)["digest"] != expected:
            raise ForgeError("Inventory changed during the copy.")
        (stage / "metadata.json").write_text(canonical(data) + "\n", encoding="utf8")
        if dest.exists() or dest.is_symlink():
            raise ForgeError("The handoff destination is occupied.")
        stage.rename(dest)
    return data


def pin(target, plan):
    """Compute the same identity in different clean directories, excluding runtime data."""
    from .gates import _manifest

    path = Path(target).absolute()
    if path.is_dir():
        path = path / "jarvis.forge.yaml"
    if path.is_symlink() or not path.is_file() or path.name != "jarvis.forge.yaml":
        raise ForgeError("Select a complete jarvis.forge.yaml project for a CI pin.")
    if plan not in {"acceptance", "release"}:
        raise ForgeError("Choose acceptance or release for the CI pin.")
    files = {path.name: file_digest(path)}
    for name in ("bin", "modules", "data", "deps"):
        folder = path.parent / name
        if folder.is_symlink():
            raise ForgeError(f"Linked input directory {name}.")
        for item in sorted(folder.rglob("*")):
            if item.is_symlink() or not (item.is_file() or item.is_dir()):
                raise ForgeError(f"Expected regular project inputs: {item}.")
            if item.is_file():
                files[item.relative_to(path.parent).as_posix()] = file_digest(item)
    return seal({"schema": "jforge.scope/1", "plan": plan,
                 "members": _manifest(path, plan), "files": files})
