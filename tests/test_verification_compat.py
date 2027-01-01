"""Exercise migration, native receipts and performance through the public CLI."""
from pathlib import Path
import json
import shutil

import pytest
import yaml

from jarvis_forge.cli import main
from jarvis_forge.verification.delivery import create_project
from test_verification_integrity import _write
from test_verification_migration import _native
from verification_examples import ARITHMETIC_RECORD


@pytest.fixture
def cli(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    def invoke(*args, code=0):
        result = main(["--json", "--home", str(tmp_path / "home"), *map(str, args)])
        streams = capsys.readouterr()
        assert result == code, (streams.out[-1400:], streams.err[-480:])
        return json.loads(streams.out)
    return invoke


def test_suite_to_record(cli, tmp_path):
    """Snapshots survive removal of originals and preserve activation, argv, Bash and nonzero exits."""
    (tmp_path / "factor").write_text("21")
    (tmp_path / "setup.sh").write_text("export DOUBLE=2\n")
    card = tmp_path / "suite.yaml"
    card.write_text("""schema_version: 1
id: calculation
inputs: {number: factor}
environment: {shell: setup.sh}
steps:
- id: calculate
  script: 'echo $(($(cat "${input:number}") * DOUBLE)) > result'
  artifacts: [result]
- id: verify
  needs: [calculate]
  cwd: '${run_dir}/workspace'
  argv: ['${python}', '-c', 'import sys; sys.exit(4 if open("result").read().strip()=="42" else 1)']
  expect_exit_code: 4
""")
    cli("project", "create", "math", "--from", card)
    (tmp_path / "factor").unlink()
    (tmp_path / "setup.sh").unlink()
    data = cli("run", "math/bin/imported.yaml")
    assert data["summary"]["status"] == "passed"
    run = tmp_path / "math" / data["directory"]
    assert next(run.rglob("outputs/result")).read_text().strip() == "42"
    assert len(list(run.rglob("activation.json"))) == 2


def test_bench_repeats_and_artifacts(cli, tmp_path):
    """Migrate deterministic seed generation and two repeats fed from verified upstream artifacts."""
    path = tmp_path / "bench.yaml"
    path.write_text("""kind: bench
name: trial
cases: {matrix: {n: [1]}, name: 'n${n}'}
steps:
- name: generate
  seed: 0
  reuse: true
  commands:
    - 'test "$SEED" = "${seed}" && echo "$SEED" > raw.json'
  outputs: {raw: raw.json}
- name: measure
  after: [generate]
  repeat: 2
  commands:
    - 'test -z "$SEED" && echo $(($(cat ${generate.outputs.raw}) + ${repeat.index})) > result.json'
  verify: 'test -s result.json'
  outputs: {answer: result.json}
- name: seeded
  after: [measure]
  seed: 0
  repeat: 2
  commands:
    - 'test "$SEED" = "${seed}" && echo "$SEED" > seed.json'
  outputs: {number: seed.json}
""")
    from jarvis_forge import bench
    from jarvis_forge.storage import ForgeHome

    home = ForgeHome(tmp_path / "original")
    home.initialize()
    original = bench.run(home, path)
    assert original["status"] in ("passed", "reported")
    assert sorted(int(p.read_text()) for p in (home.root / "bench/data").rglob("seed.json")) == [0, 1]
    cli("project", "create", "bench-project", "--from", path)
    target = "bench-project/bin/imported.yaml"
    data = cli("run", target)
    assert data["summary"]["status"] == "reported"
    run = tmp_path / "bench-project" / data["directory"]
    for filename in ("result.json", "seed.json"):
        assert sorted(int(p.read_text()) for p in run.glob(f"modules/**/work/{filename}")) == [0, 1]
    second = cli("run", target)
    assert len(list((tmp_path / "bench-project" / second["directory"]).rglob("reuse.json"))) == 1


def test_checker_target_and_status(cli, tmp_path):
    """Execute the original checker with its exact group, inventory, skip and stale-source checks."""
    from jarvis_forge.storage import ForgeHome
    from test_test_run import project

    ForgeHome(tmp_path / "home").initialize()
    root, card = project(tmp_path, profiles={"check": ["unit"], "acceptance": ["unit"]},
                         coverage={"paths": ["tests/test_*.py"]})
    cli("validate", card)
    view = cli("project", "list", "--cases", card, "--discover")
    assert view["records"][0]["native"]["confirmed"]
    assert cli("check", card, "--dry-run")["dry_run"]
    assert cli("run", card, "--plan", "acceptance")["status"] == "passed"
    assert cli("status", card)["accepted"]
    (root / "src/lib.py").write_text("VALUE=2\n")
    assert not cli("status", card, code=1)["accepted"]


def test_native_exact_skip_and_receipt(cli, tmp_path):
    """A declared skip must match the exact native reason and retain verified per-case logs."""
    root = create_project(tmp_path / "native")
    path = root / "bin/arithmetic.yaml"
    node = "test_suite.py::test_skip"
    tree = _native(path, "pytest", [node])
    data = yaml.safe_load(path.read_text())
    data["modules"]["suite"]["inputs"]["allow_skips"] = {node: "no GPU"}
    _write(path, data)
    file = tree / "test_suite.py"
    file.write_text("import pytest\ndef test_skip(): print('device'); pytest.skip('no GPU')\n")
    ok = cli("run", path)
    run = root / ok["directory"]
    assert json.loads(next(run.rglob("items.jsonl")).read_text())["completed"] == 1
    assert json.loads(next(run.rglob("progress.jsonl")).read_text())["id"] == node
    assert "device" in next(run.rglob("items/*/stdout.log")).read_text()
    file.write_text("import pytest\ndef test_skip(): pytest.skip('unplanned')\n")
    assert cli("run", path, code=1)["summary"]["status"] == "failed"


def test_measurement_history(cli, tmp_path, monkeypatch):
    """Retain CPU, elapsed time, RSS units, measurement scope and mode in per-step history."""
    root = create_project(tmp_path / "sample")
    monkeypatch.chdir(root)
    path = root / "bin/arithmetic.yaml"
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["modules"] = {"measure": {"type": "performance.run", "uses": {"program": "subject"},
                                   "inputs": {"argv": ["-c", "print(1)"], "mode": "release"}}}
    data["cases"]["addition"].update(target="measure", observe={
        "time": {"from": "${measure.measurements}", "pointer": "/elapsed_seconds", "unit": "s"}})
    _write(path, data)
    result = cli("run", path)
    metrics = json.loads(next(Path(result["directory"]).rglob("measurements.json")).read_text())
    assert metrics["scope"] and metrics["mode"] == "release" and metrics["elapsed_seconds"] > 0
    assert metrics["cpu_seconds"] >= 0 and metrics["method"] == "getrusage"
    assert metrics.get("peak_rss_bytes", 0) > 0 or "peak_rss_bytes" in metrics["unobserved"]
    assert cli("history", "--step", "measure")["runs"][0]["steps"][0]["measurements"] == metrics


def test_registered_playlist_cannot_shrink(cli, tmp_path):
    """Protect a registered plan even when a previously successful record remains in the playlist."""
    root = create_project(tmp_path / "gate")
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["plans"]["acceptance"] = ["addition"]
    _write(root / "bin/arithmetic.yaml", data)
    _write(root / "bin/second.yaml", {**data, "name": "second"})
    manifest = root / "jarvis.forge.yaml"
    original = manifest.read_text()
    manifest.write_text(original + "  - card: bin/second.yaml\n")
    assert cli("project", "register", root)["revision"] == 1
    for path in (root / "bin").glob("*.yaml"):
        cli("run", path, "--plan", "acceptance")
    assert cli("status", root)["accepted"]
    manifest.write_text(original)
    assert cli("status", root, code=1)["reasons"][0]["code"] == "acceptance.scope"
    cli("project", "register", root, code=2)
    assert cli("project", "register", root, "--revision", "1")["revision"] == 2
    assert cli("status", root)["accepted"]


def test_catalog_to_independent_record(cli, tmp_path):
    """Preserve catalog metadata, real checker reports and exact source identity after migration."""
    from jarvis_forge.storage import ForgeHome
    from test_test_run import project
    from test_catalog import catalog

    ForgeHome(tmp_path / "home").initialize()
    root, card = project(tmp_path, profiles={"acceptance": ["unit"], "check": ["unit"]},
                         coverage={"paths": ["tests/test_*.py"]})
    index = catalog(tmp_path, [{"id": "sample", "path": card.relative_to(tmp_path).as_posix()}])
    assert cli("validate", index)["target"] == "catalog"
    cli("project", "create", "converted", "--from", index)
    target = "converted/bin/sample.yaml"
    assert cli("check", target)["status"] == "passed"
    assert cli("run", target)["status"] == "passed"
    assert cli("status", target)["accepted"]
    (root / "src/lib.py").write_text("VALUE = 42\n")
    assert not cli("status", target, code=1)["accepted"]


def test_old_suite_comparison_read_only(cli, tmp_path, monkeypatch):
    """Compare old receipts without rewriting them and reject a damaged input snapshot."""
    from jarvis_forge.runner import execute
    from jarvis_forge.storage import ForgeHome
    from test_workflow import command, suite

    home = ForgeHome(tmp_path / "home")
    home.initialize()
    # Pin just the required command. Background Xcode probing is unrelated to this archive test.
    (tmp_path / "bash").symlink_to(shutil.which("bash"))
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "sample.txt").write_text("42")
    path = suite(tmp_path, [command()], inputs={"sample": "sample.txt"})
    left, right = execute(home, path), execute(home, path)
    before = list(home.root.rglob("*"))
    args = ("compare", left["run_id"], right["run_id"], "--check")
    assert cli(*args)["check_passed"]
    assert before == list(home.root.rglob("*"))
    next((Path(left["path"]) / "inputs").rglob("sample.txt")).write_text("edited")
    assert cli(*args, code=1)["status"] == "not_comparable"


