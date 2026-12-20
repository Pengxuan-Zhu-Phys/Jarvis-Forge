"""Local execution of a compiled verification record.

The scheduler is exercised through temporary projects. It does not install
software, and the tests do not import the target function into this process.
"""

from __future__ import annotations

import json
from pathlib import Path
import textwrap
import threading

import pytest

from jarvis_forge.verification import (
    compile_target,
    create_local_project,
    execute_plan,
    run_target,
)
from jarvis_forge.verification.errors import VerificationError
from jarvis_forge.verification.evidence import read_result
from jarvis_forge.verification.scaffold import ARITHMETIC_RECORD, PLAYLIST


def _card(root: Path, name: str, text: str) -> Path:
    path = root / f"{name}.yaml"
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def _run(card: Path, root: Path, **kwargs):
    result = run_target(card, root=root / "runs", **kwargs)
    assert read_result(result["directory"])["digest"] == result["digest"]
    return result


def _events(directory: str):
    return [json.loads(line) for line in Path(directory, "events.jsonl").read_text().splitlines() if line]


def _request(directory: str, instance: str) -> Path:
    root = Path(directory)
    plan = json.loads((root / "plan.json").read_text())
    paths = {m["instance"]: m["directory"] for m in plan["modules"]}
    return root / paths[instance] / "request.json"


def _assert_boundary_has_no_attempt(directory: str, instance: str) -> None:
    root = Path(directory)
    plan = json.loads((root / "plan.json").read_text())
    assert any(item["path"] == instance for item in plan["draft"]["boundaries"])
    assert all(m["instance"] != instance for m in plan["modules"])
    assert all(json.loads(p.read_text())["instance"] != instance for p in root.rglob("request.json"))


def _response(directory: str, instance: str) -> dict:
    path = _request(directory, instance).with_name("response.json")
    return json.loads(path.read_text(encoding="utf-8"))


def test_local_project_refuses_to_overwrite(tmp_path):
    project = create_local_project(tmp_path / "validation")
    assert (project / "jarvis.forge.yaml").read_text(encoding="utf-8") == PLAYLIST
    assert (project / "bin" / "arithmetic.yaml").read_text(encoding="utf-8") == ARITHMETIC_RECORD
    with pytest.raises(VerificationError) as caught:
        create_local_project(project)
    assert caught.value.diagnostics[0].code == "project.exists"
    assert (project / "bin" / "arithmetic.yaml").read_text(encoding="utf-8") == ARITHMETIC_RECORD


def test_addition_succeeds_for_a_card_and_a_playlist(tmp_path):
    project = create_local_project(tmp_path / "validation")
    card = project / "bin" / "arithmetic.yaml"
    alone = tmp_path / "alone"
    alone.mkdir()
    (alone / "card.yaml").write_text(ARITHMETIC_RECORD, encoding="utf-8")
    single = _run(card, tmp_path)
    solo = _run(alone / "card.yaml", tmp_path / "solo")
    listed = run_target(project, root=tmp_path / "playlist-runs")
    child = json.loads((Path(listed["directory"]) / listed["members"][0]["result"]).read_text())
    for result in (single, solo, child):
        case = result["cases"][0]
        assert result["summary"] == {
            "status": "passed",
            "cases": 1,
            "modules": 2,
            "passed": 1,
            "failed": 0,
            "reported": 0,
            "blocked": 0,
            "cancelled": 0,
            "interrupted": 0,
        }
        assert case["case"] == "addition"
        assert case["target"] == "verify"
        assert case["execution"] == "succeeded"
        assert case["verdict"] == "passed"
        assert case["assertions"] == [{"op": "equal", "actual": 3, "expected": 3, "passed": True}]
        assert case["observations"]["value"]["value"] == 3
        assert case["observations"]["value"]["unit"] == "1"
        assert case["observations"]["value"]["source"] == "sum.result"
        assert "accepted" not in result
    assert single["run_id"] != child["run_id"]
    request = json.loads(_request(single["directory"], "sum").read_text())
    assert request["inputs"] == {"function": "operator.add", "args": [1, 2], "kwargs": {}}
    assert request["uses"] == {"python": "binding:runtime"}
    assert _response(single["directory"], "sum")["outputs"] == {"result": 3}
    plan = json.loads(Path(single["directory"], "plan.json").read_text())
    assert request["context"]["plan_digest"] == plan["digest"] == single["plan_digest"]
    assert "jarvis_forge.verification.worker_main" not in __import__("sys").modules
    assert not list(project.rglob("plan.json"))


