"""Exercise Portal IO and event contracts with synthetic, local source distributions."""

from copy import deepcopy
import json
from pathlib import Path
import shutil

import pytest
import yaml

from jarvis_forge.verification import run_target
from jarvis_forge.verification.event_samples import collect
from jarvis_forge.verification.evidence import read_result
from jarvis_forge.verification.producer import Producers


@pytest.fixture
def demo(tmp_path):
    folder = Path(__file__).resolve().parents[1] / "examples/events-validation"
    shutil.copytree(
        folder, tmp_path, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".jforge")
    )
    return yaml.safe_load((tmp_path / "bin/example.yaml").read_text())


def execute(tmp_path, card):
    target = tmp_path / "bin/example.yaml"
    target.write_text(json.dumps(card, indent=2))
    run = run_target(target, root=tmp_path / ".jforge/runs")
    folder = Path(run["directory"])
    result = read_result(folder)
    attempts = {}
    for path in folder.glob("modules/*/*/response.json"):
        response = json.loads(path.read_text())
        request = json.loads(path.with_name("request.json").read_text())
        attempts[request["instance"]] = request, response
    return result, folder, attempts


def test_ordered_shards(tmp_path, demo):
    for i in range(2):
        result, folder, attempts = execute(tmp_path, demo)
        assert result["summary"]["status"] == "reported", result["cases"]
        assert [case["verdict"] for case in result["cases"]] == ["passed", "reported"]
        assert len(list(folder.rglob("reuse.json"))) == 2 * i
        data = attempts["collect"][1]["outputs"]
        (group,) = data["collection"]["groups"]
        assert [row["id"] for row in group["samples"]] == ["left", "right"]
        assert [row["cross_section"]["pb"] for row in group["samples"]] == [0.11, 0.1]
        assert group["cross_section"]["sample"] == "right"
        assert data["events"] == 2
        (native,) = data["processes"]
        assert (
            native["cross_section_pb"] == 0.1
            and native["cross_section_uncert_pb"] == 0.01
        )
        assert native["files"] == [row["file"] for row in group["samples"]]
        # Check the config as read by Portal, without opening a scientific file in Forge.
        effective = next(
            x
            for x in attempts["run/replay"][1]["outputs"].values()
            if isinstance(x, dict) and "processes" in x
        )
        assert effective["weight"] == "Weight"
        assert effective["processes"] == [
            {
                **native,
                "files": [".bindings/0/events.hepmc", ".bindings/1/events.hepmc"],
            }
        ]
        sr = attempts["signal"][1]["outputs"]["metrics"]
        assert (
            sr["normalization"] == 1000
            and sr["efficiency"] == 0.1
            and sr["yield_error"] == 8
        )
        assert (
            sr["comparison"] == "record_only"
            and sr["collection_digest"] == data["collection"]["digest"]
        )


def test_five_explicit_calls(tmp_path, demo):
    calls = demo["modules"]
    original = calls.pop("generate")
    del original["foreach"]
    (proc,) = calls["collect"]["inputs"]["processes"]
    proc["samples"] = []
    proc["expected"] = []
    for i in (5, 1, 4, 3, 2):
        job = {"id": f"s{i}", "seed": 20 + i, "shower": 10 + i}
        calls[f"part{i}"] = deepcopy(original)
        calls[f"part{i}"]["inputs"]["sample"] = {**job, "pb": 0.3 + (i - 3) * 0.001}
        proc["expected"].append({**job, "events": 1})
        proc["samples"].append("${part%d.sample}" % i)
    proc["cross_section"]["sample"] = "s3"
    # The frozen two-event replay must fail after all five shards have been validated.
    result, _, attempts = execute(tmp_path, demo)
    collected = attempts["collect"][1]["outputs"]
    assert collected["events"] == 5 and len(collected["processes"]) == 1
    assert collected["processes"][0]["cross_section_pb"] == 0.3
    assert [s["id"] for s in collected["collection"]["groups"][0]["samples"]] == [
        "s5",
        "s1",
        "s4",
        "s3",
        "s2",
    ]
    assert result["summary"]["failed"] == 2
    assert "event count" in attempts["signal"][1]["diagnostics"][0]["message"]