def test_provider_revision_is_bound(cli, tmp_path, monkeypatch):
    """Only dispatch a complete, explicitly registered adapter with matching descriptor bytes."""
    from jarvis_forge.verification import adapters
    from jarvis_forge.verification.adapters.extension import Extension

    root = create_project(tmp_path / "extension")
    path = root / "bin/arithmetic.yaml"
    descriptor = root / "modules/provider.yaml"
    descriptor.parent.mkdir(exist_ok=True)
    descriptor.write_text("""schema_version: 1
provider: acme
revision: "1"
capabilities:
  increment:
    inputs: {value: {type: integer}}
    outputs: {result: {type: integer}}
""")
    record = yaml.safe_load(ARITHMETIC_RECORD)
    record["imports"] = {"acme": {"provider": "acme", "revision": "1", "descriptor": "modules/provider.yaml"}}
    record["modules"]["sum"] = {"type": "acme.increment", "inputs": {"value": 2}}
    _write(path, record)

    def increment(ctx, value):
        return {"result": value + 1}

    monkeypatch.setattr(adapters, "_extensions", {})
    with pytest.raises(ValueError):
        adapters.register_provider(descriptor, {})
    adapters.register_provider(descriptor, {"increment": Extension(increment)})
    with pytest.raises(ValueError):
        adapters.register_provider(descriptor, {"increment": Extension(increment)})
    assert cli("run", path)["status"] == "passed"
    descriptor.write_text(descriptor.read_text() + "\n# Another revision in disguise\n")
    assert cli("run", path, code=1)["status"] == "failed"


