"""Local execution invariants at the plan, process and archive boundaries."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading

import pytest
import yaml

from jarvis_forge.verification import VerificationError, create_local_project, read_result, run_target
from jarvis_forge.verification.identity import seal
from jarvis_forge.verification.schemaio import validate_execution


def _write(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(body, sort_keys=False).replace("revision: 1.0.0", 'revision: "1.0.0"'), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _call(function, *args):
    return {"type": "python.call", "uses": {"python": "subject"},
            "inputs": {"function": function, "args": list(args)}}


def _measure(body, function="operator.add", args=(1, 2)):
    body["modules"] = {"sum": _call(function, *args)}
    body["cases"]["addition"].update(target="sum", observe={"value": {"from": "${sum.result}"}})
    body["execution"]["require"] = "complete"


@pytest.fixture
def project(tmp_path, monkeypatch):
    # Use the same already prepared interpreter even with an empty login HOME.
    import sys
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    return create_local_project(tmp_path / "example")


@pytest.fixture
def card(project):
    return yaml.safe_load((project / "bin/arithmetic.yaml").read_text())


def _run(project, body, *, playlist=False, **kwargs):
    path = project / "bin/arithmetic.yaml"
    _write(path, body)
    result = run_target(project if playlist else path, root=project.parent / "runs", **kwargs)
    assert read_result(result["directory"])["digest"] == result["digest"]
    return result


def _events(result):
    return [json.loads(line) for line in Path(result["directory"], "events.jsonl").read_text().splitlines()]


def test_unverifiable_environment_stops_before_dispatch(project, card):
    for env in ({"recipe": "not-ready"}, {"profiles": ["ubuntu24"], "apps": ["root"]},
                {"packages": ["not-installed"]}, {"exclude": ["unverified"]},
                {"python": {"modules": ["fictional_uninstalled_dependency"]}}):
        result = _run(project, dict(card, environment=env))
        assert result["environment"]["status"] == "blocked", env
        assert result["cases"][0]["execution"] == "blocked"
        assert not list(Path(result["directory"]).rglob("request.json"))
    card["modules"] = {"verify": {"type": "assert.equal", "inputs": {"actual": 1, "expected": 1}}}
    card["cases"]["addition"].pop("observe")
    card["environment"] = {"python": {"version": ">=99"}}
    assert _run(project, card)["cases"][0]["execution"] == "blocked"


def test_external_python_environment_is_local_to_worker(project, card):
    _measure(card, "os.getenv", ["FORGE_TEST_DECLARED"])
    card["environment"] = {"variables": {"FORGE_TEST_DECLARED": "local"},
                           "python": {"modules": ["operator"]}}
    old = os.environ.get("FORGE_TEST_DECLARED")
    result = _run(project, card)
    assert result["cases"][0]["observations"]["value"]["value"] == "local"
    assert os.environ.get("FORGE_TEST_DECLARED") == old


def test_distribution_and_module_must_match(project, card, monkeypatch, tmp_path):
    pkg = tmp_path / "pkgs"
    dist = pkg / "fixture_dist-2.5.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: fixture-dist\nVersion: 2.5\n")
    (dist / "RECORD").write_text("fixture_math.py,,\n")
    (pkg / "fixture_math.py").write_text("def add(a, b): return a + b\n")
    monkeypatch.setenv("PYTHONPATH", str(pkg))
    card["subject"] = {"kind": "python", "id": "runtime", "module": "fixture_math",
                       "name": "fixture-dist", "version": ">=2"}
    card["modules"]["sum"]["inputs"]["function"] = "fixture_math.add"
    result = _run(project, card)
    assert result["summary"]["status"] == "passed"
    assert result["subject"]["version"] == "2.5"
    for change in ({"name": "missing-dist"}, {"version": ">=99"}, {"module": "json"}):
        bad = _run(project, dict(card, subject={**card["subject"], **change}))
        assert bad["subject"]["status"] == "blocked"
        assert not list(Path(bad["directory"]).rglob("request.json"))


def test_function_source_enters_plan_identity(project, card, monkeypatch, tmp_path):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    _measure(card, "local_calc.value", [])
    rows = []
    for value in (7, 20):
        (tmp_path / "local_calc.py").write_text(f"def value(): return {value}\n")
        result = _run(project, card)
        assert result["cases"][0]["observations"]["value"]["value"] == value
        rows.append(result["plan_digest"])
    assert rows[0] != rows[1]


def _box(project, card):
    _write(project / "modules/box.yaml", {
        "schema_version": 1, "kind": "module", "name": "box", "revision": "1",
        "inputs": {"x": {"type": "json"}}, "tools": {"python": {"capability": "python-interpreter"}},
        "modules": {"f": {**_call("operator.add", "${inputs.x}", 2), "uses": {"python": "python"}}},
        "outputs": {"out": {"type": "json", "from": "${f.result}"}}})
    card["imports"] = {"box": {"path": "modules/box.yaml", "revision": "1"}}
    card["modules"] = {"wrap": {"type": "box", "uses": {"python": "subject"}, "inputs": {"x": 3}}}
    card["cases"]["addition"].update(target="wrap", observe={"value": {"from": "${wrap.out}"}})
    card["execution"]["require"] = "complete"


def test_incoming_edges_wait_for_the_external_source(project, card):
    _box(project, card)
    source = _call("operator.add", "${matrix.n}", 2)
    card["modules"]["source"] = source
    card["cases"]["addition"]["matrix"] = {"n": [1, 2]}
    wrap = card["modules"]["wrap"]
    for link in ("data", "control"):
        if link == "data":
            wrap["inputs"]["x"] = "${source.result}"
        else:
            wrap.update(needs=["source"], inputs={"x": 3})
        result = _run(project, card)
        assert result["summary"]["status"] == "reported"
        assert [c["observations"]["value"]["value"] for c in result["cases"]] == (
            [5, 6] if link == "data" else [5, 5])
        assert read_result(result["directory"])["digest"] == result["digest"]
    source["inputs"].update(function="operator.truediv", args=["${matrix.n}", 0])
    failed = _run(project, card)
    assert all(c["error"]["source"].startswith("source@") for c in failed["cases"])


def test_attempt_paths_are_short_and_unique(project, card):
    _box(project, card)
    card["modules"]["wrap--f"] = _call("operator.add", 4, 2)
    card["cases"]["flat"] = {"title": "Other", "target": "wrap--f"}
    card["plans"]["daily"].append("flat")
    result = _run(project, card)
    assert result["summary"]["reported"] == 2
    assert len(list(Path(result["directory"]).rglob("request.json"))) == 2
    _measure(card, "builtins.len", ["${matrix.word}"])
    del card["imports"], card["cases"]["flat"]
    card["plans"]["daily"].remove("flat")
    card["cases"]["addition"]["matrix"] = {"word": ["x/y", "x--y", "a" * 300]}
    result = _run(project, card)
    assert [c["observations"]["value"]["value"] for c in result["cases"]] == [3, 4, 300]
    paths = list(Path(result["directory"]).rglob("request.json"))
    assert len(paths) == 3 and len({_read(p)["instance"] for p in paths}) == 3
    assert all(len(p.parent.parent.name) < 32 for p in paths)


def test_relative_project_and_result_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = create_local_project("demo")
    play = run_target(folder, root="runs")
    assert read_result(play["directory"])["summary"]["status"] == "passed"
    single = run_target("demo/bin/arithmetic.yaml", root="runs")
    assert read_result(single["directory"])["summary"]["status"] == "passed"
    assert Path(single["directory"]).is_absolute()


def test_record_only_never_satisfies_a_required_verdict(project, card):
    _measure(card)
    card["execution"]["require"] = "passed"
    result = _run(project, card)
    assert result["cases"][0]["verdict"] == "failed"
    assert result["cases"][0]["error"]["code"] == "case.no-criterion"
    card["execution"]["require"] = "complete"
    play = _run(project, card, playlist=True)
    assert play["summary"]["status"] == play["members"][0]["status"] == "reported"
    assert play["summary"]["reported"] == 1


def test_observation_and_reference_evidence_is_required(project, card):
    spec = card["cases"]["addition"]["observe"]["value"]
    for field in ({"pointer": "/absent"}, {"uncertainty_pointer": "/missing"},
                  {"compare": {"reference": "golden", "abs": 0.1}}):
        card["cases"]["addition"]["observe"]["value"] = {**spec, **field}
        for require in ("passed", "complete"):
            result = _run(project, dict(card, execution={"require": require}))
            assert result["cases"][0]["verdict"] == "failed", field
    _measure(card, "json.loads", ['{"": 4, "err": 0.2}'])
    card["cases"]["addition"]["observe"]["value"] = {
        "from": "${sum.result}", "pointer": "/", "uncertainty_pointer": "/err"}
    observed = _run(project, card)["cases"][0]["observations"]["value"]
    assert (observed["value"], observed["uncertainty"]) == (4, 0.2)


def test_upstream_assertions_are_scoped_to_each_variant(project, card):
    card["modules"]["after"] = {**_call("operator.add", 1, 1), "needs": ["verify"]}
    card["modules"]["verify"]["inputs"]["expected"] = "${matrix.n}"
    card["cases"]["addition"].update(target="after", matrix={"n": [3, 4]})
    good, bad = _run(project, card)["cases"]
    assert good["verdict"] == "passed"
    assert bad["execution"] == "blocked"
    for case, expected in [(good, 3), (bad, 4)]:
        assert case["assertions"] == [{"op": "equal", "actual": 3, "expected": expected, "passed": expected == 3}]


def test_module_reply_cannot_cross_runs(project, card, monkeypatch):
    from jarvis_forge.verification.adapters.python_call import PythonCall

    original = PythonCall.execute
    saved = []

    def replay(adapter, call):
        outcome = original(adapter, call)
        saved.append(outcome["response"])
        outcome["response"] = saved[0]
        return outcome

    monkeypatch.setattr(PythonCall, "execute", replay)
    first, second = [_run(project, card) for _ in range(2)]
    assert first["plan_digest"] == second["plan_digest"]
    assert first["summary"]["status"] == "passed"
    assert second["cases"][0]["execution"] == "blocked"
    assert not any(e["instance"] == "verify" and e["status"] == "running" for e in _events(second))


def test_malformed_json_replies_do_not_publish(project, card, monkeypatch, tmp_path):
    from jarvis_forge.verification.adapters import python_call

    original = python_call.worker_path().read_text()
    fake = tmp_path / "bad_worker.py"
    monkeypatch.setattr(python_call, "worker_path", lambda: fake)
    for payload in ('"result":100,"result":3', '"result":NaN', '"result":1e9999'):
        fake.write_text(original.replace("handle.write(text)", f"""handle.write(text.replace('"result":3', '{payload}'))"""))
        r = _run(project, card)
        assert r["cases"][0]["execution"] == "blocked"
        assert any(e.get("code") == "module.response" for e in _events(r))
        assert read_result(r["directory"])["summary"]["status"] == "failed"


def test_record_archive_requires_logs_events_and_requests(project, card):
    result = _run(project, card)
    root = Path(result["directory"])
    events = root / "events.jsonl"
    raw = events.read_text()
    for path, new in [(events, ""), (events, raw.splitlines()[0]),
                      (events, raw.replace("succeeded", "failed", 1)),
                      (next(root.rglob("request.json")), None),
                      (next(root.rglob("response.json")), "{}"),
                      (next(root.rglob("stdout.log")), None)]:
        old = path.read_bytes()
        if new is None:
            path.unlink()
        else:
            path.write_text(new)
        with pytest.raises(VerificationError):
            read_result(root)
        path.write_bytes(old)
    assert read_result(root)["summary"]["status"] == "passed"


def test_resealed_case_must_still_match_the_plan(project, card):
    result = _run(project, card)
    root = Path(result["directory"])
    saved = _read(root / "result.json")
    saved["cases"][0]["target"] = "unrelated"
    saved["cases"][0]["origin"]["plan_digest"] = "0" * 64
    saved = seal(saved)
    mark = _read(root / "completion.json")
    mark["result_digest"] = saved["digest"]
    (root / "result.json").write_text(json.dumps(saved))
    (root / "completion.json").write_text(json.dumps(mark))
    with pytest.raises(VerificationError):
        read_result(root)


def test_playlist_readback_verifies_child_runs(project, card):
    result = _run(project, card, playlist=True)
    root = Path(result["directory"])
    assert read_result(root)["digest"] == result["digest"]
    child = (root / result["members"][0]["result"]).parent
    assert validate_execution(dict(_read(child / "plan.json"), modules=[None]), "execution-plan")
    assert validate_execution(dict(_read(child / "result.json"), summary={}), "execution-result")
    assert validate_execution(dict(_read(root / "result.json"), members=[None]), "playlist-result")
    (child / "events.jsonl").write_text("")
    with pytest.raises(VerificationError):
        read_result(root)


def test_frozen_timeouts(project, card):
    from jarvis_forge.verification.archive import check_plan

    def budget(seconds, source, **kwargs):
        result = _run(project, card, **kwargs)
        assert result["summary"]["status"] == "reported"
        plan = _read(Path(result["directory"]) / "plan.json")
        module, = plan["modules"]
        assert (module["timeout_seconds"], module["timeout_source"]) == (seconds, source)
        return plan

    _measure(card)
    plan = budget(60, "default")
    plan["modules"][0]["timeout_seconds"] = 900
    altered = seal(plan)
    with pytest.raises(ValueError, match="disagrees"):
        check_plan(altered, {"plan_digest": altered["digest"]})
    del plan["timeout_default_seconds"], plan["modules"][0]["timeout_seconds"], plan["modules"][0]["timeout_source"]
    legacy = seal(plan)
    check_plan(legacy, {"plan_digest": legacy["digest"]})

    from unittest.mock import patch
    from jarvis_forge.verification.resume import resume_run

    # An interrupted controller must not replace the recorded fallback on restart.
    with patch("jarvis_forge.verification.run.dispatch", side_effect=RuntimeError("disconnect")):
        with pytest.raises(RuntimeError, match="disconnect"):
            _run(project, card, timeout=90)
    folder = sorted((project.parent / "runs").glob("*-run"))[-1]
    assert _read(folder / "plan.json")["modules"][0]["timeout_seconds"] == 90
    assert resume_run(folder, project=project, timeout=0.001)["summary"]["status"] == "reported"
    card["execution"]["timeout_seconds"] = 7200
    budget(7200, "execution", timeout=0.001)
    card["modules"]["sum"]["timeout_seconds"] = 120
    budget(120, "module")
    card["execution"]["timeout_seconds"] = 30
    budget(30, "execution")
    _box(project, card)
    card["modules"]["wrap"]["timeout_seconds"] = 15
    budget(15, "composite")


def test_timeout_and_cancellation_reach_the_summary(project, card, monkeypatch):
    _measure(card, "time.sleep", [0.45])
    card["execution"]["timeout_seconds"] = 0.05
    timed = _run(project, card)
    assert timed["summary"]["status"] == timed["cases"][0]["execution"] == "interrupted"
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr("subprocess.Popen", lambda *a, **kw: pytest.fail("Started after cancellation"))
    cancelled = _run(project, card, cancel=cancel)
    assert cancelled["summary"]["status"] == "cancelled"
    play = _run(project, card, playlist=True, cancel=cancel)
    assert play["summary"]["status"] == "cancelled"
    assert play["summary"]["started"] == 0
    assert read_result(play["directory"])["summary"]["status"] == "cancelled"


def test_exit_status_survives_blocked_consumer(project, card):
    card["modules"]["sum"] = _call("sys.exit", 7)
    result = _run(project, card)
    assert result["cases"][0]["execution"] == "blocked"
    assert any(e.get("returncode") == 7 and e["instance"] == "sum" for e in _events(result))
    assert read_result(result["directory"])["summary"]["status"] == "failed"


def test_composite_exports_commit_together(project, card):
    _box(project, card)
    path = project / "modules/box.yaml"
    box = yaml.safe_load(path.read_text())
    box["modules"]["check"] = {**_call("operator.truediv", 1, "${inputs.x}"), "uses": {"python": "python"}}
    box["outputs"]["reciprocal"] = {"type": "json", "from": "${check.result}"}
    _write(path, box)
    card["modules"]["wrap"]["inputs"]["x"] = "${matrix.n}"
    card["modules"]["after"] = _call("operator.add", "${wrap.out}", 1)
    card["cases"]["addition"].update(target="after", matrix={"n": [1, 0]})
    result = _run(project, card)
    good, bad = result["cases"]
    assert good["verdict"] == "reported" and good["observations"]["value"]["value"] == 3
    assert bad["execution"] == "blocked" and bad["observations"]["value"]["missing"]
    assert bad["error"]["source"].startswith("wrap/check@")
    assert sum(e["instance"].startswith("after@") and e["status"] == "running" for e in _events(result)) == 1


def test_changed_worker_keeps_a_readable_failure(project, card, monkeypatch):
    from jarvis_forge.verification.adapters.python_call import PythonCall

    execute = PythonCall.execute

    def changed(adapter, call):
        from jarvis_forge.verification.adapters import python_call

        monkeypatch.setattr(python_call, "_digest", lambda _: "0" * 64)
        return execute(adapter, call)

    monkeypatch.setattr(PythonCall, "execute", changed)
    result = _run(project, card)
    assert result["summary"]["status"] == "failed"
    assert any(e.get("code") == "module.changed" for e in _events(result))
    assert not list(Path(result["directory"]).rglob("response.json"))


def test_worker_rejects_modified_request_before_call(project, card, tmp_path):
    import subprocess
    import sys
    from jarvis_forge.verification.adapters.python_call import worker_path

    result = _run(project, card)
    requests = [_read(p) for p in Path(result["directory"]).rglob("request.json")]
    request = next(r for r in requests if r["type"] == "python.call")
    request["inputs"]["args"] = [2, 3]
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(request))
    response = tmp_path / "response.json"
    proc = subprocess.run([sys.executable, "-B", worker_path(), path, response], timeout=10)
    assert proc.returncode != 0
    assert not response.exists()


def test_missing_function_module_only_blocks_its_branch(project, card):
    card["modules"]["unavailable"] = _call("missing_branch_fixture_84a8.value")
    card["cases"]["other"] = {"title": "Unavailable module", "target": "unavailable"}
    card["plans"]["daily"].append("other")
    result = _run(project, card)
    by_case = {case["case"]: case for case in result["cases"]}
    assert by_case["addition"]["verdict"] == "passed"
    assert by_case["other"]["execution"] == "blocked"
    assert by_case["other"]["error"]["code"] == "software.missing"
    assert result["summary"]["status"] == "failed"
    assert not any(e["instance"] == "unavailable" and e["status"] == "running" for e in _events(result))