def test_multiple_processes_and_regions(tmp_path, demo):
    modules = demo["modules"]
    call = modules.pop("generate")
    (proc,) = modules["collect"]["inputs"]["processes"]
    groups = []
    for i, name in enumerate(["first", "second"]):
        modules[name] = deepcopy(call)
        del modules[name]["foreach"]
        modules[name]["inputs"].update(
            process=name, sample=f"${{parameters.jobs[{i}]}}"
        )
        group = deepcopy(proc)
        group.update(
            name=name,
            samples=[f"${{{name}.sample}}"],
            expected=[demo["parameters"]["expected"][i]],
        )
        group["cross_section"]["sample"] = group["expected"][0]["id"]
        groups.append(group)
    modules["collect"]["inputs"]["processes"] = groups
    for tag, entry in [("loose", "n_sig_scaled"), ("err", "n_sig_scaled_err")]:
        demo["parameters"]["readout"].append(
            {"name": tag, "entry": "analyses.Example.signal_regions.Loose." + entry}
        )
    modules["other"] = deepcopy(modules["signal"])
    modules["other"]["inputs"].update(
        region="Loose", fields={"yield": "loose", "yield_error": "err"}
    )
    demo["cases"]["other"] = {"title": "Loose signal", "target": "other"}
    demo["plans"]["daily"].append("other")
    result, _, attempts = execute(tmp_path, demo)
    assert result["summary"]["status"] == "reported", result["cases"]
    assert len(attempts["collect"][1]["outputs"]["processes"]) == 2
    for name, expected in [("signal", 100), ("other", 250)]:
        metrics = attempts[name][1]["outputs"]["metrics"]
        assert metrics["efficiency"] == pytest.approx(expected / 2100)


def test_reject_invalid_groups(tmp_path, demo):
    _, folder, attempts = execute(tmp_path, demo)
    request = attempts["collect"][0]
    producers = Producers({"run_dir": folder, "context": request["context"]})
    (original,) = request["inputs"]["processes"]

    def invalid(edit, reason):
        group = deepcopy(original)
        edit(group)
        with pytest.raises(ValueError, match=reason):
            collect("point-A", [group], producers.verify)

    invalid(lambda g: g["samples"].pop(), "missing or extra")
    invalid(lambda g: g["samples"].reverse(), "Wrong sample")
    invalid(lambda g: g["expected"][0].update(seed=True), "positive integer")
    invalid(lambda g: g["expected"][0].update(shower=92), "summary.shower")
    invalid(lambda g: g["counts"].append("missing.count"), "missing")
    integral = deepcopy(original)
    integral["checks"][0]["equal"] = 13.0
    assert collect("point-A", [integral], producers.verify)["events"] == 2
    invalid(
        lambda g: g["checks"].append(
            {"slot": "summary", "name": "events", "equal": True}
        ),
        "summary.events",
    )
    invalid(lambda g: g["checks"][0].update(equal=12), "summary.energy")
    invalid(lambda g: g["cross_section"].update(unit="fb"), "in pb")
    invalid(
        lambda g: g["cross_section"].update(sample="missing"), "missing cross-section"
    )
    invalid(lambda g: g["normalization"].update(filter="unknown"), "filter")
    invalid(
        lambda g: g["samples"][0]["summary"]["values"].update(seed=9),
        "differs from the producer",
    )
    with pytest.raises(ValueError, match="benchmark"):
        collect("other-point", [original], producers.verify)
    file = original["samples"][0]["events"]["file"]
    (folder / file["path"]).unlink()
    with pytest.raises(ValueError, match="Missing evidence"):
        collect("point-A", [original], producers.verify)


def test_duplicate_and_incompatible_samples(tmp_path, demo):
    _, directory, attempts = execute(tmp_path, demo)
    request = attempts["collect"][0]
    producer = Producers({"run_dir": directory, "context": request["context"]})
    (original,) = request["inputs"]["processes"]
    proofs = [producer.verify(s, s["events"]["file"]) for s in original["samples"]]

    # Isolate the mathematical checks after receipt verification.
    def invalid(edit, reason):
        proc, saved = deepcopy(original), deepcopy(proofs)
        edit(proc, saved)
        iterator = iter(saved)
        with pytest.raises(ValueError, match=reason):
            collect("point-A", [proc], lambda *_: next(iterator))

    def stream(g, _):
        g["expected"][1]["shower"] = g["samples"][1]["summary"]["values"]["shower"] = 81

    def duplicate(g, p):
        g["expected"][1]["id"] = p[1]["data"]["id"] = "left"

    invalid(stream, "Duplicate .*stream")
    invalid(duplicate, "Duplicate .*sample")
    invalid(lambda g, p: p[1]["sources"].update(template="different"), "Incompatible")
    invalid(
        lambda g, p: g["samples"][1]["events"].update(
            file=g["samples"][0]["events"]["file"]
        ),
        "Duplicate .*file",
    )
    invalid(
        lambda g, p: g["samples"][1]["summary"]["values"].pop(
            "cross_section_uncert_pb"
        ),
        "uncert_pb",
    )
    invalid(
        lambda g, p: g["samples"][0]["summary"]["values"].update(
            cross_section_pb=float("inf")
        ),
        "finite",
    )

    def conflict(g, _):
        g["cross_section"].update(verify=["banner"])
        g["samples"][0]["banner"] = {"values": {"cross_section_pb": 0.15}}

    invalid(conflict, "conflicting cross section")
    for field, bad in [
        ("min_weight", -1),
        ("max_weight", 2),
        ("weight_name", "other"),
        ("sum_weights", 0),
        ("sum_weights_squared", 5),
    ]:
        invalid(
            lambda g, p: g["samples"][1]["events"]["values"].update({field: bad}),
            "weight|range",
        )


