"""Static module batches share the normal plan, worker and evidence path."""
import json
from pathlib import Path

import pytest
import yaml

from jarvis_forge.verification import Limits, VerificationError, compile_target, run_target
from jarvis_forge.verification.evidence import read_result
from jarvis_forge.verification.schemaio import audit_plan
from verification_examples import ARITHMETIC_RECORD


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))
    return path


def batch():
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["parameters"] = {"values": [9, 3, 4, 2, 1]}
    data["modules"] = {
        "check": {"type": "assert.equal", "inputs": {
            "actual": "${map[*].result}", "expected": "${parameters.values}"}},
        "map": {"type": "python.call", "uses": {"python": "subject"},
                "foreach": {"n": "${parameters.values}"},
                "inputs": {"function": "operator.add", "args": ["${item.n}", 0]}},
    }
    data["cases"] = {"batch": {"title": "Ordered batch", "target": "check"}}
    data["plans"] = {"daily": ["batch"], "check": ["batch"]}
    data["execution"]["max_concurrency"] = 3
    return data


def test_ordered_batch(tmp_path):
    data = batch()
    path = write(tmp_path / "record.yaml", data)
    plan = compile_target(path)
    assert len(plan["cases"]) == 1
    assert len(plan["nodes"]) == 6
    assert plan["order"][-1] == "check"
    sink = plan["nodes"][-1]["inputs"][0]
    assert sink["bindings"] == [{"pointer": f"/{i}", "ref": f"map--{i+1}.result"} for i in range(5)]
    assert compile_target(path) == plan
    result = run_target(path, root=tmp_path / "runs")
    assert read_result(result["directory"])["digest"] == result["digest"]
    assert result["summary"]["status"] == "passed"


def test_nested_batches(tmp_path):
    data = batch()
    inner = data["modules"]
    inner["map"]["foreach"] = {"n": "${inputs.numbers}"}
    inner["map"]["uses"]["python"] = "runtime"
    inner["check"]["inputs"]["expected"] = "${inputs.numbers}"
    write(tmp_path / "modules" / "group.yaml", {
        "schema_version": 1, "kind": "module", "name": "group", "revision": "1",
        "tools": {"runtime": {"capability": "python-interpreter"}},
        "inputs": {"numbers": {"type": "array", "items": {"type": "integer"}}},
        "modules": inner, "outputs": {"ok": {"type": "boolean", "from": "${check.matched}"}},
    })
    data["imports"] = {"group": {"path": "modules/group.yaml", "revision": "1"}}
    del data["parameters"]
    data["modules"] = {
        "box": {"type": "group", "foreach": {"set": [[3, 2], [8]]},
                "uses": {"runtime": "subject"}, "inputs": {"numbers": "${item.set}"}},
        "check": {"type": "assert.equal", "inputs": {
            "actual": "${box[*].ok}", "expected": [True, True]}},
    }
    path = write(tmp_path / "bin" / "batch.yaml", data)
    plan = compile_target(path)
    assert len(plan["boundaries"]) == 2
    node = next(n for n in plan["nodes"] if n["path"] == "box--1/map--2")
    assert node["foreach"] == [
        {"group": "box", "axis": "set", "index": 1},
        {"group": "box--1/map", "axis": "n", "index": 2},
    ]
    node["foreach"][1]["index"] = 1
    assert any("foreach" in e for e in audit_plan(plan))
    assert len(plan["nodes"]) == 6
    assert run_target(path, root=tmp_path / "runs")["summary"]["status"] == "passed"


def test_bad_batches(tmp_path):
    def reject(source, gather="${map[*].result}", *, var="${item.n}", extra=None, limits=None):
        data = batch()
        data["modules"]["map"]["foreach"] = {"n": source}
        data["modules"]["map"]["inputs"]["args"][0] = var
        data["modules"]["check"]["inputs"]["actual"] = gather
        data["modules"].update(extra or {})
        path = write(tmp_path / "record.yaml", data)
        with pytest.raises(VerificationError) as exc:
            compile_target(path, **({"limits": limits} if limits else {}))
        assert exc.value.diagnostics[0].location
        return str(exc.value)

    for value in [[], "x", "${parameters.absent}", "${check.matched}", ["${check.matched}"]]:
        reject(value)
    for ref in ["${map.result}", "${map--1.result}", "${check[*].matched}",
                "${map[*].missing}", "${missing[*].result}", "${item.n}"]:
        reject([1], ref)
    reject([1], var="${item.typo}")
    reject([1], var=1)
    reject([1], extra={"map--1": {"type": "assert.equal", "inputs": {"actual": 1, "expected": 1}}})
    assert "limit" in reject([1, 2, 3], limits=Limits(max_nodes=2))


