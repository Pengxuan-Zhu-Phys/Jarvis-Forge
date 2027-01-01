"""Local playlist, report, export and subprocess contract tests."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import pytest
import yaml

from jarvis_forge import playlist_jobs as jobs, playlist_library as library
from jarvis_forge.cli import main
from jarvis_forge.dashboard import config, records
from jarvis_forge.dashboard.server import Dashboard
from jarvis_forge.storage import ForgeHome, ForgeError, digest, read_json
from jarvis_forge.verification import playlists, plot_report
from jarvis_forge.verification.sessions import find_run
from verification_examples import ARITHMETIC_RECORD, write_arithmetic


@pytest.fixture
def local(tmp_path, monkeypatch):
    root = write_arithmetic(tmp_path / "a project", playlist=True)
    (root / "bin/second.yaml").write_text(ARITHMETIC_RECORD.replace("name: arithmetic", "name: second"))
    (root / "jarvis.project.yaml").write_text("invalid: [")
    monkeypatch.chdir(root)
    home = ForgeHome(tmp_path / "controller")
    home.initialize()
    return home, root, library.selected(home)


def cli(home, capsys, *args, code=0):
    actual = main(["--home", str(home.root), *map(str, args), "--json"])
    out = capsys.readouterr()
    assert actual == code, (out.out, out.err)
    return json.loads(out.out)


def hold(monkeypatch):
    monkeypatch.setattr(jobs, "_launch", lambda *args: None)


def play(local, monkeypatch, **kw):
    home, root, selected = local
    hold(monkeypatch)
    initial = jobs.submit(home, selected, **kw)
    jobs._drain(library._state(home, selected), home)
    return jobs.get(home, selected, initial["id"])


def test_standalone_album(local, capsys, monkeypatch):
    """List from a child directory, edit only the root and refuse a stale writer."""
    home, root, _ = local
    manifest = root / "jarvis.forge.yaml"
    manifest.write_text(manifest.read_text().replace('revision: "1"', 'revision: "2.0.0"'))
    monkeypatch.chdir(root / "bin")
    item, = cli(home, capsys, "playlist", "list")["playlists"]
    assert item["kind"] == "forge" and item["records"][0]["record_id"] == "arithmetic"
    original = digest(root / "bin/second.yaml")
    updated = cli(home, capsys, "playlist", "add", "second", "--plan", "check", "--digest", item["digest"])
    assert updated["playlist"]["revision"] == "2.0.0"
    assert updated["playlist"]["records"][1]["plan"] == "check"
    with pytest.raises(ForgeError, match="changed"):
        playlists.edit(root, "remove", "bin/arithmetic.yaml", expected=item["digest"])
    assert not cli(home, capsys, "playlist", "remove", "second", code=2)["ok"]
    cli(home, capsys, "playlist", "remove", "second", "--yes")
    assert digest(root / "bin/second.yaml") == original
    assert len(cli(home, capsys, "playlist", "show")["playlist"]["records"]) == 1
    assert not (home.root / "playlists/selection.json").exists()


def test_bad_playlist_member(local, monkeypatch):
    """Reject invalid record paths and the whole malformed selection before starting."""
    home, root, selected = local
    hold(monkeypatch)
    for card in ("../unsafe.yaml", "bin/missing.yaml", "bin/arithmetic.yaml"):
        with pytest.raises(ForgeError):
            playlists.edit(root, "add", card)
    playlists.edit(root, "add", "bin/second.yaml")
    (root / "bin/second.yaml").write_text("[")
    with pytest.raises(ForgeError):
        jobs.submit(home, selected)
    assert not jobs.list_jobs(home, selected)
    assert not (root / ".jforge/runs").exists()


def test_web_record_picker(local, monkeypatch):
    """Add an unlisted card, preview its cases and remove the entry without deleting the file."""
    home, root, selected = local
    hold(monkeypatch)
    api = Dashboard(home, root, "token").dispatch
    data = api("GET", "/api/catalog", {}, {})
    album, = data["playlists"]
    unlisted, = [c["id"] for c in data["cases"] if c["id"] not in album["members"]]
    assert unlisted == album["id"] + "/bin/second.yaml"
    path = "/api/playlists/" + album["id"]
    edit = {"op": "add", "digest": album["digest"], "entries": [{"case": unlisted}]}
    saved = api("PUT", path, {}, edit)["playlist"]
    assert len(saved["records"]) == 2
    refreshed, = api("GET", "/api/catalog", {}, {})["playlists"]
    assert [r["record_id"] for r in refreshed["records"]] == ["arithmetic", "second"]
    for record in refreshed["records"]:
        assert record["title"] == "Integer addition"
        assert record["plan"] in record["plans"]
        selected_card = {"api_version": 2, "playlist": refreshed["id"], "card": record["card"], "plan": record["plan"]}
        preview = api("POST", "/api/v2/preview", {}, selected_card)
        assert preview["records"] == [record]
    with pytest.raises(ForgeError):
        api("PUT", path, {}, edit)
    job = api("POST", "/api/jobs", {}, {"cases": [unlisted]})["job"]
    assert job["cases"][0]["record_id"] == "second"
    api("PUT", path, {}, dict(edit, op="remove", digest=saved["digest"]))
    assert (root / "bin/second.yaml").exists()
    assert len(api("GET", "/api/catalog", {}, {})["playlists"][0]["members"]) == 1


def test_static_preview_and_versions(local, monkeypatch, capsys):
    """The web and CLI agree about the selection without preparing software or executing discovery."""
    home, root, selected = local
    dashboard = Dashboard(home, root, "token")
    api = dashboard.dispatch
    name = "workshop/records"
    assert api("GET", "/api/capabilities", {}, {})["record_api"] == 2
    assert api("GET", "/api/v2/capabilities", {}, {})["api_version"] == 2
    album, = api("GET", "/api/v2/playlists", {}, {})["playlists"]
    preview = api("POST", "/api/v2/preview", {}, {"api_version": 2, "playlist": name})
    public = cli(home, capsys, "playlist", "run", "--dry-run")["preview"]
    assert preview["plan_digest"] == public["plan_digest"] == album["plan_digest"]
    assert preview["records"] == public["records"] == album["records"]
    payload = {"api_version": 2, "playlist": name, "digest": album["digest"], "op": "add", "card": "bin/second.yaml"}
    with pytest.raises(ForgeError):
        api("PUT", "/api/v2/playlists", {}, {**payload, "api_version": 1})
    assert not (root / ".jforge").exists()
    api("PUT", "/api/v2/playlists", {}, payload)
    with pytest.raises(ForgeError) as conflict:
        api("PUT", "/api/v2/playlists", {}, payload)
    assert conflict.value.code == 409
    with pytest.raises(ForgeError, match="changed"):
        api("POST", "/api/v2/jobs", {}, {"api_version": 2, "playlist": name, "request_id": "old",
                                         "digest": public["plan_digest"]})
    assert not jobs.list_jobs(home, selected)
    assert not (root / ".jforge/runs").exists()


def test_identical_projects_and_library(local, tmp_path, monkeypatch):
    """Equal names and bytes in separate checkouts have independent jobs and inventories."""
    home, root, selected = local
    other = write_arithmetic(tmp_path / "copy", playlist=True)
    second = library.load(other)
    hold(monkeypatch)
    job = jobs.submit(home, selected)
    assert not jobs.list_jobs(home, second)
    with pytest.raises(ForgeError):
        jobs.get(home, second, job["id"])
    index = tmp_path / "index"
    index.mkdir()
    (index / "library.yaml").write_text(yaml.safe_dump({
        "kind": "playlist-library", "id": "lab", "schema_version": 1, "title": "Lab",
        "shelves": [{"id": "science", "title": "Science"}],
        "projects": [{"id": p, "title": p, "shelf": "science",
                       "sources": [{"kind": "forge", "id": "record", "path": "jarvis.forge.yaml"}]}
                     for p in ("first", "second")]}))
    lab = library.use(home, index)
    for name, checkout in (("first", root), ("second", other)):
        library.register_root(home, lab, name, checkout)
    assert config.resolve(home)[0] == root
    assert config.resolve(home, library=index)[0] == index
    api = Dashboard(home, index, "token").dispatch
    ids = api("GET", "/api/capabilities", {}, {})["inventories"]
    assert len(ids) == 2 and ids["first/record"]["id"] != ids["second/record"]["id"]
    for key, value in ids.items():
        page = api("GET", "/api/test-discoveries/" + value["id"] + "/test-cases", {}, {})
        assert page["items"][0]["id"].startswith(key + "/")
    assert library.selected(home)["standalone"]
    monkeypatch.chdir(tmp_path)
    assert library.selected(home)["id"] == "lab"


def test_frozen_queue_and_replay(local, monkeypatch):
    """Retain member order and continue independent records after an assertion failure."""
    home, root, selected = local
    hold(monkeypatch)
    first = root / "bin/arithmetic.yaml"
    first.write_text(first.read_text().replace("expected: 3", "expected: 4"))
    playlists.edit(root, "add", "bin/second.yaml")
    initial = jobs.submit(home, selected, request_id="client-one")
    playlists.edit(root, "remove", "bin/second.yaml")
    assert jobs.submit(home, selected, request_id="client-one") == initial
    with pytest.raises(ForgeError, match="already used"):
        jobs.submit(home, selected, request_id="client-one", fresh=True)
    jobs._drain(library._state(home, selected), home)
    job = jobs.get(home, selected, initial["id"])
    assert job["status"] == "failed"
    assert [(r["record_id"], r["status"]) for r in job["records"]] == [("arithmetic", "failed"), ("second", "passed")]
    assert job["progress"]["completed"] == job["progress"]["total"] == 2
    assert job["progress"]["failed"] == 1 and len({c["run_id"] for c in job["cases"]}) == 2
    assert find_run(root, job["run_id"]).name.endswith("-playlist")
    assert len(jobs.list_jobs(home, selected)) == 1


def test_cancel_and_changed_card(local, monkeypatch):
    """Do not start cancelled work or silently substitute a different record."""
    home, root, selected = local
    hold(monkeypatch)
    job = jobs.submit(home, selected)
    cancelled = jobs.cancel(home, selected, job["id"], only_if_queued=True)
    assert cancelled["status"] == "cancelled" and not cancelled["progress"]["completed"]
    other = jobs.submit(home, selected)
    (root / "bin/arithmetic.yaml").write_text(ARITHMETIC_RECORD + "# different\n")
    jobs._drain(library._state(home, selected), home)
    failed = jobs.get(home, selected, other["id"])
    assert failed["status"] == "failed" and "changed" in failed["reason"]
    assert not (root / ".jforge/runs").exists()


def test_api_reports_and_pagination(local, monkeypatch):
    """Reopen a two-record job and restrict reports, logs and cursors to their original cases."""
    home, root, selected = local
    playlists.edit(root, "add", "bin/second.yaml")
    job = play(local, monkeypatch)
    assert job["status"] == "passed"
    base = "/api/jobs/" + job["id"]
    api = Dashboard(home, root, "session").dispatch
    progress = api("GET", base + "/progress", {}, {})
    assert progress["summaries"][0]["completed"] == 2
    events = api("GET", base + "/events", {"limit": ["1"]}, {})
    later = api("GET", base + "/events", {"after": [events["next_cursor"]]}, {})
    assert [e["seq"] for e in events["items"] + later["items"]] == list(range(1, progress["revision"] + 1))
    first = api("GET", base + "/test-cases", {"limit": ["1"]}, {})
    query = {"cursor": [first["next_cursor"]]}
    second = api("GET", base + "/test-cases", query, {})
    assert first["items"][0]["instance_id"] != second["items"][0]["instance_id"]
    with pytest.raises(ForgeError):
        api("GET", base + "/test-cases", {**query, "state": ["finished"]}, {})
    path = base + "/test-cases/1/"
    row = api("GET", path + "report", {}, {})["report"]
    other = api("GET", path.replace("/api/", "/api/v2/") + "report", {}, {})
    assert other["report"]["html_href"] == row["html_href"]
    with pytest.raises(ForgeError):
        api("GET", path + "log", {"attempt": ["99"]}, {})
    assert "report-view/" in row["html_href"] and row["observed"]["verdict"] == "passed"
    assert any(port.get("ref") == "sum.result" for module in row["modules"] for port in module["ports"])
    assert b"Modules and input sources" in records.html(row)
    assert api("GET", path + "log", {}, {})["eof"]
    with pytest.raises(ForgeError):
        api("GET", path + "log", {"stream": ["../../"]}, {})
    with pytest.raises(ForgeError):
        api("GET", path + "../report", {}, {})
    run = find_run(root, job["cases"][0]["run_id"])
    with pytest.raises(ForgeError):
        records.attachment(row, run, "../plan.json")
    attachment = records.attachment(row, run, "0")
    attachment.write_text("changed")
    with pytest.raises(ForgeError) as missing:
        api("GET", path + "report", {}, {})
    assert missing.value.code == 410


def test_bench_album(local, tmp_path):
    """A real bench source goes through bench run and retains the policy and receipt."""
    from test_bench import _write
    home, _, _ = local
    directory = tmp_path / "library"
    directory.mkdir()
    _write(directory / "simulation")
    (directory / "library.yaml").write_text("""schema_version: 1