def test_expected_four_keeps_the_actual_value(tmp_path):
    card = _card(tmp_path, "wide", """
        schema_version: 1
        kind: record
        name: wide
        revision: "1"
        title: Wide
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        parameters: {left: 1, right: 2, expected: 4}
        modules:
          sum:
            type: python.call
            uses: {python: subject}
            inputs:
              function: operator.add
              args: ["${parameters.left}", "${parameters.right}"]
          verify:
            type: assert.equal
            inputs:
              actual: "${sum.result}"
              expected: "${parameters.expected}"
        cases:
          addition:
            title: Add
            target: verify
            observe: {value: {from: "${sum.result}", unit: "1"}}
        plans: {daily: [addition], check: [addition]}
        execution: {require: passed}
    """)
    result = _run(card, tmp_path)
    case = result["cases"][0]
    assert case["execution"] == "succeeded"
    assert case["verdict"] == "failed"
    assert case["assertions"] == [{"op": "equal", "actual": 3, "expected": 4, "passed": False}]
    assert case["observations"]["value"]["value"] == 3
    assert result["summary"]["cases"] == 1
    assert result["summary"]["modules"] == 2
    assert _response(result["directory"], "sum")["outputs"]["result"] == 3


def test_boolean_is_not_equal_to_a_number(tmp_path):
    card = _card(tmp_path, "bools", """
        schema_version: 1
        kind: record
        name: bools
        revision: "1"
        title: Bools
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          flag:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.truth, args: [1]}
          check:
            type: assert.equal
            inputs: {actual: "${flag.result}", expected: 1}
          later:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.not_, args: ["${check.matched}"]}
        cases:
          one: {title: One, target: later}
        plans: {daily: [one], check: [one]}
    """)
    result = _run(card, tmp_path)
    response = _response(result["directory"], "check")
    assert response["status"] == "failed"
    assert response["outputs"] == {}
    assert response["diagnostics"][0]["actual"] is True
    assert response["diagnostics"][0]["expected"] == 1
    assert result["cases"][0]["execution"] == "blocked"
    assert result["cases"][0]["error"]["source"] == "check"
    assert not _request(result["directory"], "later").exists()


def test_function_exception_blocks_the_consumer(tmp_path):
    card = _card(tmp_path, "boom", """
        schema_version: 1
        kind: record
        name: boom
        revision: "1"
        title: Boom
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          bad:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.truediv, args: [1, 0]}
          use:
            type: assert.equal
            inputs: {actual: "${bad.result}", expected: 1}
        cases:
          one: {title: One, target: use}
        plans: {daily: [one], check: [one]}
    """)
    result = _run(card, tmp_path)
    response = _response(result["directory"], "bad")
    assert response["status"] == "failed"
    assert response["outputs"] == {}
    assert response["diagnostics"][0]["code"] == "module.exception"
    assert "ZeroDivisionError" in response["diagnostics"][0]["message"]
    assert result["cases"][0]["error"]["source"] == "bad"
    assert not _request(result["directory"], "use").exists()


def test_non_json_return_is_not_published(tmp_path):
    card = _card(tmp_path, "obj", """
        schema_version: 1
        kind: record
        name: obj
        revision: "1"
        title: Obj
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          bad:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.itemgetter, args: [0]}
          use:
            type: assert.equal
            inputs: {actual: "${bad.result}", expected: 0}
        cases:
          one: {title: One, target: use}
        plans: {daily: [one], check: [one]}
    """)
    result = _run(card, tmp_path)
    response = _response(result["directory"], "bad")
    assert response["diagnostics"][0]["code"] == "module.return"
    assert response["outputs"] == {}
    assert result["cases"][0]["execution"] == "blocked"
    assert not _request(result["directory"], "use").exists()


def test_abnormal_exit_keeps_the_status(tmp_path):
    card = _card(tmp_path, "exit", """
        schema_version: 1
        kind: record
        name: exit
        revision: "1"
        title: Exit
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          bad:
            type: python.call
            uses: {python: subject}
            inputs: {function: sys.exit, args: [7]}
        cases:
          one: {title: One, target: bad}
        plans: {daily: [one], check: [one]}
    """)
    result = _run(card, tmp_path)
    assert result["cases"][0]["error"]["code"] == "module.exit"
    assert "7" in result["cases"][0]["error"]["message"]
    assert not _request(result["directory"], "bad").with_name("response.json").exists()
    assert not any(item.endswith("response.json") for item in result["artifacts"])
    assert _request(result["directory"], "bad").relative_to(result["directory"]).as_posix() in result["artifacts"]


