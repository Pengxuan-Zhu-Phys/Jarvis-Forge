"""Migration, independent validation projects and rebuildable test-case indexes."""
import json
from pathlib import Path
import runpy
import shutil

import pytest
import yaml

from jarvis_forge import case_index, test_report_api
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome
from jarvis_forge.verification import handoff
from jarvis_forge.verification.delivery import fetch_project
from jarvis_forge.verification.identity import file_digest
from jarvis_forge.verification.migration import migrate
from verification_examples import write_arithmetic

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def client(tmp_path, monkeypatch, capsys):
    home = ForgeHome(tmp_path / "home")
    home.initialize()
    monkeypatch.chdir(tmp_path)

    def call(*args, code=0):
        actual = main(["--home", str(home.root), "--json", *map(str, args)])
        io = capsys.readouterr()
        assert actual == code, (io.out[-1400:], io.err[-480:])
        return json.loads(io.out)

    return call


def suite(tmp_path):
    source = tmp_path / "original"
    source.mkdir()
    (source / "number").write_text("2")
    card = source / "math.yaml"
    card.write_text("""schema_version: 1
id: calculations
inputs: {value: number}
steps:
- id: sum
  script: 'test -s "${input:value}"'
""")
    return card


def test_reviewed_migration(client, tmp_path):
    """Preview stable input and variant identities, refuse drift and never overwrite either tree."""
    source = suite(tmp_path)
    args = ("project", "create", "math", "--from", source)
    preview = client(*args, "--dry-run")["migration"]
    assert not (tmp_path / "math").exists()
    assert client(*args, "--dry-run")["migration"] == preview
    case, = preview["records"][0]["cases"]
    assert case["old_id"] == "sum" and case["case"] == "sum" and case["variants"]
    (source.parent / "number").write_text("3")
    client(*args, "--digest", preview["digest"], code=2)
    assert not (tmp_path / "math").exists()
    (source.parent / "number").write_text("2")
    before = {p: file_digest(p) for p in source.parent.iterdir()}
    assert client(*args, "--digest", preview["digest"])["migration"] == preview
    assert json.loads(Path("math/data/migration.json").read_text()) == preview
    client(*args, code=2)
    assert before == {p: file_digest(p) for p in source.parent.iterdir()}
    assert not preview["accepted"] and not preview["records"][0]["requires_original"]


def test_unsafe_migration_inputs(tmp_path):
    """Reject foreign projects, extra configuration, link escapes and in-place imports."""
    path = suite(tmp_path)
    dest = tmp_path / "blocked"
    data = path.read_text()
    path.write_text(data + "undocumented: true\n")
    with pytest.raises(ForgeError):
        migrate(path, dest)
    path.write_text(data)
    number = path.with_name("number")
    number.rename(tmp_path / "outside")
    number.symlink_to(tmp_path / "outside")
    with pytest.raises(ForgeError):
        migrate(path, dest)
    manifest = path.with_name("jarvis.project.yaml")
    manifest.write_text("project: {format: jarvis-hep}\n")
    with pytest.raises(ForgeError, match="HEP"):
        migrate(manifest, dest)
    with pytest.raises(ForgeError, match="external"):
        migrate(manifest, path.parent / "copy")
    assert not dest.exists()


def test_benchmark_project_migration(tmp_path):
    """Keep named bench entry points independent and reject slug collisions before publication."""
    source = tmp_path / "bench"
    (source / "bin").mkdir(parents=True)
    path = source / "jarvis.project.yaml"
    path.write_text("""project:
  format: jarvis-forge-bench-project
  name: old
  runtime: jforge-bench
  version: 1
  entrypoints: [bin/run-one.yaml, bin/run-two.yaml]
  defaults: {main_config: bin/run-one.yaml}
""")
    for key in ("run-one", "run-two"):
        (source / "bin" / (key + ".yaml")).write_text("""kind: bench
name: trial
cases: {matrix: {n: [1]}, name: 'n${n}'}
steps:
- name: generate
  repeat: 2
  commands: ['echo 5 > result.json']
  outputs: {answer: result.json}
""")
    dest = tmp_path / "converted"
    records = migrate(path, dest)["records"]
    assert [r["card"] for r in records] == ["bin/run-one.yaml", "bin/run-two.yaml"]
    for row in records:
        assert [c["repeat"] for c in row["cases"]] == [1, 2]
        assert {c["old_id"] for c in row["cases"]} == {"n1"}
    (source / "bin/run-two.yaml").rename(source / "bin/run_one.yaml")
    path.write_text(path.read_text().replace("run-two", "run_one"))
    with pytest.raises(ForgeError):
        migrate(path, tmp_path / "collision")
    assert not (tmp_path / "collision").exists()


