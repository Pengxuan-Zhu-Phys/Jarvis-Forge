"""Regression cases for the independent local verification workflow."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from jarvis_forge.cli import main
from jarvis_forge.verification import VerificationError, read_result, run_target
from jarvis_forge.verification import commands, run as runner
from jarvis_forge.verification.adapters import command_run
from jarvis_forge.verification.delivery import create_project, fetch_project, list_project, pack_tree
from jarvis_forge.verification.resume import resume_run
from jarvis_forge.verification.sessions import list_runs, log_text, show_run
from jarvis_forge.verification.validity import assess
from test_verification_integrity import _box, _write
from test_verification_deliver import _distribution


@pytest.fixture
def project(tmp_path):
    return create_project(tmp_path / "demo")


@pytest.fixture
def card(project):
    return project / "bin/arithmetic.yaml"


@pytest.fixture
def body(card):
    data = yaml.safe_load(card.read_text())
    data["plans"].update(acceptance=["addition"], release=["addition"])
    return data


def _load(path):
    return json.loads(path.read_text())


def _command(body, code, files=()):
    body["modules"]["sum"] = {
        "type": "command.run", "uses": {"program": "subject"},
        "inputs": {"argv": ["-c", code], "artifacts": list(files)},
    }
    body["modules"]["verify"]["inputs"] = {"actual": "${sum.exit}", "expected": 0}
    body["cases"]["addition"]["observe"] = {"value": {"from": "${sum.stdout}"}}


def _start(card, body, stage="dispatch"):
    _write(card, body)
    runs = card.parents[1] / ".jforge/runs"
    with patch.object(runner, stage, side_effect=RuntimeError("power loss")):
        with pytest.raises(RuntimeError, match="power loss"):
            run_target(card, root=runs, plan="acceptance")
    return sorted(runs.glob("*-run"))[-1]


def test_resume_keeps_global_prerequisites(project, card, body):
    body["modules"] = {"verify": {"type": "assert.equal", "inputs": {"actual": 1, "expected": 1}}}
    body["cases"]["addition"].pop("observe")
    body["environment"] = {"python": {"version": ">=99"}}
    directory = _start(card, body)
    result = resume_run(directory, project=project)
    assert result["cases"][0]["execution"] == "blocked"
    assert not assess(directory, project=project)["acceptance"]["ok"]
    assert not list(directory.rglob("request.json"))


def test_resume_audits_the_frozen_plan_before_dispatch(project, card, body):
    directory = _start(card, body)
    path = directory / "plan.json"
    plan = _load(path)
    plan["draft"]["nodes"][0]["inputs"][0]["value"] = "operator.sub"
    path.write_text(json.dumps(plan))
    with pytest.raises(VerificationError):
        resume_run(directory, project=project)
    assert not list(directory.rglob("request.json"))


def test_indeterminate_command_is_not_replayed(project, card, body):
    count = project / "count"
    _command(body, f"with open({str(count)!r}, 'a') as handle: handle.write('x')")
    _write(card, body)
    write = command_run.write_json

    def crash(path, data):
        if path.name == "response.json":
            raise RuntimeError("power loss")
        return write(path, data)

    with patch.object(command_run, "write_json", crash), pytest.raises(RuntimeError):
        run_target(card, root=project / "runs")
    directory = next((project / "runs").glob("*-run"))
    with pytest.raises(VerificationError) as error:
        resume_run(directory, project=project)
    assert error.value.diagnostics[0].code == "resume.uncertain"
    assert count.read_text() == "x"
    assert not (directory / "completion.json").exists()


def test_resume_verifies_all_attempt_files(project, card, body):
    for name in ("request.json", "stderr.log", "stdout.log", "response.json"):
        directory = _start(card, body, "commit_result")
        path = next(directory.rglob(name))
        if name == "response.json":
            response = _load(path)
            response["outputs"] = {"result": 42}
            path.write_text(json.dumps(response))
        else:
            path.unlink()
        with pytest.raises(VerificationError):
            resume_run(directory, project=project)
        assert not (directory / "completion.json").exists()


def test_resume_dry_run_is_read_only(project, card, body):
    directory = _start(card, body)
    before = {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
    outcome = commands.run_command(cwd=project, resume=directory.name, dry_run=True)
    assert outcome["exit"] == 2 and outcome["error"]["diagnostics"][0]["code"] == "resume.conflict"
    assert before == {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
    assert commands.run_command(card, cwd=project, resume=directory.name)["exit"] == 2


def test_declared_artifacts_are_part_of_acceptance(project, card, body):
    _command(body, "open('report.txt','w').write('42')", ["report.txt"])
    _write(card, body)
    directory = Path(run_target(card, root=project / "runs", plan="acceptance")["directory"])
    assert read_result(directory)["summary"]["status"] == "passed"
    next(directory.rglob("report.txt")).unlink()
    assert not assess(directory, project=project)["acceptance"]["ok"]
    with pytest.raises(VerificationError):
        read_result(directory)


def test_transitive_module_invalidates_old_acceptance(project, card, body):
    verify = body["modules"]["verify"]
    _box(project, body)
    body["modules"]["verify"] = verify
    verify["inputs"] = {"actual": "${wrap.out}", "expected": 5}
    body["cases"]["addition"]["target"] = "verify"
    _write(card, body)
    result = run_target(card, root=project / "runs", plan="acceptance")
    assert assess(result["directory"], project=project)["acceptance"]["ok"]
    module = project / "modules/box.yaml"
    changed = yaml.safe_load(module.read_text())
    changed["modules"]["f"]["inputs"]["args"][1] = 3
    _write(module, changed)
    verdict = assess(result["directory"], project=project)["acceptance"]
    assert not verdict["ok"] and verdict["reasons"][0]["code"] == "identity.implementation"
    assert run_target(card, root=project / "runs")["summary"]["status"] == "failed"


def test_playlist_checks_child_differences(project, card, body):
    _write(card, body)
    old = commands.run_command(cwd=project)["payload"]["run_id"]
    body["parameters"]["expected"] = 4
    _write(card, body)
    new = commands.run_command(cwd=project)["payload"]["run_id"]
    result = commands.compare_command(old, new, cwd=project, check=True)
    assert result["exit"] == 1
    case = result["payload"]["cases"][0]
    assert case["old"] == "passed" and case["new"] == "failed"
    assert case["observations"]["value"]["new"]["value"] == 3
    assert not commands.status_target(cwd=project)["payload"]["reuse"]["ok"]


def test_gates_select_the_right_evidence(project, card, body):
    _write(card, body)
    for plan in ("acceptance", "release"):
        commands.run_command(card, cwd=project, plan=plan)
        assert commands.status_target(card, cwd=project, plan=plan)["payload"]["accepted"]
    commands.run_command(card, cwd=project)
    assert commands.status_target(card, cwd=project)["payload"]["accepted"]
    commands.run_command(card, cwd=project, plan="acceptance", cases=["addition"])
    assert commands.status_target(card, cwd=project)["payload"]["accepted"]
    commands.run_command(cwd=project, plan="acceptance")
    for plan in (None, "acceptance"):
        result = commands.status_target(cwd=project, plan=plan)
        assert result["exit"] == 0 and result["payload"]["accepted"]
    body["parameters"]["expected"] = 4
    _write(card, body)
    assert commands.status_target(cwd=project)["exit"] == 1


def test_partial_selection_never_passes_explicit_gate(project, card, body):
    _write(card, body)
    commands.run_command(card, cwd=project, plan="release", cases=["addition"])
    assert commands.status_target(card, cwd=project, plan="release")["exit"] == 1


def test_invalid_members_and_unavailable_sources_fail_preview(project, card, body):
    card.write_text("invalid: true")
    assert commands.validate_target(cwd=project)["exit"] == 2
    assert commands.run_command(cwd=project, dry_run=True)["exit"] == 2
    body["modules"]["sum"]["inputs"]["function"] = "nonexistent_test_fixture_123.f"
    _write(card, body)
    result = commands.run_command(card, cwd=project, dry_run=True)
    assert result["exit"] == 1 and result["payload"]["records"][0]["blocked"]
    assert result["payload"]["records"][0]["dependencies"] == [{"source": "sum", "target": "verify"}]
    playlist = project / "jarvis.forge.yaml"
    _write(playlist, {**yaml.safe_load(playlist.read_text()), "records": []})
    assert commands.validate_target(cwd=project)["payload"]["notices"]
    assert commands.run_command(cwd=project, dry_run=True)["exit"] == 2
    assert not (project / ".jforge").exists()


def test_standalone_record_keeps_history_without_playlist(tmp_path, card):
    single = tmp_path / "solo.yaml"
    single.write_bytes(card.read_bytes())
    run = commands.run_command(single, cwd=tmp_path)["payload"]
    assert list_runs(tmp_path)[0]["run_id"] == run["run_id"]
    assert show_run(tmp_path, run["run_id"])["status"] == "passed"
    assert commands.status_target(single, cwd=tmp_path, plan="daily")["exit"] == 0
    assert commands.run_command(cwd=tmp_path, resume=run["run_id"])["exit"] == 0


def test_project_membership_and_revision_use_yaml(project, tmp_path):
    assert list_project(project)["records"][0]["listed"]
    catalog = tmp_path / "catalog"
    packed = pack_tree(project, catalog / "demo.tar")
    entry = {**packed, "name": "demo", "origin": "fixture", "revision": "99.1"}
    (catalog / "index.json").write_text(json.dumps({"projects": [entry]}))
    with pytest.raises(VerificationError):
        fetch_project("demo", tmp_path / "copy", catalog)
    assert not (tmp_path / "copy").exists()


def test_delivery_rejects_incomplete_or_private_files(project, tmp_path, card):
    for path, text in [("notes.env", "LOCAL=fixture"), ("data/config.yaml", "source: /home/example/data")]:
        bad = project / path
        bad.write_text(text)
        with pytest.raises(VerificationError):
            pack_tree(project, tmp_path / "demo.tar")
        bad.unlink()
    card.unlink()
    with pytest.raises(VerificationError):
        pack_tree(project, tmp_path / "demo.tar")


def test_module_and_entry_must_exist_in_package(project, card, body):
    root = project / "deps/demo"
    _distribution(root)
    body["subject"] = {"kind": "package", "id": "runtime", "name": "demo", "package": "deps/demo"}
    body["modules"]["sum"] = {"type": "package.inspect", "uses": {"package": "subject"},
                              "inputs": {"entry": "demo", "modules": ["demo"]}}
    body["modules"]["verify"]["inputs"] = {"actual": "${sum.matched}", "expected": True}
    body["cases"]["addition"].pop("observe")
    for version, status in ((">=9", "failed"), (">=1", "passed")):
        body["subject"]["version"] = version
        _write(card, body)
        assert run_target(card, root=project / "runs")["summary"]["status"] == status
    (root / "demo.py").unlink()
    assert run_target(card, root=project / "runs")["summary"]["status"] == "failed"


def test_json_select_validates_nested_structure(project, card, body):
    body["cases"]["addition"].pop("observe")
    body["modules"]["sum"] = {"type": "json.select", "inputs": {
        "value": {"x": 42}, "pointer": "",
        "schema": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["missing"]},
    }}
    body["modules"]["verify"]["inputs"] = {"actual": "${sum.value}", "expected": {"x": 42}}
    _write(card, body)
    assert run_target(card, root=project / "runs")["summary"]["status"] == "failed"


def test_retries_keep_separate_verified_attempts(project, card, body):
    flag = project / "count"
    _command(body, f"from pathlib import Path; p=Path({str(flag)!r}); exists=p.exists(); p.touch(); exit(0 if exists else 1)")
    body["modules"]["sum"]["retries"] = 1
    _write(card, body)
    result = run_target(card, root=project / "runs")
    stored = read_result(result["directory"])
    assert stored["summary"]["status"] == "passed"
    assert stored["summary"]["cases"] == 1
    assert stored["summary"]["modules"] == 2
    second = next(Path(result["directory"]).rglob("0002-attempt/request.json"))
    assert _load(second)["attempt"] == 2
    second.unlink()
    with pytest.raises(VerificationError):
        read_result(result["directory"])


def test_cli_failure_includes_actual_and_expected(project, card, body, tmp_path, monkeypatch, capsys):
    body["parameters"]["expected"] = 4
    _write(card, body)
    result = commands.run_command(card, cwd=project)["payload"]
    assert result["failures"][0]["actual"] == 3
    assert result["failures"][0]["expected"] == 4
    assert show_run(project / "bin", result["run_id"])["failures"] == result["failures"]
    monkeypatch.chdir(project)
    assert main(["--home", str(tmp_path / "home"), "run", "arithmetic.yaml"]) == 1
    output = capsys.readouterr().out
    assert "Actual: 3" in output and "Expected: 4" in output


def test_catalog_verifies_partial_bytes_and_rejects_links(project, tmp_path):
    catalog = tmp_path / "catalog"
    entry = {**pack_tree(project, catalog / "demo.tar"), "name": "demo", "revision": "1.0.0", "origin": "local"}
    (catalog / "index.json").write_text(json.dumps({"projects": [entry]}))
    outside = tmp_path / "keep"
    outside.write_text("preserve")
    partial = tmp_path / "copy.partial"
    partial.mkdir()
    payload = partial / "payload.tar"
    payload.symlink_to(outside)
    (partial / "fetch.json").write_text(json.dumps({**entry, "received": 4}))
    target = tmp_path / "copy"
    with pytest.raises(VerificationError):
        fetch_project("demo", target, catalog)
    assert not target.exists() and outside.read_text() == "preserve"
    payload.unlink()
    payload.write_bytes(b"wrong prefix")
    assert list_project(fetch_project("demo", target, catalog))["records"][0]["listed"]


def test_package_ownership_checks_real_entry_and_record(project, card, body):
    prefix = project / "deps/demo"
    _distribution(prefix)
    info = prefix / "demo-1.0.0.dist-info"
    (info / "top_level.txt").unlink()
    (info / "RECORD").write_text("demo.py,,\n")
    body["subject"] = {"id": "runtime", "kind": "package", "name": "demo", "package": "deps/demo"}
    body["modules"]["sum"] = {"type": "package.inspect", "uses": {"package": "subject"},
                              "inputs": {"entry": "demo", "modules": ["demo"]}}
    body["modules"]["verify"]["inputs"] = {"actual": "${sum.matched}", "expected": True}
    body["cases"]["addition"].pop("observe")
    _write(card, body)
    result = run_target(card, root=project / "runs", plan="acceptance")
    assert result["summary"]["status"] == "passed"
    (info / "entry_points.txt").write_text("[console_scripts]\ndemo = demo:missing\n")
    assert not assess(result["directory"], project=project)["acceptance"]["ok"]
    assert run_target(card, root=project / "runs")["summary"]["status"] == "failed"
    (info / "entry_points.txt").write_text("[console_scripts]\ndemo = demo:main\n")
    (info / "RECORD").write_text("another.py,,\n")
    assert run_target(card, root=project / "runs")["summary"]["status"] == "failed"


def test_retry_history_survives_resume_and_selects_final_log(project, card, body):
    flag = project / "counter"
    _command(body, f"from pathlib import Path; p=Path({str(flag)!r}); before=p.exists(); "
                   "print(before); p.write_text('yes'); exit(0 if before else 2)")
    body["execution"]["retries"] = 1
    directory = _start(card, body, "commit_result")
    result = resume_run(directory, project=project)
    assert result["summary"]["status"] == "passed"
    assert log_text(project, result["run_id"], "sum", "stdout").strip() == "True"
    first = directory / "modules/0001-module/0001-attempt/stdout.log"
    assert first.read_text().strip() == "False"
    first.write_text("changed")
    with pytest.raises(VerificationError):
        read_result(directory)


def test_failed_receipt_write_does_not_trigger_retry(project, card, body):
    count = project / "count"
    _command(body, f"with open({str(count)!r}, 'a') as handle: handle.write('x')")
    body["execution"]["retries"] = 2
    _write(card, body)
    original = command_run.write_json

    def fail(path, data):
        if path.name == "response.json":
            raise OSError("no space")
        return original(path, data)

    with patch.object(command_run, "write_json", fail), pytest.raises(VerificationError) as error:
        run_target(card, root=project / "runs")
    assert error.value.diagnostics[0].code == "resume.uncertain"
    assert count.read_text() == "x"


def test_resume_excludes_concurrent_controllers(project, card, body):
    from jarvis_forge.verification.checkpoint import exclusive_run

    directory = _start(card, body)
    with exclusive_run(directory), pytest.raises(VerificationError) as exc:
        resume_run(directory, project=project)
    assert exc.value.diagnostics[0].code == "resume.busy"
    assert not list(directory.rglob("request.json"))
    assert resume_run(directory, project=project)["summary"]["status"] == "passed"


def test_comparison_requires_identical_selection(project, card, body):
    _write(card, body)
    old = commands.run_command(card, cwd=project, plan="acceptance")["payload"]["run_id"]
    new = commands.run_command(card, cwd=project, plan="acceptance", cases=["addition"])["payload"]["run_id"]
    compared = commands.compare_command(old, new, cwd=project, check=True)
    assert compared["exit"] == 1
    assert compared["payload"]["reasons"][0]["code"] == "identity.selection"
    assert commands.compare_command(old, old, cwd=project, check=True)["exit"] == 0
    latest = commands.run_command(card, cwd=project, plan="acceptance")["payload"]
    path = project / latest["directory"] / "result.json"
    path.write_text(json.dumps({"context": "bad"}))
    assert commands.status_target(card, cwd=project)["exit"] == 1