def test_timeout_interrupts_and_blocks_the_consumer(tmp_path):
    card = _card(tmp_path, "slow", """
        schema_version: 1
        kind: record
        name: slow
        revision: "1"
        title: Slow
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          nap:
            type: python.call
            uses: {python: subject}
            timeout_seconds: 0.4
            inputs: {function: time.sleep, args: [30]}
          after:
            type: assert.equal
            inputs: {actual: "${nap.result}", expected: 1}
        cases:
          one: {title: One, target: after}
        plans: {daily: [one], check: [one]}
    """)
    result = _run(card, tmp_path)
    nap = next(item for item in _events(result["directory"]) if item["instance"] == "nap" and item["status"] != "running")
    assert nap["status"] == "interrupted"
    assert nap["code"] == "module.timeout"
    assert result["cases"][0]["execution"] == "blocked"
    assert result["cases"][0]["error"]["source"] == "nap"
    assert not _request(result["directory"], "after").exists()


def test_cancel_stops_dispatch(tmp_path):
    card = _card(tmp_path, "hang", """
        schema_version: 1
        kind: record
        name: hang
        revision: "1"
        title: Hang
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          nap:
            type: python.call
            uses: {python: subject}
            inputs: {function: time.sleep, args: [30]}
          after:
            type: assert.equal
            needs: [nap]
            inputs: {actual: 1, expected: 1}
        cases:
          one: {title: One, target: after}
        plans: {daily: [one], check: [one]}
    """)
    cancel = threading.Event()

    def trip():
        import time
        time.sleep(0.3)
        cancel.set()

    threading.Thread(target=trip, daemon=True).start()
    result = _run(card, tmp_path, cancel=cancel, timeout=30)
    statuses = {item["instance"]: item["status"] for item in _events(result["directory"]) if item["status"] != "running"}
    assert statuses["nap"] == "cancelled"
    assert statuses["after"] == "cancelled"
    assert not _request(result["directory"], "after").exists()


def test_missing_corrupt_late_and_extra_responses_stay_unpublished(tmp_path, monkeypatch):
    card = _card(tmp_path, "fault", """
        schema_version: 1
        kind: record
        name: fault
        revision: "1"
        title: Fault
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          bad:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
          use:
            type: assert.equal
            inputs: {actual: "${bad.result}", expected: 3}
        cases:
          one: {title: One, target: use}
        plans: {daily: [one], check: [one]}
    """)
    scripts = {
        "missing": "import sys\nsys.exit(0)\n",
        "corrupt": "import pathlib, sys\npathlib.Path(sys.argv[2]).write_text('{', encoding='utf-8')\n",
        "late": (
            "import json, pathlib, sys\n"
            "request = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
            "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
            " 'schema': 'jforge.module.result/1', 'instance': request['instance'], 'attempt': 99,\n"
            " 'status': 'succeeded', 'outputs': {'result': 1}, 'diagnostics': [],\n"
            " 'request_digest': request['request_digest'], 'input_digest': request['input_digest']}), encoding='utf-8')\n"
        ),
        "extra": (
            "import json, pathlib, sys\n"
            "request = json.loads(pathlib.Path(sys.argv[1]).read_text())\n"
            "pathlib.Path(sys.argv[2]).write_text(json.dumps({\n"
            " 'schema': 'jforge.module.result/1', 'instance': request['instance'],\n"
            " 'attempt': request['attempt'], 'status': 'succeeded',\n"
            " 'outputs': {'result': 1, 'extra': True}, 'diagnostics': [],\n"
            " 'request_digest': request['request_digest'], 'input_digest': request['input_digest']}), encoding='utf-8')\n"
        ),
    }
    expected = {
        "missing": "module.response",
        "corrupt": "module.response",
        "late": "module.late",
        "extra": "module.port",
    }
    for name, code in expected.items():
        script = tmp_path / f"{name}.py"
        script.write_text(scripts[name], encoding="utf-8")
        monkeypatch.setattr(
            "jarvis_forge.verification.adapters.python_call.worker_path",
            lambda script=script: script,
        )
        result = _run(card, tmp_path / name)
        bad = [
            item for item in _events(result["directory"])
            if item["instance"] == "bad" and item["status"] != "running"
        ]
        assert bad[-1]["code"] == code
        assert bad[-1]["status"] == "failed"
        assert result["cases"][0]["error"]["code"] == "module.blocked"
        assert result["cases"][0]["error"]["source"] == "bad"
        assert not _request(result["directory"], "use").exists()
        published = [
            item for item in _events(result["directory"])
            if item["instance"] == "bad" and item["status"] == "succeeded"
        ]
        assert published == []