kind: playlist-library
id: science
title: Science
shelves: [{id: hep, title: Physics}]
projects:
- id: cbs
  title: Collider
  shelf: hep
  root: simulation
  sources: [{id: mc, kind: bench, path: bench.yaml, profile: smoke}]
""")
    selected = library.load(directory)
    job = jobs.submit(home, selected, name="cbs/mc@smoke")
    result = jobs.wait_job(home, selected, job["id"])
    row, = result["cases"]
    assert row["bench_status"] == "passed" and row["bench_run"].endswith("-bench")
    assert result["status"] == "passed"
    api = Dashboard(home, directory, "token").dispatch
    data = api("GET", "/api/jobs/" + job["id"] + "/test-cases", {}, {})
    assert data["items"][0]["adapter"] == "bench"



def _slow_card(root):
    p = root / "bin/arithmetic.yaml"
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["modules"]["sum"]["inputs"]["function"] = "time.sleep"
    data["modules"]["sum"]["inputs"]["args"] = [25]
    p.write_text(json.dumps(data))


def wait_running(root):
    for _ in range(160):
        if any('"running"' in p.read_text() for p in (root / ".jforge/runs").glob("**/events.jsonl")
               if "children" in str(p) or "-run" in p.parent.name):
            return
        time.sleep(0.05)
    pytest.fail("No running step event")


def test_running_cancel(local):
    """Stop the current worker and do not start the next record."""
    home, root, selected = local
    _slow_card(root)
    playlists.edit(root, "add", "bin/second.yaml")
    job = jobs.submit(home, selected)
    try:
        wait_running(root)
        active = jobs.get(home, selected, job["id"])
        assert active["progress"]["active"] and not active["progress"]["completed"]
        with pytest.raises(ForgeError):
            jobs.cancel(home, selected, job["id"], only_if_queued=True)
    finally:
        jobs.cancel(home, selected, job["id"])
    stopped = jobs.wait_job(home, selected, job["id"])
    assert stopped["status"] == "cancelled" and "run_id" not in stopped["records"][1]
    assert stopped["records"][1]["status"] == "cancelled"


def test_single_card_and_versioned_job(local, monkeypatch):
    """Direct selection never requires inclusion in a parent and duplicate requests replay a receipt."""
    home, root, selected = local
    hold(monkeypatch)
    api = Dashboard(home, root, "session").dispatch
    job = {"playlist": "workshop/records", "card": "bin/second.yaml", "api_version": 2,
           "cases": ["addition"], "plan": "check"}
    preview = api("POST", "/api/v2/preview", {}, job)
    job.update(request_id="test-one", digest=preview["plan_digest"], no_install=True, fresh=True)
    with pytest.raises(ForgeError, match="boolean"):
        api("POST", "/api/v2/jobs", {}, {**job, "fresh": "false"})
    queued = api("POST", "/api/v2/jobs", {}, job)["job"]
    with pytest.raises(ForgeError, match="finished"):
        records.export_pdf(home, selected, queued["id"], {"api_version": 2})
    assert api("POST", "/api/v2/jobs", {}, job)["job"] == queued
    jobs._drain(library._state(home, selected), home)
    data = api("GET", "/api/v2/jobs/" + queued["id"], {}, {})["job"]
    assert data["status"] == "passed"
    assert data["run_id"] == data["records"][0]["run_id"]
    assert data["records"][0]["record_id"] == "second"
    assert find_run(root, data["run_id"]).name.endswith("-run")
    with pytest.raises(ForgeError):
        api("GET", "/api/v2/archives/" + data["run_id"] + "/report", {}, {})
    full = play(local, monkeypatch, card="bin/arithmetic.yaml")["run_id"]
    play(local, monkeypatch, card="bin/arithmetic.yaml", cases=["addition"])
    album = playlists.inventory(*next(playlists.sources(home, selected)))[0]
    assert album["records"][0]["latest"]["run_id"] == full
    assert api("GET", "/api/v2/archives/" + full + "/report", {}, {})["report"]["run_id"] == full


def test_playlist_report(local, monkeypatch, capsys):
    """Export the original ordered children and refuse corrupt, partial or substituted evidence."""
    from jarvis_forge.verification import library as reports

    home, root, selected = local
    playlists.edit(root, "add", "bin/second.yaml")
    job = play(local, monkeypatch, plan="check", fresh=True)
    run = job["run_id"]
    first, second = job["records"]
    assert run and job["status"] == "passed"
    playlists.edit(root, "remove", "bin/second.yaml")
    view = reports.report(root, run)
    assert view["schema"] == "jforge.playlist-report/1"
    assert [m["report"]["run_id"] for m in view["members"]] == [first["run_id"], second["run_id"]]
    assert "second" in reports.render(view, "md") and "arithmetic" in reports.render(view, "csv")
    with pytest.raises(ForgeError, match="record run"):
        reports.report(root, run, case="addition")
    with pytest.raises(ForgeError, match="one record"):
        plot_report.export(root, view, render=False, comparison=root / "absent.json")
    template = root / "report.yaml"
    template.write_text("title: Physics checks\nrevision: '1'\nlabels: {value: Count}\n")
    receipt = cli(home, capsys, "show", run, "--report", "--format", "jplot")["export"]
    out = Path(receipt["directory"])
    document = read_json(out / "report.json")
    assert document["title"] == "Physics checks"
    assert document["frame"] in receipt["files"] and document["formats"] in receipt["files"]
    assert "Count" in json.dumps(document) and len(receipt["members"]) == 2
    assert receipt["source_digest"] == view["source_digest"]
    dashboard = Dashboard(home, root, "session")
    def read_member(run_id):
        endpoint = f"/api/v2/jobs/{job['id']}/records/{run_id}/report"
        return dashboard.dispatch("GET", endpoint, {}, {})["report"]
    for member in (first, second):
        detail = read_member(member["run_id"])
        assert detail["record_id"] == member["record_id"]
        assert detail["run_id"] == member["run_id"] and detail["timing"]["elapsed"] >= 0
        item, = detail["cases"]
        assert item["expected"] == ["Required value   3"]
        assert "Count   3 1" in item["observed"] and item["verdict"] == "passed"
        assert item["timing"]["start"] <= item["timing"]["end"]
        assert 0 <= item["timing"]["active"] <= detail["timing"]["elapsed"]
    with pytest.raises(ForgeError, match="does not belong"):
        read_member(job["run_id"])
    with pytest.raises(ForgeError, match="does not belong"):
        records.export_pdf(home, selected, job["id"], {"api_version": 2, "record_run_id": "unrelated"})
    for options in ({"api_version": 1}, {"api_version": 2, "out": "/tmp"}):
        with pytest.raises(ForgeError, match="version 2"):
            records.export_pdf(home, selected, job["id"], options)
    path = find_run(root, second["run_id"])
    (path / "events.jsonl").write_text("")
    with pytest.raises(ForgeError):
        read_member(second["run_id"])
    assert read_member(first["run_id"])["record_id"] == first["record_id"]
    with pytest.raises(ForgeError):
        records.export_pdf(home, selected, job["id"], {"api_version": 2})
    assert list(out.parent.glob("*-report")) == [out]


def test_report_metrics(tmp_path):
    assert plot_report._printable("line\none\t▸ ± 1") == "line one U+25B8 ± 1"
    """Only project a selected instance's archived JSON output, with the original value and digest."""
    from jarvis_forge.storage import write_json
    template = tmp_path / "report.yaml"
    template.write_text("""title: Cross section
revision: "2"
records:
  experiment:
    cases:
      signal:
        artifact: outputs/stats.json
        metrics: {Cross section (pb): /cross/0}
""")
    spec = plot_report.template(template)["records"]["experiment"]
    row = {"case": "signal", "variant": "1", "origin": {"instance": "select", "attempt": 2},
           "execution": "succeeded"}
    view = {"cases": [row], "run_id": "demo", "source_digest": "checked"}
    asset = "modules/0001-module/0002-attempt/work/outputs/stats.json"
    write_json(tmp_path / "plan.json", {"modules": [{"instance": "select", "directory": "modules/0001-module/0001-attempt"}]})
    write_json(tmp_path / asset, {"cross": [0.0123456789]})
    hashes = {key: digest(tmp_path / key) for key in ("plan.json", asset)}
    mark = {"result_digest": "checked", "files": hashes}
    write_json(tmp_path / "completion.json", mark)
    sources = []
    assert plot_report._metrics(tmp_path, view, spec, sources)["signal", "1"]["Cross section (pb)"] == 0.0123456789
    assert sources[0]["sha256"] == hashes[asset]
    write_json(tmp_path / asset, {"cross": [0]})
    with pytest.raises(ForgeError, match="changed"):
        plot_report._metrics(tmp_path, view, spec, [])
    template.write_text(template.read_text().replace("outputs/stats.json", "../stats.json"))
    with pytest.raises(ForgeError, match="relative"):
        plot_report.template(template)
    template.write_text("""title: Geometry
revision: "1"
records:
  experiment:
    cases:
      signal:
        step: distance
        metrics: {Count: {path: /values, reduce: count}, Maximum: {path: /values, reduce: max}}
        observed: "Of {Count} draws the largest was {Maximum}."
""")
    spec = plot_report.template(template)["records"]["experiment"]
    assert spec["cases"]["signal"]["step"] == "distance"
    template.write_text(template.read_text().replace("{Maximum}", "{outside}"))
    with pytest.raises(ForgeError, match="exact label"):
        plot_report.template(template)
    plan = read_json(tmp_path / "plan.json")
    plan["draft"] = {"cases": [{"id": "signal", "variants": [{"key": "1", "instances": {"distance": "select"}}]}]}
    write_json(tmp_path / "plan.json", plan)
    response = "modules/0001-module/0002-attempt/response.json"
    write_json(tmp_path / response, {"outputs": {"values": [0.01, 0.2]}})
    events = [dict(instance=i, status=s, attempt=a, time=f"2026-01-01T00:00:0{t}+00:00")
              for i, s, a, t in [("shared", "running", 1, 1), ("select", "running", 2, 2),
                                 ("shared", "succeeded", 1, 3), ("select", "succeeded", 2, 4)]]
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    mark["files"] = {p: digest(tmp_path / p) for p in ["plan.json", "events.jsonl", response]}
    write_json(tmp_path / "completion.json", mark)
    archive = plot_report.Evidence(tmp_path, view)
    assert archive.timing(["select", "shared", "shared"])["active"] == 3
    assert archive.metrics(spec, [])["signal", "1"] == {"Count": 2, "Maximum": 0.2}
    spec["cases"]["signal"]["step"] = "shared"
    with pytest.raises(ForgeError, match="No completed step"):
        archive.metrics(spec, [])