def test_original_evidence_is_read_only(client, tmp_path, monkeypatch):
    """Link old runs and mapped cases without promoting an old verdict or trusting an edited map."""
    client("project", "create", "math", "--from", suite(tmp_path))
    folder = tmp_path / "home/runs/0001-run"
    folder.mkdir(parents=True)
    (folder / "request.json").write_text(json.dumps({"run_id": folder.name, "suite_id": "calculations"}))
    report = folder / "report.json"
    report.write_text(json.dumps({"run_id": folder.name, "accepted": True}))
    before = {p: file_digest(p) for p in folder.iterdir()}
    assert not client("history", "--legacy", folder.name)["accepted"]
    monkeypatch.chdir(tmp_path / "math")
    result = client("history", "--legacy", "calculations")
    assert not result["accepted"]
    assert result["evidence"][0]["path"] == str(report)
    assert result["evidence"][0]["records"] == ["bin/imported.yaml"]
    assert client("history", "--legacy", "sum")["mapping"][0]["cases"][0]["old_id"] == "sum"
    client("history", "--legacy", "../run", code=2)
    client("history", "--legacy", folder.name, "--suite", "math", code=2)
    card = Path("bin/imported.yaml")
    text = card.read_text()
    card.write_text(text + "\n")
    client("history", "--legacy", folder.name, code=2)
    card.write_text(text)
    Path("data/migration.json").write_text("{}")
    client("history", "--legacy", "sum", code=2)
    assert before == {p: file_digest(p) for p in folder.iterdir()}


def test_partial_library_handoff(client, tmp_path, monkeypatch):
    """An ordered saved subset has no full gate and cannot silently acquire more tests."""
    root = tmp_path / "product"
    (root / "tests").mkdir(parents=True)
    for test in ("first", "second"):
        (root / f"tests/test_{test}.py").write_text("def test_ok(): pass\n")
    card = root / "tests/checker.yaml"
    groups = [{"id": test, "match": [f"tests/test_{test}.py"], "inputs": ["tests/*.py"], "skip_allow": []}
              for test in ("first", "second")]
    card.write_text(yaml.safe_dump({"schema_version": 2, "kind": "checker", "id": "product",
        "project": "..", "groups": groups, "coverage": {"paths": ["tests/test_*.py"]},
        "default_profile": "acceptance",
        "profiles": {"acceptance": ["first", "second"]}}))
    parent = tmp_path / "lib"
    (parent / "playlists").mkdir(parents=True)
    config = parent / "library.yaml"
    config.write_text("""schema_version: 1
kind: playlist-library
id: demo
title: Demo
shelves: [{id: local, title: Local}]
projects:
- id: test
  shelf: local
  root: ../product
  title: Project
  sources: [{id: cases, kind: test, path: tests/checker.yaml}]
""")
    saved = parent / "playlists/some.json"
    spec = {"schema": 1, "id": "some", "shelf": "local", "title": "One", "goal": "Inspect",
            "frozen": None, "changes": [], "entries": [{"case": "test/cases/second"}]}
    saved.write_text(json.dumps(spec))
    result = client("project", "create", "selection", "--from", saved)
    row, = result["migration"]["records"]
    assert row["requires_original"] and [c["old_id"] for c in row["cases"]] == ["second"]
    target = tmp_path / "selection" / row["card"]
    assert yaml.safe_load(target.read_text())["plans"] == {"selected": ["suite"]}
    client("run", target, "--plan", "acceptance", code=2)
    partial = client("run", target)
    assert partial["status"] == "passed" and not partial["accepted"]
    report, = (tmp_path / "home/checker/reports").glob("*.json")
    assert set(json.loads(report.read_text())["entries"][0]["groups"]) == {"second"}
    original = client("history", "--legacy", report.stem)
    assert not original["accepted"] and "acceptance" in {r["kind"] for r in original["evidence"]}
    with monkeypatch.context() as scope:
        scope.chdir(target.parent.parent)
        mapped, = client("history", "--legacy", "test/cases/second")["mapping"]
        assert mapped["cases"] == row["cases"]
        assert client("history", "--legacy", "some")["mapping"] == [mapped]
    full = client("project", "create", "all-tests", "--from", config)["migration"]
    assert {c["old_id"] for c in full["records"][0]["cases"]} == {"first", "second"}
    saved.write_text(json.dumps({**spec, "unknown": True}))
    client("project", "create", "unsafe", "--from", saved, code=2)
    assert not Path("unsafe").exists()


