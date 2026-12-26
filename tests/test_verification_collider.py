"""Local process doubles exercise the handoff, never a physics reference."""
from pathlib import Path
import gzip
import os
import shutil
import sys

import pytest
import yaml

from jarvis_forge.verification.adapters import collider
from jarvis_forge.verification.evidence import read_result
from jarvis_forge.verification.planning import compile_target
from jarvis_forge.verification.run import execute_plan

PROJECT = Path(__file__).resolve().parents[1] / "examples/cbs-test-atlas"
CARD = "bin/atlas.yaml"

_GENERATOR = r'''
import gzip, re, sys, os
from pathlib import Path
if sys.argv[1] == "launch.mg5":
    assert Path(os.environ["LHAPDF_DATA_PATH"], "pdfsets.index").is_file()
    work = Path("PROC/Events/run_01")
    work.mkdir(parents=True)
    text = Path("launch.mg5").read_text()
    seed = int(re.search(r"set iseed (\d+)", text)[1])
    n = int(re.search(r"set nevents (\d+)", text)[1])
    with gzip.open(work/"tag_1_pythia8_events.hepmc.gz", "wt") as f:
        f.write("HepMC::Asciiv3-START_EVENT_LISTING\n")
        for i in range(n):
            f.write(f"E {i} 0 1\nP 1 0 11 1 2 3 4 0 1\n")
        f.write("HepMC::Asciiv3-END_EVENT_LISTING\n")
    (work/"run_01_tag_1_banner.txt").write_text(
        f"{seed} = iseed\n{n} = nevents\n# Integrated weight (pb) : 2.5D-3\n")
else:
    assert Path(sys.argv[1]).read_text().endswith("output PROC\n")
'''

_CBS = r'''
from pathlib import Path
import sys,json,os
assert sys.argv[1:] == ["--report","full","run.yaml"]
cfg = json.loads(Path("run.yaml").read_text())
s = cfg["settings"]
assert s["nominal_weight_name"] == "Weight"
n = 1
if "processes" in s:
    assert [p["name"] for p in s["processes"]] == ["W", "Z"]
    for p in s["processes"]:
        assert Path(p["files"][0]).is_file()
    n = 4
results = {"run":{"n_events":n},"analyses":{cfg["analyses"][0]:{
    "luminosity":100, "signal_regions":{"SR":{"n_sig_scaled": 10, "n_sig_scaled_err": 2}}}}}
Path("CBS_result.json").write_text(json.dumps(results))
'''


@pytest.fixture
def simulation(tmp_path):
    project = tmp_path / "test project"
    shutil.copytree(PROJECT, project)
    card = project / CARD
    d = yaml.safe_load(card.read_text())
    d["parameters"]["events"] = 2
    for name, files in (("model", ["VLQ_v4_4FNS_UFO/particles.py"]),
                        ("pdf", [f"{collider._GRID}/{collider._GRID}{s}" for s in ("_0000.dat", ".info")])):
        d["inputs"][name] = {"path": "data/" + name, "media_type": "application/x-directory"}
        for file in files:
            p = project / "data" / name / file
            p.parent.mkdir(exist_ok=True, parents=True)
            p.write_text("test data")
    for path, code in (("CBS", _CBS), ("bin/mg5_aMC", _GENERATOR)):
        p = tmp_path / path
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_text(f"#!{sys.executable}\n" + code)
        p.chmod(0o755)
    runtime = {"binding": {"identity": "test"}, "process": dict(os.environ),
               "resolved": {"apps": [{"name": "cbs", "version": "1", "prefix": str(tmp_path)}],
                            "packages": {"nodes": []},
                            "bundles": [{"name": "mg5-pythia8", "nodes": [
                                {"name": "jforge-mg5amc", "version": "3.6.3", "prefix": str(tmp_path)}]}]}}
    def run(plan="physics", force=False, *, bindings=None):
        card.write_text(yaml.safe_dump(d, sort_keys=False).replace("revision: 1.0.0", 'revision: "1.0.0"'))
        draft = compile_target(CARD, cwd=project, plan=plan)
        selected = bindings(runtime) if bindings else runtime
        result = execute_plan(draft, project=project, parent=project/".jforge/runs", runtime=selected, force=force)
        folder = Path(result["directory"])
        read_result(folder)
        return result, folder
    return d, run


def test_cbs_record_closure(simulation):
    """Check uses only CBS and the pinned fixture, physics has two production branches."""
    smoke = compile_target(CARD, cwd=PROJECT, plan="check")
    assert len(smoke["nodes"]) == 3 and [t["name"] for t in smoke["tools"]] == ["cbs"]
    assert {t["id"] for t in smoke["resources"]} == {"fixed", "settings"}
    physical = compile_target(CARD, cwd=PROJECT)
    assert len(physical["nodes"]) == 8 and len(physical["cases"]) == 1
    assert "fixed" not in [r["id"] for r in physical["resources"]]
    _, run = simulation
    report, folder = run("check")
    assert report["summary"]["status"] == "passed", report["cases"]
    report, folder = run()
    assert report["summary"]["status"] == "reported", report["cases"]
    obs = report["cases"][0]["observations"]
    assert obs["efficiency"]["value"] == 0.02 and obs["efficiency"]["uncertainty"] == 0.004
    assert len(list(folder.rglob("CBS_result.json"))) == 1


