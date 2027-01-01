"""Regression checks for selection and evidence migration."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from jarvis_forge.cli import main
from jarvis_forge.verification.delivery import create_project
from test_verification_integrity import _write
from verification_examples import ARITHMETIC_RECORD


@pytest.fixture
def record(tmp_path, monkeypatch, capsys):
    project = create_project(tmp_path / "project path" / "demo")
    path = project / "bin/arithmetic.yaml"
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["cases"]["addition"]["tags"] = ["fast"]
    data["cases"]["also"] = {"title": "Another test", "target": "verify", "tags": ["extended"]}
    data["plans"]["acceptance"] = list(data["cases"])
    data["features"] = {"small": {"title": "One test", "cases": ["addition"]}}
    data["feature_sets"] = {"core": ["small"]}
    _write(path, data)
    monkeypatch.chdir(project)
    def cli(*args, code=0):
        rc = main(["--home", str(tmp_path / "home"), "--json", *args])
        io = capsys.readouterr()
        assert rc == code, (io.out[-1200:], io.err)
        return json.loads(io.out)
    return cli, path


def test_select_features_and_tags_before_preparation(record):
    """Filter before planning and prevent diagnostic selections from passing a gate."""
    cli, path = record
    args = ("run", path.name, "--plan", "acceptance")
    for kind, name in [("--tag", "fast"), ("--feature", "small"), ("--feature-set", "core")]:
        preview = cli(*args, kind, name, "--dry-run")
        assert preview["records"][0]["cases"] == ["addition"]
        result = cli(*args, kind, name)
        assert not result["accepted"] and result["summary"]["cases"] == 1
    cli(*args, "--tag", "missing", code=2)
    cli(*args, "--case", "addition", "--feature", "small", code=2)
    cli(*args, "--tag", "fast", "--batch", "1/2", "--acceptance-id", "mix", code=2)
    assert not cli("status", path.name, code=1)["accepted"]


def test_batch_gate_exact_membership(record):
    """Only one complete named series of current shards covers a declared gate."""
    cli, path = record
    args = ("run", path.name, "--plan", "acceptance")
    gate = ("status", path.name, "--acceptance-id", "full")
    cli(*args, "--batch", "2/2", code=2)
    cli(*args, "--batch", "3/2", "--acceptance-id", "full", code=2)
    cli(*args, "--batch", "2/2", "--acceptance-id", "different")
    assert not cli(*args, "--batch", "1/2", "--acceptance-id", "full")["accepted"]
    assert not cli(*gate, code=1)["accepted"]
    second = cli(*args, "--batch", "2/2", "--acceptance-id", "full")
    assert not cli("status", path.name, code=1)["accepted"]
    assert cli(*gate)["accepted"]
    assert not cli("run", "--resume", second["run_id"])["accepted"]
    cli(*args, "--batch", "1/2", "--acceptance-id", "full")
    assert "acceptance.duplicate" in str(cli(*gate, code=1))


def test_batch_gate_rejects_changed_evidence(record):
    """Editing a record or a shard log invalidates the combined report."""
    cli, path = record
    for index in (1, 2):
        result = cli("run", path.name, "--plan", "acceptance", "--batch", f"{index}/2", "--acceptance-id", "edit")
    gate = ("status", path.name, "--acceptance-id", "edit")
    assert cli(*gate)["accepted"]
    saved = path.read_bytes()
    path.write_bytes(saved + b"\n")
    assert not cli(*gate, code=1)["accepted"]
    path.write_bytes(saved)
    assert cli(*gate)["accepted"]
    log = next(Path(result["directory"]).rglob("stdout.log"))
    log.write_text("corrupt")
    assert not cli(*gate, code=1)["accepted"]

def test_measurement_comparison_is_explicit():
    """Record changes without implicit tolerance and compare only aligned finite values."""
    from jarvis_forge.verification.comparison import align, compare_value

    def sample(value, unit="GeV"):
        return {"value": value, "unit": unit}
    assert compare_value(sample(0), sample(1))["verdict"] == "recorded"
    assert compare_value(sample(0), sample(1))["review"]
    assert compare_value(sample(0), sample(1), policy={"rel": 1})["verdict"] == "failed"
    assert compare_value(sample(0), sample(1), policy={"abs": 1})["relative"] is None
    assert compare_value(sample(0.3), sample(0.4), policy={"abs": 0.1})["verdict"] == "passed"
    assert compare_value(sample(-10), sample(-11), policy={"rel": 0.1})["verdict"] == "passed"
    assert compare_value(sample(10**50), sample(10**50+1), policy={"abs": 0})["verdict"] == "failed"
    for value in [True, float("nan"), float("inf"), "10"]:
        assert compare_value(sample(0), sample(value), policy={"abs": 2})["verdict"] == "incomparable"
    assert compare_value(sample(0), sample(1, "kg"))["verdict"] == "incomparable"
    assert compare_value(sample(0), sample(1), policy={"reference": "other", "abs": 2})["verdict"] == "no_reference"
    assert align({"x": sample(1)}, {})["x"]["verdict"] == "missing"


def test_command_json_evidence_port(record):
    """Pass a verified file to the next step and detect byte-only edits to the archive."""
    cli, path = record
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["modules"]["calculate"] = {
        "type": "command.json", "uses": {"program": "subject"},
        "inputs": {"argv": ["-c", "import json; json.dump({'value':3},open('value.json','w')); raise SystemExit(7)"],
                   "output": "value.json", "exit_codes": [7]}}
    data["modules"]["sum"] = {"type": "json.select", "inputs": {
        "document": "${calculate.document}", "pointer": "/value"}}
    _write(path, json.loads(json.dumps(data).replace("sum.result", "sum.value")))
    result = cli("run", path.name)
    assert result["summary"]["status"] == "passed"
    directory = Path(result["directory"])
    file = next(directory.rglob("value.json"))
    file.write_bytes(file.read_bytes() + b"\n")
    assert not cli("run", "--resume", result["run_id"], code=1).get("accepted")
    for name in ("bad.json", "../outside"):
        changed = yaml.safe_load(path.read_text())
        changed["modules"]["calculate"]["inputs"]["output"] = name
        _write(path, changed)
        assert cli("run", path.name, code=1)["summary"]["status"] == "failed"

def _native(path, framework, tests):
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["inputs"] = {"suite": {"path": "data/suite", "media_type": "application/x-directory"}}
    slot = "python" if framework == "pytest" else "program"
    if framework == "ctest":
        data["subject"]["name"] = "ctest"
        data["environment"] = {}
    data["modules"] = {"suite": {"type": f"{framework}.run", "uses": {slot: "subject"},
                                  "inputs": {"tree": "${inputs.suite}", "tests": tests}}}
    data["cases"]["addition"].update(target="suite", observe={"results": {"from": "${suite.results}"}})
    _write(path, data)
    tree = path.parents[1] / "data/suite"
    tree.mkdir(exist_ok=True, parents=True)
    return tree


def test_pytest_native_status_and_inventory(record):
    """Collect real pytest node ids and retain per-item outcomes on a failed process."""
    cli, path = record
    ids = ["test_math.py::test_" + name for name in ("ok", "bad", "skip")]
    tree = _native(path, "pytest", ids)
    source = tree / "test_math.py"
    source.write_text("import pytest\ndef test_ok(): pass\ndef test_bad(): assert False\ndef test_skip(): pytest.skip('why')\n")
    listing = ("project", "list", "--cases", path.name)
    assert cli(*listing)["records"][0]["cases"][0]["id"] == "addition"
    assert cli(*listing, "--discover")["records"][0]["native"][0]["discovered"] == ids
    assert not (path.parents[1] / ".jforge/runs").exists()
    result = cli("run", path.name, code=1)
    assert "directory" in result, str(result)
    raw = json.loads((Path(result["directory"]) / "result.json").read_text())
    case = raw["cases"][0]
    assert {a["id"]: a["actual"] for a in case["assertions"]} == dict(zip(ids, ["passed", "failed", "skipped"])), case
    assert not list(tree.glob(".*cache*"))
    _native(path, "pytest", ids[:1])
    mismatch = cli(*listing, "--discover", code=1)
    assert mismatch["records"][0]["native"][0]["unexpected"] == ids[1:]
    assert cli("run", path.name, code=1)["summary"]["status"] == "failed"
    source.write_text("def test_ok(): pass\n")
    assert cli("run", path.name)["summary"]["status"] == "passed"
    # Splitting a shared runner by pytest ID must isolate failures and the selected closure.
    source.write_text("""import unittest
