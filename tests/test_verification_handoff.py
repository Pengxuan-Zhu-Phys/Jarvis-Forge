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
    assert {f.name for f in (project / "bin").glob("*.yaml")} == {
        "sampling.yaml", "feedback.yaml", "cli.yaml", "runtime.yaml", "basic.yaml"}
    policy = yaml.safe_load((ROOT / "tools/validation/hep/reference.yaml").read_text())
    assert hep["revision"] == policy["revision"]
    assert {k: handoff.pin(project, k)["digest"] for k in ("acceptance", "release")} == policy["plans"]
    assert not (project / "tests").exists() and not (project / "data/runtime/reference.yaml").exists()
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


def test_validation_comparison(tmp_path, monkeypatch, client):
    """Expose the same HEP selection in the UI and CLI and reject stale reference evidence."""
    from jarvis_forge.dashboard.server import Dashboard
    from jarvis_forge.verification.playlists import compile_album, describe

    base = ROOT / "tools/validation"
    legacy = runpy.run_path(str(base / "reference.py"))
    verify = runpy.run_path(str(base / "verify.py"))
    builder = runpy.run_path(str(base / "pytest_records.py"))
    ids = ["tests/test_task.py::test_rule[" + k + "]" for k in ("1", "2")]
    nodes = [dict(nodeid=name, slow=i == 1, description="Apply a rule.") for i, name in enumerate(ids)]
    rules = {"records": {"tasks": {"match": ["tests/test_*.py"]}}, "skip_allow": {ids[1]: "opt-in"}}
    assert builder["assign"](nodes, rules) == {"tasks": nodes}
    for invalid in (nodes + nodes, nodes + [dict(nodeid="other.py::test_new")], nodes[:1]):
        with pytest.raises(ValueError):
            builder["assign"](invalid, rules)
    with pytest.raises(ValueError, match="ambiguous"):
        builder["assign"](nodes, {"records": {**rules["records"], "overlap": {"match": ["tests/*.py"]}}})
    experiment = {"modules": {}, "cases": {}, "plans": {"acceptance": ["experiment"]}}
    builder["attach"](experiment, nodes, "project", rules)
    keys = list(experiment["cases"])
    assert [experiment["cases"][key]["native"] for key in keys] == ids
    assert experiment["plans"]["daily"] == keys[:1]
    assert experiment["plans"]["acceptance"] == ["experiment", *keys]
    assert experiment["modules"]["native"]["inputs"]["allow_skips"] == rules["skip_allow"]
    policy = yaml.safe_load((base / "hep/reference.yaml").read_text())
    ci = yaml.load((ROOT / ".github/workflows/hep-validation.yml").read_text(), Loader=yaml.BaseLoader)
    assert ci["on"] == "workflow_dispatch" and ci["permissions"] == {"contents": "read"}
    steps = ci["jobs"]["compare"]["steps"]
    assert all(s["with"]["persist-credentials"] == "false" for s in steps if "checkout@" in s.get("uses", ""))
    commands = [s.get("run", "") for s in steps]
    for script in ("reference.py", "verify.py", "live_read.py", "smoke_install", "smoke_agent_install",
                   "smoke_redis_install"):
        assert any(script in cmd for cmd in commands)
    project = tmp_path / "hep-validation"
    runpy.run_path(str(ROOT / "tools/build_validation_catalog.py"))["_write_project"](project, "hep", None)
    monkeypatch.chdir(project)
    api = Dashboard(ForgeHome(tmp_path / "home"), project, "local").dispatch
    album, = api("GET", "/api/v2/playlists", {}, {})["playlists"]
    preview = api("POST", "/api/v2/preview", {}, {"api_version": 2, "playlist": album["id"]})
    cli = client("playlist", "run", "--dry-run")["preview"]
    assert cli["records"] == preview["records"] and cli["plan_digest"] == preview["plan_digest"]
    assert preview["records"] == [describe(project, compile_album(project, card=r["card"])) for r in album["records"]]
    assert all("acceptance" in record["plans"] for record in album["records"])
    assert (project / "report.yaml").is_file()
    scopes = {p: handoff.pin(project, p) for p in policy["plans"]}
    card = {"file": policy["checker"], "profiles": {}, "checks": [], "acceptance": ["fast", "slow"],
            "groups": {"fast": {"files": [*policy["pairs"], "other.py"]}, "slow": {"files": ["other.py"]}}}
    card["groups"]["extra"] = {"files": ["extra.py"]}
    gates = {"acceptance": card["acceptance"], "release": ["fast", "slow", "extra", "wheel-smoke"]}
    comparison = legacy["coverage"](policy, {"cards": [card]}, scopes, gates)
    assert comparison["gates"] == gates
    assert comparison["reference_only_files"] == ["extra.py", "other.py"]
    assert not comparison["equivalence_approved"]
    card["groups"]["fast"]["files"].pop(0)
    with pytest.raises(ValueError, match="unmatched"):
        legacy["coverage"](policy, {"cards": [card]}, scopes, gates)
    with pytest.raises(ValueError, match="unmatched"):
        legacy["coverage"](policy, {"cards": [card]}, scopes, {"release": ["extra"]})
    document = tmp_path / "ci.yml"
    document.write_text("on: {push: {}}\npermissions: {contents: read}\njobs:\n  smoke:\n"
                        "    runs-on: ubuntu-latest\n    steps: [{run: 'python -m pytest -q'}]\n")
    rule = {"job": "smoke", "events": ["push"], "pytest": [["-q"]]}
    assert legacy["workflow"](document, rule)["pytest"] == [["-q"]]
    with pytest.raises(ValueError, match="selectors"):
        legacy["workflow"](document, dict(rule, pytest=[["-m", "slow"]]))
    smoke = {"job": "smoke", "events": ["push"], "profile": "portable"}
    document.write_text("on: {push: {}}\npermissions: {contents: read}\njobs:\n  smoke:\n"
                        "    runs-on: ubuntu-latest\n    steps:\n      - run: |\n"
                        "          jforge --home /tmp/demo init\n"
                        "          jforge --home /tmp/demo --json test run --profile portable | tee result.json\n")
    assert legacy["workflow"](document, smoke)["profiles"] == ["portable"]
    for change in ("daily", "portable --group small", "portable || true"):
        document.write_text(document.read_text().replace("portable |", change + " |"))
        with pytest.raises(ValueError, match="selectors"):
            legacy["workflow"](document, smoke)
        document.write_text(document.read_text().replace(change + " |", "portable |"))
    _compare_ci_receipts(base, tmp_path)
    _portable_gates(base, tmp_path, runpy.run_path(str(base / "gates.py")), verify, monkeypatch)
    xml = tmp_path / "report.xml"
    xml.write_text('<testsuite><testcase name="ok"/><testcase name="missing">'
                   '<skipped message="Skipped: optional"/></testcase></testsuite>')
    assert not legacy["junit"](xml, [])["passed"]
    assert legacy["junit"](xml, ["^optional$"])["passed"]
    receipt = {"plan": "release", "scope_digest": "reviewed", "status": "passed", "ok": True,
               "accepted": True, "records": [{"card": "one", "run_id": "1", "accepted": True, "status": "passed"}]}
    verify["check_receipt"](receipt, receipt, "release", "reviewed")
    with pytest.raises(ValueError, match="certify"):
        verify["check_receipt"](receipt, dict(receipt, records=[]), "release", "reviewed")
    with pytest.raises(ValueError, match="certify"):
        verify["check_receipt"](receipt, dict(receipt, records=[dict(receipt["records"][0], accepted=False)]),
                                "release", "reviewed")
    with pytest.raises(ValueError, match="Missing"):
        verify["outputs"](project, {"directory": ".jforge/none"}, {"grid.json"})
    with pytest.raises(ValueError, match="disagree"):
        verify["compare"](policy, {"distribution.json": {"versions": {}}},
                          {"distribution.json": {"versions": {"other": "1"}}})