def test_cbs_reuse_is_per_channel(simulation, tmp_path):
    """Reuse is sensitive to one seed and corruption, independent of the downstream program."""
    data, run = simulation
    first, base = run()
    assert first["summary"]["status"] == "reported"
    binary = tmp_path / "CBS"
    binary.write_text(binary.read_text() + "\n# Updated analysis\n")
    replay, reanalyzed = run()
    from jarvis_forge.verification.validity import compare_results
    assert not compare_results(base, reanalyzed)["comparable"]
    assert compare_results(base, reanalyzed, allow_subject_change=True)["comparable"]
    assert set(replay["cases"][0]["origin"]["reused"]) == {"z/simulate", "w/simulate"}
    data["parameters"]["seed_w"] += 5
    report, folder = run()
    assert set(report["cases"][0]["origin"]["reused"]) == {"z/simulate"}
    assert not compare_results(base, folder, allow_subject_change=True)["comparable"]
    assert len(list(folder.rglob("*.hepmc.gz"))) == 2
    data["parameters"]["seed_cbs"] += 1
    again, _ = run()
    assert set(again["cases"][0]["origin"]["reused"]) == {"z/simulate", "w/simulate"}
    for banner in base.rglob("*banner.txt"):
        banner.write_text("damaged")
    regenerated, _ = run()
    assert set(regenerated["cases"][0]["origin"]["reused"]) == {"w/simulate"}
    fresh, _ = run(force=True)
    assert "reused" not in fresh["cases"][0]["origin"]


def test_reuse_tracks_only_consumed_environments(simulation):
    """A producer uses its own frozen environment independently of a downstream rebuild."""
    from jarvis_forge.verification.managed import _compose
    from jarvis_forge.storage import fingerprint

    _, run = simulation

    def execute(subject, generator):
        def bindings(runtime):
            resolved = runtime["resolved"]

            def environment(name, apps, bundles):
                selection = {**resolved, "apps": apps, "bundles": bundles}
                binding = {"name": name, "profile": "ubuntu24", "kind": "recipe",
                           "identity": fingerprint(selection)}
                return {**runtime, "binding": binding, "resolved": selection}

            primary = environment("primary", [dict(resolved["apps"][0], artifact_id=subject)], [])
            tool = environment("tool", [], [dict(resolved["bundles"][0], revision=generator)])
            return _compose(primary, {"generator": tool})

        result, _ = run(bindings=bindings)
        assert result["summary"]["status"] == "reported"
        return set(result["cases"][0]["origin"].get("reused", {}))

    assert not execute("one", "first")
    assert execute("two", "first") == {"w/simulate", "z/simulate"}
    assert not execute("two", "second")


def test_cbs_rejects_mixed_samples_and_partial_channels(simulation):
    """One failed branch blocks analysis, a mismatched channel cannot supply a sample."""
    data, run = simulation
    data["modules"]["w"]["inputs"]["process"] = "${inputs.proc_z}"
    report, folder = run()
    assert report["summary"]["status"] == "failed"
    assert not list(folder.rglob("run.yaml"))
    assert len(list(folder.rglob("*.hepmc.gz"))) == 1
    data["modules"]["w"]["inputs"]["process"] = "${inputs.proc_w}"
    data["modules"]["analyze"]["inputs"]["samples"] = {"W": "${z.sample}", "Z": "${w.sample}"}
    report, folder = run()
    assert report["summary"]["status"] == "failed"
    assert not list(folder.rglob("run.yaml"))


def test_cbs_corrupt_stream_banner_and_units(tmp_path):
    """Damaged generation evidence and invalid normalization cannot become measurements."""
    text = "1 = iseed\n2 = nevents\n# Integrated weight (pb) : "
    for value in ("-1", "0", "inf", "nan", "1\n# Integrated weight (pb) : 3"):
        with pytest.raises(ValueError):
            collider.cross_section(text + value, 1, 2)
    with pytest.raises(ValueError):
        collider.cross_section(text + "1", 3, 2)
    path = tmp_path/"events.gz"
    for content in (b"E 0\n", b"HepMC::Asciiv3-START_EVENT_LISTING\nE 1\nHepMC::Asciiv3-END_EVENT_LISTING\n"):
        path.write_bytes(gzip.compress(content))
        with pytest.raises(ValueError):
            collider.check_events(path, 1)
    with pytest.raises(ValueError):
        collider.normalize(None, {"mode": "fixture", "processes": []})
    with pytest.raises(ValueError):
        collider.normalize(None, {"mode": "generated", "processes": [{"name": n, "cross_section_pb": 0.1}
                                                                       for n in ("W","Z")],
                                  "cross_section_pb": .2, "luminosity_fb_inverse": 1, "yield": 201, "yield_error": 1})


def test_cbs_checks_raw_result(simulation, tmp_path):
    """CBS must analyze the expected number of events and provide a valid signal region."""
    _, run = simulation
    original = (tmp_path/"CBS").read_text()
    for before, after in [('n = 4','n = 3'), ('"SR"', '"unknown"'), ('"n_sig_scaled_err": 2','"n_sig_scaled_err": -1')]:
        (tmp_path/"CBS").write_text(original.replace(before, after))
        report, _ = run()
        assert report["summary"]["status"] == "failed"