def test_export_json_without_renderer(local, monkeypatch, capsys):
    """Keep units, uncertainty, template identity and values without importing a plotting library."""
    home, root, selected = local
    job = play(local, monkeypatch, card="bin/arithmetic.yaml")
    run = job["run_id"]
    path = find_run(root, run)
    sha = digest(path / "result.json")
    tpl = root / "style.yaml"
    tpl.write_text("title: A result\nrevision: '2'\nlabels: {value: Sum}\n")
    monkeypatch.setattr(plot_report.shutil, "which", lambda _: None)
    args = ["show", run, "--report", "--template", tpl, "--out", root / "exports", "--format"]
    receipt = cli(home, capsys, *args, "jplot")["export"]
    export = Path(receipt["directory"])
    assert receipt == {"directory": str(export), **read_json(export / "metadata.json")}
    assert receipt["source_digest"] == read_json(path / "result.json")["digest"]
    assert receipt["template"]["digest"] == digest(tpl)
    doc = read_json(export / "report.json")
    assert doc["schema"] == plot_report.FORMAT and "Sum   3 1" in json.dumps(doc)
    assert not cli(home, capsys, *args, "pdf", code=1)["ok"]
    assert digest(path / "result.json") == sha and len(list(export.parent.glob("*-report"))) == 1
    assert plot_report._measurement(dict(value=2.1, unit="pb", uncertainty=0.4)) == "2.1 ± 0.4 pb"