def test_illegal_function_is_rejected_before_the_process(tmp_path):
    card = _card(tmp_path, "port", """
        schema_version: 1
        kind: record
        name: port
        revision: "1"
        title: Port
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          bad:
            type: python.call
            uses: {python: subject}
            inputs: {function: "operator.add()", args: [1, 2]}
        cases:
          one: {title: One, target: bad}
        plans: {daily: [one], check: [one]}
    """)
    result = _run(card, tmp_path)
    assert result["cases"][0]["error"]["code"] == "module.port"
    assert result["cases"][0]["origin"]["attempt"] == 0
    assert list(Path(result["directory"]).rglob("request.json")) == []
    assert Path(result["directory"], "plan.json").is_file()


def test_unmet_version_and_unsupported_capability_do_not_start(tmp_path):
    old = _card(tmp_path, "old", """
        schema_version: 1
        kind: record
        name: old
        revision: "1"
        title: Old
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        environment:
          python: {version: ">=99"}
        modules:
          sum:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
        cases:
          one: {title: One, target: sum}
        plans: {daily: [one], check: [one]}
    """)
    blocked = _run(old, tmp_path)
    assert blocked["cases"][0]["error"]["code"] == "environment.version"
    assert "3.13" in blocked["cases"][0]["error"]["message"] or "does not satisfy" in blocked["cases"][0]["error"]["message"]
    assert list(Path(blocked["directory"]).rglob("request.json")) == []
    assert json.loads(Path(blocked["directory"], "plan.json").read_text())["environment"]["status"] == "blocked"
    command = _card(tmp_path, "cmd", """
        schema_version: 1
        kind: record
        name: cmd
        revision: "1"
        title: Cmd
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          echo:
            type: command.run
            uses: {program: subject}
            inputs: {argv: ["-c", "print(1)"]}
        cases:
          one: {title: One, target: echo}
        plans: {daily: [one], check: [one]}
    """)
    # command.run now has an adapter. Hide it so this case still guards a declared
    # capability that the scheduler cannot execute.
    import jarvis_forge.verification.schedule as schedule
    real_adapter = schedule.adapter_for

    def hidden(name):
        if name["capability"] == "command.run":
            return None
        return real_adapter(name)

    patch = pytest.MonkeyPatch()
    patch.setattr(schedule, "adapter_for", hidden)
    try:
        unsupported = _run(command, tmp_path / "command")
    finally:
        patch.undo()
    assert unsupported["cases"][0]["error"]["code"] == "module.unsupported"
    assert list(Path(unsupported["directory"]).rglob("request.json")) == []


def test_control_failure_leaves_an_independent_branch(tmp_path):
    card = _card(tmp_path, "branch", """
        schema_version: 1
        kind: record
        name: branch
        revision: "1"
        title: Branch
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          bad:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.truediv, args: [1, 0]}
          good:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
          use_bad:
            type: assert.equal
            needs: [bad]
            inputs: {actual: 1, expected: 1}
          use_good:
            type: assert.equal
            inputs: {actual: "${good.result}", expected: 3}
        cases:
          broken: {title: Broken, target: use_bad}
          fine: {title: Fine, target: use_good}
        plans: {daily: [broken, fine], check: [broken, fine]}
    """)
    result = _run(card, tmp_path)
    by_case = {item["case"]: item for item in result["cases"]}
    assert by_case["broken"]["execution"] == "blocked"
    assert by_case["broken"]["error"]["source"] == "bad"
    assert by_case["fine"]["verdict"] == "passed"
    assert by_case["fine"]["assertions"][0]["actual"] == 3
    assert not _request(result["directory"], "use_bad").exists()
    assert _response(result["directory"], "good")["outputs"]["result"] == 3


