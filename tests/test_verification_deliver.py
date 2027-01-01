"""Project delivery, verification commands, generic modules, identity, and resume.

These tests use temporary directories, a temporary home, and a local catalog
fixture. They do not install software, contact the network, or read the
developer's Forge home.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import textwrap
import threading

import pytest

from jarvis_forge.cli import main
from jarvis_forge.verification import (
    assess,
    compile_target,
    create_project,
    read_result,
    resume_run,
    run_target,
)
from jarvis_forge.verification.delivery import fetch_project, list_catalog, pack_tree
from jarvis_forge.verification.errors import VerificationError
from jarvis_forge.verification.identity import file_digest


def _text(body: str) -> str:
    return textwrap.dedent(body).lstrip("\n")


def _card(root: Path, name: str, body: str) -> Path:
    path = root / "bin" / f"{name}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_text(body), encoding="utf-8")
    return path


def _run(card: Path, root: Path, **kwargs):
    project = card.parent.parent if card.parent.name == "bin" else card.parent
    result = run_target(card, cwd=project, root=root, **kwargs)
    assert read_result(result["directory"])["digest"] == result["digest"]
    return result


def _events(directory: str):
    return [json.loads(line) for line in Path(directory, "events.jsonl").read_text().splitlines() if line]


def _response(directory: str, instance: str) -> dict:
    plan = json.loads(Path(directory, "plan.json").read_text(encoding="utf-8"))
    folder = next(item["directory"] for item in plan["modules"] if item["instance"] == instance)
    return json.loads(Path(directory, folder, "response.json").read_text(encoding="utf-8"))


def _codes(result: dict) -> set[str]:
    return {item["code"] for item in result.get("reasons") or []}


def _cli(monkeypatch, cwd: Path, home: Path, args: list[str]):
    monkeypatch.chdir(cwd)
    return main(["--home", str(home), *args])


def _distribution(prefix: Path, *, version="1.0.0", entry="demo", modules=("demo",), editable=False, outside=False):
    info = prefix / "demo-1.0.0.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: demo\nVersion: {version}\n", encoding="utf-8")
    (info / "top_level.txt").write_text("".join(f"{name}\n" for name in modules), encoding="utf-8")
    (info / "entry_points.txt").write_text(
        f"[console_scripts]\n{entry} = demo:main\n" if entry else "", encoding="utf-8")
    (prefix / "demo.py").write_text("VALUE = 1\n\ndef main():\n    return VALUE\n", encoding="utf-8")
    if editable or outside:
        (info / "direct_url.json").write_text(json.dumps({
            "dir_info": {"editable": editable},
            "url": "file:///tmp/not-this-prefix",
        }), encoding="utf-8")


def _catalog(tmp: Path):
    source = create_project(tmp / "source" / "demo")
    catalog = tmp / "catalog"
    catalog.mkdir()
    packed = pack_tree(source, catalog / "demo-1.0.0.tar")
    entry = {
        "name": "demo", "revision": "1.0.0", "digest": packed["digest"],
        "origin": "fixture:demo", "archive": packed["archive"], "manifest": packed["manifest"],
    }
    (catalog / "index.json").write_text(json.dumps({"projects": [entry]}) + "\n", encoding="utf-8")
    return source, catalog, entry


def _command(name: str, argv: list[str], *, exit_codes=None, artifacts=None, timeout=None, needs=None) -> str:
    lines = ["          " + name + ":"]
    if timeout is not None:
        lines.append(f"            timeout_seconds: {timeout}")
    if needs:
        lines.append("            needs: [" + ", ".join(needs) + "]")
    lines.append("            type: command.run")
    lines.append("            uses: {program: subject}")
    lines.append("            inputs:")
    rendered = ", ".join(json.dumps(item) for item in argv)
    lines.append(f"              argv: [{rendered}]")
    if exit_codes is not None:
        lines.append("              exit_codes: [" + ", ".join(str(item) for item in exit_codes) + "]")
    if artifacts is not None:
        rendered_files = ", ".join(json.dumps(item) for item in artifacts)
        lines.append(f"              artifacts: [{rendered_files}]")
    return "\n".join(lines)


def test_create_refuses_a_second_copy(tmp_path):
    project = create_project(tmp_path / "demo")
    playlist = (project / "jarvis.forge.yaml").read_text(encoding="utf-8")
    record = (project / "bin" / "arithmetic.yaml").read_text(encoding="utf-8")
    assert "name: demo\n" in playlist
    assert "name: arithmetic\n" in record
    for name in ("modules", "data", "deps", "bin"):
        assert (project / name).is_dir()
    assert not list(project.rglob(".jforge"))
    with pytest.raises(VerificationError) as caught:
        create_project(project)
    assert caught.value.diagnostics[0].code == "project.exists"
    assert (project / "jarvis.forge.yaml").read_text(encoding="utf-8") == playlist
    with pytest.raises(VerificationError) as bad_name:
        create_project(tmp_path / "Demo")
    assert bad_name.value.diagnostics[0].code == "project.name"
    joined = "\n".join(path.read_text(encoding="utf-8") for path in project.rglob("*") if path.is_file())
    assert "/Users/" not in joined and "/tmp/" not in joined and "credentials" not in joined


def test_fetch_checks_digest_and_resumes_a_partial_copy(tmp_path):
    _source, catalog, entry = _catalog(tmp_path)
    archive = catalog / entry["archive"]
    bad = tmp_path / "bad"
    forged = dict(entry, digest="0" * 64)
    (catalog / "index.json").write_text(json.dumps({"projects": [forged]}) + "\n", encoding="utf-8")
    with pytest.raises(VerificationError) as digest_error:
        fetch_project("demo", bad, catalog)
    assert digest_error.value.diagnostics[0].code == "catalog.digest"
    assert not bad.exists()
    (catalog / "index.json").write_text(json.dumps({"projects": [entry]}) + "\n", encoding="utf-8")
    destination = tmp_path / "demo"
    payload = archive.read_bytes()
    partial = destination.parent / "demo.partial"
    partial.mkdir()
    (partial / "payload.tar").write_bytes(payload[:8])
    (partial / "fetch.json").write_text(json.dumps({
        "received": 8, "digest": entry["digest"], "origin": "other:origin",
    }) + "\n", encoding="utf-8")
    with pytest.raises(VerificationError) as origin_error:
        fetch_project("demo", destination, catalog)
    assert origin_error.value.diagnostics[0].code == "catalog.origin"
    assert not destination.exists()
    (partial / "fetch.json").write_text(json.dumps({
        "received": 8, "digest": entry["digest"], "origin": entry["origin"],
    }) + "\n", encoding="utf-8")
    fetched = fetch_project("demo", destination, catalog)
    assert (fetched / "bin" / "arithmetic.yaml").is_file()
    assert json.loads((fetched / "delivery.json").read_text(encoding="utf-8"))["digest"] == entry["digest"]
    assert compile_target(fetched, cwd=fetched)["source"]["name"] == "demo"
    before = (fetched / "jarvis.forge.yaml").read_text(encoding="utf-8")
    with pytest.raises(VerificationError) as exists:
        fetch_project("demo", fetched, catalog)
    assert exists.value.diagnostics[0].code == "project.exists"
    assert (fetched / "jarvis.forge.yaml").read_text(encoding="utf-8") == before


def test_catalog_rejects_conflicts_escapes_and_secrets(tmp_path):
    source, catalog, entry = _catalog(tmp_path)
    conflict = [entry, dict(entry, origin="fixture:other", revision="9")]
    (catalog / "index.json").write_text(json.dumps({"projects": conflict}) + "\n", encoding="utf-8")
    with pytest.raises(VerificationError) as caught:
        list_catalog(catalog)
    assert caught.value.diagnostics[0].code == "catalog.conflict"
    escaped = dict(entry, archive="../outside.tar")
    (catalog / "index.json").write_text(json.dumps({"projects": [escaped]}) + "\n", encoding="utf-8")
    with pytest.raises(VerificationError) as path_error:
        fetch_project("demo", tmp_path / "out", catalog)
    assert path_error.value.diagnostics[0].code == "catalog.escape"
    assert not (tmp_path / "out").exists()
    hostile = tmp_path / "hostile.tar"
    import io
    import tarfile
    data = b"escaped"
    with tarfile.open(hostile, "w") as archive:
        info = tarfile.TarInfo("../outside.txt")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    digest = file_digest(hostile)
    hostile.replace(catalog / "hostile.tar")
    (catalog / "index.json").write_text(json.dumps({"projects": [{
        "name": "demo", "revision": "1", "digest": digest, "origin": "fixture:demo",
        "archive": "hostile.tar", "manifest": entry["manifest"],
    }]}) + "\n", encoding="utf-8")
    with pytest.raises(VerificationError) as member:
        fetch_project("demo", tmp_path / "escaped", catalog)
    assert member.value.diagnostics[0].code == "catalog.escape"
    assert not (tmp_path / "outside.txt").exists()
    linked = tmp_path / "linked.tar"
    with tarfile.open(linked, "w") as archive:
        info = tarfile.TarInfo("bin/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "arithmetic.yaml"
        archive.addfile(info)
    digest = file_digest(linked)
    linked.replace(catalog / "linked.tar")
    (catalog / "index.json").write_text(json.dumps({"projects": [{
        "name": "demo", "revision": "1", "digest": digest, "origin": "fixture:demo",
        "archive": "linked.tar", "manifest": entry["manifest"],
    }]}) + "\n", encoding="utf-8")
    with pytest.raises(VerificationError) as link_error:
        fetch_project("demo", tmp_path / "linked", catalog)
    assert link_error.value.diagnostics[0].code == "catalog.escape"
    secret = source / ".netrc"
    secret.write_text("machine example\n", encoding="utf-8")
    with pytest.raises(VerificationError) as secret_error:
        pack_tree(source, tmp_path / "secret.tar")
    assert secret_error.value.diagnostics[0].code == "catalog.secret"
    secret.unlink()
    leaked = source / "bin" / "note.txt"
    leaked.write_text("see /Users/someone/project\n", encoding="utf-8")
    with pytest.raises(VerificationError) as absolute:
        pack_tree(source, tmp_path / "absolute.tar")
    assert absolute.value.diagnostics[0].code == "catalog.absolute"
    leaked.unlink()
    history = source / ".jforge" / "runs" / "0001-run"
    history.mkdir(parents=True)
    (history / "result.json").write_text("{}\n", encoding="utf-8")
    with pytest.raises(VerificationError) as history_error:
        pack_tree(source, tmp_path / "clean.tar")
    assert history_error.value.diagnostics[0].code == "catalog.escape"
    assert not (tmp_path / "clean.tar").exists()


def test_moved_project_and_standalone_card_stay_runnable(tmp_path):
    project = create_project(tmp_path / "demo")
    _card(project, "needs-module", """
        schema_version: 1
        kind: record
        name: needs-module
        revision: "1"
        title: Missing module
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        imports:
          pair: {path: modules/pair.yaml, revision: "1"}
        modules:
          box:
            type: pair
            inputs: {left: 1}
        cases:
          one: {title: One, target: box}
        plans: {daily: [one]}
    """)
    with pytest.raises(VerificationError) as missing_module:
        compile_target(project / "bin" / "needs-module.yaml", cwd=project)
    assert any(item.code == "schema.invalid" for item in missing_module.value.diagnostics)
    sample = project / "data" / "sample.json"
    sample.write_text('{"value": 1}\n', encoding="utf-8")
    resource = _card(project, "needs-data", """
        schema_version: 1
        kind: record
        name: needs-data
        revision: "1"
        title: Missing data
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        inputs:
          sample: {path: data/missing.json, media_type: application/json}
        modules:
          pick:
            type: json.select
            inputs:
              document: "${inputs.sample}"
              pointer: /value
        cases:
          one: {title: One, target: pick}
        plans: {daily: [one]}
    """)
    with pytest.raises(VerificationError) as missing_data:
        run_target(resource, cwd=project, root=tmp_path / "missing-data")
    assert missing_data.value.diagnostics[0].code == "path.invalid"
    assert "sample" in missing_data.value.diagnostics[0].message
    assert not (tmp_path / "missing-data").exists()
    moved = tmp_path / "other" / "demo"
    import shutil
    shutil.copytree(project, moved)
    playlist = (moved / "jarvis.forge.yaml").read_text(encoding="utf-8")
    (moved / "jarvis.forge.yaml").write_text("not: a playlist\n", encoding="utf-8")
    alone = compile_target(moved / "bin" / "arithmetic.yaml", cwd=moved)
    assert alone["source"]["name"] == "arithmetic"
    (moved / "jarvis.forge.yaml").write_text(playlist, encoding="utf-8")
    copied = tmp_path / "card-only" / "arithmetic.yaml"
    copied.parent.mkdir()
    copied.write_text((project / "bin" / "arithmetic.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    solo = _run(copied, tmp_path / "solo")
    assert solo["cases"][0]["observations"]["value"]["value"] == 3
    assert "accepted" not in solo


def test_cli_resolves_short_relative_absolute_and_spaced_paths(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    root = tmp_path / "my project"
    project = create_project(root / "demo")
    assert _cli(monkeypatch, root, home, ["--json", "validate", str(project / "bin" / "arithmetic.yaml")]) == 0
    absolute = json.loads(capsys.readouterr().out)
    assert absolute["record"] == "arithmetic"
    assert _cli(monkeypatch, root, home, ["--json", "validate", "demo/bin/arithmetic.yaml"]) == 0
    assert json.loads(capsys.readouterr().out)["record"] == "arithmetic"
    assert _cli(monkeypatch, project, home, ["--json", "validate", "arithmetic.yaml"]) == 0
    assert json.loads(capsys.readouterr().out)["plan"] == "daily"
    assert _cli(monkeypatch, project, home, ["--json", "validate", "jarvis.forge.yaml"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["playlist"] == "demo"
    assert listed["records"][0]["card"] == "bin/arithmetic.yaml"
    assert not (project / ".jforge").exists()


def test_cli_rejects_unknown_arguments_bad_plans_and_empty_selection(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    project = create_project(tmp_path / "demo")
    assert _cli(monkeypatch, project, home, ["validate", "--bogus"]) == 2
    capsys.readouterr()
    assert _cli(monkeypatch, project, home, ["--json", "run", "--plan", "missing"]) == 2
    error = json.loads(capsys.readouterr().out)
    assert error["ok"] is False
    assert not (project / ".jforge").exists()
    assert _cli(monkeypatch, project, home, ["--json", "run", "--case", "missing"]) == 2
    assert not (project / ".jforge").exists()
    from jarvis_forge.verification.commands import run_command
    empty = run_command(project / "bin" / "arithmetic.yaml", cwd=project, cases=[])
    assert empty["exit"] == 2
    assert empty["error"]["diagnostics"][0]["code"] == "select.empty"
    assert _cli(monkeypatch, tmp_path, home, ["project", "create", "demo"]) == 2


def test_validate_is_static_without_network_software_or_home(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    project = create_project(tmp_path / "demo")
    _card(project, "absent", """
        schema_version: 1
        kind: record
        name: absent
        revision: "1"
        title: Absent
        default: daily
        subject: {id: runtime, kind: command, name: not-a-real-binary-zz}
        modules:
          run:
            type: command.run
            uses: {program: subject}
            inputs:
              argv: ["--version"]
        cases:
          one: {title: One, target: run}
        plans: {daily: [one]}
    """)
    blocked = tmp_path / "blocked-home"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.delenv("JFORGE_HOME", raising=False)
    monkeypatch.setenv("HOME", str(blocked))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(blocked))

    def refuse(*_args, **_kwargs):
        raise AssertionError("validate contacted the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    assert _cli(monkeypatch, project, home, ["--json", "validate", "absent.yaml"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "valid"
    assert payload["discovery"]["declared"] == ["one"]
    assert payload["discovery"]["discovered"] == []
    assert payload["discovery"]["status"] == "unavailable"
    assert not (project / ".jforge").exists()


def test_missing_check_plan_does_not_run_another_plan(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    project = create_project(tmp_path / "demo")
    _card(project, "daily-only", """
        schema_version: 1
        kind: record
        name: daily-only
        revision: "1"
        title: Daily only
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          value:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
        cases:
          one: {title: One, target: value}
        plans: {daily: [one]}
    """)
    (project / "jarvis.forge.yaml").write_text(_text("""
        schema_version: 1
        kind: playlist
        name: demo
        revision: "1.0.0"
        title: Demo
        records:
          - card: bin/daily-only.yaml
            plan: daily
    """), encoding="utf-8")
    assert _cli(monkeypatch, project, home, ["--json", "check"]) == 2
    captured = capsys.readouterr()
    assert "check" not in captured.err
    body = json.loads(captured.out)
    assert body["ok"] is False
    assert not (project / ".jforge").exists()
    assert _cli(monkeypatch, project, home, ["--json", "check", "daily-only.yaml"]) == 2
    assert not (project / ".jforge").exists()


def test_card_and_playlist_report_the_same_addition(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    project = create_project(tmp_path / "demo")
    assert _cli(monkeypatch, project, home, ["--json", "run"]) == 0
    playlist = json.loads(capsys.readouterr().out)
    assert playlist["status"] == "passed"
    assert playlist["accepted"] is False
    assert playlist["records"][0]["status"] == "passed"
    assert _cli(monkeypatch, project, home, ["--json", "run", "arithmetic.yaml"]) == 0
    card = json.loads(capsys.readouterr().out)
    assert card["status"] == "passed"
    assert card["records"][0]["record"] == "arithmetic"
    child = project / ".jforge" / "runs" / playlist["directory"].split("/")[-1]
    # The playlist directory is relative to the project.
    playlist_dir = project / playlist["directory"]
    member = json.loads((playlist_dir / "result.json").read_text(encoding="utf-8"))["members"][0]
    child_result = json.loads((playlist_dir / member["result"]).read_text(encoding="utf-8"))
    card_result = json.loads((project / card["directory"] / "result.json").read_text(encoding="utf-8"))
    assert child_result["cases"][0]["observations"]["value"]["value"] == 3
    assert card_result["cases"][0]["observations"]["value"]["value"] == 3
    assert child_result["run_id"] != card_result["run_id"]
    del child


def test_dry_run_writes_no_run_and_changes_no_selection(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    project = create_project(tmp_path / "demo")
    before = sorted(path.relative_to(project).as_posix() for path in project.rglob("*"))
    assert _cli(monkeypatch, project, home, ["--json", "run", "--dry-run", "--no-install"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert payload["install"] is False
    assert payload["records"][0]["plan"] == "daily"
    assert payload["records"][0]["blocked"] is False
    assert "run" not in captured.err
    assert _cli(monkeypatch, project, home, ["--json", "check", "--dry-run"]) == 0
    check = json.loads(capsys.readouterr().out)
    assert check["records"][0]["plan"] == "check"
    after = sorted(path.relative_to(project).as_posix() for path in project.rglob("*"))
    assert after == before
    assert not (project / ".jforge").exists()


def test_json_progress_and_exit_codes(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    project = create_project(tmp_path / "demo")
    record = project / "bin" / "arithmetic.yaml"
    record.write_text(record.read_text(encoding="utf-8").replace("expected: 3", "expected: 4"), encoding="utf-8")
    assert _cli(monkeypatch, project, home, ["--json", "run", "arithmetic.yaml"]) == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert list(captured.out.strip().splitlines())[0].startswith("{")
    json.loads(captured.out)
    assert captured.err.strip() == "run"
    assert payload["ok"] is False
    assert payload["status"] == "failed"
    assert payload["accepted"] is False
    result = json.loads((project / payload["directory"] / "result.json").read_text(encoding="utf-8"))
    assert result["cases"][0]["assertions"][0]["actual"] == 3
    assert result["cases"][0]["assertions"][0]["expected"] == 4
    assert _cli(monkeypatch, project, home, ["--json", "status", "arithmetic.yaml", "--plan", "daily"]) == 1
    status = json.loads(capsys.readouterr().out)
    assert status["accepted"] is False
    assert status["status"] == "failed"


def test_legacy_commands_remain_addressable(capsys):
    assert main(["-h"]) == 0
    output = capsys.readouterr().out
    for earlier, later in (("│ apt ", "│ test "), ("│ test ", "│ suite "),
                           ("│ suite ", "│ playlist "), ("│ playlist ", "│ history "),
                           ("│ history ", "│ init ")):
        assert output.index(earlier) < output.index(later)
    for removed in ("│ paths ", "│ example ", "│ checker ", "│ toolchain ", "│ executor ",
                    "│ list ", "│ info "):
        assert removed not in output
    assert "│ project " in output
    assert "│ validate " in output
    assert main(["test", "-h"]) == 0
    assert "Usage:" in capsys.readouterr().out


def test_command_run_covers_exit_cancel_timeout_and_workdir(tmp_path):
    project = create_project(tmp_path / "demo")
    marker = project / "bin" / "arithmetic.yaml"
    original = marker.read_bytes()
    success = _card(project, "echo", f"""
        schema_version: 1
        kind: record
        name: echo
        revision: "1"
        title: Echo
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("run", ["-c", "import sys; print(sys.argv[1])", "a && b"])}
          verify:
            type: assert.equal
            inputs:
              actual: "${{run.stdout}}"
              expected: "a && b\\n"
        cases:
          one: {{title: One, target: verify}}
        plans: {{daily: [one], check: [one]}}
    """)
    passed = _run(success, tmp_path / "ok")
    assert passed["summary"]["status"] == "passed"
    assert _response(passed["directory"], "run")["outputs"]["stdout"] == "a && b\n"
    assert marker.read_bytes() == original
    expected = _card(project, "code", f"""
        schema_version: 1
        kind: record
        name: code
        revision: "1"
        title: Code
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("run", ["-c", "import sys; sys.exit(2)"], exit_codes=[2])}
          verify:
            type: assert.equal
            inputs: {{actual: "${{run.exit}}", expected: 2}}
        cases:
          one: {{title: One, target: verify}}
        plans: {{daily: [one]}}
    """)
    nonzero = _run(expected, tmp_path / "nonzero")
    assert nonzero["summary"]["status"] == "passed"
    unexpected = _card(project, "surprise", f"""
        schema_version: 1
        kind: record
        name: surprise
        revision: "1"
        title: Surprise
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("run", ["-c", "import sys; sys.exit(3)"])}
        cases:
          one: {{title: One, target: run}}
        plans: {{daily: [one]}}
    """)
    failed = run_target(unexpected, cwd=project, root=tmp_path / "bad-exit")
    assert failed["summary"]["status"] == "failed"
    diagnostic = _response(failed["directory"], "run")["diagnostics"][0]
    assert diagnostic["code"] == "command.exit"
    assert diagnostic["actual"] == 3
    missing = _card(project, "files", f"""
        schema_version: 1
        kind: record
        name: files
        revision: "1"
        title: Files
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("run", ["-c", "print('no file')"], artifacts=["out.txt"])}
        cases:
          one: {{title: One, target: run}}
        plans: {{daily: [one]}}
    """)
    absent = run_target(missing, cwd=project, root=tmp_path / "missing-file")
    assert _response(absent["directory"], "run")["diagnostics"][0]["code"] == "command.missing"
    escaped = _card(project, "escape", f"""
        schema_version: 1
        kind: record
        name: escape
        revision: "1"
        title: Escape
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("run", ["-c", "print('x')"], artifacts=["../out.txt"])}
        cases:
          one: {{title: One, target: run}}
        plans: {{daily: [one]}}
    """)
    outside = run_target(escaped, cwd=project, root=tmp_path / "escape")
    assert outside["summary"]["status"] == "failed"
    assert next(item["code"] for item in _events(outside["directory"]) if item["status"] != "running") == "module.port"
    assert not list(Path(outside["directory"]).rglob("request.json"))
    slow = _card(project, "slow", f"""
        schema_version: 1
        kind: record
        name: slow
        revision: "1"
        title: Slow
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("run", ["-c", "import time; time.sleep(30)"], timeout=0.3)}
        cases:
          one: {{title: One, target: run}}
        plans: {{daily: [one]}}
    """)
    timed = run_target(slow, cwd=project, root=tmp_path / "timeout")
    assert timed["summary"]["status"] == "interrupted"
    hang = _card(project, "hang", f"""
        schema_version: 1
        kind: record
        name: hang
        revision: "1"
        title: Hang
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("nap", ["-c", "import time; time.sleep(30)"])}
          after:
            type: assert.equal
            needs: [nap]
            inputs: {{actual: 1, expected: 1}}
        cases:
          one: {{title: One, target: after}}
        plans: {{daily: [one]}}
    """)
    cancel = threading.Event()

    def trip():
        import time
        time.sleep(0.3)
        cancel.set()

    threading.Thread(target=trip, daemon=True).start()
    stopped = run_target(hang, cwd=project, root=tmp_path / "cancel", cancel=cancel, timeout=30)
    statuses = {item["instance"]: item["status"] for item in _events(stopped["directory"]) if item["status"] != "running"}
    assert statuses["nap"] == "cancelled"
    assert statuses["after"] == "cancelled"
    assert marker.read_bytes() == original


def test_json_pointer_covers_escapes_indexes_and_types(tmp_path):
    project = create_project(tmp_path / "demo")
    document = project / "data" / "sample.json"
    document.write_text(json.dumps({
        "": {"a/b": 7, "~": 8},
        "items": [10, True],
        "flag": True,
    }), encoding="utf-8")

    def select(name: str, pointer: str, schema: str = ""):
        schema_line = f"\n                  schema: {schema}" if schema else ""
        return _card(project, name, f"""
            schema_version: 1
            kind: record
            name: {name}
            revision: "1"
            title: {name}
            default: daily
            subject: {{id: runtime, kind: command, name: python3}}
            inputs:
              sample: {{path: data/sample.json, media_type: application/json}}
            modules:
              pick:
                type: json.select
                inputs:
                  document: "${{inputs.sample}}"
                  pointer: "{pointer}"{schema_line}
              verify:
                type: assert.equal
                inputs:
                  actual: "${{pick.value}}"
                  expected: 7
            cases:
              one: {{title: One, target: verify}}
            plans: {{daily: [one]}}
        """)

    chosen = _run(select("slash", "//a~1b", "{type: integer}"), tmp_path / "slash")
    assert chosen["cases"][0]["verdict"] == "passed"
    empty = _card(project, "empty", """
        schema_version: 1
        kind: record
        name: empty
        revision: "1"
        title: Empty
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          pick:
            type: json.select
            inputs:
              value: {"": 4, "a/b": 7}
              pointer: "/"
        cases:
          one: {title: One, target: pick}
        plans: {daily: [one]}
        execution: {require: complete}
    """)
    reported = _run(empty, tmp_path / "empty")
    assert _response(reported["directory"], "pick")["outputs"]["value"] == 4
    typed = select("bool", "/items/1", "{type: integer}")
    rejected = run_target(typed, cwd=project, root=tmp_path / "bool")
    assert _response(rejected["directory"], "pick")["diagnostics"][0]["code"] == "json.type"
    missing = select("gone", "/missing")
    absent = run_target(missing, cwd=project, root=tmp_path / "gone")
    assert _response(absent["directory"], "pick")["diagnostics"][0]["code"] == "json.pointer"
    padded = select("padded", "/items/01")
    bad_index = run_target(padded, cwd=project, root=tmp_path / "padded")
    assert _response(bad_index["directory"], "pick")["diagnostics"][0]["code"] == "json.pointer"
    import jarvis_forge.verification.adapters.json_select as selector
    real = selector._load

    def changed(call):
        # Alter the file after binding but before the consumer reads it.
        document.write_bytes(document.read_bytes() + b"\n")
        return real(call)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(selector, "_load", changed)
    try:
        stale = run_target(select("stale", "//a~1b"), cwd=project, root=tmp_path / "stale")
    finally:
        monkeypatch.undo()
    assert _response(stale["directory"], "pick")["diagnostics"][0]["code"] == "json.digest"
    document.write_text("{", encoding="utf-8")
    broken = run_target(select("broken", "/items/0"), cwd=project, root=tmp_path / "broken")
    assert _response(broken["directory"], "pick")["diagnostics"][0]["code"] == "json.parse"


def test_package_inspect_rejects_the_wrong_distribution(tmp_path):
    def project_for(name: str, **facts):
        root = create_project(tmp_path / name)
        _distribution(root / "deps" / "demo", **facts)
        card = _card(root, "inspect", """
            schema_version: 1
            kind: record
            name: inspect
            revision: "1"
            title: Inspect
            default: daily
            subject: {id: runtime, kind: package, name: demo, package: deps/demo}
            modules:
              look:
                type: package.inspect
                uses: {package: subject}
                inputs:
                  version: "1.0.0"
                  entry: demo
                  modules: [demo]
              verify:
                type: assert.equal
                inputs:
                  actual: "${look.matched}"
                  expected: true
            cases:
              one: {title: One, target: verify}
            plans: {daily: [one], acceptance: [one]}
        """)
        return root, card

    root, card = project_for("good")
    passed = _run(card, tmp_path / "good-run")
    assert passed["summary"]["status"] == "passed"
    identity = _response(passed["directory"], "look")["outputs"]["identity"]
    assert identity["version"] == "1.0.0"
    assert identity["name"] == "demo"
    assert identity["editable"] is False
    assert _response(passed["directory"], "look")["outputs"]["matched"] is True
    (root / "deps" / "demo" / "demo.py").write_text("VALUE = 2\n\ndef main():\n    return VALUE\n", encoding="utf-8")
    changed = _run(card, tmp_path / "changed-run")
    assert changed["summary"]["status"] == "passed"
    compared = __import__(
        "jarvis_forge.verification.validity", fromlist=["compare_results"]
    ).compare_results(passed["directory"], changed["directory"])
    assert compared["comparable"] is False
    assert "identity.content" in _codes(compared)
    stale = assess(passed["directory"], project=root)
    assert stale["reuse"]["reasons"][0]["code"] == "identity.content"
    (root / "deps" / "demo" / "demo.py").write_text(
        "VALUE = 1\n\ndef main():\n    return VALUE\n", encoding="utf-8")
    metadata = root / "deps" / "demo" / "demo-1.0.0.dist-info" / "METADATA"
    metadata.write_text("Metadata-Version: 2.1\nName: demo\nVersion: 1.0.1\n", encoding="utf-8")
    version = assess(passed["directory"], project=root)
    assert [item["code"] for item in version["reuse"]["reasons"]] == ["identity.subject"]
    metadata.write_text("Metadata-Version: 2.1\nName: demo\nVersion: 1.0.0\n", encoding="utf-8")

    def failure(name: str, code: str, **facts):
        _root, failed_card = project_for(name, **facts)
        result = run_target(failed_card, cwd=_root, root=tmp_path / f"{name}-run")
        assert result["summary"]["status"] == "failed"
        diagnostic = _response(result["directory"], "look")["diagnostics"][0]
        assert diagnostic["code"] == code
        assert _response(result["directory"], "look")["outputs"]["matched"] is False

    failure("version", "package.version", version="9.9.9")
    failure("entry", "package.entry", entry="other")
    failure("modules", "package.modules", modules=("other",))
    failure("editable", "package.editable", editable=True)
    failure("origin", "package.origin", outside=True)
    missing_root = create_project(tmp_path / "missing-prefix")
    missing = _card(missing_root, "inspect", """
        schema_version: 1
        kind: record
        name: inspect
        revision: "1"
        title: Inspect
        default: daily
        subject: {id: runtime, kind: package, name: demo, package: deps/missing}
        modules:
          look:
            type: package.inspect
            uses: {package: subject}
            inputs: {version: "1.0.0"}
        cases:
          one: {title: One, target: look}
        plans: {daily: [one]}
    """)
    blocked = run_target(missing, cwd=missing_root, root=tmp_path / "missing-prefix-run")
    assert blocked["summary"]["status"] == "failed"
    assert blocked["cases"][0]["native"] == "blocked"
    assert blocked["cases"][0]["error"]["code"] == "software.missing"


def test_shared_predecessor_isolates_a_failed_branch(tmp_path):
    project = create_project(tmp_path / "demo")
    card = _card(project, "branches", f"""
        schema_version: 1
        kind: record
        name: branches
        revision: "1"
        title: Branches
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("once", ["-c", "print('once')"])}
          left:
            type: assert.equal
            inputs: {{actual: "${{once.exit}}", expected: 0}}
          right:
            type: command.run
            uses: {{program: subject}}
            inputs:
              argv: ["-c", "import sys; sys.exit(9)"]
          check:
            type: assert.equal
            inputs: {{actual: "${{right.exit}}", expected: 0}}
        cases:
          good: {{title: Good, target: left}}
          bad: {{title: Bad, target: check}}
        plans: {{daily: [good, bad]}}
    """)
    result = _run(card, tmp_path / "branches")
    assert [item["verdict"] for item in result["cases"]] == ["passed", "failed"]
    running = [item for item in _events(result["directory"]) if item["instance"] == "once" and item["status"] == "running"]
    assert len(running) == 1
    assert result["summary"]["cases"] == 2
    grid = _card(project, "grid", f"""
        schema_version: 1
        kind: record
        name: grid
        revision: "1"
        title: Grid
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("run", ["-c", "import sys; sys.exit(0)"])}
          verify:
            type: assert.equal
            inputs: {{actual: "${{run.exit}}", expected: "${{matrix.expected}}"}}
        cases:
          echoed:
            title: Echoed
            target: verify
            matrix: {{expected: [0, 1]}}
        plans: {{daily: [echoed]}}
    """)
    matrix = _run(grid, tmp_path / "grid")
    assert [item["verdict"] for item in matrix["cases"]] == ["passed", "failed"]
    assert matrix["summary"]["cases"] == 2
    running = [item["instance"] for item in _events(matrix["directory"]) if item["status"] == "running"]
    assert running.count("run") == 1
    assert sum(name.startswith("verify") for name in running) == 2


def test_scheduler_has_no_capability_special_cases():
    from importlib.resources import files

    root = files("jarvis_forge.verification")
    for relative in ("schedule.py", "run.py"):
        text = (root / relative).read_text(encoding="utf-8")
        for name in ("command.run", "json.select", "package.inspect", "arithmetic"):
            assert name not in text


def test_one_identity_change_names_one_stale_reason(tmp_path, monkeypatch):
    project = create_project(tmp_path / "demo")
    sample = project / "data" / "sample.json"
    sample.write_text('{"n": 1}\n', encoding="utf-8")
    card = _card(project, "sample", """
        schema_version: 1
        kind: record
        name: sample
        revision: "1"
        title: Sample
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        inputs:
          sample: {path: data/sample.json, media_type: application/json}
        modules:
          pick:
            type: json.select
            inputs: {document: "${inputs.sample}", pointer: /n}
          verify:
            type: assert.equal
            inputs: {actual: "${pick.value}", expected: 1}
        cases:
          one: {title: One, target: verify}
        plans: {daily: [one]}
    """)
    result = _run(card, tmp_path / "sample-run")
    assert assess(result["directory"], project=project)["reuse"]["ok"] is True
    sample.write_text('{"n": 2}\n', encoding="utf-8")
    assert [item["code"] for item in assess(result["directory"], project=project)["reuse"]["reasons"]] == ["identity.input"]
    sample.write_text('{"n": 1}\n', encoding="utf-8")
    original = card.read_text(encoding="utf-8")
    card.write_text(original.replace("expected: 1", "expected: 5"), encoding="utf-8")
    assert [item["code"] for item in assess(result["directory"], project=project)["reuse"]["reasons"]] == ["identity.record"]
    card.write_text(original, encoding="utf-8")
    arithmetic = _run(project / "bin" / "arithmetic.yaml", tmp_path / "arithmetic-run")
    import jarvis_forge.verification.adapters.python_call as python_call
    real_digest = python_call.file_digest

    def worker_digest(path):
        if Path(path).name == "worker_main.py":
            return "ab" * 32
        return real_digest(path)

    monkeypatch.setattr(python_call, "file_digest", worker_digest)
    implementation = assess(arithmetic["directory"], project=project)
    assert [item["code"] for item in implementation["reuse"]["reasons"]] == ["identity.implementation"]
    monkeypatch.setattr(python_call, "file_digest", real_digest)
    import jarvis_forge.verification.binding as binding
    real_binding = binding.file_digest
    executable = Path(os.sys.executable).resolve()

    def interpreter_digest(path):
        if Path(path).resolve() == executable:
            return "cd" * 32
        return real_binding(path)

    monkeypatch.setattr(binding, "file_digest", interpreter_digest)
    environment = assess(arithmetic["directory"], project=project)
    assert [item["code"] for item in environment["reuse"]["reasons"]] == ["identity.environment"]


def test_playlist_reorder_keeps_card_evidence(tmp_path):
    project = create_project(tmp_path / "demo")
    extra = _card(project, "other", """
        schema_version: 1
        kind: record
        name: other
        revision: "1"
        title: Other
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          value:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
          verify:
            type: assert.equal
            inputs: {actual: "${value.result}", expected: 3}
        cases:
          one: {title: One, target: verify}
        plans: {daily: [one], check: [one]}
    """)
    card = _run(project / "bin" / "arithmetic.yaml", tmp_path / "card")
    listed = run_target(project, cwd=project, root=tmp_path / "playlist")
    (project / "jarvis.forge.yaml").write_text(_text("""
        schema_version: 1
        kind: playlist
        name: demo
        revision: "1.0.0"
        title: Reordered
        records:
          - card: bin/other.yaml
            plan: daily
          - card: bin/arithmetic.yaml
            plan: daily
    """), encoding="utf-8")
    card_view = assess(card["directory"], project=project)
    assert card_view["reuse"]["ok"] is True
    playlist_view = assess(listed["directory"], project=project)
    assert playlist_view["reuse"]["reasons"][0]["code"] == "identity.playlist"
    assert extra.name == "other.yaml"


def test_ordinary_partial_and_failed_runs_are_not_acceptance(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    project = create_project(tmp_path / "demo")
    record = (project / "bin" / "arithmetic.yaml").read_text(encoding="utf-8")
    record = record.replace(
        "plans:\n  check: [addition]\n  daily: [addition]\n",
        "plans:\n  check: [addition]\n  daily: [addition]\n  acceptance: [addition]\n",
    )
    record = record.replace(
        "cases:\n  addition:\n",
        "cases:\n  extra:\n    title: Extra\n    target: verify\n  addition:\n",
    )
    record = record.replace("acceptance: [addition]", "acceptance: [addition, extra]")
    (project / "bin" / "arithmetic.yaml").write_text(record, encoding="utf-8")
    assert _cli(monkeypatch, project, home, ["--json", "run", "--plan", "daily", "arithmetic.yaml"]) == 0
    daily = json.loads(capsys.readouterr().out)
    assert daily["accepted"] is False
    assert _cli(monkeypatch, project, home, ["--json", "status", "arithmetic.yaml"]) == 1
    ordinary = json.loads(capsys.readouterr().out)
    assert ordinary["accepted"] is False
    assert ordinary["reasons"][0]["code"] == "acceptance.undefined"
    assert _cli(monkeypatch, project, home, ["--json", "status", "arithmetic.yaml", "--plan", "daily"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["accepted"] is False
    assert shown["status"] == "passed"
    assert _cli(monkeypatch, project, home, ["--json", "run", "--plan", "acceptance", "--case", "addition", "arithmetic.yaml"]) == 0
    partial = json.loads(capsys.readouterr().out)
    partial_result = json.loads((project / partial["directory"] / "result.json").read_text(encoding="utf-8"))
    assert partial_result["context"]["diagnostic"] is True
    assert _cli(monkeypatch, project, home, ["--json", "status", "arithmetic.yaml"]) == 1
    diagnostic = json.loads(capsys.readouterr().out)
    assert diagnostic["accepted"] is False
    assert diagnostic["reasons"][0]["code"] == "acceptance.ordinary"
    assert _cli(monkeypatch, project, home, ["--json", "run", "--plan", "acceptance", "arithmetic.yaml"]) == 0
    capsys.readouterr()
    assert _cli(monkeypatch, project, home, ["--json", "status", "arithmetic.yaml"]) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["accepted"] is True
    assert accepted["status"] == "passed"


def test_damaged_evidence_cannot_be_read_as_success(tmp_path):
    project = create_project(tmp_path / "demo")
    result = _run(project / "bin" / "arithmetic.yaml", tmp_path / "runs")
    directory = Path(result["directory"])
    completion = directory / "completion.json"
    completion.unlink()
    with pytest.raises(VerificationError) as incomplete:
        read_result(directory)
    assert incomplete.value.diagnostics[0].code == "evidence.incomplete"
    # Restore by reusing the original bytes from a second sealed run's shape:
    # rewrite completion from the result we already trust, then damage one file.
    from jarvis_forge.verification.evidence import commit_result
    commit_result(directory, {key: value for key, value in result.items() if key != "directory"}, result["plan_digest"])
    assert read_result(directory)["digest"] == result["digest"]
    events = directory / "events.jsonl"
    saved_events = events.read_text(encoding="utf-8")
    events.write_text(saved_events.replace("{", "x", 1), encoding="utf-8")
    with pytest.raises(VerificationError) as corrupt:
        read_result(directory)
    assert corrupt.value.diagnostics[0].code == "evidence.invalid"
    events.write_text(saved_events, encoding="utf-8")
    response = next(directory.rglob("response.json"))
    saved_response = response.read_text(encoding="utf-8")
    response.write_text(saved_response.replace('"succeeded"', '"failed"'), encoding="utf-8")
    with pytest.raises(VerificationError) as forged:
        read_result(directory)
    assert forged.value.diagnostics[0].code == "evidence.invalid"
    response.write_text(saved_response, encoding="utf-8")
    other = _run(project / "bin" / "arithmetic.yaml", tmp_path / "other")
    foreign = next(Path(other["directory"]).rglob("response.json"))
    response.write_text(foreign.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(VerificationError) as crossed:
        read_result(directory)
    assert crossed.value.diagnostics[0].code == "evidence.invalid"
    listed = run_target(project, cwd=project, root=tmp_path / "playlist")
    parent = Path(listed["directory"])
    document = json.loads((parent / "result.json").read_text(encoding="utf-8"))
    document["members"][0]["run_id"] = "not-the-child"
    from jarvis_forge.verification.identity import seal
    (parent / "result.json").write_text(
        json.dumps(seal({key: value for key, value in document.items() if key != "digest"}), indent=2) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(VerificationError) as parent_error:
        read_result(parent)
    assert parent_error.value.diagnostics[0].code == "evidence.invalid"


def _counter_card(project: Path, first: Path, second: Path) -> Path:
    script = project.parent / "inc.py"
    script.write_text(
        "import pathlib, sys\n"
        "p = pathlib.Path(sys.argv[1])\n"
        "p.write_text(str(int(p.read_text() if p.exists() else '0') + 1))\n",
        encoding="utf-8",
    )
    return _card(project, "counters", f"""
        schema_version: 1
        kind: record
        name: counters
        revision: "1"
        title: Counters
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
{_command("first", [str(script), str(first)])}
{_command("second", [str(script), str(second)], needs=["first"])}
          verify:
            type: assert.equal
            inputs: {{actual: "${{second.exit}}", expected: 0}}
        cases:
          one: {{title: One, target: verify}}
        plans: {{daily: [one]}}
    """)


def _terminals(directory: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in _events(str(directory)):
        if event["status"] == "running":
            continue
        counts[event["instance"]] = counts.get(event["instance"], 0) + 1
    return counts


def test_resume_after_each_injected_fault_counts_once(tmp_path, monkeypatch):
    project = create_project(tmp_path / "demo")
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    card = _counter_card(project, first, second)

    def crash(module, name, message):
        original = getattr(module, name)

        def boom(*args, **kwargs):
            raise RuntimeError(message)

        monkeypatch.setattr(module, name, boom)
        try:
            with pytest.raises(RuntimeError, match=message):
                run_target(card, cwd=project, root=tmp_path / message)
        finally:
            monkeypatch.setattr(module, name, original)
        return next((tmp_path / message).glob("*-run"))

    import jarvis_forge.verification.run as run_mod
    before = crash(run_mod, "dispatch", "before-dispatch")
    assert first.exists() is False
    resumed = resume_run(before, project=project)
    assert resumed["resumed"] is True
    assert resumed["run_id"] == json.loads((before / "metadata.json").read_text())["run_id"]
    assert first.read_text() == "1"
    assert second.read_text() == "1"
    assert resumed["summary"]["cases"] == 1
    assert _terminals(before) == {"first": 1, "second": 1, "verify": 1}

    first.write_text("0")
    second.write_text("0")
    import jarvis_forge.verification.schedule as schedule
    during_dir = tmp_path / "during"
    adapter = schedule.adapter_for("command.run")
    original_execute = adapter.execute

    def once(call):
        if call["instance"] == "second":
            raise RuntimeError("during")
        return original_execute(call)

    monkeypatch.setattr(adapter, "execute", once)
    try:
        with pytest.raises(RuntimeError, match="during"):
            run_target(card, cwd=project, root=during_dir)
    finally:
        monkeypatch.setattr(adapter, "execute", original_execute)
    during = next(during_dir.glob("*-run"))
    assert first.read_text() == "1"
    resumed = resume_run(during, project=project)
    assert first.read_text() == "1"
    assert second.read_text() == "1"
    assert resumed["summary"]["cases"] == 1
    assert _terminals(during)["first"] == 1
    assert _terminals(during)["second"] == 1

    first.write_text("0")
    second.write_text("0")
    after_dir = tmp_path / "after-response"
    original_accept = schedule._accept

    def stop_accept(*args, **kwargs):
        raise RuntimeError("after-response")

    monkeypatch.setattr(schedule, "_accept", stop_accept)
    try:
        with pytest.raises(RuntimeError, match="after-response"):
            run_target(card, cwd=project, root=after_dir)
    finally:
        monkeypatch.setattr(schedule, "_accept", original_accept)
    after = next(after_dir.glob("*-run"))
    assert first.read_text() == "1"
    resumed = resume_run(after, project=project)
    assert first.read_text() == "1"
    assert second.read_text() == "1"
    assert _terminals(after)["first"] == 1

    first.write_text("0")
    second.write_text("0")
    commit_dir = tmp_path / "before-commit"
    original_commit = run_mod.commit_result

    def stop_commit(*args, **kwargs):
        raise RuntimeError("before-commit")

    monkeypatch.setattr(run_mod, "commit_result", stop_commit)
    try:
        with pytest.raises(RuntimeError, match="before-commit"):
            run_target(card, cwd=project, root=commit_dir)
    finally:
        monkeypatch.setattr(run_mod, "commit_result", original_commit)
    pending = next(commit_dir.glob("*-run"))
    assert not (pending / "completion.json").exists()
    resumed = resume_run(pending, project=project)
    assert first.read_text() == "1"
    assert second.read_text() == "1"
    assert (pending / "completion.json").is_file()
    assert read_result(pending)["summary"]["cases"] == 1

    response = next(path for path in pending.rglob("response.json") if "0001-module" in path.as_posix())
    saved = response.read_text(encoding="utf-8")
    response.write_text("{", encoding="utf-8")
    (pending / "completion.json").unlink()
    (pending / "result.json").unlink()
    # A damaged receipt does not prove that the command never ran.
    with pytest.raises(VerificationError) as damaged:
        resume_run(pending, project=project)
    assert damaged.value.diagnostics[0].code == "evidence.invalid"
    assert first.read_text() == second.read_text() == "1"
    assert response.read_text() == "{"
    assert _terminals(pending)["first"] == 1
    response.write_text(saved)
    resumed = resume_run(pending, project=project)
    assert read_result(pending)["digest"] == resumed["digest"]
    assert first.read_text() == second.read_text() == "1"


def test_resume_refuses_a_changed_record_or_binding(tmp_path, monkeypatch):
    project = create_project(tmp_path / "demo")
    result = _run(project / "bin" / "arithmetic.yaml", tmp_path / "runs")
    directory = Path(result["directory"])
    sealed = (directory / "result.json").read_bytes()
    record = project / "bin" / "arithmetic.yaml"
    record.write_text(record.read_text(encoding="utf-8").replace("expected: 3", "expected: 4"), encoding="utf-8")
    with pytest.raises(VerificationError) as changed:
        resume_run(directory, project=project)
    assert changed.value.diagnostics[0].code == "identity.record"
    assert (directory / "result.json").read_bytes() == sealed
    record.write_text(record.read_text(encoding="utf-8").replace("expected: 4", "expected: 3"), encoding="utf-8")
    import jarvis_forge.verification.binding as binding
    real = binding.file_digest
    executable = Path(os.sys.executable).resolve()

    def interpreter_digest(path):
        if Path(path).resolve() == executable:
            return "ef" * 32
        return real(path)

    monkeypatch.setattr(binding, "file_digest", interpreter_digest)
    with pytest.raises(VerificationError) as rebound:
        resume_run(directory, project=project)
    assert rebound.value.diagnostics[0].code == "identity.environment"
    assert (directory / "result.json").read_bytes() == sealed
    same = resume_run.__wrapped__ if hasattr(resume_run, "__wrapped__") else None
    del same


def test_terminal_failure_cancel_and_timeout_stay_put(tmp_path):
    project = create_project(tmp_path / "demo")
    failed_card = _card(project, "bad", """
        schema_version: 1
        kind: record
        name: bad
        revision: "1"
        title: Bad
        default: daily
        subject: {id: runtime, kind: command, name: python3}
        modules:
          value:
            type: python.call
            uses: {python: subject}
            inputs: {function: operator.add, args: [1, 2]}
          verify:
            type: assert.equal
            inputs: {actual: "${value.result}", expected: 4}
        cases:
          one: {title: One, target: verify}
        plans: {daily: [one]}
    """)
    failed = _run(failed_card, tmp_path / "failed")
    again = resume_run(failed["directory"], project=project)
    assert again["resumed"] is False
    assert again["summary"]["status"] == "failed"
    assert again["run_id"] == failed["run_id"]
    assert len(_events(failed["directory"])) == len(_events(again["directory"]))
    slow = _card(project, "slow", """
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
            timeout_seconds: 0.3
            inputs: {function: time.sleep, args: [30]}
        cases:
          one: {title: One, target: nap}
        plans: {daily: [one]}
        execution: {require: complete}
    """)
    timed = run_target(slow, cwd=project, root=tmp_path / "timed")
    kept = resume_run(timed["directory"], project=project)
    assert kept["resumed"] is False
    assert kept["summary"]["status"] == "interrupted"
    cancel = threading.Event()

    def trip():
        import time
        time.sleep(0.25)
        cancel.set()

    hang = _card(project, "hang", """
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
        cases:
          one: {title: One, target: nap}
        plans: {daily: [one]}
        execution: {require: complete}
    """)
    threading.Thread(target=trip, daemon=True).start()
    stopped = run_target(hang, cwd=project, root=tmp_path / "stopped", cancel=cancel, timeout=30)
    kept_cancel = _sealed(stopped["directory"])
    # Continuing a cancelled run executes it in a new directory. Stop that one as well.
    again = resume_run(stopped["directory"], project=project, cancel=cancel)
    assert again["resumed"] is True and again["resumed_from"] == stopped["run_id"]
    assert again["run_id"] != stopped["run_id"] and again["summary"]["status"] == "cancelled"
    assert _sealed(stopped["directory"]) == kept_cancel


def _sealed(directory):
    return {str(path): path.read_bytes() for path in Path(directory).rglob("*") if path.is_file()}


SAMPLE = """
import json, pathlib, sys, time
log, gate = pathlib.Path(sys.argv[2]), pathlib.Path(sys.argv[3])
with log.open("a") as stream:
    stream.write(sys.argv[1] + " ")