def _portable_gates(base, root, legacy, verify, monkeypatch):
    """Exercise portable packaging using a product unrelated to the HEP example."""
    import sys
    import tarfile
    from types import SimpleNamespace
    from jarvis_forge.verification.identity import canonical, digest_text

    tools = runpy.run_path(str(base / "prepare.py"))
    product = root / "example"
    (product / "tests").mkdir(parents=True)
    (product / "tests/test_calc.py").write_text("def test_calc(): assert 2 + 2 == 4\n")
    doc = {"schema_version": 2, "kind": "checker", "id": "calc", "project": "..",
           "default_profile": "acceptance", "profiles": {"acceptance": ["unit"], "release": ["unit", "cli"]},
           "coverage": {"paths": ["tests/test_*.py"]},
           "groups": [{"id": "unit", "match": ["tests/test_*.py"], "inputs": ["**/*.py"], "skip_allow": []}],
           "checks": [{"id": "cli", "needs": ["unit"], "argv": ["python", "-V"], "cache": False}]}
    path = product / "tests/jforge-tests.yaml"
    path.write_text(yaml.safe_dump(doc))
    spec = {"commit": "a" * 40, "checker": "tests/jforge-tests.yaml",
            "inputs": {"tests/jforge-tests.yaml": file_digest(path)}}

    def snapshot(source, spec, output, corpus):
        data = output / "extra/sample.csv"
        data.parent.mkdir()
        data.write_text("value\n1\n")
        return shutil.copytree(source, output / source.name), {"extra/sample.csv": file_digest(data)}

    module = SimpleNamespace(review=lambda *args: None, snapshot=snapshot)
    monkeypatch.setitem(sys.modules, "reference", module)
    bind = tools["prepare"]
    local = root / "bundle"
    proof = bind(product, spec, root / "independent", local)
    assert proof["plans"] == {"acceptance": ["unit"], "release": ["unit", "cli"]}
    assert yaml.safe_load((local / "checker.yaml").read_text())["groups"][0]["isolate"] == "workspace"
    assert file_digest(path) == proof["original"]
    legacy["checked_bundle"](root, proof)
    with pytest.raises(ValueError, match="available"):
        legacy["run_gates"](root, Path(sys.executable), ["release", "release"])
    with pytest.raises(ValueError, match="selection"):
        legacy["checked_bundle"](root, dict(proof, plans={"release": ["unit"]}))
    with pytest.raises(ValueError, match="external input"):
        legacy["checked_bundle"](root, dict(proof, inputs={"extra/sample.csv": "f" * 64}))
    portable = root / "portable.tar.gz"
    assert bind(product, spec, root / "independent", portable) == proof
    with tarfile.open(portable) as stream:
        names = set(stream.getnames())
        assert {"bundle/extra/sample.csv", "bundle/source.tar", "bundle/checker.yaml"} <= names
        assert not any(Path(name).name.startswith("._") for name in names)
    cases = [{"old_id": step, "plan": p} for p, steps in proof["plans"].items() for step in steps]
    migration = {"source": {"kind": "checker", "sha256": proof["card"]}, "records": [{"cases": cases}]}
    legacy["check_mapping"](proof, migration, list(proof["plans"]))
    cases.pop()
    with pytest.raises(ValueError, match="selection"):
        legacy["check_mapping"](proof, migration, ["release"])
    entry = dict(selected=["unit", "cli"], groups={"unit": {}}, checks={"cli": ["passed"]},
                 runs=["run"], profile="release", source=proof["subject"], evidence={"card": proof["card"]})
    unit = dict(id="unit", kind="pytest", status="passed", pytest_exit_code=0)
    cli = dict(id="cli", kind="argv", status="passed")
    execution = dict(status="passed", full=True, partial=False, rerun_of=None, reused=0, source_changed=False,
                     run_id="run", profile="release", batch={"index": 1, "count": 1}, steps=[unit, cli],
                     source=entry["source"], source_end=entry["source"], evidence=entry["evidence"],
                     evidence_end=entry["evidence"])
    legacy["check_execution"](entry, execution)
    for change in (dict(steps=[unit]), dict(steps=[unit, dict(cli, status="reused")]),
                   dict(steps=[dict(unit, pytest_exit_code=1), cli]), dict(evidence_end={}), dict(full=False)):
        with pytest.raises(ValueError):
            legacy["check_execution"](entry, {**execution, **change})
    with pytest.raises(ValueError, match="changed checker steps"):
        legacy["check_execution"](dict(entry, checks={}), execution)
    ci = runpy.run_path(str(base / "compare_ci.py"))
    status = root / "release.status.json"
    status.write_text("{}")
    monkeypatch.setitem(sys.modules, "gates", module)
    module.gate_receipt = lambda folder, plan: dict(
        plan=plan, run_id="abc", host="linux", forge="1", commit=proof["commit"], checker="0001-checker",
        checks=entry["checks"], source=entry["source"], external=proof["inputs"],
    )
    gate = ci["evidence"](status)
    assert gate["scope"]["plan"] == "release"
    with pytest.raises(ValueError, match="distinct"):
        ci["compare"]([gate, gate])
    other = dict(gate, host="mac", run_id="xyz")
    assert ci["compare"]([gate, other])["scope"]["checks"] == entry["checks"]
    for key in ("checks", "source", "external"):
        with pytest.raises(ValueError, match=key):
            ci["compare"]([gate, dict(other, scope={**other["scope"], key: {}})])
    data = product / "payload.json"
    data.write_text("{}")
    package = {"tests/test_calc.py": file_digest(product / "tests/test_calc.py"),
               spec["checker"]: file_digest(path), "payload.json": file_digest(data)}
    spec.update(version="1", package={"distribution": "calc", "directory": product.name,
                                       "digest": digest_text(canonical(package))})
    identity = {"package": str(data), "versions": {"calc": "1"}}
    assert verify["package_identity"](spec, identity)["files"] == 3
    data.write_text('{"changed":true}')
    with pytest.raises(ValueError, match="reviewed tree"):
        verify["package_identity"](spec, identity)