def test_failed_shard_blocks_consumer(tmp_path, demo):
    jobs = demo["parameters"]["jobs"]
    jobs[1]["shower"] = demo["parameters"]["expected"][1]["shower"] = jobs[0]["shower"]
    result, _, attempts = execute(tmp_path, demo)
    assert result["summary"]["status"] == "failed"
    assert "Duplicate" in attempts["collect"][1]["diagnostics"][0]["message"]
    assert not attempts["collect"][1]["outputs"]
    assert "run/replay" not in attempts and "signal" not in attempts


def test_mismatched_readouts(tmp_path, demo):
    for changes, reason in [
        ({"region": "Loose"}, "SR"),
        ({"analysis": "Other"}, "Analysis"),
        ({"luminosity_fb_inverse": 20}, "Luminosity"),
    ]:
        updated = deepcopy(demo)
        updated["modules"]["signal"]["inputs"].update(changes)
        result, _, attempts = execute(tmp_path, updated)
        assert result["summary"]["failed"] == 1
        assert reason in attempts["signal"][1]["diagnostics"][0]["message"]


def test_native_record_contract(tmp_path):
    """Check the distributed project through the compiler and installed Portal registry."""
    import asyncio

    from jarvis_forge.verification import compile_target
    from jarvis_forge.verification.binding import _bind_resource
    from jarvis_forge.verification.calculator.reference import resolve
    from jarvis_forge.verification.portal_io import PortalIO

    folder = Path(__file__).resolve().parents[1] / "examples/cbs-validation"
    shutil.copytree(
        folder, tmp_path, dirs_exist_ok=True, ignore=shutil.ignore_patterns(".jforge")
    )
    from jarvis_forge.verification.plot_report import template
    from packaging.version import Version

    versions = []
    for target in ("bin/atlas.yaml", "templates/import.yaml"):
        doc = yaml.safe_load((tmp_path / target).read_text())
        versions.append(Version(doc["subject"]["version"]))
        gate = doc["cases"]["counts"]["observe"]["benchmark"]
        assert gate == {"from": "${signal.metrics}", "pointer": "/comparison/required_status", "compare": "required"}
        assert doc["cases"]["sr"]["observe"]["benchmark"]["compare"] == "record"
        assert doc["plans"][doc["default"]] == ["completeness", "counts", "sr"]
        assert doc["name"] in template(tmp_path / "report.yaml")["records"]
    assert versions[0] == versions[1]
    recipes = tmp_path / "recipes"
    generate, inspect = [
        yaml.safe_load((recipes / name).read_text())["steps"][0]
        for name in ("generate.yaml", "inspect.yaml")
    ]
    assert not inspect["command"] and inspect["output"] == generate["output"]
    draft = compile_target(tmp_path / "bin/atlas.yaml")
    resources = {item["id"]: item for item in draft["resources"]}
    for item in resources.values():
        if item["form"] == "path":
            assert _bind_resource(item, tmp_path)["status"] == "verified"
    steps = [
        next(item["value"] for item in node["inputs"] if item["port"] == "step")
        for node in draft["nodes"]
        if node["provider"] == "calculator"
    ]
    prepare, *generators, analyze = steps
    assert prepare["output"][0]["links"] == "internal"
    assert len(generators) == 5
    assert sum(step["data"]["events"] for step in generators) == 100000
    for stream in ("seed", "shower_seed"):
        assert len({step["data"][stream] for step in generators}) == len(generators)
    assert analyze["command"][0]["argv"] == ["--report", "full", "run.yaml"]
    step = generators[0]
    cards = next(slot for slot in step["input"] if slot["name"] == "cards")
    root = tmp_path / "work"
    shutil.copytree(tmp_path / resources["native_cards"]["path"], root / cards["path"])
    io = PortalIO(root)
    for output in step["output"]:
        if "against" in output:
            _, original = resolve(output, step["input"])
            values = asyncio.run(io.read(original))
            assert values and set(values) == {
                var["name"] for var in original["variables"]
            }
    launch = next(slot for slot in step["input"] if slot["name"] == "launch")
    shutil.copyfile(tmp_path / resources["launch_card"]["path"], root / "template")
    asyncio.run(io.write({**launch, "source": "template"}, step["data"]))
    assert (root / launch["path"]).is_file()
    # A mutated baseline must not silently validate against itself.
    (tmp_path / resources["native_cards"]["path"] / "unexpected").touch()
    assert (
        _bind_resource(resources["native_cards"], tmp_path)["code"] == "resource.digest"
    )