if sys.argv[1] == "sample":
    if log.read_text().split().count("sample") == 1:
        sys.exit(1)
    pathlib.Path("events.json").write_text(json.dumps({"value": 7}))
elif sys.argv[1] == "analyse":
    while not gate.exists():
        time.sleep(0.05)
"""


def _long_card(project, *, sample="", expected=7, extra=""):
    """The sample needs a retry, so its files belong to the second attempt."""
    script = project.parent / "sample.py"
    script.write_text(SAMPLE, encoding="utf-8")
    log, gate = project.parent / "log", project.parent / "gate"
    log.touch()
    argv = lambda step: json.dumps([str(script), step, str(log), str(gate)])
    card = _card(project, "long", f"""
        schema_version: 1
        kind: record
        name: long
        revision: "1"
        title: Long
        default: daily
        subject: {{id: runtime, kind: command, name: python3}}
        modules:
          sample:
            type: command.json
            retries: 1
            uses: {{program: subject}}
            {sample or "timeout_seconds: 60"}
            inputs: {{argv: {argv("sample")}, output: events.json}}
          pick:
            type: json.select
            inputs: {{document: "${{sample.document}}", pointer: /value}}
          accept:
            type: assert.equal
            inputs: {{actual: "${{pick.value}}", expected: {expected}}}
          analyse:
            type: command.run
            uses: {{program: subject}}
            needs: [pick]
            inputs: {{argv: {argv("analyse")}}}
          verify:
            type: assert.equal
            inputs: {{actual: "${{analyse.exit}}", expected: 0}}
        cases:
          one: {{title: One, target: verify}}
          two: {{title: Two, target: accept}}
        plans: {{daily: [one, two]}}
    """)
    return card, log, gate


def _cancelled(action, log, *, step="analyse"):
    """Cancel once `step` has started another time."""
    import time
    before = log.read_text().split().count(step)
    cancel = threading.Event()

    def trip():
        while log.read_text().split().count(step) == before:
            time.sleep(0.02)
        cancel.set()

    threading.Thread(target=trip, daemon=True).start()
    result = action(cancel)
    assert result["summary"]["status"] == "cancelled"
    assert read_result(result["directory"])["digest"] == result["digest"]
    return result


def test_cancelled_run_continues_without_repeating_finished_steps(tmp_path):
    project = create_project(tmp_path / "demo")
    card, log, gate = _long_card(project)
    first = _cancelled(lambda cancel: run_target(card, cwd=project, root=tmp_path / "runs", cancel=cancel), log)
    assert log.read_text().split() == ["sample", "sample", "analyse"]
    before = _sealed(first["directory"])
    # A second cancellation keeps the origin of the step that really ran.
    second = _cancelled(lambda cancel: resume_run(first["directory"], project=project, cancel=cancel), log)
    assert second["resumed_from"] == first["run_id"]
    gate.touch()
    last = resume_run(second["directory"], project=project)
    assert last["summary"]["status"] == "passed", last["cases"]
    assert log.read_text().split() == ["sample", "sample", "analyse", "analyse", "analyse"]
    assert len({first["run_id"], second["run_id"], last["run_id"]}) == 3
    assert read_result(last["directory"])["digest"] == last["digest"]
    assert _sealed(first["directory"]) == before
    origin = f"jforge-resume:{first['run_id']}:{first['digest']}:sample:2"
    assert last["cases"][0]["origin"]["reused"]["sample"] == origin
    copied = _response(last["directory"], "sample")
    document = Path(last["directory"], copied["outputs"]["document"]["path"])
    assert "0001-attempt" in document.parts and json.loads(document.read_text()) == {"value": 7}
    # The finished run is sealed with a verdict. Nothing is left to continue.
    assert resume_run(last["directory"], project=project)["resumed"] is False


def test_cancelled_run_is_not_continued_after_a_change(tmp_path):
    project = create_project(tmp_path / "demo")
    card, log, gate = _long_card(project)
    first = _cancelled(lambda cancel: run_target(card, cwd=project, root=tmp_path / "runs", cancel=cancel), log)
    gate.touch()
    card.write_text(card.read_text().replace("expected: 7", "expected: 8"))
    with pytest.raises(VerificationError) as changed:
        resume_run(first["directory"], project=project)
    assert changed.value.diagnostics[0].code == "identity.record"
    ready = threading.Event()
    ready.set()
    early = run_target(card, cwd=project, root=tmp_path / "early", cancel=ready)
    with pytest.raises(VerificationError) as empty:
        resume_run(early["directory"], project=project)
    assert empty.value.diagnostics[0].code == "resume.unprepared"
    assert len(list((tmp_path / "runs").glob("*-run"))) == 1


def test_failed_takeover_does_not_repeat_finished_work(tmp_path, monkeypatch):
    """A full disk stops the copy. The hours spent on the sample are not spent again."""
    import jarvis_forge.verification.reuse as reuse
    project = create_project(tmp_path / "demo")
    card, log, gate = _long_card(project)
    first = _cancelled(lambda cancel: run_target(card, cwd=project, root=tmp_path / "runs", cancel=cancel), log)
    gate.touch()

    def full(*_):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(reuse.shutil, "copyfile", full)
        failed = resume_run(first["directory"], project=project)
    assert failed["summary"]["status"] == "failed"
    assert any(event.get("diagnostics", [{}])[0].get("code") == "resume.copy" for event in _events(failed["directory"])
               if event.get("diagnostics"))
    # The original run is still complete, so the same command works once there is space.
    passed = resume_run(first["directory"], project=project)
    assert passed["summary"]["status"] == "passed", passed["cases"]
    assert log.read_text().split() == ["sample", "sample", "analyse", "analyse"]


@pytest.mark.parametrize("expected, repeated", [(7, 0), (8, 1)])
def test_new_run_reuses_a_producer_of_a_cancelled_run(tmp_path, expected, repeated):
    """The user stopped the run, so its finished producer stands unless a check already failed."""
    project = create_project(tmp_path / "demo")
    card, log, gate = _long_card(project, sample="reuse: true", expected=expected)
    log.write_text("sample ")  # The first attempt succeeds. Only that one can be reused.
    runs = project / ".jforge/runs"
    _cancelled(lambda cancel: run_target(card, cwd=project, root=runs, cancel=cancel), log)
    gate.touch()
    count = log.read_text().split().count("sample")
    result = run_target(card, cwd=project, root=runs)
    assert result["summary"]["status"] == ("passed" if expected == 7 else "failed")
    assert log.read_text().split().count("sample") == count + repeated


def test_interrupted_command_names_the_way_to_continue(tmp_path):
    """Press Ctrl-C, then run the command from the hint. The sealed playlist does not change."""
    import signal
    import subprocess
    import sys
    import time
    project = create_project(tmp_path / "demo")
    card, log, gate = _long_card(project)
    playlist = project / "jarvis.forge.yaml"
    playlist.write_text(playlist.read_text() + "  - card: bin/long.yaml\n    plan: daily\n")
    base = [sys.executable, "-m", "jarvis_forge", "--home", str(tmp_path / "home"), "--json", "run"]

    def stop(target):
        started = log.read_text().split().count("analyse")
        process = subprocess.Popen([*base, target], cwd=project, stdout=subprocess.PIPE, text=True)
        while log.read_text().split().count("analyse") == started and process.poll() is None:
            time.sleep(0.05)
        process.send_signal(signal.SIGINT)
        answer = json.loads(process.communicate(timeout=60)[0])
        assert process.returncode == 130 and answer["status"] == "cancelled", answer
        return answer

    answer = stop("bin/long.yaml")
    hint = answer["error"]["hint"]
    assert hint == f"Continue with jforge run --resume {answer['run_id']}."
    listed = stop("jarvis.forge.yaml")
    parent = project / listed["directory"]
    sealed = _sealed(parent)
    member = next(row for row in read_result(parent)["members"] if row["name"] == "long")
    gate.touch()
    for run in (answer["run_id"], member["run_id"]):
        done = subprocess.run([*base, "--resume", run], cwd=project, capture_output=True, text=True, timeout=60)
        value = json.loads(done.stdout)
        assert done.returncode == 0 and value["status"] == "passed" and value["resumed_from"] == run, value
        assert (project / ".jforge/runs" / value["directory"]).is_dir()
    assert _sealed(parent) == sealed and read_result(parent)["summary"]["status"] == "cancelled"


def test_demo_project_failure_compare_and_resume(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    work = tmp_path / "work"
    work.mkdir()
    assert _cli(monkeypatch, work, home, ["project", "create", "demo"]) == 0
    capsys.readouterr()
    project = work / "demo"
    assert _cli(monkeypatch, project, home, ["--json", "project", "list"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["playlist"] == "demo"
    assert listed["records"][0]["name"] == "arithmetic"
    for command in (["validate"], ["check"], ["run"], ["validate", "arithmetic.yaml"],
                    ["check", "arithmetic.yaml"], ["run", "arithmetic.yaml"]):
        assert _cli(monkeypatch, project, home, ["--json", *command]) == 0
        capsys.readouterr()
    assert _cli(monkeypatch, project, home, ["--json", "history"]) == 0
    history = json.loads(capsys.readouterr().out)
    run_id = history["runs"][-1]["run_id"]
    assert _cli(monkeypatch, project, home, ["--json", "show", run_id]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["record"] == "arithmetic"
    assert shown["accepted"] is False
    assert _cli(monkeypatch, project, home, ["--json", "logs", run_id, "--step", "sum"]) == 0
    logged = json.loads(capsys.readouterr().out)
    assert logged["step"] == "sum"
    assert logged["stream"] == "stdout"
    assert "text" in logged
    record = project / "bin" / "arithmetic.yaml"
    record.write_text(record.read_text(encoding="utf-8").replace("expected: 3", "expected: 4"), encoding="utf-8")
    assert _cli(monkeypatch, project, home, ["--json", "status", "arithmetic.yaml", "--plan", "daily"]) == 1
    stale = json.loads(capsys.readouterr().out)
    assert stale["reasons"][0]["code"] == "identity.record"
    assert _cli(monkeypatch, project, home, ["--json", "run", "arithmetic.yaml"]) == 1
    failed = json.loads(capsys.readouterr().out)
    observed = json.loads((project / failed["directory"] / "result.json").read_text(encoding="utf-8"))
    assert observed["cases"][0]["assertions"][0]["actual"] == 3
    assert observed["cases"][0]["verdict"] == "failed"
    assert _cli(monkeypatch, project, home, ["--json", "compare", run_id, failed["run_id"]]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["comparable"] is False
    assert report["cases"][0]["old"] == "passed"
    assert report["cases"][0]["new"] == "failed"
    assert _cli(monkeypatch, project, home, ["--json", "compare", run_id, failed["run_id"], "--check"]) == 1
    capsys.readouterr()
    assert _cli(monkeypatch, project, home, ["--json", "run", "--resume", run_id]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["ok"] is False
    assert refused["error"]["diagnostics"][0]["code"] == "identity.record"
    import jarvis_forge.verification.run as run_mod
    original = run_mod.dispatch

    def boom(*args, **kwargs):
        raise RuntimeError("stop")

    monkeypatch.setattr(run_mod, "dispatch", boom)
    record.write_text(record.read_text(encoding="utf-8").replace("expected: 4", "expected: 3"), encoding="utf-8")
    try:
        with pytest.raises(RuntimeError):
            run_target(project / "bin" / "arithmetic.yaml", cwd=project, root=project / ".jforge" / "runs")
    finally:
        monkeypatch.setattr(run_mod, "dispatch", original)
    interrupted = max((project / ".jforge" / "runs").glob("*-run"), key=lambda path: path.name)
    assert not (interrupted / "completion.json").exists()
    assert _cli(monkeypatch, project, home, ["--json", "run", "--resume", interrupted.name]) == 0
    recovered = json.loads(capsys.readouterr().out)
    assert recovered["resumed"] is True
    assert recovered["status"] == "passed"
    assert recovered["run_id"] == json.loads((interrupted / "metadata.json").read_text())["run_id"]
    fresh = run_target(project / "bin" / "arithmetic.yaml", cwd=project, root=project / ".jforge" / "runs")
    assert fresh["run_id"] != recovered["run_id"]
    assert fresh["context"].get("diagnostic") is not True