def _compare_ci_receipts(base, root):
    ci = runpy.run_path(str(base / "compare_ci.py"))
    run = root / "forge/runs/0001-checker"
    data = run / "steps/inputs"
    data.mkdir(parents=True)
    checks = run / "steps/unit"
    checks.mkdir()
    (run / "checker.yaml").write_text("id: demo\nprofiles: {portable: [inputs, unit]}\n")
    (data / "inputs.json").write_text(json.dumps({"inputs": {"*.py": [["app.py", "a" * 64]]}}))
    (checks / "junit.xml").write_text('<testsuite tests="2"><testcase classname="sample" file="sample.py" '
                                      'name="test_one"/></testsuite>')
    row = dict(step="unit", outcome="passed", node="sample.py::test_one")
    cases = run / "cases.jsonl"
    cases.write_text(json.dumps(row) + "\n")
    selected = ["inputs", "unit"]
    item = dict(profile="portable", suite_id="demo", status="passed", run_id=run.name, acceptance_id="one",
                source=None, source_changed=False, partial=False, batch={"index": 1, "count": 1},
                reused=0, rerun_of=None, seeds=selected, groups=selected, host={"platform": "linux"},
                forge_version="1", steps=[dict(id="inputs", status="passed", kind="argv"),
                                          dict(id="unit", status="passed", kind="pytest", pytest_exit_code=0,
                                               counts=dict(consistent=True, tests=2, passed=2, failed=0,
                                                           errors=0, skipped=0, xfailed=0),
                                               python={"version": "3.10"})])
    entry = dict(status="passed", complete=True, profile="portable", selected=selected, runs=[run.name])
    result = dict(ok=True, command="test run", status="passed", acceptance_id="one", runs=[item],
                  summary=dict(status="passed", acceptance_id="one", entries=[entry]))
    (root / "ci.json").write_text(json.dumps(result))
    original = ci["evidence"](root)
    assert original["case_count"] == 1 and original["scope"]["pytest_totals"] == {"unit": 2}
    with pytest.raises(ValueError, match="at least two"):
        ci["compare"]([original])
    assert ci["compare"]([original, dict(original, host="mac")])["scope"] == original["scope"]
    for key in ("card", "inputs", "cases", "junit", "steps", "pytest_totals"):
        with pytest.raises(ValueError, match=key):
            ci["compare"]([original, dict(original, scope={**original["scope"], key: None})])
    item["steps"][1]["counts"]["passed"] = 1
    (root / "ci.json").write_text(json.dumps(result))
    with pytest.raises(ValueError, match="totals"):
        ci["evidence"](root)
    item["steps"][1]["counts"]["passed"] = 2
    (root / "ci.json").write_text(json.dumps(result))
    for bad in (dict(row, outcome="skipped"), dict(row, node="sample.py::test_other")):
        cases.write_text(json.dumps(bad))
        with pytest.raises(ValueError, match="case logs"):
            ci["evidence"](root)
    item["partial"] = True
    (root / "ci.json").write_text(json.dumps(result))
    with pytest.raises(ValueError, match="Incomplete"):
        ci["evidence"](root)