def test_import_archived_files(tmp_path, demo, monkeypatch):
    """Read saved artifacts again, with no generator or copy command in the import."""
    from jarvis_forge.verification.calculator import reader

    _, folder, attempts = execute(tmp_path, demo)
    import runpy

    script = Path(__file__).parents[1] / "tools/validation/bind_samples.py"
    helper = runpy.run_path(str(script))
    template = tmp_path / "bind.yaml"
    template.write_text(
        "parameters: {point: point-A}\ninputs: {first: {path: samples/inclusive/left/events.hepmc}}\n"
    )
    resource = helper["bind"](template, folder)["inputs"]["first"]
    assert resource["url"].startswith(folder.resolve().as_uri() + "/")
    assert len(resource["sha256"]) == 64
    template.write_text(template.read_text().replace("point-A", "another"))
    with pytest.raises(ValueError, match="Missing"):
        helper["bind"](template, folder)
    collection = attempts["collect"][1]["outputs"]["collection"]
    recipe = yaml.safe_load((tmp_path / "recipes/sample.yaml").read_text())
    step = recipe["steps"][0]
    recipe["tools"] = {}
    step["command"] = []
    step["input"] = []
    for key in ("metadata", "template"):
        recipe["inputs"].pop(key)
    demo["imports"]["inspect"] = demo["imports"].pop("sample")
    recipe["name"] = "inspect"
    for slot in step["output"]:
        key = slot["name"]
        recipe["inputs"][key] = {"type": "artifact", "kind": "file"}
        step["input"].append(
            {
                "name": key,
                "kind": "file",
                "path": slot["path"],
                "source": "${inputs." + key + "}",
            }
        )
    (tmp_path / "recipes/sample.yaml").write_text(yaml.safe_dump(recipe))
    modules = demo["modules"]
    modules.pop("generate")
    (group,) = modules["collect"]["inputs"]["processes"]
    group["samples"] = []
    group.pop("shared_inputs")
    for i, row in enumerate(collection["groups"][0]["samples"]):
        name = row["id"]
        args = {
            "point": "${parameters.point}",
            "process": "${parameters.process}",
            "sample": f"${{parameters.jobs[{i}]}}",
        }
        for slot, evidence in row["evidence"].items():
            handle = evidence["file"]
            alias = name + "_" + slot
            path = "cards/" + alias
            shutil.copyfile(folder / handle["path"], tmp_path / path)
            demo["inputs"][alias] = {"path": path, "sha256": handle["sha256"]}
            args[slot] = "${inputs." + alias + "}"
        modules[name] = {"type": "inspect", "inputs": args}
        group["samples"].append("${" + name + ".sample}")
    monkeypatch.setattr(reader, "WORKER_BYTES", 0)
    result, imported, after = execute(tmp_path, demo)
    assert result["summary"]["status"] == "reported", [
        v[1]["diagnostics"] for v in after.values()
    ]
    fresh = after["collect"][1]["outputs"]["collection"]["groups"][0]
    assert fresh["cross_section"] == collection["groups"][0]["cross_section"]
    for before, current in zip(
        collection["groups"][0]["samples"], fresh["samples"], strict=True
    ):
        assert current["file"]["sha256"] == before["file"]["sha256"]
        assert not current["producer"]["tools"]
        assert current["weights"] == before["weights"]
        assert current["streams"] == before["streams"]
    commands = [
        json.loads(p.read_text())
        for p in imported.glob("modules/*/*/commands/*/command.json")
    ]
    assert commands and all(cmd["instance"] == "run/replay" for cmd in commands)