def test_export_pdf_transaction(local, monkeypatch, capsys):
    """Run external validation before rendering and keep the last good output after an error."""
    home, root, selected = local
    run = play(local, monkeypatch, card="bin/arithmetic.yaml")["run_id"]
    tool = root / "jplot"
    tool.write_text("""#!/usr/bin/env python3
import sys, json, pathlib
action = sys.argv[2]
assert sys.argv[1:] == (['report',action,'report.json']+(['--out','pdf'] if action=='build' else [])+['--both','--json'])
assert json.loads(pathlib.Path('report.json').read_text())['schema']=='jarvisplot.report/flow-draft-3'
if action == 'validate':
    pathlib.Path('validated').touch()
if action == 'build':
    assert pathlib.Path('validated').is_file()
    pathlib.Path('validated').unlink()
    pathlib.Path('pdf').mkdir()
    for name in ['Print','Design']:
        pathlib.Path('pdf/JarvisPLOT-Flow-'+name+'.pdf').write_bytes(b'%PDF-1.7')
print(json.dumps(dict(api_version=1,ok=True,command='report '+action,data=dict(outputs=[file.name for file in pathlib.Path('pdf').glob('*')]))))
""")
    tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(root) + os.pathsep + os.environ["PATH"])
    args = ["show", run, "--report", "--format", "pdf"]
    receipt = cli(home, capsys, *args)["export"]
    path = Path(receipt["directory"])
    assert {"report.json", "formats.json", "frame.json", "pdf/JarvisPLOT-Flow-Print.pdf",
            "pdf/JarvisPLOT-Flow-Design.pdf"} <= receipt["files"].keys()
    assert set(receipt["files"]) == {p.relative_to(path).as_posix() for p in path.rglob("*")
                                     if p.is_file() and p.name != "metadata.json"}
    album = play(local, monkeypatch)
    from io import BytesIO
    from types import SimpleNamespace
    from jarvis_forge.dashboard.server import Handler
    service = Dashboard(home, root, "session")
    class Client:
        def __init__(self):
            self.response = BytesIO()

        def makefile(self, *args):
            return BytesIO(self.query)

        def sendall(self, data):
            self.response.write(data)

    def post(token, **options):
        channel = Client()
        body = json.dumps(dict(api_version=2, **options)).encode()
        channel.query = (f"POST /api/v2/jobs/{album['id']}/report.pdf HTTP/1.0\r\nHost: localhost:8787\r\n"
                         f"X-Jforge-Token: {token}\r\nContent-Type: application/json\r\n"
                         f"Content-Length: {len(body)}\r\n\r\n").encode() + body
        Handler(channel, ("127.0.0.1", 0), SimpleNamespace(dashboard=service, server_port=8787))
        return channel.response.getvalue()

    assert b"401 Unauthorized" in post("wrong")
    reply = post("session")
    assert b"Content-Type: application/pdf" in reply and reply.endswith(b"\r\n\r\n%PDF-1.7")
    assert b"404 Not Found" in post("session", record_run_id=run)
    member = album["records"][0]
    assert b"Content-Type: application/pdf" in post("session", record_run_id=member["run_id"])
    exported = sorted(path.parent.glob("*-report"))[-1]
    assert read_json(exported / "metadata.json")["run_id"] == member["run_id"]
    blocks = read_json(exported / "report.json")["pages"][0]["blocks"]
    assert all(b["type"] != "table" for b in blocks)
    assert {"Expected", "Observed"} <= {b.get("text") for b in blocks}
    tool.write_text("#!/bin/sh\nexit 1\n")
    assert not cli(home, capsys, *args, code=1)["ok"]
    assert all(digest(path / file) == sha for file, sha in receipt["files"].items())
    assert len(list(path.parent.glob("*-report"))) == 3