def test_handoff_inventory_and_copy(client, tmp_path, monkeypatch):
    """Include local data and modified assertions without importing code or leaking environment values."""
    root = tmp_path / "product"
    (root / "tests").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / ".github/workflows").mkdir(parents=True)
    (root / ".github/workflows/tests.yml").write_text("run: python -m pytest tests\n")
    (root / "tests/test_original.py").write_text("""import os
raise RuntimeError('must never import this module')
def test_x():
    assert os.environ['HANDOFF_FIXTURE']
""")
    monkeypatch.setenv("HANDOFF_FIXTURE", "do-not-print")
    (root / "tests/local.dat").write_bytes(b"\x00\x01")
    (root / "tests/conftest.py").write_text("import math\n")
    (root / "tests/__pycache__").mkdir()
    (root / "tests/__pycache__/cache.pyc").write_bytes(b"compiled")
    tracked = ["tests/test_original.py", "tests/conftest.py"]

    def git(root, action, *args):
        return {"ls-files": "\0".join(tracked), "rev-parse": "head", "diff": tracked[0]}[action]

    monkeypatch.setattr(handoff, "_git", git)
    review = client("project", "audit", root)["audit"]
    assert not review["accepted"] and "do-not-print" not in json.dumps(review)
    files = review["files"]
    assert len(files) == 4 and files["tests/local.dat"]["state"] == "local"
    source = files[tracked[0]]
    assert source["state"] == "modified" and source["assertion_lines"] == [4]
    assert source["environment_keys"] == ["HANDOFF_FIXTURE"]
    assert files[tracked[1]]["kind"] == "fixture"
    assert files[".github/workflows/tests.yml"]["references"] == [1]
    out = tmp_path / "review-copy"
    digest = review["digest"]
    client("project", "audit", root, "--out", out, code=2)
    client("project", "audit", root, "--out", root / "internal", "--digest", digest, code=2)
    client("project", "audit", root, "--out", out, "--digest", digest)
    assert json.loads((out / "metadata.json").read_text()) == review
    assert (out / "source/tests/local.dat").read_bytes() == b"\x00\x01"
    client("project", "audit", root, "--out", out, "--digest", digest, code=2)
    (root / "tests/local.dat").write_text("other")
    with pytest.raises(ForgeError, match="changed"):
        handoff.audit(root, out=tmp_path / "changed", expected=digest)
    (root / "tests/external").symlink_to(tmp_path, target_is_directory=True)
    tracked.append("tests/missing.py")
    updated = handoff.audit(root)
    assert any("missing.py" in note for note in updated["review"])
    assert any("external" in note for note in updated["review"])
    with pytest.raises(ForgeError, match="missing inputs"):
        handoff.audit(root, out=tmp_path / "blocked", expected=updated["digest"])


def gate(tmp_path):
    root = write_arithmetic(tmp_path / "workshop", playlist=True)
    path = root / "bin/arithmetic.yaml"
    path.write_text(path.read_text().replace("  daily: [addition]", "  daily: [addition]\n  acceptance: [addition]"))
    return root