def test_nested_inputs_share_one_predecessor(tmp_path):
    card = _card(tmp_path, "join", """
        schema_version: 1
        kind: record
        name: join
        revision: "1"
        title: Join
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          source:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
          sink:
            type: python.call
            uses: {python: subject}
            inputs:
              function: builtins.dict
              kwargs: {left: "${source.result}", right: 2}
          left:
            type: assert.equal
            inputs: {actual: "${source.result}", expected: 3}
          right:
            type: assert.equal
            inputs: {actual: "${sink.result}", expected: {left: 3, right: 2}}
        cases:
          one: {title: One, target: left}
          two: {title: Two, target: right}
        plans: {daily: [one, two], check: [one, two]}
    """)
    result = _run(card, tmp_path)
    assert all(item["verdict"] == "passed" for item in result["cases"])
    running = [item for item in _events(result["directory"]) if item["instance"] == "source" and item["status"] == "running"]
    assert len(running) == 1
    assert _response(result["directory"], "sink")["outputs"]["result"] == {"left": 3, "right": 2}
    assert result["summary"]["cases"] == 2


def test_matrix_and_repeat_are_isolated(tmp_path):
    card = _card(tmp_path, "grid", """
        schema_version: 1
        kind: record
        name: grid
        revision: "1"
        title: Grid
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          base:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
          total:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.mul, args: ["${base.result}", "${matrix.factor}"]}
          again:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [4, "${repeat}"]}
        cases:
          scaled:
            title: Scaled
            target: total
            matrix: {factor: [1, 2]}
            observe: {value: {from: "${total.result}", unit: "1"}}
          repeated:
            title: Repeated
            target: again
            repeat: 2
            observe: {value: {from: "${again.result}", unit: "1"}}
        plans: {daily: [scaled, repeated], check: [scaled, repeated]}
    """)
    result = _run(card, tmp_path)
    scaled = [item["observations"]["value"]["value"] for item in result["cases"] if item["case"] == "scaled"]
    repeated = [item["observations"]["value"]["value"] for item in result["cases"] if item["case"] == "repeated"]
    assert scaled == [3, 6]
    assert repeated == [5, 6]
    assert len([item for item in _events(result["directory"]) if item["instance"] == "base" and item["status"] == "running"]) == 1
    first = _request(result["directory"], "again@repeat=1")
    second = _request(result["directory"], "again@repeat=2")
    assert first.exists() and second.exists()
    assert first.parent != second.parent
    assert result["summary"]["cases"] == 4