def test_validation_oracles(monkeypatch):
    """Detect invalid scans, throughput and archive access without installing HEP."""
    import itertools
    import math
    import os
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock

    root = ROOT / "tools/validation/hep"
    require_busy = runpy.run_path(str(root / "live_read.py"))["require_busy"]

    class ArchiveBusyError(RuntimeError):
        pass

    require_busy(Mock(side_effect=ArchiveBusyError), ArchiveBusyError)
    for error in (OSError, RuntimeError):
        with pytest.raises(error):
            require_busy(Mock(side_effect=error), ArchiveBusyError)
    with pytest.raises(ValueError, match="active archive"):
        require_busy(lambda: set(), ArchiveBusyError)

    runtime = runpy.run_path(str(root / "scan.py"))
    closed = []
    hooks = SimpleNamespace(shutdown_jarvis_logging=lambda: closed.append(directory.exists()))
    monkeypatch.setitem(sys.modules, "jarvishep2.logging", hooks)
    monkeypatch.setenv("JARVIS_SAMPLERS_HOME", "original")
    with pytest.raises(RuntimeError, match="scan failed"):
        with runtime["workspace"]() as directory:
            assert os.environ["JARVIS_SAMPLERS_HOME"] == str(directory / "samplers")
            raise RuntimeError("scan failed")
    assert closed == [True] and not directory.exists() and os.environ["JARVIS_SAMPLERS_HOME"] == "original"
    verify = runtime["verify_rows"]
    rows = []
    for x, y in itertools.product([0.0, 0.5, 1.0], repeat=2):
        value = (math.sin(x) * math.cos(y) + 2) ** 5
        rows.append(dict(x=x, y=y, z=value, LogL=value, LogL_Z=value))
    assert verify("Grid", 9, rows[::-1])["max_absolute_error"] == 0
    for damaged in (rows[:-1], rows[:-1] + rows[:1], rows[:-1] + [dict(rows[-1], LogL=float("nan"))],
                    rows[:-1] + [dict(rows[-1], z=0.0)]):
        with pytest.raises(ValueError):
            verify("Grid", 9, damaged)
    scaling = runpy.run_path(str(root / "scaling.py"))
    one = dict(workers=1, sample_count=16, archived=17, elapsed_sec=8.0, samples_per_sec=2.0)
    two = dict(workers=2, sample_count=16, archived=18, elapsed_sec=4.0, samples_per_sec=4.0)
    assert scaling["gate"](one, two)["speedup_ratio"] == 2
    for bad in (dict(two, archived=17), dict(two, elapsed_sec=0), dict(two, samples_per_sec=8.0)):
        with pytest.raises(ValueError, match="throughput"):
            scaling["gate"](one, bad)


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