def test_accounting_and_units():
    from jarvis_forge.verification.event_samples import (
        audit_run,
        weights,
        cross_section,
    )

    policy = {"name": "w", "require": "signed"}
    a = dict(
        weight_name="w",
        events=3,
        min_weight=-1,
        max_weight=2,
        sum_weights=2,
        sum_weights_squared=6,
    )
    assert weights(a, policy)["sum_weights"] == 2
    with pytest.raises(ValueError):
        weights(a, {**policy, "require": "positive"})
    with pytest.raises(ValueError):
        weights({**a, "sum_weights_squared": 7}, policy)
    xs = cross_section(
        {"f": {"values": {"cross_section_fb": 2, "cross_section_uncert_fb": 0.2}}},
        {"source": "f", "sample": "a", "unit": "fb"},
    )
    assert xs["pb"] == 0.002 and xs["uncert_pb"] == 0.0002
    same = {"first": {"values": {"cross_section_fb": 350, "cross_section_uncert_fb": 1}},
            "second": {"values": {"cross_section_nb": 0.00035, "cross_section_uncert_nb": 0.000001}}}
    policy = {"sample": "first", "source": "first", "unit": "auto", "verify": ["second"]}
    assert cross_section(same, policy)["pb"] == 0.35
    same["second"]["values"]["cross_section_uncert_nb"] *= 2
    with pytest.raises(ValueError, match="conflicting uncertainty"):
        cross_section(same, policy)
    collection = dict(events=6, groups=[])
    run = dict(
        n_events=6,
        status="complete",
        weight_normalization="process_sigma_over_sum_nominal_weights",
        colliders=[dict(name="col", n_events=6, n_files=2, cross_section_fb=8.0)],
        processes=[],
        input_files=[],
    )
    for name, sigma in (("one", 2.0), ("two", 6.0)):
        scale = (6 / 2) * sigma / 8
        collection["groups"].append(
            dict(
                name=name,
                cross_section=dict(pb=sigma / 1000, uncert_pb=0.0002),
                samples=[dict(file={"sha256": name}, events=3, weights=a)],
            )
        )
        common = dict(collider="col", n_events=3, sum_weights=2.0, sum_weights2=6.0)
        run["processes"].append(
            dict(
                name=name,
                **common,
                cross_section_fb=sigma,
                cross_section_uncert_fb=0.2,
                normalized_sum_weights=2 * scale,
                normalized_sum_weights2=6 * scale**2,
            )
        )
        run["input_files"].append(
            dict(
                file=name,
                process=name,
                nominal_name="w",
                **common,
                process_cross_section_fb=sigma,
                process_cross_section_uncert_fb=0.2,
                weight_scale=scale,
            )
        )
    handles = {"one": "one", "two": "two"}
    run["input_files"].reverse()
    assert audit_run(collection, run, handles)["cross_section_fb"] == 8
    with pytest.raises(ValueError, match="Repeated"):
        audit_run(collection, run, dict(one="two", two="two"))
    run["processes"][0]["normalized_sum_weights2"] += 0.1
    with pytest.raises(ValueError, match="normalized_sum_weights2"):
        audit_run(collection, run, handles)


def test_physical_reference_boundary():
    from jarvis_forge.verification.event_comparison import compare, scalar

    point = dict(
        analysis="Example", point="point-A", region="A", luminosity_fb_inverse=139
    )
    entries = dict(
        regions="analyses.Example.signal_regions",
        cutflows="analyses.Example.cutflows",
        histograms="analyses.Example.histograms.1d",
    )
    signal = dict(point, **{"yield": 2, "yield_error": 0.3})
    values = dict(
        cutflows=[
            {
                "name": "flow",
                "cuts": [{"cut_name": "x", "parent": -1, "yield": 2, "mc_stat": 0.2}],
            }
        ],
        histograms=[
            dict(
                name="p",
                bins=[dict(x_low=0, x_high=1, count=2, error=0.3)],
                underflow=0,
                overflow=0,
            )
        ],
    )
    row = {"value": 2, "rtol": 0.01}
    ref = dict(
        point,
        source="paper",
        items=[
            dict(id="y", kind="yield", unit="events", locator="Table", reference=row),
            dict(
                id="sel",
                kind="cutflow",
                name="flow",
                unit="events",
                locator="Table",
                rows=[dict(axis=["x", -1], reference=row)],
            ),
            dict(
                id="bins",
                kind="histogram",
                name="p",
                unit="events",
                locator="Figure",
                rows=[dict(axis=[0, 1], reference=row)],
            ),
        ],
    )
    assert compare(signal, values, entries, ref)["status"] == "passed"
    missing = compare(signal, {**values, "cutflows": []}, entries, ref)
    assert missing["status"] == "missing"
    assert "rows" not in missing["items"][1]
    assert scalar(1, dict(value=0))["ratio"] is None
    assert scalar(1, dict(value=1, approximate=True, atol=0))["status"] == "reported"
    assert scalar(1, dict(value=0, atol=0))["status"] == "failed"
    with pytest.raises(ValueError, match="benchmark"):
        compare(signal, values, entries, {**ref, "point": "another"})
    values["histograms"][0]["bins"][0]["x_high"] = 2
    mismatched = compare(signal, values, entries, ref)
    assert mismatched["status"] == "incompatible"
    assert "rows" not in mismatched["items"][2]
    signal["yield"] = 1
    assert compare(signal, values, entries, ref)["status"] == "failed"