def test_measurement_context_mismatch(cli, tmp_path, monkeypatch):
    """Identical programs measured in distinct build modes or on different machines cannot compare."""
    root = create_project(tmp_path / "performance")
    monkeypatch.chdir(root)
    path = root / "bin/arithmetic.yaml"
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["modules"] = {"measure": {"type": "performance.run", "uses": {"program": "subject"},
                                   "inputs": {"argv": ["-c", "pass"], "mode": "release"}}}
    data["cases"]["addition"].update(target="measure", observe={
        "time": {"from": "${measure.measurements}", "pointer": "/elapsed_seconds", "unit": "s"}})
    _write(path, data)
    first = cli("run", path)
    data["modules"]["measure"]["inputs"]["mode"] = "asan"
    _write(path, data)
    second = cli("run", path)
    diff = cli("compare", first["run_id"], second["run_id"], "--check", code=1)
    assert "identity.measurement" in {r["code"] for r in diff["reasons"]}
    from jarvis_forge.verification.adapters import tasks
    real = tasks.measure

    def another_machine(*args, **kwargs):
        payload = real(*args, **kwargs)
        payload["measurements"]["host"][-1] = "different-machine"
        return payload

    from jarvis_forge.verification.adapters import ADAPTERS
    monkeypatch.setattr(ADAPTERS["performance.run"], "handler", another_machine)
    third = cli("run", path)
    diff = cli("compare", second["run_id"], third["run_id"], "--check", code=1)
    assert "identity.measurement" in {r["code"] for r in diff["reasons"]}


def test_suite_failure_blocks_only_descendants(cli, tmp_path):
    """One failed step blocks linked work while the independent branch still runs."""
    card = tmp_path / "flow.yaml"
    card.write_text("""schema_version: 1
id: failure
steps:
- {id: prepare, script: "exit 9"}
- {id: blocked, needs: [prepare], script: "echo never"}
- {id: independent, script: "echo still-ran"}
""")
    cli("project", "create", "failure", "--from", card)
    result = cli("run", "failure/bin/imported.yaml", code=1)
    folder = tmp_path / "failure" / result["directory"]
    body = json.loads((folder / "result.json").read_text())
    rows = {item["case"]: item["execution"] for item in body["cases"]}
    assert rows == {"prepare": "failed", "blocked": "blocked", "independent": "succeeded"}


def test_checker_v1_conversion(cli, tmp_path):
    """Keep an explicit check and an ordinary default without granting a v1 card formal acceptance."""
    from jarvis_forge.storage import ForgeHome
    from test_checker import config, command

    ForgeHome(tmp_path / "home").initialize()
    inputs = tmp_path / "original"
    inputs.mkdir()
    (inputs / "value").write_text("1")
    source = config(inputs, [command("first", ["value"])])
    assert cli("check", source)["status"] == "passed"
    cli("project", "create", "old", "--from", source)
    target = "old/bin/regression.yaml"
    assert cli("run", target)["plan"] == "daily"
    assert cli("check", target)["plan"] == "check"
    assert not cli("status", target, code=1)["accepted"]