class Batch(unittest.TestCase):
    def test_good(self):
        for i in range(2):
            with self.subTest(i=i):
                self.assertLess(i, 2)
    def test_bad(self):
        self.fail("intentional")
""")
    data = yaml.safe_load(path.read_text())
    data["modules"]["suite"]["inputs"]["tests"] = []
    data["cases"] = {name: {"target": "suite", "native": "test_math.py::Batch::test_" + name, "title": name}
                     for name in ("bad", "good")}
    data["plans"] = {"daily": ["bad", "good"]}
    _write(path, data)
    result = cli("run", path.name, code=1)
    assert result["summary"]["failed"] == result["summary"]["passed"] == 1
    case = cli("show", result["run_id"], "--case", "good", "--report")["report"]["cases"][0]
    assert case["verdict"] == "passed" and len(case["assertions"]) == 1
    assert case["observations"]["duration"]["value"] >= 0
    rerun = cli("run", path.name, "--case", "good")
    assert rerun["summary"]["cases"] == 1
    batch = json.loads(next(Path(rerun["directory"]).rglob("native.json")).read_text())
    assert batch["tests"] == [data["cases"]["good"]["native"]]
    from jarvis_forge.verification.case_history import outcome
    source.write_text(source.read_text().replace('self.fail("intentional")', 'self.skipTest("optional")'))
    data["modules"]["suite"]["inputs"]["allow_skips"] = {data["cases"]["bad"]["native"]: "optional"}
    _write(path, data)
    accepted = cli("run", path.name)
    selected = cli("show", accepted["run_id"], "--case", "bad", "--report")["report"]["cases"][0]
    assert selected["verdict"] == "passed" and outcome(selected) == "skipped"
    data["modules"]["suite"]["inputs"]["allow_skips"][data["cases"]["bad"]["native"]] = "another reason"
    _write(path, data)
    assert cli("run", path.name, code=1)["summary"]["failed"] == 1
    data["cases"]["bad"]["native"] = data["cases"]["good"]["native"]
    _write(path, data)
    cli("run", path.name, "--dry-run", code=2)


def test_ctest_native_status_and_junit_integrity(record):
    """Reject missing or contradictory JUnit evidence and check installed CTest when available."""
    from xml.etree.ElementTree import ParseError
    from jarvis_forge.verification.adapters.native import junit_cases
    case = b'<testcase name="a" status="run"/>'
    report = b'<testsuite tests="1">' + case + b'</testsuite>'
    assert junit_cases(report, ["a"])["a"] == {"status": "passed", "log": None}
    for damaged in (report[:-6], report.replace(case, case * 2), report.replace(case, b""),
                    report.replace(b'"run"', b'"notrun"'), report.replace(b'"1"', b'"2"')):
        with pytest.raises((ValueError, ParseError)):
            junit_cases(damaged, ["a"])
    if not shutil.which("ctest"):
        return
    cli, path = record
    names = ["ok", "bad", "off", "skip"]
    tree = _native(path, "ctest", names)
    config = tree / "CTestTestfile.cmake"
    config.write_text('add_test(ok "/usr/bin/true")\nadd_test(bad "/usr/bin/false")\n'
                      'add_test(off "/usr/bin/true")\nset_tests_properties(off PROPERTIES DISABLED TRUE)\n'
                      'add_test(skip "/usr/bin/false")\nset_tests_properties(skip PROPERTIES SKIP_RETURN_CODE 1)\n')
    inventory = cli("project", "list", "--cases", path.name, "--discover")
    assert inventory["records"][0]["native"][0]["discovered"] == names
    result = cli("run", path.name, code=1)
    assert "directory" in result, str(result)
    raw = json.loads((Path(result["directory"]) / "result.json").read_text())
    case = raw["cases"][0]
    assert {a["id"]: a["actual"] for a in case["assertions"]} == dict(zip(names, ["passed", "failed", "disabled", "skipped"])), case
    assert not (tree / "Testing").exists()
    config.write_text('add_test(ok "/usr/bin/true")\n')
    _native(path, "ctest", ["ok"])
    assert cli("run", path.name)["summary"]["status"] == "passed"


def test_producer_reuse_keeps_source_and_invalidates_corruption(record, tmp_path):
    """Preserve an original sample across downstream edits and rerun when bytes or seed change."""
    cli, path = record
    counter = tmp_path / "generations"
    data = yaml.safe_load(ARITHMETIC_RECORD.replace("sum.result", "sum.value"))
    data["parameters"]["seed"] = "1"
    data["modules"]["generate"] = {
        "type": "command.json", "uses": {"program": "subject"}, "reuse": True,
        "inputs": {"argv": ["-c", "from pathlib import Path; import sys; "
                            "Path('sample.json').write_text(sys.argv[1]); "
                            "open(sys.argv[2],'a').write(sys.argv[1])",
                            "${parameters.seed}", str(counter)], "output": "sample.json"}}
    data["modules"]["sum"] = {"type": "json.select", "inputs": {
        "document": "${generate.document}", "pointer": ""}}
    data["parameters"]["expected"] = 1

    def run(*args):
        _write(path, data)
        report = cli("run", path.name, *args)
        folder = Path(report["directory"])
        result = json.loads((folder / "result.json").read_text())
        return folder, result["cases"][0]["origin"].get("reused", {}), result["run_id"]

    original, previous, source_id = run()
    assert not previous and counter.read_text() == "1"
    data["modules"]["sum"]["inputs"]["schema"] = {"type": "integer"}
    copy, origins, _ = run()
    assert source_id in origins["generate"] and counter.read_text() == "1"
    assert not next(original.rglob("sample.json")).samefile(next(copy.rglob("sample.json")))
    next(original.rglob("sample.json")).write_text("0")
    assert not run()[1] and counter.read_text() == "11"
    data["parameters"].update(seed="2", expected=2)
    assert not run()[1] and counter.read_text() == "112"
    assert not run("--full")[1] and counter.read_text() == "1122"
    data["modules"]["generate"]["reuse"] = False
    assert not run()[1] and counter.read_text() == "11222"


def test_offline_rules_and_byte_comparison(record, tmp_path):
    """Reassess numbers and file bytes without rerunning either command or editing its evidence."""
    cli, path = record
    data = yaml.safe_load(ARITHMETIC_RECORD.replace("sum.result", "sum.value"))
    data["modules"]["generate"] = {
        "type": "command.json", "uses": {"program": "subject"},
        "inputs": {"argv": ["-c", "from pathlib import Path; import sys; "
                            "Path('sample.json').write_bytes(Path(sys.argv[1]).read_bytes())",
                            str(tmp_path / "live")], "output": "sample.json"}}
    data["modules"]["sum"] = {"type": "json.select", "inputs": {
        "document": "${generate.document}", "pointer": "/value"}}
    data["modules"]["verify"]["needs"] = ["sum"]
    data["modules"]["verify"]["inputs"].update(actual="${generate.exit}", expected=0)
    _write(path, data)
    runs = []
    for sample in ('{"value": 10}', '{"value":10}', '{"value":11}'):
        (tmp_path / "live").write_text(sample)
        runs.append(cli("run", path.name))
    (tmp_path / "live").unlink()
    start, same, changed = [r["run_id"] for r in runs]
    args = ("compare", start, changed, "--check")
    assert cli(*args)["review"]
    assert not cli("compare", start, same, "--check")["review"]
    failed = cli("compare", start, same, "--bytes", "--check", code=1)
    assert not failed["files"][0]["same"]
    rules = tmp_path / "rules.yaml"

    def evaluate(rule, code):
        _write(rules, {"schema_version": 1, "kind": "comparison",
                       "cases": {"addition": {"value": rule}}})
        return cli(*args, "--rules", str(rules), code=code)
    old = evaluate({"unit": "1", "abs": 0.9}, 1)
    fresh = evaluate({"unit": "1", "rel": 0.1}, 0)
    assert old["rules_digest"] != fresh["rules_digest"]
    assert fresh["cases"][0]["observations"]["value"]["verdict"] == "passed"
    assert not evaluate({"unit": "events", "abs": 2}, 1)["comparable"]
    evaluate({"unit": "1", "abs": -1}, 2)
    assert cli(*args)["cases"][0]["observations"]["value"]["verdict"] == "recorded"


def test_archival_reports_and_history(record):
    """Render a stable case history and refuse to display corrupted runs as valid evidence."""
    cli, path = record
    daily = cli("run", path.name)
    identifier = daily["run_id"]
    history = cli("history", "--record", "arithmetic", "--plan", "daily",
                  "--case", "addition", "--item", "value")["runs"]
    assert len(history) == 1 and history[0]["valid"] is True
    assert history[0]["measurements"][0]["observations"]["value"]["value"] == 3
    assert not cli("history", "--record", "other")["runs"]
    view = cli("show", identifier, "--report", "--case", "addition")["report"]
    assert view["cases"][0]["verdict"] == "passed"
    from jarvis_forge.verification.library import render
    assert "addition" in render(view, "md")
    assert "addition," in render(view, "csv")
    assert json.loads(render(view, "json")) == view
    path.write_text("invalid record changed since execution")
    assert cli("show", identifier, "--report")["report"]["source_digest"] == view["source_digest"]
    next(Path(daily["directory"]).rglob("stdout.log")).write_text("edited")
    assert not cli("history", "--record", "arithmetic")["runs"][0]["valid"]
    # A damaged input archive prevents rendering, a CLI input error.
    assert cli("show", identifier, "--report", code=2)["ok"] is False

    data = yaml.safe_load(ARITHMETIC_RECORD)
    obs = data["cases"]["addition"]["observe"]
    obs["value"]["compare"] = {"reference": "expected", "revision": "r1", "value": 0, "abs": 3}
    from jarvis_forge.verification.migration import _dump
    path.write_text(_dump(data))
    run = cli("run", path.name)
    first = cli("show", run["run_id"], "--report")["report"]["cases"][0]["assertions"][-1]
    assert first["absolute"] == first["limit"] == 3 and first["relative"] is None
    obs["value"]["compare"].update(abs=2, revision="r2")
    obs["second"] = {"from": "${sum.result}", "compare": {"reference": "expected", "revision": "r2", "value": True}}
    path.write_text(_dump(data))
    bad = cli("run", path.name, "--case", "addition", code=1)
    detail = cli("show", bad["run_id"], "--report")["report"]["cases"][0]
    assert [a["verdict"] for a in detail["assertions"] if a["op"] == "compare"] == ["failed", "incomparable"]
    assert cli("show", run["run_id"], "--report")["report"]["cases"][0]["assertions"][-1] == first
    import sqlite3
    from contextlib import closing
    cli("history", "--project", str(path.parents[1]))
    index = next((path.parents[3] / "home").rglob("history.sqlite3"))
    index.write_bytes(b"corrupted")
    cli("history", "--project", str(path.parents[1]))
    with closing(sqlite3.connect(index)) as db:
        assert db.execute("SELECT count(*) FROM runs").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM runs WHERE partial=1").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM runs WHERE elapsed_seconds >= 0").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM cases WHERE active_seconds >= 0").fetchone()[0] >= 2
        assert db.execute("SELECT count(*) FROM comparisons WHERE passed=0").fetchone() == (2,)


def test_native_dependencies_follow_the_selected_closure(record, monkeypatch, tmp_path):
    """Preview and execution must reject a missing runner without imposing it on ordinary Python cases."""
    import os
    import venv

    cli, path = record
    venv.EnvBuilder(with_pip=False).create(tmp_path / "external")
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "external/bin") + os.pathsep + os.environ["PATH"])
    tree = _native(path, "pytest", ["test_one.py::test_ok"])
    (tree / "test_one.py").write_text("def test_ok(): pass\n")
    data = yaml.safe_load(path.read_text())
    plain = yaml.safe_load(ARITHMETIC_RECORD)
    data["modules"].update(plain["modules"])
    data["cases"]["plain"] = {"title": "No native runner", "target": "verify"}
    data["plans"]["daily"].append("plain")
    _write(path, data)
    for args in [("run", path.name, "--dry-run"), ("project", "install", path.name, "--no-install")]:
        plan = cli(*args, code=1)
        assert plan["blocked"] and any(a["kind"] == "module" and a["name"] == "pytest"
                                       and a["action"] == "blocked" for a in plan["actions"])
    assert not (path.parents[1] / ".jforge/runs").exists()
    result = cli("run", path.name, "--case", "plain", "--no-install")
    assert result["summary"]["status"] == "passed"


def test_required_status_cli(record):
    """The CLI must propagate an ordinary producer decision and retain all evidence."""
    cli, path = record
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["plans"] = {"acceptance": ["addition"]}
    data["default"] = "acceptance"
    data["modules"] = {"check": {"type": "json.select", "inputs": {"value": {}, "pointer": "/result"}}}
    data["cases"]["addition"].update(target="check", observe={
        "quality": {"from": "${check.value}", "pointer": "/quality", "compare": "required"},
        "value": {"from": "${check.value}", "pointer": "/number", "compare": {
            "reference": "expected", "revision": "1", "value": 10, "abs": 0.5, "rel": 0.05, "combine": "sum"}}
    })
    for decision in ("failed", "missing", "incompatible", "reported", "passed"):
        data["modules"]["check"]["inputs"]["value"] = {"result": {"quality": decision, "number": 11}}
        _write(path, data)
        code = int(decision != "passed")
        run = cli("run", path.name, code=code)
        assert run["status"] == ("failed" if code else "passed")
        if code:
            assert run["failures"][0]["code"] == "case.comparison"
        case = cli("show", run["run_id"], "--report")["report"]["cases"][0]
        assert case["execution"] == "succeeded"
        checks = {item["id"]: item for item in case["assertions"]}
        assert checks["quality"]["actual"] == decision
        assert checks["value"]["passed"] and checks["value"]["combine"] == "sum"
        assert checks["value"]["limit"] == 1
        assert cli("status", path.name, "--plan", "acceptance", code=code)["accepted"] == (not code)
    compare = data["cases"]["addition"]["observe"]["value"]["compare"]
    del compare["combine"]
    _write(path, data)
    default = cli("run", path.name, code=1)
    checks = cli("show", default["run_id"], "--report")["report"]["cases"][0]["assertions"]
    decision = next(a for a in checks if a["id"] == "value")
    assert decision["combine"] == "any" and decision["limit"] == 0.5
    compare["combine"] = "unknown"
    _write(path, data)
    assert not cli("run", path.name, "--dry-run", code=2)["ok"]