@pytest.mark.parametrize("card", ["bin/atlas.yaml", "templates/import.yaml"])
def test_shipped_benchmark_can_pass_and_fail(card):
    """The gate of the distributed card reacts to its counts. Known gaps stay visible beside it."""
    from jarvis_forge.verification.event_comparison import compare

    folder = Path(__file__).resolve().parents[1] / "examples/cbs-validation"
    ref = yaml.safe_load((folder / card).read_text())["parameters"]["benchmark"]
    prefix = "analyses." + ref["analysis"]
    entries = dict(regions=prefix + ".signal_regions", cutflows=prefix + ".cutflows",
                   histograms=prefix + ".histograms.1d")
    signal = {**{k: ref[k] for k in ("analysis", "point", "region", "luminosity_fb_inverse")},
              "efficiency": 0.007, "efficiency_error_fixed_normalization": 0.0001, "yield": 33, "yield_error": 1}
    counts = {i["kind"]: i["reference"]["value"] for i in ref["items"] if i.get("required")}
    assert counts.keys() == {"n_obs", "n_bkg", "n_bkg_err"}
    values = dict(regions={"SR": counts}, cutflows=[], histograms=[])
    result = compare(signal, values, entries, ref)
    assert result["required_status"] == "passed" and result["status"] == "missing"
    # Every required item is comparable and bounded, so the gate cannot fail by construction.
    assert {i["id"]: i["status"] for i in result["items"] if not i.get("required")} == {
        "efficiency": "reported", "signal": "incompatible", "selection": "missing", "mass": "missing"}
    for name in counts:
        values["regions"] = {"SR": {**counts, name: counts[name] + 1}}
        assert compare(signal, values, entries, ref)["required_status"] == "failed"
    values["regions"] = {"SR": counts}
    # A gap in a required item is never a pass, and an unmarked benchmark has no gate.
    marked = {**ref, "items": [{**i, "required": True} for i in ref["items"]]}
    assert compare(signal, values, entries, marked)["required_status"] == "missing"
    plain = {**ref, "items": [{k: v for k, v in i.items() if k != "required"} for i in ref["items"]]}
    assert "required_status" not in compare(signal, values, entries, plain)
    with pytest.raises(ValueError, match="required"):
        compare(signal, values, entries, {**ref, "items": [{**ref["items"][0], "required": "yes"}]})


def test_report_from_event_receipts(tmp_path, demo):
    from jarvis_forge.verification import library, plot_report

    # Synthetic fixture corresponding to the two staged files in the demo.
    files = [
        dict(
            file=f".bindings/{i}/events.hepmc",
            process="inclusive",
            collider="C",
            n_events=1,
            sum_weights=1,
            sum_weights2=1,
            weight_scale=1,
            nominal_name="Weight",
            process_cross_section_fb=100,
            process_cross_section_uncert_fb=10,
        )
        for i in range(2)
    ]
    run = dict(
        status="complete",
        weight_normalization="process_sigma_over_sum_nominal_weights",
        n_events=2,
        input_files=files,
        colliders=[dict(name="C", n_events=2, n_files=2, cross_section_fb=100)],
        processes=[
            dict(
                name="inclusive",
                collider="C",
                n_events=2,
                sum_weights=2,
                sum_weights2=2,
                normalized_sum_weights=2,
                normalized_sum_weights2=2,
                cross_section_fb=100,
                cross_section_uncert_fb=10,
            )
        ],
    )
    fixture = {
        "run": run,
        "analyses": {
            "Example": {
                "luminosity": 10,
                "signal_regions": {
                    "Tight": {"n_sig_scaled": 100, "n_sig_scaled_err": 8}
                },
            }
        },
    }
    (tmp_path / "cards/result.json").write_text(json.dumps(fixture))
    demo["parameters"]["readout"].append(dict(name="accounting", entry="run"))
    ref = dict(
        point="point-A",
        region="Tight",
        analysis="Example",
        luminosity_fb_inverse=10,
        source="Synthetic test",
        items=[
            dict(
                id="signal",
                kind="yield",
                unit="events",
                locator="Fixture",
                reference=dict(value=100, atol=0),
            )
        ],
    )
    demo["modules"]["signal"]["inputs"].update(run_field="accounting", benchmark=ref)
    result, folder, attempts = execute(tmp_path, demo)
    assert result["summary"]["status"] == "reported", [
        v[1]["diagnostics"] for v in attempts.values()
    ]
    assert (
        attempts["signal"][1]["outputs"]["metrics"]["comparison"]["status"] == "passed"
    )
    view = library._record_report(result)
    spec = dict(
        case="sr",
        step="signal",
        description="A fixture",
        production="Replay",
        selection="Tight",
    )
    style = dict(title="Signals", records={demo["name"]: dict(signal=spec)})
    card = plot_report._report_card(folder, view, style, [])
    assert [p["title"] for p in card["pages"]] == [
        "Analysis and event samples",
        "Event accounting",
        "Signal region results",
    ]
    assert "Physical comparison" in json.dumps(card)
    assert "Largest |pull|" in json.dumps(card)
    assert plot_report._report_card(folder, view, style, []) == card
    demo["cases"]["sr"]["observe"]["agreement"] = {
        "from": "${signal.metrics}", "pointer": "/comparison/status", "compare": "required"
    }
    for value, status in [(33, "failed"), (100, "passed")]:
        ref["items"][0]["reference"]["value"] = value
        checked, archived, _ = execute(tmp_path, demo)
        assert checked["summary"]["status"] == status
        case = next(x for x in checked["cases"] if x["case"] == "sr")
        assert case["execution"] == "succeeded" and case["verdict"] == status
        assert case["assertions"][0]["actual"] == status
        if status == "failed":
            assert case["error"]["code"] == "case.comparison"
        assert read_result(archived) == checked
    # A gate without any required item is missing, not passed.
    demo["cases"]["sr"]["observe"]["agreement"]["pointer"] = "/comparison/required_status"
    assert execute(tmp_path, demo)[0]["summary"]["status"] == "failed"
    ref["items"][0]["required"] = True
    assert execute(tmp_path, demo)[0]["summary"]["status"] == "passed"