def test_ci_pin_requires_complete_scope(client, tmp_path):
    """Bind a portable gate to its inputs and plan and reject subsets, changed files and links."""
    root = gate(tmp_path)
    (root / "deps").mkdir()
    data = root / "deps/params"
    data.write_text("1")
    other = tmp_path / "copy"
    shutil.copytree(root, other)
    audit = client("project", "audit", root, "--plan", "acceptance")["audit"]
    assert handoff.pin(other, "acceptance") == audit and len(audit["members"]) == 1
    args = ("workshop", "--plan", "acceptance", "--digest", audit["digest"])
    client("run", *args, "--case", "addition", code=2)
    client("run", *args, "--batch", "1/1", code=2)
    client("run", root, "--digest", audit["digest"], code=2)
    assert not (root / ".jforge").exists()
    assert client("run", *args)["scope_digest"] == audit["digest"]
    assert client("status", *args)["accepted"]
    assert client("project", "audit", root, "--plan", "acceptance")["audit"] == audit
    data.write_text("2")
    client("run", *args, code=1)
    client("status", *args, code=1)
    data.unlink()
    data.symlink_to(other / "deps/params")
    with pytest.raises(ForgeError, match="regular project inputs"):
        handoff.pin(root, "acceptance")


def test_declared_python_source_changes(client, tmp_path, monkeypatch):
    """Use stdlib queue and expire evidence when a declared worker changes in place."""
    root = gate(tmp_path)
    folder = tmp_path / "target"
    folder.mkdir()
    worker = folder / "external_worker.py"
    worker.write_text("from queue import Queue\ndef add(x, y): return x + y\n")
    monkeypatch.setenv("PYTHONPATH", str(folder))
    path = root / "bin/arithmetic.yaml"
    config = path.read_text().replace('version: ">=3.11"', 'version: ">=3.11", modules: [external_worker]')
    path.write_text(config.replace("operator.add", "external_worker.add"))
    args = (root, "--plan", "acceptance")
    client("run", *args)
    assert client("status", *args)["accepted"]
    worker.write_text("from queue import Queue\ndef add(x, y): return x - y\n")
    assert not client("status", *args, code=1)["accepted"]
    client("run", *args, code=1)
    # Required imports are significant even outside the target function.
    path.write_text(config)
    client("run", *args)
    assert client("status", *args)["accepted"]
    worker.write_text(worker.read_text() + "\n")
    assert not client("status", *args, code=1)["accepted"]


def test_large_case_pages(tmp_path):
    """Seek across blocks, stream filters and recover lost or damaged indexes without altering evidence."""
    source = tmp_path / "inventory.json"
    items = [{"native_id": f"demo[{i}]", "component": "test", "tags": ["even" if i % 2 == 0 else "odd"],
              "metadata_status": "documented", "title": f"Row {i}"} for i in range(10003)]
    source.write_text(json.dumps(items))
    original = file_digest(source)
    loads = []

    def load():
        loads.append(True)
        return json.loads(source.read_text()), str(len(loads)), True

    def read(**options):
        return case_index.page(source, {k: [v] for k, v in options.items()}, load)

    first = read(limit="499")
    assert first == test_report_api.page(iter(items), "1", {"limit": ["499"]})
    second = read(limit="499", cursor=first["next_cursor"])
    assert second["items"][0]["native_id"] == "demo[499]"
    assert second["items"][-1]["variant_count"] == len(items)
    for tag in ("odd", "even"):
        assert read(tag=tag, limit="5") == test_report_api.page(items, "1", {"tag": [tag], "limit": ["5"]})
    with pytest.raises(ForgeError, match="query changed"):
        read(cursor=first["next_cursor"], tag="odd")
    assert len(loads) == 1
    for name in ("pages.json", "cases.pages"):
        index = tmp_path / name
        index.write_bytes(b"broken")
        assert read(limit="499")["items"] == first["items"]
        index.unlink()
        assert read()["total"] == len(items)
    assert len(loads) == 5 and file_digest(source) == original
    source.write_text("[]")
    with pytest.raises(ForgeError, match="Inventory or query changed"):
        read(cursor=first["next_cursor"])
    assert read()["items"] == []
    (tmp_path / "pages.json").unlink()
    (tmp_path / "pages.json").symlink_to(source)
    with pytest.raises(ForgeError, match="index location"):
        read()
    assert source.read_text() == "[]"


