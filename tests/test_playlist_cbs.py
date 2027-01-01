"""Local cross-software smoke playback through the Dashboard contract."""

from contextlib import contextmanager
import os
import shutil
import sys

import pytest

from jarvis_forge import playlist_jobs as jobs, playlist_library as library
from jarvis_forge.dashboard.server import Dashboard
from jarvis_forge.storage import ForgeError, ForgeHome
from jarvis_forge.verification import managed
from test_verification_collider import PROJECT, _CBS


def test_cbs_dashboard_smoke(tmp_path, monkeypatch):
    """Submit the shipped ATLAS check through a registered checkout and read its case evidence."""
    home = ForgeHome(tmp_path / "home")
    home.initialize()
    checkout = tmp_path / "CBS smoke"
    shutil.copytree(PROJECT, checkout)
    index = tmp_path / "lab"
    index.mkdir()
    (index / "library.yaml").write_text("""schema_version: 1
kind: playlist-library
id: lab
title: Lab
shelves: [{id: gambit, title: GAMBIT}]
projects:
- id: cbs
  title: CBS
  shelf: gambit
  sources: [{id: atlas, kind: forge, path: jarvis.forge.yaml}]
""")
    selected = library.load(index)
    library.register_root(home, selected, "cbs", checkout)
    cbs = tmp_path / "CBS"
    cbs.write_text(f"#!{sys.executable}\n" + _CBS)
    cbs.chmod(0o755)

    @contextmanager
    def fixed_runtime(draft, project, **options):
        assert project == checkout
        card = draft["members"][0]["plan"]
        assert card["selection"]["plan"] == "check"
        assert [tool["name"] for tool in card["tools"]] == ["cbs"]
        assert {r["id"] for r in card["resources"]} == {"fixed", "settings"}
        runtime = {"binding": {"identity": "smoke"}, "process": dict(os.environ),
                   "resolved": {"apps": [{"name": "cbs", "version": "fixture", "prefix": str(tmp_path)}],
                                "packages": {"nodes": []}, "bundles": []}}
        yield {"blocked": False}, {card["digest"]: runtime}

    monkeypatch.setattr(managed, "provision", fixed_runtime)
    monkeypatch.setattr(jobs, "_launch", lambda *args: None)
    api = Dashboard(home, index, "secret").dispatch
    request = {"api_version": 2, "playlist": "cbs/atlas"}
    preview = api("POST", "/api/v2/preview", {}, request)
    assert preview["records"][0]["plan"] == "check"
    with pytest.raises(ForgeError):
        api("POST", "/api/jobs", {}, {"playlist": "cbs/atlas", "fresh": "false"})
    assert not jobs.list_jobs(home, selected)
    job = api("POST", "/api/v2/jobs", {}, dict(request, request_id="smoke", digest=preview["plan_digest"]))["job"]
    jobs._drain(library._state(home, selected), home)
    job = jobs.get(home, selected, job["id"])
    assert job["status"] == "passed", job.get("reason") or job["cases"]
    report = api("GET", f"/api/v2/jobs/{job['id']}/test-cases/1/report", {}, {})["report"]
    assert report["instance"]["record_id"] == "cbs-test-atlas"
    assert report["observed"]["verdict"] == "passed" and report["html_href"]
    assert len(report["modules"]) == 3
    from jarvis_forge.verification import library as reports, plot_report
    view = reports.report(checkout, job["run_id"])
    export = plot_report.export(checkout, view, render=False)
    assert export["members"][0]["name"] == "cbs-test-atlas"
    assert export["members"][0]["result_digest"] == job["cases"][0]["result_digest"]