def producers(tmp_path):
    data = batch()
    data["parameters"]["values"] = ["5", "2", "7", "3", "1"]
    data["modules"]["map"] = {
        "type": "command.run", "uses": {"program": "subject"}, "reuse": True,
        "foreach": {"n": "${parameters.values}"},
        "inputs": {
            "argv": ["-c", "import sys,time;from pathlib import Path;"
                     "n=sys.argv[1];time.sleep(.15 if n=='5' else 0);"
                     "open(sys.argv[2],'a').write(n);"
                     "Path('sample.txt').write_text(n);"
                     "print(n,end='');sys.exit(int(n=='0'))",
                     "${item.n}", str(tmp_path / "executed")],
            "artifacts": ["sample.txt"],
        },
    }
    data["modules"]["check"]["inputs"]["actual"] = "${map[*].stdout}"
    return data


def execute(tmp_path, data):
    path = write(tmp_path / "bin" / "batch.yaml", data)
    result = run_target(path, root=tmp_path / ".jforge/runs")
    return read_result(result["directory"]), Path(result["directory"])


def test_incremental_batch(tmp_path):
    data = producers(tmp_path)
    values = data["parameters"]["values"]
    result, folder = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert len(list(folder.rglob("sample.txt"))) == 5
    assert sorted((tmp_path / "executed").read_text()) == sorted(values)
    values.append("8")
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert (tmp_path / "executed").read_text()[5:] == "8"
    values[2] = "4"
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert (tmp_path / "executed").read_text()[5:] == "84"


def test_failed_batch(tmp_path):
    data = producers(tmp_path)
    data["parameters"]["values"][2] = "0"
    result, folder = execute(tmp_path, data)
    assert result["cases"][0]["error"]["source"] == "map--3"
    assert len(list(folder.rglob("request.json"))) == 5
    assert sorted((tmp_path / "executed").read_text()) == sorted("52031")
    data["parameters"]["values"][2] = "7"
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert (tmp_path / "executed").read_text()[5:] == "7"


