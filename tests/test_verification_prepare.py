"""Read-only preparation plans for a compiled verification closure.

Profiles, environments, and package prefixes are temporary fixtures. These
tests do not install software, call a native solver, or read a developer home.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import sysconfig
import textwrap

import pytest

from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeHome
from jarvis_forge.verification import VerificationError, compile_target, create_local_project
from jarvis_forge.verification.commands import check_target, run_command, validate_target
from jarvis_forge.verification.preparation import plan_preparation


def test_bundle_evidence_keeps_member_identity_and_version_separate(tmp_path):
    from jarvis_forge.verification.preparation import ServiceInventory, _declaration, _prove
    from jarvis_forge.verification.subject import Requirement

    def app(**detail):
        return Requirement("app", "utilities", "bin/demo.yaml", "demo", detail)

    root = {"name": "tool", "hash": "native-id", "version": "2.3", "prefix": str(tmp_path)}
    bundle = {"name": "utilities", "run_id": "0001-build", "recipe_sha256": "a" * 64,
              "requests": [{"name": "tool", "hash": "native-id"}], "nodes": [root]}

    def prove(*items, bundles=None):
        return _prove([], items, {"resolved": {"bundles": [bundle] if bundles is None else bundles}})

    member = app(kind="app", package="tool", version=">=2")
    declaration = _declaration("demo", str(tmp_path / "demo.yaml"), [], [app(), member], [], None,
                               inventory=ServiceInventory())
    assert not declaration.recipe.apps[0]["version"]
    proven, missing = prove(app(), member)
    assert not missing and proven[1]["binding"]["prefix"] == str(tmp_path)
    for item in (app(version="2.3"), app(kind="app"), app(entry="bin/tool"),
                 app(package="other"), app(package="tool", version=">=3")):
        assert prove(item) == ([], ["utilities"])
    for invalid in ({"run_id": ""}, {"recipe_sha256": ""}, {"requests": []},
                    {"requests": [{"name": "tool", "hash": "other"}]},
                    {"nodes": [dict(root, prefix=str(tmp_path / "missing"))]}):
        assert prove(app(), bundles=[{**bundle, **invalid}]) == ([], ["utilities"])
    assert prove(app(), bundles=[bundle, bundle]) == ([], ["utilities"])


def _text(body: str) -> str:
    return textwrap.dedent(body).lstrip("\n")


def _write(root: Path, relative: str, body: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_text(body), encoding="utf-8")
    return path


def _forge(path: Path) -> ForgeHome:
    return ForgeHome(Path(path))


def _compile(project: Path, relative: str, plan=None):
    return compile_target(project / relative, plan=plan, cwd=project)


def _prepare(draft, project: Path, home: Path, **kwargs):
    return plan_preparation(draft, project=project, home=_forge(home), **kwargs)


def _names(plan, kind=None, action=None):
    rows = plan["actions"]
    if kind is not None:
        rows = [item for item in rows if item["kind"] == kind]
    if action is not None:
        rows = [item for item in rows if item["action"] == action]
    return [item["name"] for item in rows]


def _one(plan, **match):
    found = [
        item for item in plan["actions"]
        if all(item.get(key) == value for key, value in match.items())
    ]
    assert len(found) == 1, plan["actions"]
    return found[0]


def _executable(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(root: Path):
    if not root.exists():
        return []
    rows = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            rows.append((relative, "link", os.readlink(path)))
        elif path.is_file():
            rows.append((relative, "file", path.read_bytes()))
        else:
            rows.append((relative, "dir", None))
    return rows


def _host():
    from jarvis_forge.unified_profiles import host

    return host()


def _profile(home: Path, name: str, *, status="ready", target=None, version=None, abi=None, backend=True):
    current = _host()
    root = home / "profiles" / name
    root.mkdir(parents=True, exist_ok=True)
    facts = {
        "executable": sys.executable,
        "version": version or sys.version.split()[0],
        "abi": sysconfig.get_config_var("SOABI") or "" if abi is None else abi,
    }
    if abi is not None:
        facts["abi"] = abi
    if version is not None:
        facts["version"] = version
    (root / "metadata.json").write_text(json.dumps({
        "schema_version": 3,
        "kind": "profile",
        "model": "builtin-profile/1",
        "id": name,
        "preset": name,
        "backend": "homebrew",
        "status": status,
        "host": current,
        "target": current["machine"] if target is None else target,
        "python": facts,
    }), encoding="utf-8")
    if backend:
        activation = root / "activate.sh"
        activation.write_text("return 0\n", encoding="utf-8")
        (root / "homebrew.json").write_text("{}\n", encoding="utf-8")
        (root / "packages.json").write_text(json.dumps({
            "homebrew": {"roots": [], "packages": []},
            "activation": str(activation),
        }), encoding="utf-8")
    return root


def _selection(home: Path, name: str) -> Path:
    from jarvis_forge.unified_profiles import _host_id

    current = _host()
    path = home / "profiles" / "selection.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": 3,
        "hosts": {_host_id(current): {"id": name, "host": current, "environment": None}},
    }) + "\n", encoding="utf-8")
    return path


class Scripted:
    """Stand-in for the read-only half of env_service. It never installs."""

    def __init__(self, *, row=None, report=None, visible=None, prefixes=None, unmet_rows=None, allow_plan=False):
        self.row = {"installed": False, "ready": False, "problems": []} if row is None else row
        self.report = report
        self.visible_names = visible
        self.prefix_rows = prefixes
        self.unmet_rows = list(unmet_rows or [])
        self.allow_plan = allow_plan
        self.planned = []

    def declare(self, name, origin, **needs):
        from jarvis_forge import env_service

        return env_service.declare(name, origin, **needs)

    def inspect(self, home, profile, target):
        name = getattr(target, "name", None) or str(target)
        if callable(self.row):
            return self.row(name, target)
        return {**self.row, "name": name, "profile": profile.root.name}

    def unmet(self, home, profile, name, target):
        return list(self.unmet_rows)

    def plan(self, home, profile, targets):
        self.planned.append(targets)
        if not self.allow_plan:
            raise AssertionError("environment planner must not run")
        if callable(self.report):
            return self.report(targets)
        if self.report is None:
            raise AssertionError("environment planner must not run")
        return self.report

    def visible(self, home, profile, target):
        return self.visible_names

    def prefixes(self, home, profile, target):
        return self.prefix_rows


def _install_report(targets):
    return {"status": "planned", "dry_run": True, "profile": "alpha",
            "plans": [_install_target(target) for target in targets]}


def _install_target(target):
    name = getattr(target, "name", str(target))
    recipe = getattr(target, "recipe", None)
    packages = [] if recipe is None else [
        {"request": spec, "action": "install", "required_by": [name]}
        for spec in recipe.packages
    ]
    apps = [] if recipe is None else [
        {
            "name": app["name"], "version": app.get("version") or "1.0.0", "action": "build",
            "reason": f"App {app['name']} would be built for this closure.", "required_by": [name],
        }
        for app in recipe.apps
    ]
    return {"name": name, "action": "install", "reason": "The environment is not installed.",
            "packages": packages, "apps": apps}


def _ready_row(prefix: Path, *, apps=None):
    return {
        "installed": True,
        "ready": True,
        "status": "ready",
        "identity": "fixture",
        "problems": [],
        "resolved": {
            "packages": {"nodes": [{"name": "libdemo", "version": "1.2.0", "prefix": str(prefix)}]},
            "bundles": [],
            "apps": list(apps or []),
        },
    }


@pytest.fixture(autouse=True)
def forbid_real_solver(monkeypatch):
    def boom(*_args, **_kwargs):
        raise AssertionError("verification preparation must not call the real environment solver")

    # These synthetic profiles only model the candidate matrix. Real profile
    # verification, activation and receipts are exercised in test_verification_managed.
    monkeypatch.setattr("jarvis_forge.apt_profiles.validate_active", lambda profile: None)
    monkeypatch.setattr("jarvis_forge.env_service.plan", boom)
    monkeypatch.setattr("jarvis_forge.env_service.prepare", boom)
    monkeypatch.setattr("jarvis_forge.env_service.use", boom)
    monkeypatch.setattr("jarvis_forge.env_service.bind", boom)


def test_pure_python_and_external_command_need_no_profile(tmp_path, monkeypatch):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    _write(project, "bin/arithmetic.yaml", """
        schema_version: 1
        kind: record
        name: arithmetic
        revision: "1.0.0"
        title: Integer addition
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          python: {version: ">=3.11"}
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          addition:
            title: Adding one and two
            target: work
        plans:
          check: [addition]
          daily: [addition]
        """)
    binary = _executable(tmp_path / "bin", "demo-cmd")
    _write(project, "bin/external.yaml", """
        schema_version: 1
        kind: record
        name: external
        revision: "1.0.0"
        title: External command
        default: daily
        subject: {id: runtime, kind: command, name: demo-cmd}
        modules:
          work:
            type: command.run
            uses: {program: subject}
            inputs:
              argv: ["ok"]
        cases:
          one:
            title: Run the external command
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    inventory = Scripted()
    python_plan = _prepare(_compile(project, "bin/arithmetic.yaml", "check"), project, home, inventory=inventory)
    assert python_plan["profile"]["status"] == "unneeded"
    assert python_plan["blocked"] is False
    assert python_plan["performed"] is False
    python = _one(python_plan, kind="python", action="reuse")
    assert python["binding"]["executable"]
    assert python["binding"]["version"]
    module = _one(python_plan, kind="module", name="operator", action="reuse")
    assert module["binding"]["origin"]
    assert "install" not in _names(python_plan, action="install")
    original_which = shutil.which
    monkeypatch.setattr(
        "jarvis_forge.verification.preparation.shutil.which",
        lambda command: str(binary) if command == "demo-cmd" else original_which(command),
    )
    command_plan = _prepare(_compile(project, "bin/external.yaml", "check"), project, home, inventory=inventory)
    assert command_plan["profile"]["status"] == "unneeded"
    command = _one(command_plan, kind="command", action="reuse")
    assert command["binding"]["path"] == str(binary)
    assert command["binding"]["digest"] == _digest(binary)
    assert inventory.planned == []
    outcome = check_target(project / "bin" / "arithmetic.yaml", cwd=project, dry_run=True, home=_forge(home), inventory=inventory)
    assert outcome["exit"] == 0
    assert outcome["payload"]["records"][0]["blocked"] is False