def test_composite_publishes_only_after_every_export_succeeds(tmp_path):
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules" / "pair.yaml").write_text(textwrap.dedent("""
        schema_version: 1
        kind: module
        name: pair
        revision: "1"
        tools:
          python: {capability: python-interpreter}
        inputs:
          left: {type: json}
          right: {type: json}
          expected: {type: json}
        modules:
          total:
            type: python.call
            uses: {python: python}
            inputs:
              function: operator.add
              args: ["${inputs.left}", "${inputs.right}"]
          judge:
            type: assert.equal
            inputs:
              actual: "${total.result}"
              expected: "${inputs.expected}"
        outputs:
          matched: {type: boolean, from: "${judge.matched}"}
    """).lstrip("\n"), encoding="utf-8")
    good = _card(tmp_path, "box", """
        schema_version: 1
        kind: record
        name: box
        revision: "1"
        title: Box
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        imports:
          pair: {path: modules/pair.yaml, revision: "1"}
        modules:
          box:
            type: pair
            uses: {python: subject}
            inputs: {left: 1, right: 2, expected: 3}
          after:
            type: assert.equal
            inputs: {actual: "${box.matched}", expected: true}
        cases:
          one:
            title: One
            target: after
            observe: {flag: {from: "${box.matched}", unit: "1"}}
        plans: {daily: [one], check: [one]}
    """)
    bad = _card(tmp_path, "boxbad", """
        schema_version: 1
        kind: record
        name: boxbad
        revision: "1"
        title: Box bad
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        imports:
          pair: {path: modules/pair.yaml, revision: "1"}
        modules:
          box:
            type: pair
            uses: {python: subject}
            inputs: {left: 1, right: 2, expected: 4}
          after:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.not_, args: ["${box.matched}"]}
        cases:
          one: {title: One, target: after}
        plans: {daily: [one], check: [one]}
    """)
    passed = _run(good, tmp_path)
    assert passed["cases"][0]["verdict"] == "passed"
    assert passed["cases"][0]["observations"]["flag"]["value"] is True
    _assert_boundary_has_no_attempt(passed["directory"], "box")
    assert _response(passed["directory"], "box/total")["outputs"]["result"] == 3
    failed = _run(bad, tmp_path / "bad")
    assert failed["cases"][0]["execution"] == "blocked"
    assert failed["cases"][0]["error"]["source"] == "box/judge"
    assert _response(failed["directory"], "box/judge")["diagnostics"][0]["actual"] == 3
    assert _response(failed["directory"], "box/judge")["diagnostics"][0]["expected"] == 4
    _assert_boundary_has_no_attempt(failed["directory"], "box")
    assert not _request(failed["directory"], "after").exists()


def test_check_plan_does_not_fall_back(tmp_path):
    project = create_local_project(tmp_path / "validation")
    (project / "bin" / "onlydaily.yaml").write_text(textwrap.dedent("""
        schema_version: 1
        kind: record
        name: onlydaily
        revision: "1"
        title: Daily only
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          sum:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
        cases:
          one: {title: One, target: sum}
        plans: {daily: [one]}
    """).lstrip("\n"), encoding="utf-8")
    (project / "jarvis.forge.yaml").write_text(textwrap.dedent("""
        schema_version: 1
        kind: playlist
        name: validation
        revision: "1.0.0"
        title: Function checks
        records:
          - {card: bin/arithmetic.yaml, plan: daily}
          - {card: bin/onlydaily.yaml, plan: daily}
    """).lstrip("\n"), encoding="utf-8")
    with pytest.raises(VerificationError) as caught:
        run_target(project / "bin" / "onlydaily.yaml", plan="check", root=tmp_path / "card-runs")
    assert caught.value.diagnostics[0].code == "select.no-check"
    assert not (tmp_path / "card-runs").exists()
    refused = run_target(project, plan="check", root=tmp_path / "list-runs")
    assert refused["summary"]["status"] == "failed"
    assert refused["summary"]["started"] == 0
    assert refused["plan"] == "check"
    assert {item["name"]: item["status"] for item in refused["members"]} == {
        "arithmetic": "blocked",
        "onlydaily": "invalid",
    }
    assert any(item.get("code") == "select.no-check" for item in refused["members"][1]["diagnostics"])
    assert not (Path(refused["directory"]) / "children").exists()


def test_evidence_reads_back_and_matches_the_plan(tmp_path):
    project = create_local_project(tmp_path / "validation")
    result = run_target(project / "bin" / "arithmetic.yaml", plan="daily", root=tmp_path / "runs")
    loaded = read_result(result["directory"])
    assert loaded["digest"] == result["digest"]
    assert loaded["plan_digest"] == json.loads(Path(result["directory"], "plan.json").read_text())["digest"]
    assert loaded["cases"][0]["origin"]["plan_digest"] == loaded["plan_digest"]
    completion = Path(result["directory"]) / "completion.json"
    original_mark = completion.read_bytes()
    completion.unlink()
    with pytest.raises(VerificationError) as missing:
        read_result(result["directory"])
    assert missing.value.diagnostics[0].code == "evidence.incomplete"
    completion.write_text("{}\n", encoding="utf-8")
    with pytest.raises(VerificationError) as empty:
        read_result(result["directory"])
    assert empty.value.diagnostics[0].code == "evidence.invalid"
    completion.write_bytes(original_mark)
    assert read_result(result["directory"]) == loaded
    result_path = Path(result["directory"]) / "result.json"
    result_path.write_text(result_path.read_text().replace("passed", "failed", 1), encoding="utf-8")
    with pytest.raises(VerificationError) as invalid:
        read_result(result["directory"])
    assert invalid.value.diagnostics[0].code == "evidence.invalid"
    draft = compile_target(project / "bin" / "arithmetic.yaml", plan="daily")
    draft["nodes"][0]["descriptor_digest"] = "0" * 64
    with pytest.raises(VerificationError) as stale:
        execute_plan(draft, project=project, parent=tmp_path / "stale")
    assert stale.value.diagnostics[0].code == "plan.internal"
    assert not (tmp_path / "stale").exists()


def test_scheduler_does_not_name_the_example():
    from importlib.resources import files

    root = files("jarvis_forge.verification")
    schedule = (root / "schedule.py").read_text(encoding="utf-8")
    assert "operator.add" not in schedule
    assert "arithmetic" not in schedule
    assert "addition" not in schedule
    for name in ("schedule.py", "run.py", "adapters/python_call.py", "worker_main.py"):
        text = (root / name).read_text(encoding="utf-8")
        assert "pytest" not in text
        assert "jarvis_hep" not in text