def test_comparison_export(local, monkeypatch, capsys):
    """Only export comparisons for this run, retaining the explanation for incomparable data."""
    home, root, selected = local
    left = play(local, monkeypatch, card="bin/arithmetic.yaml")["run_id"]
    target = root / "bin/arithmetic.yaml"
    target.write_text(target.read_text().replace('unit: "1"', 'unit: "events"'))
    right = play(local, monkeypatch, card="bin/arithmetic.yaml")["run_id"]
    diff = cli(home, capsys, "compare", left, right)
    assert not diff["comparable"]
    source = root / "diff.json"
    source.write_text(json.dumps(diff))
    args = ["--comparison", source, "--report", "--format", "jplot"]
    out = cli(home, capsys, "show", right, *args)["export"]
    document = json.dumps(read_json(Path(out["directory"]) / "report.json"))
    assert diff["reasons"][0]["message"] in document
    assert not cli(home, capsys, "show", left, *args, code=2)["ok"]


def test_independent_process(local, tmp_path):
    """Keep standalone argv, paths, streams and the HEP project boundary distinct."""
    home, root, _ = local
    command = [sys.executable, "-B", "-m", "jarvis_forge", "--home", str(home.root)]
    def invoke(*args, code=0):
        r = subprocess.run([*command, *args], text=True, capture_output=True, timeout=30)
        assert r.returncode == code, (r.stdout, r.stderr)
        assert "\x1b" not in r.stdout and "Traceback" not in r.stderr
        return r
    assert "Usage: jforge" in invoke().stdout
    assert invoke("-V").stdout.startswith("Jarvis-Forge ")
    assert json.loads(invoke("--json", "-v").stdout)["command"] == "version"
    assert json.loads(invoke("playlist", "--json", "--help").stdout)["help"].startswith("Usage:")
    assert json.loads(invoke("validate", str(root), "--json").stdout)["status"] == "valid"
    assert json.loads(invoke("--json", "run", "--", "--help", code=2).stdout)["error"]["message"]
    assert not invoke("not-a-command", code=2).stdout
    (root / "jarvis.forge.yaml").unlink()
    assert json.loads(invoke("--json", "validate", str(root), code=2).stdout)["error"]["message"]
    direct = invoke("run", str(root / "bin/arithmetic.yaml"), "--json")
    assert json.loads(direct.stdout)["status"] == "passed" and "run" in direct.stderr