def test_frozen_batch_resume(tmp_path, monkeypatch):
    from jarvis_forge.verification import schedule
    from jarvis_forge.verification.resume import resume_run

    data = producers(tmp_path)
    data["execution"]["max_concurrency"] = 2
    dispatch = schedule._dispatch_one

    def stop_before_next_wave(attempt_dir, deadline, node, *args, **kwargs):
        if node["path"] in {"map--3", "map--4"}:
            raise RuntimeError("controller stopped")
        return dispatch(attempt_dir, deadline, node, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(schedule, "_dispatch_one", stop_before_next_wave)
        with pytest.raises(RuntimeError, match="controller stopped"):
            execute(tmp_path, data)
    directory = next((tmp_path / ".jforge/runs").glob("*-run"))
    assert sorted((tmp_path / "executed").read_text()) == ["2", "5"]
    result = resume_run(directory, project=tmp_path)
    assert result["resumed"] and result["summary"]["status"] == "passed"
    assert sorted((tmp_path / "executed").read_text()) == sorted(data["parameters"]["values"])


def test_failed_comparison_does_not_authorize_reuse(tmp_path):
    data = producers(tmp_path)
    data["modules"]["check"]["inputs"]["expected"] = []
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "failed"
    data["modules"]["check"]["inputs"]["expected"] = "${parameters.values}"
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert len((tmp_path / "executed").read_text()) == 10


def test_control_and_data_edges(tmp_path):
    data = batch()
    values = list(range(12, 0, -1)) + [2]
    data["modules"]["map"]["foreach"] = {"n": values}
    data["modules"]["check"]["needs"] = ["map"]
    data["modules"]["check"]["inputs"] = {
        "actual": {"nested": ["${map[*].result}"]}, "expected": {"nested": [values]}}
    card = write(tmp_path / "plan.yaml", data)
    plan = compile_target(card)
    sink = plan["nodes"][-1]
    assert len(sink["needs"]) == len(values)
    bindings = sink["inputs"][0]["bindings"]
    assert [v["ref"] for v in bindings] == [f"map--{n}.result" for n in range(1, 14)]
    assert bindings[-1]["pointer"] == "/nested/0/12"
    data["modules"]["map"]["needs"] = ["check"]
    with pytest.raises(VerificationError) as exc:
        compile_target(write(card, data))
    assert any(d.code == "graph.cycle" for d in exc.value.diagnostics)


def test_static_item_data_and_limits(tmp_path):
    data = batch()
    path = tmp_path / "batch.yaml"
    data["parameters"]["values"] = ["${other.secret}"]
    plan = compile_target(write(path, data))
    assert plan["nodes"][0]["inputs"][1]["value"] == ["${other.secret}", 0]
    assert plan["nodes"][0]["foreach"] == [{"group": "map", "axis": "n", "index": 1}]
    assert plan["parameters"][0]["id"] == "values"
    data["modules"]["map"]["foreach"] = {"n": [{"x": 2, "ok": True}]}
    plan = compile_target(write(path, data))
    assert plan["nodes"][0]["inputs"][1]["value"][0] == {"x": 2, "ok": True}
    data["modules"]["map"]["foreach"] = {"n": list(range(32))}
    data["modules"]["check"]["inputs"]["actual"] = ["${map[*].result}"] * 50
    with pytest.raises(VerificationError, match="budget"):
        compile_target(write(path, data), limits=Limits(max_yaml_nodes=600))


def test_example_card(tmp_path):
    example = Path(__file__).resolve().parents[1] / "examples/forge-validation/bin/foreach.yaml"
    path = tmp_path / "sample.yaml"
    path.write_bytes(example.read_bytes())
    result = run_target(path, root=tmp_path / "runs")
    assert result["summary"]["status"] == "passed"
    samples = [json.loads(item.read_text()) for item in Path(result["directory"]).rglob("sample.json")]
    assert sorted(s["seed"] for s in samples) == [str(n) for n in range(4242, 4247)]


def test_damaged_batch_archive(tmp_path):
    data = producers(tmp_path)
    data["parameters"]["values"][2] = "0"
    _, folder = execute(tmp_path, data)
    next(folder.rglob("sample.txt")).write_text("corrupted")
    data["parameters"]["values"][2] = "7"
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert len((tmp_path / "executed").read_text()) == 10


@pytest.fixture
def checks(monkeypatch):
    """Count what reuse reads from earlier runs, and run a hook after the first complete check."""
    from jarvis_forge.verification import evidence, sessions

    seen = {"lists": 0, "tried": [], "checked": [], "after": lambda root: None}
    read, listed = evidence.read_result, sessions.list_runs

    def check(root, **options):
        seen["tried"].append(Path(root).name)
        result = read(root, **options)
        seen["checked"].append(Path(root).name)
        if len(seen["checked"]) == 1:
            seen["after"](Path(root))
        return result

    def listing(cwd):
        seen["lists"] += 1
        return listed(cwd)

    monkeypatch.setattr(evidence, "read_result", check)
    monkeypatch.setattr(sessions, "list_runs", listing)
    return seen


def test_one_run_checks_each_earlier_run_once(tmp_path, checks):
    """A check reads the complete earlier run, so its count must not grow with the number of steps."""
    data = producers(tmp_path)
    data["parameters"]["values"] = [str(n) for n in range(1, 10)]
    _, first = execute(tmp_path, data)
    data["parameters"]["values"].append("11")
    _, second = execute(tmp_path, data)
    data["parameters"]["values"].append("12")
    checks.update(lists=0, checked=[])
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert len(result["cases"][0]["origin"]["reused"]) == 10
    # Nine steps come from the first run and one from the second.
    assert checks["lists"] == 1 and sorted(checks["checked"]) == [first.name, second.name]


@pytest.mark.parametrize("name", ["request.json", "response.json", "outcome.json", "producer.json", "work/sample.txt"])
def test_step_changed_after_the_check_is_executed_again(tmp_path, checks, name):
    """Steps share one check, so each one still compares its own files with it."""
    data = producers(tmp_path)
    data["execution"]["max_concurrency"] = 1
    data["parameters"]["values"] = ["4", "2", "7"]
    execute(tmp_path, data)

    def change(root):
        folder = next(path.parent.parent for path in root.rglob("sample.txt") if path.read_text() == "7")
        (folder / name).write_text((folder / name).read_text().replace("7", "8") + " ")

    checks["after"] = change
    checks.update(checked=[])
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert (tmp_path / "executed").read_text() == "4277"
    assert len(result["cases"][0]["origin"]["reused"]) == 2


@pytest.mark.parametrize("name", ["plan.json", "work/sample.txt"])
def test_damaged_run_is_checked_once_and_an_older_run_serves(tmp_path, checks, name):
    from jarvis_forge.verification.run import run_compiled

    data = producers(tmp_path)
    _, older = execute(tmp_path, data)
    draft = compile_target(tmp_path / "bin/batch.yaml")
    latest = Path(run_compiled(draft, project=tmp_path, parent=tmp_path / ".jforge/runs", force=True)["directory"])
    damaged = next(latest.rglob("sample.txt")) if name != "plan.json" else latest / name
    damaged.write_text("damaged")
    checks.update(tried=[])
    result = run_compiled(draft, project=tmp_path, parent=tmp_path / ".jforge/runs")
    assert result["summary"]["status"] == "passed" and len((tmp_path / "executed").read_text()) == 10
    assert len(result["cases"][0]["origin"]["reused"]) == 5
    assert sorted(checks["tried"]) == ([older.name] if name == "plan.json" else [older.name, latest.name])


def test_matrix_batch_sharing(tmp_path):
    data = batch()
    data["cases"]["batch"]["matrix"] = {"offset": [1, 2]}
    data["modules"]["check"] = {
        "type": "python.call", "uses": {"python": "subject"},
        "inputs": {"function": "operator.getitem", "args": ["${map[*].result}", "${matrix.offset}"]},
    }
    card = write(tmp_path / "matrix.yaml", data)
    plan = compile_target(card)
    assert len(plan["cases"][0]["variants"]) == 2
    assert len(plan["nodes"]) == 7
    data["modules"]["map"]["inputs"]["args"][1] = "${matrix.offset}"
    plan = compile_target(write(card, data))
    assert len(plan["nodes"]) == 12
    assert not audit_plan(plan)


def test_structured_parameters(tmp_path):
    data = batch()
    payload = {"rows": [{"a.b/0": [0, False, None, [], {}, "${private.value}"]}]}
    data["parameters"] = {"cfg": payload}
    values = payload["rows"][0]["a.b/0"]
    base = '${parameters.cfg.rows[0]["a.b/0"]}'
    data["modules"] = {"check": {"type": "assert.equal", "inputs": {
        "actual": {"all": "${parameters.cfg}", "list": base,
                   "parts": [base[:-1] + f"[{i}]}}" for i in range(len(values))]},
        "expected": {"all": "${parameters.cfg}", "list": base, "parts": base}}}}
    path = write(tmp_path / "bin" / "structured.yaml", data)
    plan = compile_target(path)
    assert not audit_plan(plan)
    assert plan["parameters"] == [{"id": "cfg", "value": payload, "reasons": [{"node": "check"}]}]
    actual = plan["nodes"][0]["inputs"][0]["value"]
    assert json.dumps(actual["parts"]) == json.dumps(values)
    assert actual["all"] == payload and actual["list"] == values
    assert run_target(path, root=tmp_path / "runs")["summary"]["status"] == "passed"


def test_nested_item_reuse(tmp_path):
    data = producers(tmp_path)
    samples = [{"settings": {"seeds": [v]}, "tag": "first"} for v in ["5", "2", "7"]]
    data["parameters"] = {"job": {"samples": samples, "expected": ["5", "2", "7"]}}
    producer = data["modules"]["map"]
    producer["foreach"] = {"sample": "${parameters.job.samples}"}
    producer["inputs"]["argv"][-2] = "${item.sample.settings.seeds[0]}"
    data["modules"]["check"]["inputs"]["expected"] = "${parameters.job.expected}"
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    samples[0]["tag"] = "unread"
    samples[1]["settings"]["seeds"][0] = "9"
    data["parameters"]["job"]["expected"][1] = "9"
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert (tmp_path / "executed").read_text()[3:] == "9"


def test_structured_formals(tmp_path):
    data = batch()
    inner = data["modules"]
    inner["map"]["foreach"] = {"row": "${inputs.cfg.rows}"}
    inner["map"]["uses"]["python"] = "runtime"
    inner["map"]["inputs"]["args"] = ["${item.row.n}", "${inputs.cfg.offsets[0]}"]
    inner["check"]["inputs"]["expected"] = "${inputs.cfg.answers}"
    cfg = {"rows": [{"n": 8}, {"n": 4}], "offsets": [1], "answers": [9, 5]}
    write(tmp_path / "modules" / "group.yaml", {
        "schema_version": 1, "kind": "module", "name": "group", "revision": "1",
        "tools": {"runtime": {"capability": "python-interpreter"}},
        "inputs": {"cfg": {"type": "object", "open": True, "required": False, "default": cfg}},
        "modules": inner, "outputs": {"ok": {"type": "boolean", "from": "${check.matched}"}},
    })
    data["imports"] = {"group": {"path": "modules/group.yaml", "revision": "1"}}
    data["parameters"] = {"jobs": [cfg]}
    data["modules"] = {
        "box": {"type": "group", "uses": {"runtime": "subject"}, "inputs": {"cfg": "${parameters.jobs[0]}"}},
        "check": {"type": "assert.equal", "inputs": {"actual": "${box.ok}", "expected": True}},
    }
    for inputs in [{"cfg": "${parameters.jobs[0]}"}, {}, {"cfg": {**cfg, "rows": "${parameters.jobs[0].rows}"}}]:
        data["modules"]["box"]["inputs"] = inputs
        result, _ = execute(tmp_path, data)
        assert result["summary"]["status"] == "passed"
    data["modules"]["box"]["inputs"] = {"cfg": "${check.matched}"}
    with pytest.raises(VerificationError, match="runtime"):
        compile_target(write(tmp_path / "bin" / "batch.yaml", data))


def test_bad_selectors(tmp_path):
    data = batch()
    data["parameters"]["cfg"] = {"rows": [{"n": False}], "empty": []}
    path = tmp_path / "bad.yaml"
    for ref in ["parameters.cfg.rows[1]", "parameters.cfg.rows[-1]", "parameters.cfg.rows[01]",
                "parameters.cfg.rows[*]", "parameters.cfg.rows[0:1]", "parameters.cfg.rows.n",
                "parameters.cfg.rows[0].absent", "parameters.cfg.rows[0].n.x", "parameters.cfg[0]",
                "parameters.cfg.rows[0].n()", "inputs.file.key", "map.result.field", "item.n[0]"]:
        data["modules"]["check"]["inputs"]["expected"] = "${" + ref + "}"
        with pytest.raises(VerificationError) as exc:
            compile_target(write(path, data))
        assert any(d.location and d.location.pointer.endswith("/inputs/expected")
                   and d.code in {"reference.invalid", "graph.private"} for d in exc.value.diagnostics)
    data = producers(tmp_path)
    data["parameters"]["rows"] = [{"n": "1"}, {"n": False}]
    data["modules"]["map"]["foreach"] = {"n": "${parameters.rows}"}
    data["modules"]["map"]["inputs"]["argv"][-2] = "${item.n.n}"
    with pytest.raises(VerificationError) as exc:
        compile_target(write(path, data))
    assert any(d.code == "graph.type" for d in exc.value.diagnostics)
    del data["parameters"]["rows"][1]["n"]
    with pytest.raises(VerificationError, match="Missing dictionary key"):
        compile_target(write(path, data))
    data["parameters"]["rows"] = []
    with pytest.raises(VerificationError, match="non-empty"):
        compile_target(write(path, data))
