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
    result = cli("run", path.name, code=1)
    assert "directory" in result, str(result)
    raw = json.loads((Path(result["directory"]) / "result.json").read_text())
    case = raw["cases"][0]
    assert {a["id"]: a["actual"] for a in case["assertions"]} == dict(zip(ids, ["passed", "failed", "skipped"])), case
    assert not list(tree.glob(".*cache*"))
    _native(path, "pytest", ids[:1])
    assert cli("run", path.name, code=1)["summary"]["status"] == "failed"
    source.write_text("def test_ok(): pass\n")
    assert cli("run", path.name)["summary"]["status"] == "passed"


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
    result = cli("run", path.name, code=1)
    assert "directory" in result, str(result)
    raw = json.loads((Path(result["directory"]) / "result.json").read_text())
    case = raw["cases"][0]
    assert {a["id"]: a["actual"] for a in case["assertions"]} == dict(zip(names, ["passed", "failed", "disabled", "skipped"])), case
    assert not (tree / "Testing").exists()
    config.write_text('add_test(ok "/usr/bin/true")\n')
    _native(path, "ctest", ["ok"])
    assert cli("run", path.name)["summary"]["status"] == "passed"