def test_shared_tolerances():
    """The same declared rule has one meaning in all entry points."""
    from jarvis_forge import bench, bench_cards
    from jarvis_forge.storage import ForgeError
    from jarvis_forge.verification.calculator.reference import matches
    from jarvis_forge.verification.comparison import compare_value, expected_assertion
    from jarvis_forge.verification.event_comparison import scalar

    for strategy, expected, limit in [("all", "failed", 1), ("any", "failed", 1), ("sum", "passed", 2)]:
        rule = dict(abs=1, rel=0.001, combine=strategy)
        bench_cards._tolerance(rule, "test")
        a = bench.judge(1001.5, 1000, None, None, rule)
        b = compare_value(dict(value=1000), dict(value=1001.5), policy=rule)
        c = scalar(1001.5, dict(value=1000, atol=1, rtol=0.001, combine=strategy))
        d = expected_assertion("x", dict(value=1001.5, compare=dict(rule, value=1000, revision="1")))
        assert a["status"] == b["verdict"] == c["status"] == d["verdict"] == expected
        for row in (a, b, c, d):
            assert row["combine"] == strategy and row["limit"] == limit
    for combine, expected in [("all", "failed"), ("any", "passed"), ("sum", "passed")]:
        assert scalar(1000.5, dict(value=1000, atol=0.1, rtol=0.01, combine=combine))["status"] == expected
    # Legacy meanings must survive an upgrade.
    assert bench.judge(1000.5, 1000, None, None, dict(abs=0.1, rel=0.01))["combine"] == "all"
    assert compare_value(dict(value=1), dict(value=1), policy=dict(abs=0))["combine"] == "any"
    assert scalar(1, dict(value=1, rtol=0))["combine"] == "sum"
    assert matches(0.3, 0.33, {"rtol": 0.1})
    assert scalar(0.4, dict(value=0.3, atol=0.1))["status"] == "passed"
    assert scalar(1, dict(value=0, atol=1, rtol=1, combine="all"))["status"] == "failed"
    for bad in (float("nan"), float("inf"), -float("inf"), True):
        assert bench.judge(bad, 1, None, None, {"abs": 1})["status"] == "failed"
        assert compare_value(dict(value=1), dict(value=bad), policy={"abs": 1})["verdict"] == "incomparable"
        with pytest.raises(ValueError):
            scalar(1, dict(value=1, rtol=bad))
        with pytest.raises(ForgeError):
            bench_cards._tolerance({"abs": bad}, "test")
    for rule in (dict(combine="sum"), dict(abs=1, combine="bad"), dict(rel=-1)):
        with pytest.raises(ForgeError):
            bench_cards._tolerance(rule, "test")
        assert compare_value(dict(value=1), dict(value=1), policy=rule)["verdict"] == "incomparable"


def test_required_observations():
    """A producer's status is data until an observation explicitly requires it."""
    from jarvis_forge.verification.observers import evaluate

    for state in ("passed", "missing", "failed", "incompatible", "reported", "unknown", True, None):
        obs = dict(value=state, missing=state is None, compare="required")
        assertions = []
        verdict, cause = evaluate("succeeded", assertions, "complete", {"value": obs}, False)
        assert assertions[0]["actual"] == state
        if state == "passed":
            assert (verdict, cause) == ("passed", None)
        else:
            assert verdict == "failed" and cause["code"] == "case.comparison"
            assert not assertions[0]["passed"]
    assert evaluate("succeeded", [], "complete", {"v": dict(value="failed", compare="record")}, False) == ("reported", None)


