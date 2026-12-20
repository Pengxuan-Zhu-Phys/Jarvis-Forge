"""Reference policy tests use temporary archives and simulated terminal input."""
import io
import json
from pathlib import Path
import shutil
import sys

import pytest
import yaml

from jarvis_forge.storage import ForgeError
from jarvis_forge.verification import commands, references
from jarvis_forge.verification.comparison import compare_value, policies
from jarvis_forge.verification.delivery import create_project
from jarvis_forge.verification.run import run_target
from jarvis_forge.verification.yamlutil import load_yaml
from verification_examples import ARITHMETIC_RECORD
from test_verification_integrity import _write


class Terminal(io.StringIO):
    def isatty(self):
        return True


@pytest.fixture
def sample(tmp_path, monkeypatch):
    root = create_project(tmp_path / "history")
    card = root / "bin/arithmetic.yaml"
    source = tmp_path / "counter"
    d = yaml.safe_load(ARITHMETIC_RECORD)
    d["execution"] = {"require": "complete"}
    d["cases"]["addition"]["target"] = "sum"
    d["modules"] = {
        "command": {"type": "command.json", "uses": {"program": "subject"},
                    "inputs": {"argv": ["-c", f"import shutil; shutil.copyfile({str(source)!r},'value.json')"],
                               "output": "value.json"}},
        "sum": {"type": "json.select", "inputs": {"document": "${command.document}", "pointer": ""}}}
    d["cases"]["addition"]["observe"]["value"]["from"] = "${sum.value}"
    _write(card, d)

    def run(value):
        source.write_text(json.dumps(value))
        result = run_target("bin/arithmetic.yaml", cwd=root, root=root/".jforge/runs")
        assert result["summary"]["status"] == "reported"
        return result

    def approve(record, revision=0, rules=None):
        with monkeypatch.context() as m:
            m.setattr(sys, "stdin", Terminal(record["run_id"] + "\n"))
            m.setattr(sys, "stderr", Terminal())
            return references.review(root, record["run_id"], revision=revision,
                                     reason="Simulated approval in test", rules=rules)
    return root, run, approve


def test_reference_is_explicit_and_immutable(sample):
    """No fallback to latest, scripted approval or stale revision can update golden evidence."""
    root, run, approve = sample
    first = run(428)
    assert commands.compare_command("golden", first["run_id"], cwd=root)["exit"] == 1
    with pytest.raises(ForgeError, match="terminal"):
        references.review(root, first["run_id"], revision=0, reason="cannot approve")
    assert approve(first)["reference"]["revision"] == 1
    shutil.rmtree(first["directory"])
    for value in (421, 421):
        newer = run(value)
        record = json.loads((Path(newer["directory"])/"comparison.json").read_text())
        assert record["review"] and "advanced" not in record
        diff = record["comparisons"]["golden"]["cases"][0]["observations"]["value"]
        assert diff["absolute"] == 7 and diff["verdict"] == "recorded"
    with pytest.raises(ForgeError, match="changed"):
        approve(newer)
    assert references.review(root, newer["run_id"])["revision"] == 1
    assert approve(newer, 1)["reference"]["revision"] == 2


def test_daily_reference_requires_both_policies(sample):
    """A series of small shifts must not drift away from the original golden value."""
    root, run, approve = sample
    rules = root / "rules.yaml"
    rules.write_text('schema_version: 1\nkind: comparison\ncases:\n  addition:\n    value: {unit: "1", abs: 2}\n')
    approve(run(10), rules=rules)
    second = run(12)
    assert references.review(root, second["run_id"])["revision"] == 2
    third = run(14)
    review = json.loads((Path(third["directory"])/"comparison.json").read_text())
    assert review["review"] and not review.get("advanced")
    assert review["comparisons"]["golden"]["review"] and not review["comparisons"]["daily"]["review"]
    assert references.review(root, third["run_id"])["revision"] == 2
    assert commands.compare_command("golden", third["run_id"], cwd=root, rules=rules, check=True)["exit"] == 1


def test_keyed_observations(tmp_path):
    """Reordering cannot change a cutflow but duplicate, missing and incompatible columns must fail."""
    path = tmp_path / "rules.yaml"
    path.write_text('schema_version: 1\nkind: comparison\ncases:\n  signal:\n    cuts:\n'
                    '      key: name\n      columns:\n        count: {unit: events, abs: 0}\n')
    policy = policies(load_yaml(path))["signal"]["cuts"]
    items = [{"name": "pT", "count": 30}, {"name": "MET", "count": 23}]
    def compare(rows):
        return compare_value({"value": items}, {"value": rows}, policy=policy)["verdict"]
    assert compare(items[::-1]) == "passed"
    assert compare(items[:1]) == "missing"
    assert compare(items + items) == "incomparable"
    assert compare([items[0], {"name": "MET", "count": 22}]) == "failed"
    assert compare([items[0], {"name": "MET", "count": {"value": 23, "unit": "pb"}}]) == "incomparable"


def test_card_requires_frozen_golden(sample):
    """Apply inline limits to a pinned, approved observation and replay without consulting mutable references."""
    from jarvis_forge.verification.evidence import read_result
    root, run, approve = sample
    first = run(10)
    approve(first)
    card = root / "bin/arithmetic.yaml"
    data = yaml.safe_load(card.read_text())
    data["cases"]["addition"]["observe"]["value"]["compare"] = {"reference": "golden", "abs": 1}
    _write(card, data)
    (root.parent / "counter").write_text("11")
    passed = run_target("bin/arithmetic.yaml", cwd=root, root=root/".jforge/runs")
    assert passed["summary"]["status"] == "passed", passed["cases"]
    (root.parent / "counter").write_text("12")
    failed = run_target("bin/arithmetic.yaml", cwd=root, root=root/".jforge/runs")
    assert failed["cases"][0]["error"]["code"] == "case.comparison"
    assert read_result(Path(passed["directory"]))["cases"][0]["assertions"][0]["expected"] == 10