def test_interrupt_json(local):
    """A real SIGINT stops the child process and returns one JSON response with exit code 130."""
    home, root, _ = local
    _slow_card(root)
    process = subprocess.Popen([sys.executable, "-B", "-m", "jarvis_forge", "--home", str(home.root),
                                "run", "--json", "bin/arithmetic.yaml"], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True)
    try:
        wait_running(root)
        process.send_signal(signal.SIGINT)
        out, err = process.communicate(timeout=8)
        assert process.returncode == 130 and not json.loads(out)["ok"], (out, err)
        assert "Traceback" not in err
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_orphaned_playback_reconciles_request(local, monkeypatch):
    """A lost controller is visible from replay, wait and cancel without another submission."""
    home, root, selected = local
    _slow_card(root)
    launched = []
    spawn = subprocess.Popen

    def capture(*args, **kwargs):
        child = spawn(*args, **kwargs)
        if kwargs.get("pass_fds"):
            launched.append(child)
        return child

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "Popen", capture)
        job = jobs.submit(home, selected, request_id="one")
    runner, = launched
    try:
        wait_running(root)
    finally:
        runner.kill()
        runner.wait(timeout=5)
    same = jobs.submit(home, selected, request_id="one")
    assert same["id"] == job["id"] and same["status"] == "interrupted"
    assert jobs.wait_job(home, selected, job["id"])["status"] == "interrupted"
    assert jobs.cancel(home, selected, job["id"])["status"] == "interrupted"
    assert len(jobs.list_jobs(home, selected)) == 1