def test_process_consistency():
    """The diagnostic is independent of ordering and of the normalization sample."""
    import math

    from jarvis_forge.verification.consistency import independent

    estimates = [(10, 1), (12, 2), (11, 1)]
    result = independent(estimates, max_pull=5)
    assert result["mean"] == pytest.approx(10 + 2 / 3)
    assert result["chi2"] == pytest.approx(1)
    assert result["ndof"] == 2
    for i, (value, error) in enumerate(estimates):
        others = estimates[:i] + estimates[i+1:]
        total = sum(1 / e**2 for _, e in others)
        mean = sum(x / e**2 for x, e in others) / total
        assert result["pulls"][i] == pytest.approx((value - mean) / math.sqrt(error**2 + 1/total))
    reverse = independent(estimates[::-1], max_pull=5)
    assert result["pulls"] == reverse["pulls"][::-1]
    assert result["chi2"] == reverse["chi2"]
    assert independent([(1, 0)], max_pull=5)["status"] == "not_applicable"
    assert independent([(1, 3), (26, 4)], max_pull=5)["status"] == "passed"
    assert independent([(1, 3), (26.01, 4)], max_pull=5)["status"] == "failed"
    assert independent([(1, 1e-120), (9, 1)], max_pull=5)["status"] == "failed"
    # Comparing only to a very imprecise selected shard would miss the conflict.
    assert independent([(1, 1000), (1, 0.01), (2, 0.01)], max_pull=5)["status"] == "failed"
    for invalid in (0, -1, True, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            independent([(1, invalid), (1, 1)], max_pull=5)
        with pytest.raises(ValueError):
            independent(estimates, max_pull=invalid)


def test_cross_section_conflict_stops_publication(tmp_path, demo):
    """A bad nonselected shard must block consumers and preserve failure evidence."""
    demo["parameters"]["jobs"][0]["pb"] = 110
    result, folder, attempts = execute(tmp_path, demo)
    assert result["summary"]["status"] == "failed"
    assert "run/replay" not in attempts and "signal" not in attempts
    assert not attempts["collect"][1]["outputs"]
    assert "conflicting cross sections" in attempts["collect"][1]["diagnostics"][0]["message"]
    path, = folder.glob("modules/*/*/work/consistency.json")
    check = json.loads(path.read_text())["consistency"]
    assert check["status"] == "failed" and check["ndof"] == 1
    assert check["chi2"] > check["max_pull"] ** 2
    assert [r["pb"] for r in check["samples"]] == [110, 0.1]
    assert str(path.relative_to(folder)) in result["artifacts"]


def test_normalized_units_and_loss_budget(tmp_path, demo):
    """Readout units must match and every lost event must be declared and accounted for."""
    _, folder, attempts = execute(tmp_path, demo)
    request = attempts["collect"][0]
    origin = request["inputs"]["processes"][0]
    producer = Producers({"run_dir": folder, "context": request["context"]})
    proofs = [producer.verify(s, s["events"]["file"]) for s in origin["samples"]]

    def check(group):
        # Mutate only after the fixture receipts have been independently checked.
        saved = iter(proofs)
        return collect("point-A", [group], lambda *_: next(saved))["collection"]["groups"][0]

    group = deepcopy(origin)
    first = group["samples"][0]["summary"]["values"]
    first["cross_section_fb"] = 110
    with pytest.raises(ValueError, match="one cross section"):
        check(group)
    del first["cross_section_pb"]
    group["cross_section"]["unit"] = "auto"
    with pytest.raises(ValueError, match="different unit"):
        check(group)
    del first["cross_section_uncert_pb"]
    first["cross_section_uncert_fb"] = 10
    mixed = check(group)
    assert mixed["consistency"]["chi2"] == pytest.approx(0.5)
    assert mixed["cross_section"]["pb"] == 0.1
    assert mixed["samples"][0]["cross_section"]["input_unit"] == "fb"
    group["cross_section"]["sample"] = "left"
    selected = check(group)
    assert selected["consistency"] == mixed["consistency"]
    assert selected["cross_section"]["pb"] == 0.11
    group["cross_section"]["max_pull"] = 0.5
    with pytest.raises(ValueError, match="conflicting"):
        check(group)

    group = deepcopy(origin)
    first = group["expected"][0]
    first["events"] = group["samples"][0]["summary"]["values"]["events"] = 3
    with pytest.raises(ValueError, match="Unaccounted event loss"):
        check(group)
    first["retained"] = 1
    with pytest.raises(ValueError, match="filter-inclusive"):
        check(group)
    group["normalization"]["filter"] = "included"
    approved = check(group)
    assert approved["samples"][0]["lost"] == 2 and approved["cross_section"]["pb"] == 0.1
    for invalid in (None, True, 0, 2, 4):
        first["retained"] = invalid
        with pytest.raises(ValueError):
            check(group)
    first.pop("retained")
    with pytest.raises(ValueError, match="Unaccounted"):
        check(group)