def test_satisfied_native_closure_is_reused(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    app_root = tmp_path / "app"
    app_root.mkdir()
    receipt = tmp_path / "receipt.json"
    receipt.write_text("{}\n", encoding="utf-8")
    _write(project, "bin/native.yaml", """
        schema_version: 1
        kind: record
        name: native
        revision: "1.0.0"
        title: Native closure
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
          apps: [demo-app@1.0.0]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    inventory = Scripted(row=_ready_row(prefix, apps=[{
        "name": "demo-app", "version": "1.0.0", "root": str(app_root),
        "artifact_id": "art", "receipt": str(receipt),
    }]))
    plan = _prepare(_compile(project, "bin/native.yaml", "check"), project, home, inventory=inventory)
    assert plan["profile"]["status"] == "unique"
    assert plan["blocked"] is False
    assert _one(plan, kind="package", name="libdemo")["action"] == "reuse"
    assert _one(plan, kind="package", name="libdemo")["binding"]["prefix"] == str(prefix)
    assert _one(plan, kind="app", name="demo-app")["action"] == "reuse"
    assert _one(plan, kind="app", name="demo-app")["binding"]["root"] == str(app_root)
    assert inventory.planned == []
    assert not (home / "profiles" / "selection.json").exists()

    missing = tmp_path / "missing-prefix"
    broken = Scripted(row=_ready_row(missing, apps=[{
        "name": "demo-app", "version": "9.9.9", "root": str(app_root),
        "artifact_id": "art", "receipt": str(receipt),
    }]))
    refused = _prepare(_compile(project, "bin/native.yaml", "check"), project, home, inventory=broken)
    assert refused["blocked"] is True
    assert _one(refused, kind="environment")["code"] == "environment.damaged"
    assert "prefix" in _one(refused, kind="environment")["reason"]
    assert broken.planned == []


def test_profile_resolution_covers_absent_unique_selected_and_ambiguous(tmp_path):
    project = tmp_path / "demo"
    _write(project, "bin/native.yaml", """
        schema_version: 1
        kind: record
        name: native
        revision: "1.0.0"
        title: Native closure
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    draft = _compile(project, "bin/native.yaml", "check")
    empty = tmp_path / "empty"
    absent = _prepare(draft, project, empty, inventory=Scripted())
    assert absent["profile"]["status"] == "absent"
    assert absent["blocked"] is True
    assert "libdemo" in _names(absent, kind="package")
    assert _one(absent, kind="package", name="libdemo")["action"] == "blocked"
    assert _one(absent, kind="package", name="libdemo")["code"] == "profile.absent"

    one = tmp_path / "one"
    _profile(one, "alpha")
    unique = _prepare(draft, project, one, inventory=Scripted(report=_install_report, allow_plan=True))
    assert unique["profile"]["status"] == "unique"
    assert unique["profile"]["name"] == "alpha"
    assert not (one / "profiles" / "selection.json").exists()
    assert _one(unique, kind="package", name="libdemo")["action"] == "install"
    assert unique["blocked"] is False

    chosen = tmp_path / "chosen"
    _profile(chosen, "alpha")
    _profile(chosen, "beta")
    selection = _selection(chosen, "beta")
    before = selection.read_bytes()
    selected = _prepare(draft, project, chosen, inventory=Scripted(report=_install_report, allow_plan=True))
    assert selected["profile"]["status"] == "selected"
    assert selected["profile"]["name"] == "beta"
    assert selection.read_bytes() == before

    many = tmp_path / "many"
    _profile(many, "alpha")
    _profile(many, "beta")
    inventory = Scripted()
    ambiguous = _prepare(draft, project, many, inventory=inventory)
    assert ambiguous["profile"]["status"] == "ambiguous"
    assert ambiguous["blocked"] is True
    assert "alpha" in ambiguous["profile"]["reason"] and "beta" in ambiguous["profile"]["reason"]
    assert inventory.planned == []
    assert not (many / "profiles" / "selection.json").exists()


def test_explicit_profile_and_record_constraint_conflict(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    _profile(home, "beta")
    _write(project, "bin/limited.yaml", """
        schema_version: 1
        kind: record
        name: limited
        revision: "1.0.0"
        title: Limited profile
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          profiles: [alpha]
          packages: [libdemo]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    _write(project, "bin/other.yaml", """
        schema_version: 1
        kind: record
        name: other
        revision: "1.0.0"
        title: Other profile
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          profiles: [beta]
          packages: [libdemo]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    _write(project, "jarvis.forge.yaml", """
        schema_version: 1
        kind: playlist
        name: shared
        revision: "1.0.0"
        title: Two constraints
        records:
          - card: bin/limited.yaml
          - card: bin/other.yaml
        """)
    inventory = Scripted()
    conflict = _prepare(
        _compile(project, "bin/limited.yaml", "check"), project, home,
        profile="beta", inventory=inventory,
    )
    assert conflict["profile"]["status"] == "incompatible"
    assert conflict["profile"]["name"] == "beta"
    assert "alpha" in conflict["profile"]["reason"]
    assert inventory.planned == []
    both = _prepare(_compile(project, "jarvis.forge.yaml"), project, home, inventory=inventory)
    assert both["profile"]["status"] == "incompatible"
    assert "common profile" in both["profile"]["reason"]
    assert inventory.planned == []


def test_cpu_abi_and_python_constraints_reject_a_profile(tmp_path, monkeypatch):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _write(project, "bin/native.yaml", """
        schema_version: 1
        kind: record
        name: native
        revision: "1.0.0"
        title: Native closure
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
          python: {version: ">=3.11"}
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    draft = _compile(project, "bin/native.yaml", "check")
    _profile(home, "alpha", target="not-this-cpu")
    inventory = Scripted()
    cpu = _prepare(draft, project, home, profile="alpha", inventory=inventory)
    assert cpu["profile"]["status"] == "incompatible"
    assert "not-this-cpu" in cpu["profile"]["reason"]
    assert inventory.planned == []

    home2 = tmp_path / "forge-python"
    _profile(home2, "alpha", version="3.8.0")
    python = _prepare(draft, project, home2, profile="alpha", inventory=inventory)
    assert python["profile"]["status"] == "incompatible"
    assert "3.8.0" in python["profile"]["reason"]
    assert ">=" in python["profile"]["reason"]

    home3 = tmp_path / "forge-abi"
    _profile(home3, "alpha", abi="not-the-soabi")
    abi = _prepare(draft, project, home3, profile="alpha", inventory=inventory)
    assert abi["profile"]["status"] == "incompatible"
    assert "not-the-soabi" in abi["profile"]["reason"]
    assert inventory.planned == []

    def _empty_abi(groups):
        if not any(item.kind == "python" for _draft, requirements in groups for item in requirements):
            return None
        return {"executable": sys.executable, "version": "3.13.0", "abi": "", "status": "verified"}

    monkeypatch.setattr("jarvis_forge.verification.preparation._probe_default", _empty_abi)
    unknown = _prepare(draft, project, home3, profile="alpha", inventory=inventory)
    assert unknown["profile"]["status"] == "incompatible"
    assert "cannot be compared" in unknown["profile"]["reason"]

    home4 = tmp_path / "forge-match"
    _profile(home4, "alpha", abi="ignored-without-python")
    _write(project, "bin/packages.yaml", """
        schema_version: 1
        kind: record
        name: packages
        revision: "1.0.0"
        title: Packages only
        default: daily
        subject: {id: runtime, kind: command, name: demo-cmd}
        environment:
          packages: [libdemo]
        tools:
          needed: {kind: package, name: libdemo, version: "1"}
        modules:
          work:
            type: package.inspect
            uses: {package: needed}
        cases:
          one:
            title: Inspect the package
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    matched = _prepare(
        _compile(project, "bin/packages.yaml", "check"), project, home4,
        inventory=Scripted(report=_install_report, allow_plan=True),
    )
    assert matched["profile"]["status"] == "unique"
    assert matched["profile"]["candidates"][0]["compatible"] is True


def test_damaged_backend_record_and_activation_are_blocked(tmp_path):
    project = tmp_path / "demo"
    _write(project, "bin/native.yaml", """
        schema_version: 1
        kind: record
        name: native
        revision: "1.0.0"
        title: Native closure
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    draft = _compile(project, "bin/native.yaml", "check")
    for label, mutate in (
        ("marker", lambda root: (root / "homebrew.json").unlink()),
        ("state", lambda root: (root / "packages.json").unlink()),
        ("activation", lambda root: (root / "activate.sh").unlink()),
        ("status", lambda root: _rewrite_status(root, "broken")),
    ):
        home = tmp_path / label
        root = _profile(home, "alpha")
        mutate(root)
        inventory = Scripted(report=_install_report, allow_plan=True)
        plan = _prepare(draft, project, home, inventory=inventory)
        assert plan["profile"]["candidates"][0]["compatible"] is False, label
        assert plan["blocked"] is True
        assert inventory.planned == [], label

    recorded = tmp_path / "recorded"
    profile = _profile(recorded, "alpha")
    metadata = profile / "envs" / "native-check" / "metadata.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text("{", encoding="utf-8")
    damaged = _prepare(draft, project, recorded, inventory=None)
    assert damaged["blocked"] is True
    assert _one(damaged, kind="environment")["code"] == "environment.damaged"
    assert "native-check" in _one(damaged, kind="environment")["name"]

    activated = tmp_path / "activated"
    _profile(activated, "alpha")
    inventory = Scripted(row={
        "installed": True, "ready": False, "status": "broken", "problems": [
            {"message": "The activation entry is unusable."},
        ],
    })
    entry = _prepare(draft, project, activated, inventory=inventory)
    assert entry["blocked"] is True
    assert "activation entry" in _one(entry, kind="environment")["reason"]
    assert inventory.planned == []


def _rewrite_status(root: Path, status: str) -> None:
    path = root / "metadata.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["status"] = status
    path.write_text(json.dumps(data), encoding="utf-8")


def test_same_named_command_outside_the_environment_does_not_count(tmp_path, monkeypatch):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    outside = _executable(tmp_path / "outside", "demo-cmd")
    inside = _executable(tmp_path / "inside", "demo-cmd")
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    monkeypatch.setattr(
        "jarvis_forge.verification.preparation.shutil.which",
        lambda command: str(outside) if command == "demo-cmd" else (_ for _ in ()).throw(AssertionError(command)),
    )
    _write(project, "bin/command.yaml", """
        schema_version: 1
        kind: record
        name: command-env
        revision: "1.0.0"
        title: Managed command
        default: daily
        subject: {id: runtime, kind: command, name: demo-cmd}
        environment:
          packages: [libdemo]
        modules:
          work:
            type: command.run
            uses: {program: subject}
            inputs:
              argv: ["ok"]
        cases:
          one:
            title: Run the command
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    _write(project, "bin/versioned.yaml", """
        schema_version: 1
        kind: record
        name: versioned
        revision: "1.0.0"
        title: Versioned command
        default: daily
        subject: {id: runtime, kind: command, name: demo-cmd, version: "1.2.0"}
        environment:
          packages: [libdemo]
        modules:
          work:
            type: command.run
            uses: {program: subject}
            inputs:
              argv: ["ok"]
        cases:
          one:
            title: Run the versioned command
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    draft = _compile(project, "bin/command.yaml", "check")
    ready = _ready_row(prefix)
    hidden = _prepare(draft, project, home, inventory=Scripted(row=ready, prefixes=None))
    blocked = _one(hidden, kind="command", name="demo-cmd")
    assert blocked["action"] == "blocked"
    assert blocked["code"] == "command.outside"
    assert str(outside) in blocked["reason"]
    assert "does not count" in blocked["reason"]

    proven = _prepare(
        draft, project, home,
        inventory=Scripted(row=ready, prefixes=[str(inside.parent)]),
    )
    reused = _one(proven, kind="command", name="demo-cmd")
    assert reused["action"] == "reuse"
    assert reused["binding"]["path"] == str(inside)
    assert reused["binding"]["path"] != str(outside)

    versioned = _prepare(
        _compile(project, "bin/versioned.yaml", "check"), project, home,
        inventory=Scripted(row=ready, prefixes=[str(inside.parent)]),
    )
    assert _one(versioned, kind="command")["code"] == "command.unproven"


def test_missing_python_module_is_blocked_without_install(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _write(project, "bin/modules.yaml", """
        schema_version: 1
        kind: record
        name: modules
        revision: "1.0.0"
        title: Python modules
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          python:
            version: ">=3.11"
            modules: [zzz_not_installed]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    _write(project, "bin/old.yaml", """
        schema_version: 1
        kind: record
        name: old-python
        revision: "1.0.0"
        title: Old Python
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          python: {version: "==1.2.3"}
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    plan = _prepare(_compile(project, "bin/modules.yaml", "check"), project, home, inventory=Scripted())
    assert plan["profile"]["status"] == "unneeded"
    interpreter = _one(plan, kind="python")
    assert interpreter["action"] == "reuse"
    assert interpreter["binding"]["executable"]
    missing = _one(plan, kind="module", name="zzz_not_installed")
    assert missing["action"] == "blocked"
    assert missing["code"] == "python.module"
    assert missing["binding"]["executable"] == interpreter["binding"]["executable"]
    assert _one(plan, kind="module", name="operator")["action"] == "reuse"
    assert "install" not in {item["action"] for item in plan["actions"]}

    old = _prepare(_compile(project, "bin/old.yaml", "check"), project, home, inventory=Scripted())
    refused = _one(old, kind="python")
    assert refused["action"] == "blocked"
    assert refused["code"] == "python.version"
    assert refused["binding"]["executable"]
    assert "install" not in {item["action"] for item in old["actions"]}


def test_mutex_and_undeclared_software_are_visible(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    _write(project, "bin/native.yaml", """
        schema_version: 1
        kind: record
        name: native
        revision: "1.0.0"
        title: Native closure
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
          exclude: [banned-app]
          variables: {DEMO_FLAG: "1"}
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    inventory = Scripted(
        row=_ready_row(prefix),
        visible=["libdemo", "banned-app", "secret-lib"],
    )
    plan = _prepare(_compile(project, "bin/native.yaml", "check"), project, home, inventory=inventory)
    reason = _one(plan, kind="environment")["reason"]
    assert plan["blocked"] is True
    assert "banned-app is excluded but visible" in reason
    assert "secret-lib is visible" in reason
    assert "does not declare" in reason
    assert inventory.planned == []


def test_nested_closure_drops_unselected_modules(tmp_path, monkeypatch):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    binary = _executable(tmp_path / "bin", "demo-cmd")
    monkeypatch.setattr(
        "jarvis_forge.verification.preparation.shutil.which",
        lambda command: str(binary) if command == "demo-cmd" else None,
    )
    _write(project, "modules/mid.yaml", """
        schema_version: 1
        kind: module
        name: mid
        revision: "1"
        inputs:
          note: {type: string, required: false}
        tools:
          program: {capability: command, required: true}
        modules:
          run:
            type: command.run
            uses: {program: program}
            inputs:
              argv: ["ok"]
        outputs:
          exit: {type: integer, from: "${run.exit}"}
        """)
    _write(project, "modules/wrap.yaml", """
        schema_version: 1
        kind: module
        name: wrap
        revision: "1"
        inputs:
          note: {type: string, required: false}
        imports:
          mid: {path: modules/mid.yaml, revision: "1"}
        tools:
          program: {capability: command, required: true}
        modules:
          inner:
            type: mid
            uses: {program: program}
        outputs:
          exit: {type: integer, from: "${inner.exit}"}
        """)
    _write(project, "modules/idle.yaml", """
        schema_version: 1
        kind: module
        name: idle
        revision: "1"
        inputs:
          note: {type: string, required: false}
        tools:
          artifact: {capability: package, required: true}
        modules:
          look:
            type: package.inspect
            uses: {package: artifact}
        outputs:
          identity: {type: json, from: "${look.identity}"}
        """)
    _write(project, "bin/nested.yaml", """
        schema_version: 1
        kind: record
        name: nested
        revision: "1.0.0"
        title: Nested command
        default: acceptance
        subject: {id: runtime, kind: command, name: python3}
        imports:
          wrap: {path: modules/wrap.yaml, revision: "1"}
          idle: {path: modules/idle.yaml, revision: "1"}
        tools:
          runner: {kind: command, name: demo-cmd}
          extra: {kind: package, name: unused-lib, version: "1"}
        modules:
          selected:
            type: wrap
            uses: {program: runner}
          other:
            type: idle
            uses: {artifact: extra}
        cases:
          nested:
            title: Nested command
            target: selected
          other:
            title: Unused package
            target: other
        plans:
          check: [nested]
          acceptance: [nested, other]
        """)
    check = _prepare(_compile(project, "bin/nested.yaml", "check"), project, home, inventory=Scripted())
    assert check["profile"]["status"] == "unneeded"
    assert _one(check, kind="command", name="demo-cmd")["action"] == "reuse"
    assert "unused-lib" not in _names(check)
    assert "idle" not in check["records"][0]["modules"]
    acceptance = _prepare(
        _compile(project, "bin/nested.yaml", "acceptance"), project, home, inventory=Scripted(),
    )
    assert "unused-lib" in _names(acceptance, kind="package")
    assert acceptance["blocked"] is True


def test_check_and_acceptance_closures_differ(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    _write(project, "bin/example.yaml", """
        schema_version: 1
        kind: record
        name: example
        revision: "1.0.0"
        title: Two plans
        default: acceptance
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
        tools:
          extra: {kind: app, name: needed-app, version: "1.0.0"}
        modules:
          smoke:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
          full:
            type: package.inspect
            uses: {package: extra}
        cases:
          smoke:
            title: Smoke
            target: smoke
          full:
            title: Full
            target: full
        plans:
          check: [smoke]
          acceptance: [smoke, full]
        """)
    inventory = Scripted(report=_install_report, allow_plan=True)
    check = _prepare(_compile(project, "bin/example.yaml", "check"), project, home, inventory=inventory)
    assert "libdemo" in _names(check, kind="package")
    assert "needed-app" not in _names(check)
    acceptance = _prepare(_compile(project, "bin/example.yaml", "acceptance"), project, home, inventory=inventory)
    assert "libdemo" in _names(acceptance, kind="package")
    assert _one(acceptance, kind="app", name="needed-app")["action"] == "build"


def test_unselected_branch_creates_no_install_demand(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    digest = "ab" * 32
    _write(project, "bin/branch.yaml", f"""
        schema_version: 1
        kind: record
        name: branch
        revision: "1.0.0"
        title: Branches
        default: acceptance
        subject: {{id: runtime, kind: command, name: python3}}
        inputs:
          sample:
            url: https://example.invalid/sample.json
            sha256: {digest}
            media_type: application/json
        tools:
          extra: {{kind: package, name: extra-lib, version: "1"}}
        modules:
          local:
            type: json.select
            inputs:
              value: {{ok: true}}
              pointer: /ok
          remote:
            type: json.select
            inputs:
              document: "${{inputs.sample}}"
              pointer: /ok
          inspect:
            type: package.inspect
            uses: {{package: extra}}
        cases:
          local:
            title: Local value
            target: local
          remote:
            title: Remote document
            target: remote
          inspect:
            title: Extra package
            target: inspect
        plans:
          check: [local]
          acceptance: [local, remote, inspect]
        """)
    inventory = Scripted(report=_install_report, allow_plan=True)
    check = _prepare(_compile(project, "bin/branch.yaml", "check"), project, home, inventory=inventory)
    assert check["profile"]["status"] == "unneeded"
    assert "extra-lib" not in _names(check)
    assert "sample" not in _names(check, kind="resource")
    assert inventory.planned == []
    acceptance = _prepare(_compile(project, "bin/branch.yaml", "acceptance"), project, home, inventory=inventory)
    assert _one(acceptance, kind="resource", name="sample")["action"] == "download"
    assert _one(acceptance, kind="package", name="extra-lib")["action"] == "install"
    assert acceptance["performed"] is False


def test_shared_dependency_is_one_action(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    body = """
        schema_version: 1
        kind: record
        name: {name}
        revision: "1.0.0"
        title: {name}
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        environment:
          packages: [libdemo]
          apps: [demo-app@1.0.0]
        modules:
          work:
            type: python.call
            uses: {{python: subject}}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """
    _write(project, "bin/left.yaml", body.format(name="left"))
    _write(project, "bin/right.yaml", body.format(name="right"))
    _write(project, "jarvis.forge.yaml", """
        schema_version: 1
        kind: playlist
        name: shared
        revision: "1.0.0"
        title: Shared software
        records:
          - card: bin/left.yaml
          - card: bin/right.yaml
        """)
    plan = _prepare(
        _compile(project, "jarvis.forge.yaml", "check"), project, home,
        inventory=Scripted(report=_install_report, allow_plan=True),
    )
    packages = [item for item in plan["actions"] if item["kind"] == "package" and item["name"] == "libdemo"]
    apps = [item for item in plan["actions"] if item["kind"] == "app" and item["name"] == "demo-app"]
    assert len(packages) == 1
    assert packages[0]["action"] == "install"
    assert packages[0]["records"] == ["left", "right"]
    assert len(apps) == 1
    assert apps[0]["action"] == "build"
    assert apps[0]["records"] == ["left", "right"]
    assert {item["environment"] for item in plan["records"]} == {"left-check", "right-check"}


def test_resources_are_reused_blocked_or_downloaded(tmp_path, monkeypatch):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    sample = _write(project, "data/sample.json", '{"ok": true}\n')
    digest = _digest(sample)
    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("dry-run fetched a resource")),
    )
    _write(project, "bin/present.yaml", f"""
        schema_version: 1
        kind: record
        name: present
        revision: "1.0.0"
        title: Present resource
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        inputs:
          sample:
            path: data/sample.json
            sha256: {digest}
            media_type: application/json
        modules:
          work:
            type: json.select
            inputs:
              document: "${{inputs.sample}}"
              pointer: /ok
        cases:
          one:
            title: Read the sample
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    _write(project, "bin/missing.yaml", """
        schema_version: 1
        kind: record
        name: missing
        revision: "1.0.0"
        title: Missing resource
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        inputs:
          sample:
            path: data/missing.json
            media_type: application/json
          local:
            path: data/sample.json
            media_type: application/json
        modules:
          work:
            type: json.select
            inputs:
              document: "${inputs.sample}"
              pointer: /ok
          nearby:
            type: json.select
            inputs:
              document: "${inputs.local}"
              pointer: /ok
        cases:
          one:
            title: Read the missing sample
            target: work
          nearby:
            title: Read the present sample
            target: nearby
        plans:
          check: [nearby]
          daily: [one]
        """)
    _write(project, "bin/digest.yaml", """
        schema_version: 1
        kind: record
        name: digest
        revision: "1.0.0"
        title: Digest mismatch
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        inputs:
          sample:
            path: data/sample.json
            sha256: 0000000000000000000000000000000000000000000000000000000000000000
            media_type: application/json
        modules:
          work:
            type: json.select
            inputs:
              document: "${inputs.sample}"
              pointer: /ok
        cases:
          one:
            title: Read the sample
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    remote = "cd" * 32
    _write(project, "bin/remote.yaml", f"""
        schema_version: 1
        kind: record
        name: remote
        revision: "1.0.0"
        title: Remote resource
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        inputs:
          sample:
            url: https://example.invalid/sample.json
            sha256: {remote}
            media_type: application/json
          bundled:
            asset: assets/sample.json
            sha256: {remote}
            media_type: application/json
        tools:
          bundle: {{kind: archive, name: bundle, input: sample}}
        modules:
          fetch:
            type: command.run
            uses: {{program: bundle}}
            inputs:
              argv: ["ok"]
          work:
            type: json.select
            needs: [fetch]
            inputs:
              document: "${{inputs.bundled}}"
              pointer: /ok
        cases:
          one:
            title: Read the remote sample
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    present = _prepare(_compile(project, "bin/present.yaml", "check"), project, home, inventory=Scripted())
    reused = _one(present, kind="resource", name="sample")
    assert reused["action"] == "reuse"
    assert reused["binding"]["digest"] == digest
    missing = _prepare(_compile(project, "bin/missing.yaml", "check"), project, home, inventory=Scripted())
    assert "sample" not in _names(missing, kind="resource")
    assert _one(missing, kind="resource", name="local")["action"] == "reuse"
    with pytest.raises(VerificationError) as caught:
        _compile(project, "bin/missing.yaml", "daily")
    assert any(item.code == "path.invalid" and "sample" in item.message for item in caught.value.diagnostics)
    mismatch = _prepare(_compile(project, "bin/digest.yaml", "check"), project, home, inventory=Scripted())
    assert _one(mismatch, kind="resource")["code"] == "resource.digest"
    downloaded = _prepare(_compile(project, "bin/remote.yaml", "check"), project, home, inventory=Scripted())
    assert {item["name"] for item in downloaded["actions"] if item["action"] == "download"} >= {"sample", "bundle"}
    assert _one(downloaded, kind="resource", name="bundled")["action"] == "blocked"
    assert downloaded["performed"] is False
    assert all(item["action"] != "reuse" or item["kind"] != "resource" for item in downloaded["actions"])


def test_fixed_env_and_source_distribution_stay_generic(tmp_path):
    project = tmp_path / "demo"
    home = tmp_path / "forge"
    _profile(home, "alpha")
    _write(project, "bin/distribution.yaml", """
        schema_version: 1
        kind: record
        name: distribution
        revision: "1.0.0"
        title: Project distribution
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        tools:
          demo: {kind: package, name: demo, version: "1.0.0", package: opt/demo}
        modules:
          work:
            type: package.inspect
            uses: {package: demo}
        cases:
          one:
            title: Inspect the project distribution
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    _distribution(project / "opt" / "demo")
    inventory = Scripted()
    local = _prepare(_compile(project, "bin/distribution.yaml", "check"), project, home, inventory=inventory)
    assert local["profile"]["status"] == "unneeded"
    row = _one(local, kind="package", name="demo")
    assert row["action"] == "reuse"
    assert row["constraint"]["scope"] == "project"
    assert inventory.planned == []

    _write(project, "bin/source.yaml", """
        schema_version: 1
        kind: record
        name: source-tool
        revision: "1.0.0"
        title: Source tool
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        tools:
          vendor: {kind: source, name: vendor-tree}
        modules:
          work:
            type: command.run
            uses: {program: vendor}
            inputs:
              argv: ["ok"]
        cases:
          one:
            title: Use the source tool
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    source = _prepare(_compile(project, "bin/source.yaml", "check"), project, home, inventory=inventory)
    assert _one(source, kind="source", name="vendor-tree")["code"] == "software.unsupported"

    _write(project, "bin/fixed.yaml", """
        schema_version: 1
        kind: record
        name: fixed
        revision: "1.0.0"
        title: Fixed environment
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    draft = _compile(project, "bin/fixed.yaml", "check")
    unmet = _prepare(draft, project, home, env="demo-env", inventory=inventory)
    assert unmet["blocked"] is True
    assert _one(unmet, kind="environment", name="demo-env")["action"] == "blocked"
    assert "not installed" in _one(unmet, kind="environment")["reason"]
    assert inventory.planned == []
    held = Scripted(
        row=_ready_row(tmp_path / "held-prefix"),
        unmet_rows=["demo-env does not contain package libdemo."],
    )
    (tmp_path / "held-prefix").mkdir()
    gap = _prepare(draft, project, home, env="demo-env", inventory=held)
    assert gap["blocked"] is True
    assert "does not contain package libdemo" in _one(gap, kind="environment")["reason"]
    assert held.planned == []


def _distribution(prefix: Path):
    info = prefix / "demo-1.0.0.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n", encoding="utf-8")
    (info / "top_level.txt").write_text("demo\n", encoding="utf-8")
    (info / "entry_points.txt").write_text("[console_scripts]\ndemo = demo:main\n", encoding="utf-8")
    (prefix / "demo.py").write_text("VALUE = 1\n\ndef main():\n    return VALUE\n", encoding="utf-8")


def test_dry_run_has_no_side_effects_and_matches_json(tmp_path, monkeypatch, capsys):
    home = tmp_path / "forge"
    project = create_local_project(tmp_path / "demo")
    _write(project, "bin/example.yaml", """
        schema_version: 1
        kind: record
        name: example
        revision: "1.0.0"
        title: Example
        default: acceptance
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          acceptance: [one]
        """)
    before_project = _snapshot(project)
    before_home = _snapshot(home)
    assert _cli(monkeypatch, project, home, ["--json", "run", "--dry-run"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert list(payload) and payload["dry_run"] is True
    assert payload["performed"] is False
    assert payload["records"][0]["plan"] == "daily"
    assert payload["records"][0]["blocked"] is False
    assert _cli(monkeypatch, project, home, ["run", "--dry-run"]) == 0
    text = capsys.readouterr()
    assert "run" not in text.err
    assert "reuse" in text.out
    assert "python" in text.out
    assert "python3" in text.out
    rendered = text.out
    again = json.loads(_capture_json(monkeypatch, project, home, ["--json", "run", "--dry-run"], capsys))
    for token in ("reuse", "python", "python3", again["actions"][0]["reason"]):
        assert token in rendered
    binding = again["actions"][0]["binding"]["executable"]
    assert binding in rendered
    assert _snapshot(project) == before_project
    assert _snapshot(home) == before_home
    assert not (project / ".jforge").exists()

    blocked = _cli(monkeypatch, project, home, ["--json", "run", "bin/example.yaml", "--plan", "acceptance", "--dry-run"])
    captured = capsys.readouterr()
    assert blocked == 1
    document = json.loads(captured.out)
    assert document["ok"] is False
    assert document["blocked"] is True
    assert "libdemo" in json.dumps(document["actions"])
    assert "run" not in captured.err
    plain = _cli(monkeypatch, project, home, ["run", "bin/example.yaml", "--plan", "acceptance", "--dry-run"])
    shown = capsys.readouterr()
    assert plain == 1
    assert "blocked" in shown.out and "libdemo" in shown.out
    assert "profile" in shown.out
    assert _snapshot(project) == before_project

    preview = check_target(
        project / "bin" / "example.yaml", cwd=project, dry_run=True, no_install=True,
        home=_forge(home), inventory=Scripted(report=_install_report, allow_plan=True),
    )
    # No profile is selected, so the package is blocked rather than installed.
    assert preview["exit"] == 1
    assert preview["payload"]["install"] is False
    installed = tmp_path / "install-home"
    _profile(installed, "alpha")
    allowed = check_target(
        project / "bin" / "example.yaml", cwd=project, dry_run=True,
        home=_forge(installed), inventory=Scripted(report=_install_report, allow_plan=True),
    )
    assert allowed["exit"] == 0
    assert allowed["payload"]["blocked"] is False
    assert _one(allowed["payload"], kind="package", name="libdemo")["action"] == "install"
    refused = check_target(
        project / "bin" / "example.yaml", cwd=project, dry_run=True, no_install=True,
        home=_forge(installed), inventory=Scripted(report=_install_report, allow_plan=True),
    )
    assert refused["exit"] == 1
    assert refused["payload"]["install"] is False
    assert refused["payload"]["blocked"] is True
    assert _one(refused["payload"], kind="package", name="libdemo")["action"] == "install"
    calls = {"validate": 0}

    def explode(*_args, **_kwargs):
        calls["validate"] += 1
        raise AssertionError("validate planned an environment")

    monkeypatch.setattr("jarvis_forge.verification.preparation.plan_preparation", explode)
    assert validate_target(project / "bin" / "arithmetic.yaml", cwd=project)["exit"] == 0
    assert calls["validate"] == 0


def test_no_install_refuses_missing_native_software_and_keeps_pure_python(tmp_path):
    project = create_local_project(tmp_path / "demo")
    home = tmp_path / "forge"
    _profile(home, "alpha")
    _write(project, "bin/native.yaml", """
        schema_version: 1
        kind: record
        name: native
        revision: "1.0.0"
        title: Native closure
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          packages: [libdemo]
        modules:
          work:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["1", "2"]
        cases:
          one:
            title: Selected case
            target: work
        plans:
          check: [one]
          daily: [one]
        """)
    refused = check_target(
        project / "bin" / "native.yaml", cwd=project, home=_forge(home), profile="alpha", no_install=True,
    )
    assert refused["exit"] == 1
    assert refused["payload"]["blocked"]
    assert "project install" in refused["payload"]["records"][0]["reasons"][0]
    assert not (project / ".jforge").exists()
    unknown = check_target(
        project / "bin" / "arithmetic.yaml", cwd=project, home=_forge(home), profile="missing",
    )
    assert unknown["exit"] == 1
    assert unknown["payload"]["blocked"] is True
    assert unknown["payload"]["profile"]["status"] == "unknown"
    assert not (project / ".jforge").exists()
    ran = check_target(
        project / "bin" / "arithmetic.yaml", cwd=project, home=_forge(home), profile="alpha",
    )
    assert ran["exit"] == 0
    assert (project / ".jforge").exists()


def test_generic_planner_names_no_physics_package():
    from jarvis_forge.verification import preparation
    root = Path(preparation.__file__).resolve().parent
    text = (root / "preparation.py").read_text(encoding="utf-8") + (root / "subject.py").read_text(encoding="utf-8")
    for name in ("ROOT", "CBS", "GAMBIT", "Rivet"):
        assert name not in text


def _cli(monkeypatch, cwd: Path, home: Path, args: list[str]) -> int:
    monkeypatch.chdir(cwd)
    return main(["--home", str(home), *args])


def _capture_json(monkeypatch, cwd: Path, home: Path, args: list[str], capsys) -> str:
    assert _cli(monkeypatch, cwd, home, args) == 0
    return capsys.readouterr().out
