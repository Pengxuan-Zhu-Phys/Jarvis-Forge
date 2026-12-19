"""Exercise the input lifecycle via local byte streams, including concurrent publication."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
from unittest.mock import patch
import zipfile

import yaml

from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeHome
from jarvis_forge.verification import commands
from jarvis_forge.verification.delivery import create_project, fetch_project, pack_tree
from jarvis_forge.verification.identity import file_digest
from test_verification_integrity import _write


def _example(project, resource, *, env=None):
    path = project / "bin/arithmetic.yaml"
    _write(path, {
        "schema_version": 1, "kind": "record", "name": "arithmetic", "revision": "1.0.0",
        "title": "Input verification", "default": "daily",
        "subject": {"id": "runtime", "kind": "command", "name": "python3"},
        "environment": env or {}, "inputs": {"sample": resource},
        "modules": {"read": {"type": "json.select", "inputs": {
            "document": "${inputs.sample}", "pointer": "/value"}},
            "match": {"type": "assert.equal", "inputs": {"actual": "${read.value}", "expected": 42}}},
        "cases": {"value": {"title": "Read value", "target": "match"}},
        "plans": {"check": ["value"], "daily": ["value"], "acceptance": ["value"]},
    })
    if resource.get("unpack"):
        body = yaml.safe_load(path.read_text())
        body["subject"] = {"kind": "archive", "name": "tool", "id": "bundle", "input": "sample"}
        body["modules"] = {"match": {"type": "command.run", "uses": {"program": "subject"}, "inputs": {"argv": []}}}
        _write(path, body)
    return path


def _inputs(tmp_path):
    folder = create_project(tmp_path / "demo")
    source = tmp_path / "input.json"
    source.write_text('{"value":42}')
    item = {"url": source.as_uri(), "sha256": file_digest(source), "media_type": "application/json"}
    return folder, source, item


def test_inputs_only_cli_and_disconnected_run(tmp_path, monkeypatch, capsys):
    """Acquire selected bytes without even asking for software and then run offline without the origin."""
    project, source, item = _inputs(tmp_path)
    _example(project, item, env={"packages": ["missing"]})
    monkeypatch.chdir(project)
    args = ["--home", str(tmp_path / "forge"), "--json"]
    prefetch = [*args, "project", "install", "--inputs-only"]
    with patch("jarvis_forge.env_service.plan", side_effect=AssertionError):
        assert main([*prefetch, "--dry-run"]) == 0
        assert json.loads(capsys.readouterr().out)["actions"][0]["action"] == "download"
        assert not (project / ".jforge").exists()
        assert main([*prefetch, "--no-install"]) == 1
        capsys.readouterr()
        assert main(prefetch) == 0
        assert json.loads(capsys.readouterr().out)["performed"]
        assert not (project / ".jforge/runs").exists()
    source.unlink()
    _example(project, item)
    with patch("jarvis_forge.verification.transport.verified_archive", side_effect=AssertionError):
        assert main([*args, "run", "arithmetic.yaml", "--no-install", "--plan", "acceptance"]) == 0
        capsys.readouterr()
        assert main([*args, "status", "arithmetic.yaml"]) == 0
        capsys.readouterr()
        cached, = (project / ".jforge/inputs").glob("*-input/original")
        cached.write_bytes(b"broken")
        assert main([*args, "status", "arithmetic.yaml"]) == 1
        assert json.loads(capsys.readouterr().out)["reasons"][0]["code"] == "identity.input"
        assert main([*args, "run", "--no-install"]) == 1


def test_input_digest_size_and_concurrent_publication(tmp_path):
    """Check digest and size before publication and serialize writers sharing one input cache."""
    project, source, item = _inputs(tmp_path)
    home = ForgeHome(tmp_path / "forge")
    def load():
        return commands.install_command(cwd=project, home=home, inputs_only=True)
    _example(project, {**item, "sha256": "ab"*32})
    assert load()["exit"] == 1
    _example(project, {**item, "size": 4})
    assert load()["exit"] == 1
    assert not list((project / ".jforge/inputs").glob("*-input"))
    _example(project, item)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: load(), range(2)))
    assert all(r["exit"] == 0 for r in outcomes), outcomes
    assert sum(r["payload"]["performed"] for r in outcomes) == 1
    artifact, = (project / ".jforge/inputs").glob("*-input/original")
    assert file_digest(artifact) == file_digest(source)


def test_extraction_and_cache_boundary(tmp_path):
    """Reject unsafe extraction and symlinked caches, then detect mutations of verified unpacked files."""
    project, source, _ = _inputs(tmp_path)
    home = ForgeHome(tmp_path / "forge")
    def load(*, offline=False):
        return commands.install_command(cwd=project, home=home, inputs_only=True, no_install=offline)
    for name in ("../outside", "sample.json"):
        with zipfile.ZipFile(source, "w") as tree:
            tree.writestr(name, "data")
        _example(project, {"url": source.as_uri(), "sha256": file_digest(source), "unpack": True})
        outcome = load()
        if name.startswith("."):
            assert outcome["exit"] != 0
            assert not list(tmp_path.rglob("outside"))
        else:
            assert outcome["exit"] == 0, outcome
    extracted, = (project / ".jforge/inputs").glob("*-input/content/sample.json")
    assert load(offline=True)["exit"] == 0
    extracted.write_text("different")
    assert load(offline=True)["exit"] == 1
    shutil.rmtree(project / ".jforge")
    (project / ".jforge").symlink_to(tmp_path)
    assert load()["exit"] == 1
    assert not (tmp_path / "inputs").exists()


def test_catalog_asset_must_match_delivery(tmp_path):
    """Bind only manifest-listed assets and reject edited bytes before dispatch."""
    project = create_project(tmp_path / "demo")
    payload = project / "data/example.json"
    payload.parent.mkdir(exist_ok=True)
    payload.write_text('{"value":42}')
    _example(project, {"asset": "data/example.json", "media_type": "application/json"})
    folder = tmp_path / "catalog"
    archive = pack_tree(project, folder / "demo.tar")
    (folder / "index.json").write_text(json.dumps({"projects": [{
        "name": "demo", "revision": "1.0.0", "origin": "fixture:demo", **archive}]}))
    fetched = fetch_project("demo", tmp_path / "copy", folder)
    assert commands.run_command(cwd=fetched, no_install=True)["exit"] == 0
    (fetched / "data/example.json").write_text('{"value":43}')
    assert commands.run_command(cwd=fetched, dry_run=True)["exit"] == 1


def test_verified_archive_executable_offline(tmp_path):
    """Bind a program to the verified extraction and reject a missing or non-executable entry."""
    project, source, _ = _inputs(tmp_path)
    home = ForgeHome(tmp_path / "forge")
    with zipfile.ZipFile(source, "w") as tree:
        entry = zipfile.ZipInfo("bin/answer")
        entry.external_attr = 0o100755 << 16
        tree.writestr(entry, "#!/bin/sh\necho 42\n")
    path = _example(project, {"url": source.as_uri(), "sha256": file_digest(source), "unpack": True})
    data = yaml.safe_load(path.read_text())
    data["subject"]["entry"] = "bin/answer"
    data["modules"]["execute"] = data["modules"].pop("match")
    data["modules"]["match"] = {"type": "assert.equal", "inputs": {
        "actual": "${execute.stdout}", "expected": "42\n"}}
    _write(path, data)
    opts = dict(target=path, cwd=project, home=home)
    installed = commands.install_command(**opts)
    assert installed["exit"] == 0, installed
    source.unlink()
    preview = commands.run_command(**opts, no_install=True, dry_run=True)
    assert preview["exit"] == 0, preview
    assert all(row["action"] == "reuse" for row in preview["payload"]["actions"])
    result = commands.run_command(**opts, no_install=True)
    assert result["exit"] == 0, result
    binary, = (project / ".jforge/inputs").glob("*-input/content/bin/answer")
    binary.chmod(0o600)
    assert commands.install_command(**opts, no_install=True)["exit"] == 1
    data["subject"]["entry"] = "bin/not-found"
    _write(path, data)
    assert commands.run_command(**opts, dry_run=True)["exit"] == 1