def test_repeated_local_sync(tmp_path):
    """Sync the same playlist repeatedly and restore its discarded inventory from the project."""
    from jarvis_forge import playlist_library
    root = gate(tmp_path)
    home = ForgeHome(tmp_path / "controller")
    home.initialize()
    selected = playlist_library.load(root)
    expected = playlist_library.sync(home, selected)
    assert not expected["errors"] and expected["cases"]
    assert playlist_library.sync(home, selected) == expected
    index = playlist_library._state(home, selected) / "inventory.json"
    index.unlink()
    assert playlist_library.sync(home, selected) == expected
    assert json.loads(index.read_text()) == expected


def test_catalog_roundtrip(tmp_path):
    """Deliver reproducible archives without checkout references and reject damaged or unapproved data."""
    from jarvis_forge.verification.errors import VerificationError
    builder = runpy.run_path(str(ROOT / "tools/build_validation_catalog.py"))["build"]
    catalog = tmp_path / "catalog"
    result = builder(catalog)
    assert builder(tmp_path / "another") == result
    assert {row["name"] for row in result["projects"]} == {
        key + "-validation" for key in ("hep", "sampler", "operas", "plot", "portal", "forge")}
    hep = result["projects"][0]
    project = fetch_project(hep["name"], tmp_path / "isolated", catalog)
    assert handoff.pin(project, "acceptance")["digest"] == hep["acceptance_digest"]
    assert {f.name for f in (project / "bin").glob("*.yaml")} == {"sampling.yaml", "feedback.yaml", "cli.yaml"}
    for card in (project / "bin").glob("*.yaml"):
        assert "pytest" not in card.read_text() and "acceptance" in yaml.safe_load(card.read_text())["plans"]
    with pytest.raises(FileExistsError):
        builder(catalog)
    archive = catalog / hep["archive"]
    archive.write_bytes(b"invalid")
    with pytest.raises(VerificationError, match="digest"):
        fetch_project(hep["name"], tmp_path / "changed", catalog)
    with pytest.raises(ValueError, match="original Eggbox"):
        builder(tmp_path / "bad", eggbox=archive)
    assert not (tmp_path / "bad").exists()


def test_process_group_exit_race(monkeypatch):
    """Preserve cancellation during process reaping and propagate real permission failures."""
    import signal
    import subprocess
    from types import SimpleNamespace
    from jarvis_forge import process_groups
    from jarvis_forge.verification.adapters.process import wait_for

    process = SimpleNamespace(pid=123, returncode=None, poll=lambda: process.returncode)
    signals = []
    responses = []

    def wait(timeout=None):
        process.returncode = -signal.SIGTERM
        return process.returncode

    def deliver(pid, sig):
        assert pid == process.pid
        signals.append(sig)
        if sig == signal.SIGKILL:
            raise PermissionError("final signal")
        if sig == 0:
            raise responses.pop(0)

    process.wait = wait
    monkeypatch.setattr(process_groups, "os", SimpleNamespace(killpg=deliver))
    monkeypatch.setattr(process_groups, "time", SimpleNamespace(sleep=lambda _: None))
    responses.extend([PermissionError(), ProcessLookupError()])
    result = wait_for(process, None, SimpleNamespace(is_set=lambda: True))
    assert result["killed"] == "cancelled" and result["returncode"] == -signal.SIGTERM
    assert signals == [signal.SIGTERM, signal.SIGKILL, 0, 0]

    signals.clear()
    process.returncode = None
    responses.extend([PermissionError()] * 10)
    with pytest.raises(PermissionError, match="final signal"):
        process_groups.stop(process)
    assert signals.count(signal.SIGKILL) == 1 and 0 in signals

    def still_running(timeout=None):
        raise subprocess.TimeoutExpired("worker", timeout)

    signals.clear()
    process.returncode = None
    process.wait = still_running
    with pytest.raises(PermissionError, match="final signal"):
        process_groups.stop(process)
    assert signals == [signal.SIGTERM, signal.SIGKILL]
