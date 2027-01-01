"""Regression tests for the A1 review findings.

Each test builds a temporary project from embedded YAML. Nothing is installed,
executed, downloaded or read from Jarvis-Books.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

import pytest

from jarvis_forge.verification import Limits, VerificationError, compile_target
from jarvis_forge.verification.yamlutil import load_yaml_bytes
from verification_examples import ARITHMETIC_RECORD, write_arithmetic, write_atlas, write_text


def _fail(target, **kwargs) -> list:
    with pytest.raises(VerificationError) as caught:
        compile_target(target, **kwargs)
    return list(caught.value.diagnostics)


def _codes(target, **kwargs) -> set[str]:
    return {item.code for item in _fail(target, **kwargs)}


def _node(plan, path):
    return next(item for item in plan["nodes"] if item["path"] == path)


def _input(plan, path, port):
    return next(item for item in _node(plan, path)["inputs"] if item["port"] == port)


def _boundary_input(plan, path, port):
    boundary = next(item for item in plan["boundaries"] if item["path"] == path)
    return next(item for item in boundary["inputs"] if item["port"] == port)


def _unescape(part: str) -> str:
    return part.replace("~1", "/").replace("~0", "~")


def _walk(value, pointer: str):
    if pointer == "":
        return value
    current = value
    for part in pointer.split("/")[1:]:
        part = _unescape(part)
        current = current[int(part)] if isinstance(current, list) else current[part]
    return current


def _assign(value, pointer: str, replacement):
    parts = pointer.split("/")[1:]
    current = value
    for part in parts[:-1]:
        part = _unescape(part)
        current = current[int(part)] if isinstance(current, list) else current[part]
    last = _unescape(parts[-1])
    if isinstance(current, list):
        current[int(last)] = replacement
    else:
        current[last] = replacement


def _restore(value, bindings, lookup):
    result = copy.deepcopy(value)
    for binding in bindings:
        _assign(result, binding["pointer"], lookup(binding["ref"]))
    return result


def _reseal(document):
    body = {key: value for key, value in document.items() if key != "digest"}
    sealed = dict(document)
    sealed["digest"] = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    return sealed


def _record(name, body, modules, cases, plans):
    return (
        "schema_version: 1\n"
        "kind: record\n"
        f"name: {name}\n"
        "revision: \"1\"\n"
        f"title: {name}\n"
        "default: daily\n"
        "subject: {id: runtime, kind: command, name: python3}\n"
        f"{body}"
        "modules:\n"
        f"{modules}"
        "cases:\n"
        f"{cases}"
        "plans:\n"
        f"{plans}"
    )


def test_composite_calls_share_the_leaf_input_contract(tmp_path):
    root = write_atlas(tmp_path / "cbs")
    record = root / "bin" / "atlas.yaml"
    original = record.read_text()
    record.write_text(original.replace('      seed: "${parameters.seed_w}"\n', "", 1))
    missing = _fail(record, plan="physics")
    seed = next(item for item in missing if item.code == "graph.type" and "seed" in item.message)
    assert seed.location is not None and seed.location.pointer.startswith("/modules/w")
    assert any(item.path == "modules/generate-events.yaml" and item.pointer == "/inputs/seed" for item in seed.related)

    record.write_text(original.replace(
        '      seed: "${parameters.seed_w}"\n',
        '      seed: "${parameters.seed_w}"\n      bonus: 1\n',
        1,
    ))
    unknown = _fail(record, plan="physics")
    bonus = next(item for item in unknown if item.code == "graph.unknown-port" and "bonus" in item.message)
    assert bonus.location is not None and bonus.location.pointer == "/modules/w/inputs/bonus"
    assert any(item.path == "modules/generate-events.yaml" for item in bonus.related)

    write_text(
        tmp_path,
        "modules/gate.yaml",
        "schema_version: 1\nkind: module\nname: gate\nrevision: \"1\"\n"
        "inputs:\n"
        "  scale: {type: integer, required: false, default: 5}\n"
        "  flag: {type: boolean, required: false, default: false}\n"
        "  tags: {type: array, required: false, default: [], items: {type: string}}\n"
        "  note: {type: string, required: false}\n"
        "  hole: {type: integer, required: false, nullable: true}\n"
        "modules:\n"
        "  sink:\n    type: python.call\n"
        "    inputs:\n      function: pkg.id\n"
        "      args: [\"${inputs.scale}\", \"${inputs.flag}\", \"${inputs.tags}\", \"${inputs.hole}\"]\n"
        "outputs:\n  result: {type: json, from: \"${sink.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/gate.yaml",
        _record(
            "gate-case",
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  omitted:\n    type: gate\n    inputs: {hole: null}\n"
            "  given:\n    type: gate\n"
            "    inputs: {scale: 0, flag: false, tags: [], hole: 0}\n"
            "  sink:\n    type: python.call\n"
            "    inputs:\n      function: pkg.sink\n"
            "      args: [\"${omitted.result}\", \"${given.result}\"]\n",
            "  one: {title: Gate, target: sink}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    plan = compile_target(tmp_path / "bin" / "gate.yaml", plan="check")
    assert _input(plan, "omitted/sink", "args")["value"] == [5, False, [], None]
    assert _input(plan, "given/sink", "args")["value"] == [0, False, [], 0]
    omitted_ports = {item["port"] for item in next(item for item in plan["boundaries"] if item["path"] == "omitted")["inputs"]}
    assert "note" not in omitted_ports
    assert "scale" in omitted_ports
    assert _boundary_input(plan, "omitted", "flag")["origin"] == "default"
    assert _boundary_input(plan, "given", "flag")["origin"] == "literal"
    assert _boundary_input(plan, "given", "scale")["value"] == 0
    assert _boundary_input(plan, "given", "flag")["value"] is False
    assert _boundary_input(plan, "given", "tags")["value"] == []

    write_text(
        tmp_path,
        "bin/open.yaml",
        _record(
            "open-case",
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  box:\n    type: gate\n    inputs: {hole: null}\n",
            "  one: {title: Open, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    module = (tmp_path / "modules" / "gate.yaml").read_text().replace(
        'args: ["${inputs.scale}", "${inputs.flag}", "${inputs.tags}", "${inputs.hole}"]',
        'args: ["${inputs.note}"]',
    )
    (tmp_path / "modules" / "gate.yaml").write_text(module)
    unresolved = _fail(tmp_path / "bin" / "open.yaml", plan="check")
    assert any(item.code == "reference.invalid" and "note" in item.message for item in unresolved)
    assert all(item.code != "plan.internal" for item in unresolved)

    (tmp_path / "modules" / "gate.yaml").write_text(
        "schema_version: 1\nkind: module\nname: gate\nrevision: \"1\"\n"
        "inputs:\n  scale: {type: integer, required: false, default: 5}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.scale}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${sink.result}\"}\n"
    )
    write_text(
        tmp_path,
        "bin/null.yaml",
        _record(
            "null-case",
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  box:\n    type: gate\n    inputs: {scale: null}\n",
            "  one: {title: \"Null\", target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    assert "graph.type" in _codes(tmp_path / "bin" / "null.yaml", plan="check")


def test_nested_formals_resolve_one_scope_at_a_time(tmp_path):
    write_text(
        tmp_path,
        "modules/core.yaml",
        "schema_version: 1\nkind: module\nname: core\nrevision: \"1\"\n"
        "tools:\n  runtime: {capability: python-interpreter, required: false}\n"
        "inputs:\n  x: {type: json}\n"
        "modules:\n"
        "  work:\n    type: python.call\n    uses: {python: runtime}\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.x}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${work.result}\"}\n",
    )
    write_text(
        tmp_path,
        "modules/wrap.yaml",
        "schema_version: 1\nkind: module\nname: wrap\nrevision: \"1\"\n"
        "imports:\n  core: {path: modules/core.yaml, revision: \"1\"}\n"
        "tools:\n  engine: {capability: python-interpreter, required: false}\n"
        "inputs:\n  x: {type: json}\n"
        "modules:\n"
        "  inner:\n    type: core\n    uses: {runtime: engine}\n"
        "    inputs: {x: \"${inputs.x}\"}\n"
        "outputs:\n  result: {type: json, from: \"${inner.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/same.yaml",
        _record(
            "same",
            "imports:\n  wrap: {path: modules/wrap.yaml, revision: \"1\"}\n",
            "  src:\n    type: python.call\n    inputs: {function: pkg.src, args: [7]}\n"
            "  box:\n    type: wrap\n    uses: {engine: subject}\n"
            "    inputs: {x: \"${src.result}\"}\n"
            "  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.sink, args: [\"${box.result}\"]}\n",
            "  one: {title: Same, target: sink}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    same = compile_target(tmp_path / "bin" / "same.yaml", plan="check")
    assert _input(same, "box/inner/work", "args")["bindings"][0]["ref"].endswith("src.result")
    assert _node(same, "box/inner/work")["uses"][0]["tool"] == "runtime"
    assert any(edge["source"].endswith("src") and edge["target"].endswith("work") and edge["pointer"] == "/0"
               for edge in same["edges"])
    assert {item["source_port"] for item in same["output_maps"]} == {"result"}

    wrap = (tmp_path / "modules" / "wrap.yaml").read_text().replace("inputs:\n  x: {type: json}\n", "inputs:\n  val: {type: json}\n")
    wrap = wrap.replace('inputs: {x: "${inputs.x}"}', 'inputs: {x: "${inputs.val}"}')
    (tmp_path / "modules" / "wrap.yaml").write_text(wrap)
    text = (tmp_path / "bin" / "same.yaml").read_text().replace('inputs: {x: "${src.result}"}', 'inputs: {val: "${src.result}"}')
    (tmp_path / "bin" / "same.yaml").write_text(text)
    renamed = compile_target(tmp_path / "bin" / "same.yaml", plan="check")
    assert _input(renamed, "box/inner/work", "args")["bindings"][0]["ref"].endswith("src.result")
    assert any(edge["source"].endswith("src") and edge["target"].endswith("work") for edge in renamed["edges"])
    assert "src" in renamed["order"]

    write_text(
        tmp_path,
        "bin/flat.yaml",
        _record(
            "flat",
            "",
            "  src:\n    type: python.call\n    uses: {python: subject}\n"
            "    inputs: {function: pkg.src, args: [7]}\n"
            "  work:\n    type: python.call\n    uses: {python: subject}\n"
            "    inputs: {function: pkg.id, args: [\"${src.result}\"]}\n"
            "  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.sink, args: [\"${work.result}\"]}\n",
            "  one: {title: Flat, target: sink}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    flat = compile_target(tmp_path / "bin" / "flat.yaml", plan="check")
    assert _input(flat, "work", "function")["value"] == _input(renamed, "box/inner/work", "function")["value"]
    assert _node(flat, "work")["uses"][0]["tool"] == _node(renamed, "box/inner/work")["uses"][0]["tool"]
    assert _input(flat, "sink", "args")["bindings"][0]["ref"].endswith("result")
    assert _input(renamed, "sink", "args")["bindings"][0]["ref"].endswith("result")

    write_text(
        tmp_path,
        "bin/twins.yaml",
        _record(
            "twins",
            "imports:\n  wrap: {path: modules/wrap.yaml, revision: \"1\"}\n",
            "  left:\n    type: wrap\n    uses: {engine: subject}\n    inputs: {val: 1}\n"
            "  right:\n    type: wrap\n    uses: {engine: subject}\n    inputs: {val: 2}\n"
            "  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.sink, args: [\"${left.result}\", \"${right.result}\"]}\n",
            "  one: {title: Twins, target: sink}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    twins = compile_target(tmp_path / "bin" / "twins.yaml", plan="check")
    assert _input(twins, "left/inner/work", "args")["value"] == [1]
    assert _input(twins, "right/inner/work", "args")["value"] == [2]
    assert _input(twins, "left/inner/work", "args")["value"] != _input(twins, "right/inner/work", "args")["value"]

    write_text(
        tmp_path,
        "modules/loop.yaml",
        "schema_version: 1\nkind: module\nname: loop\nrevision: \"1\"\n"
        "imports:\n  loop: {path: modules/loop.yaml, revision: \"1\"}\n"
        "inputs: {x: {type: json}}\n"
        "modules:\n  inner:\n    type: loop\n    inputs: {x: \"${inputs.x}\"}\n"
        "outputs:\n  result: {type: json, from: \"${inner.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/loop.yaml",
        _record(
            "loop-case",
            "imports:\n  loop: {path: modules/loop.yaml, revision: \"1\"}\n",
            "  box:\n    type: loop\n    inputs: {x: 1}\n",
            "  one: {title: Loop, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    assert "graph.import-cycle" in _codes(tmp_path / "bin" / "loop.yaml", plan="check")


def test_each_variant_keeps_its_own_bindings(tmp_path):
    root = write_atlas(tmp_path / "cbs")
    record = root / "bin" / "atlas.yaml"
    record.write_text(record.read_text().replace(
        "    title: Measure ATLAS SR yield and efficiency from W and Z\n",
        "    title: Measure ATLAS SR yield and efficiency from W and Z\n    repeat: 2\n",
    ))
    plan = compile_target(record, plan="physics")
    variants = plan["cases"][0]["variants"]
    assert [item["key"] for item in variants] == ["repeat=1", "repeat=2"]
    assert len({item["target"] for item in variants}) == 2
    assert len({item["observe"][0]["from"] for item in variants}) == 2
    assert len({item["evidence"][0]["ref"] for item in variants}) == 2
    assert all(item["observe"][0]["from"].startswith(item["target"]) for item in variants)
    assert all("w@repeat=" in item["evidence"][0]["ref"] for item in variants)
    vias = {edge["via"] for edge in plan["edges"] if edge.get("via", "").startswith("w")}
    assert vias == {"w@repeat=1", "w@repeat=2"}
    maps = {item["boundary"] for item in plan["output_maps"] if item["port"] == "sample" and item["boundary"].startswith("w")}
    assert maps == {"w@repeat=1", "w@repeat=2"}
    assert _input(plan, "w/prepare@repeat=1", "seed")["value"] == 4242
    assert _input(plan, "w/prepare@repeat=2", "seed")["value"] == 4242
    assert _input(plan, "z/prepare@repeat=1", "seed")["value"] == 4243
    record.write_text(record.read_text().replace("seed_w: 4242", "seed_w: 9999"))
    changed = compile_target(record, plan="physics")
    assert _input(changed, "w/prepare@repeat=1", "seed")["value"] == 9999
    assert _input(changed, "w/prepare@repeat=2", "seed")["value"] == 9999
    assert _input(changed, "z/prepare@repeat=1", "seed")["value"] == 4243
    assert _input(changed, "z/prepare@repeat=2", "seed")["value"] == 4243

    write_text(
        tmp_path,
        "modules/hold.yaml",
        "schema_version: 1\nkind: module\nname: hold\nrevision: \"1\"\n"
        "inputs:\n  value: {type: json}\n  factor: {type: integer}\n"
        "modules:\n  work:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.value}\", \"${inputs.factor}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${work.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/grid.yaml",
        _record(
            "grid",
            "imports:\n  hold: {path: modules/hold.yaml, revision: \"1\"}\n",
            "  src:\n    type: python.call\n    inputs: {function: pkg.src, args: [1]}\n"
            "  box:\n    type: hold\n"
            "    inputs: {value: \"${src.result}\", factor: \"${matrix.factor}\"}\n"
            "  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.sink, args: [\"${box.result}\"]}\n",
            "  one:\n    title: Grid\n    target: sink\n    matrix: {factor: [1, 2]}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    grid = compile_target(tmp_path / "bin" / "grid.yaml", plan="check")
    assert [item["path"] for item in grid["nodes"]].count("src") == 1
    assert _input(grid, "box/work@factor=1", "args")["value"][1] == 1
    assert _input(grid, "box/work@factor=2", "args")["value"][1] == 2
    assert {edge["via"] for edge in grid["edges"] if edge["target"].startswith("box/work")} == {"box@factor=1", "box@factor=2"}
    write_text(
        tmp_path,
        "bin/both.yaml",
        _record(
            "both",
            "imports:\n  hold: {path: modules/hold.yaml, revision: \"1\"}\n",
            "  box:\n    type: hold\n    inputs: {value: 3, factor: \"${matrix.factor}\"}\n",
            "  one:\n    title: Both\n    target: box\n    matrix: {factor: [4, 5]}\n    repeat: 2\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    both = compile_target(tmp_path / "bin" / "both.yaml", plan="check")
    keys = [item["key"] for item in both["cases"][0]["variants"]]
    assert keys == ["repeat=1,factor=4", "repeat=2,factor=4", "repeat=1,factor=5", "repeat=2,factor=5"]
    assert _input(both, "box/work@repeat=2,factor=5", "args")["value"] == [3, 5]
    assert _input(both, "box/work@repeat=1,factor=4", "args")["value"] == [3, 4]
    assert len({item["target"] for item in both["cases"][0]["variants"]}) == 4


def test_mixed_inputs_survive_a_json_round_trip(tmp_path):
    write_text(
        tmp_path,
        "bin/mixed.yaml",
        "schema_version: 1\nkind: record\nname: mixed\nrevision: \"1\"\ntitle: Mixed\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n"
        "  source:\n    type: python.call\n    inputs: {function: pkg.source, args: [1]}\n"
        "  sink:\n    type: python.call\n"
        "    inputs:\n      function: pkg.sink\n"
        "      args: [\"${source.result}\", 7, false]\n"
        "      kwargs:\n        nested:\n          flag: false\n"
        "          item: \"${source.result}\"\n"
        "          empty: []\n          blank: {}\n          hole: null\n"
        "          a/b: 1\n          a~b: \"${source.result}\"\n"
        "        again: \"${source.result}\"\n"
        "cases:\n  one: {title: Mixed, target: sink}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    plan = json.loads(json.dumps(compile_target(tmp_path / "bin" / "mixed.yaml", plan="check")))
    args = _input(plan, "sink", "args")
    kwargs = _input(plan, "sink", "kwargs")
    lookup = {"source.result": "FIXED"}

    def recovered(row):
        assert row["origin"] == "literal"
        assert "value" in row and "bindings" in row
        for binding in row["bindings"]:
            found = _walk(row["value"], binding["pointer"])
            assert found is not None
            assert found != lookup[binding["ref"]]
        return _restore(row["value"], row["bindings"], lookup.get)

    assert recovered(args) == ["FIXED", 7, False]
    assert recovered(kwargs) == {
        "nested": {
            "flag": False,
            "item": "FIXED",
            "empty": [],
            "blank": {},
            "hole": None,
            "a/b": 1,
            "a~b": "FIXED",
        },
        "again": "FIXED",
    }
    assert _walk(kwargs["value"], "/nested/hole") is None
    assert all(binding["pointer"] != "/nested/hole" for binding in kwargs["bindings"])
    assert [binding["pointer"] for binding in kwargs["bindings"] if binding["pointer"].endswith("b")] == ["/nested/a~0b"]
    assert sum(1 for binding in args["bindings"] + kwargs["bindings"] if binding["ref"] == "source.result") == 4


def test_escaped_record_symlink_is_rejected_before_it_is_read(tmp_path):
    root = write_arithmetic(tmp_path / "project", playlist=True)
    outside = tmp_path / "outside.yaml"
    outside.write_text("this is not yaml: [\n")
    escaped = root / "bin" / "escape.yaml"
    escaped.symlink_to(outside)
    playlist = (
        "schema_version: 1\nkind: playlist\nname: workshop\nrevision: \"1\"\n"
        "title: Workshop\nrecords:\n"
        "  - {card: bin/arithmetic.yaml, plan: daily}\n"
        "  - {card: bin/escape.yaml}\n"
    )
    write_text(root, "jarvis.forge.yaml", playlist)

    for target, kwargs in (
        (escaped, {}),
        ("escape", {"cwd": root}),
    ):
        diagnostics = _fail(target, **kwargs)
        assert {item.code for item in diagnostics} == {"path.symlink"}
        assert all("yaml" not in item.code for item in diagnostics)

    for target in (root, root / "jarvis.forge.yaml"):
        draft = compile_target(target, cwd=root)
        assert draft["ok"] is False
        by_card = {item["card"]: item for item in draft["members"]}
        assert by_card["bin/arithmetic.yaml"]["status"] == "planned"
        assert by_card["bin/arithmetic.yaml"]["plan"]["source"]["name"] == "arithmetic"
        bad = by_card["bin/escape.yaml"]
        assert bad["status"] == "invalid"
        assert {item["code"] for item in bad["diagnostics"]} == {"path.symlink"}
        assert "plan" not in bad

    loop = root / "bin" / "loop.yaml"
    loop.symlink_to(loop)
    loop_diagnostics = _fail(loop)
    assert {item.code for item in loop_diagnostics} == {"path.symlink"}
    nulled = _fail("bin/bad\x00.yaml", cwd=root)
    assert {item.code for item in nulled} <= {"path.invalid", "yaml.read", "project.short-name"}
    assert "ValueError" not in " ".join(item.message for item in nulled)


def test_entries_and_selected_archives_stay_inside_the_project(tmp_path):
    payload = tmp_path / "project" / "data" / "payload.tar"
    payload.parent.mkdir(parents=True)
    payload.write_bytes(b"tar")
    write_text(
        tmp_path / "project",
        "bin/pack.yaml",
        "schema_version: 1\nkind: record\nname: pack\nrevision: \"1\"\ntitle: Pack\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "tools:\n"
        "  runner: {kind: app, name: runner, entry: bin/runner, package: runner}\n"
        "  bundle: {kind: archive, name: bundle, input: payload}\n"
        "  spare: {kind: archive, name: spare, input: missing}\n"
        "inputs:\n"
        "  payload: {path: data/payload.tar, media_type: application/gzip}\n"
        "  missing: {path: data/missing.tar, media_type: application/gzip}\n"
        "modules:\n"
        "  seen:\n    type: package.inspect\n    uses: {package: bundle}\n"
        "  run:\n    type: command.run\n    uses: {program: runner}\n    inputs: {argv: [echo]}\n"
        "  hidden:\n    type: package.inspect\n    uses: {package: spare}\n"
        "cases:\n"
        "  yes: {title: Yes, target: run}\n"
        "  held: {title: Held, target: seen}\n"
        "  no: {title: No, target: hidden}\n"
        "plans: {daily: [yes], check: [held]}\n",
    )
    plan = compile_target(tmp_path / "project" / "bin" / "pack.yaml", plan="daily")
    assert plan["tools"][0]["entry"] == "bin/runner"
    assert "spare" not in {item["id"] for item in plan["tools"]}
    assert "payload" not in {item["id"] for item in plan["resources"]}
    text = (tmp_path / "project" / "bin" / "pack.yaml").read_text()
    selected = compile_target(tmp_path / "project" / "bin" / "pack.yaml", plan="check")
    assert "payload" in {item["id"] for item in selected["resources"]}
    payload.unlink()
    assert "path.invalid" in _codes(tmp_path / "project" / "bin" / "pack.yaml", plan="check")
    try:
        compile_target(tmp_path / "project" / "bin" / "pack.yaml", plan="daily")
    except VerificationError as exc:
        assert "path.invalid" not in {item.code for item in exc.diagnostics}
    for entry in ("/usr/bin/runner", "../../outside"):
        (tmp_path / "project" / "bin" / "pack.yaml").write_text(text.replace("entry: bin/runner", f"entry: {entry}"))
        assert "path.invalid" in _codes(tmp_path / "project" / "bin" / "pack.yaml", plan="daily")
    (tmp_path / "project" / "bin" / "pack.yaml").write_text(text.replace("package: runner", "package: ../../outside"))
    assert "path.invalid" in _codes(tmp_path / "project" / "bin" / "pack.yaml", plan="daily")


def test_self_needs_and_mixed_cycles_are_cycles(tmp_path):
    write_text(
        tmp_path,
        "bin/self.yaml",
        _record(
            "self-case",
            "",
            "  sum:\n    type: python.call\n    needs: [sum]\n    inputs: {function: pkg.sum}\n",
            "  one: {title: Self, target: sum}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    self_need = _fail(tmp_path / "bin" / "self.yaml", plan="check")
    assert any(item.code == "graph.cycle" and item.location is not None and item.location.pointer == "/modules/sum"
               and "sum" in item.message for item in self_need)

    write_text(
        tmp_path,
        "modules/echo.yaml",
        "schema_version: 1\nkind: module\nname: echo\nrevision: \"1\"\n"
        "inputs: {value: {type: json}}\n"
        "modules:\n  work:\n    type: python.call\n    needs: [work]\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.value}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${work.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/inner.yaml",
        _record(
            "inner-case",
            "imports:\n  echo: {path: modules/echo.yaml, revision: \"1\"}\n",
            "  box:\n    type: echo\n    needs: [box]\n    inputs: {value: 1}\n",
            "  one: {title: Inner, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    inner = _fail(tmp_path / "bin" / "inner.yaml", plan="check")
    assert any(item.code == "graph.cycle" and "box" in item.message for item in inner)
    assert any(item.code == "graph.cycle" and item.location is not None and item.location.path == "modules/echo.yaml"
               and "work" in item.message for item in inner)

    write_text(
        tmp_path,
        "bin/mixed.yaml",
        _record(
            "mixed-case",
            "",
            "  left:\n    type: python.call\n    needs: [right]\n"
            "    inputs: {function: pkg.left, args: [\"${right.result}\"]}\n"
            "  right:\n    type: python.call\n"
            "    inputs: {function: pkg.right, args: [\"${left.result}\"]}\n",
            "  one: {title: Mixed, target: left}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    mixed = _fail(tmp_path / "bin" / "mixed.yaml", plan="check")
    assert any(item.code == "graph.cycle" and "left" in item.message and "right" in item.message for item in mixed)

    write_text(
        tmp_path,
        "bin/forward.yaml",
        _record(
            "forward-case",
            "",
            "  sink:\n    type: python.call\n    needs: [earlier]\n    inputs: {function: pkg.sink}\n"
            "  earlier:\n    type: python.call\n    inputs: {function: pkg.earlier}\n"
            "  shared:\n    type: python.call\n    inputs: {function: pkg.shared, args: [1]}\n"
            "  left:\n    type: python.call\n    inputs: {function: pkg.left, args: [\"${shared.result}\"]}\n"
            "  right:\n    type: python.call\n    inputs: {function: pkg.right, args: [\"${shared.result}\"]}\n",
            "  one: {title: Forward, target: sink}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    # left and right are not case targets and nothing consumes them, so use a sink that does.
    text = (tmp_path / "bin" / "forward.yaml").read_text().replace(
        "inputs: {function: pkg.sink}",
        "inputs: {function: pkg.sink, args: [\"${left.result}\", \"${right.result}\"]}",
    )
    (tmp_path / "bin" / "forward.yaml").write_text(text)
    forward = compile_target(tmp_path / "bin" / "forward.yaml", plan="check")
    assert forward["order"].index("earlier") < forward["order"].index("sink")
    assert forward["order"].count("shared") == 1


def test_evidence_must_name_a_public_port(tmp_path):
    root = write_arithmetic(tmp_path / "arith")
    text = (root / "bin" / "arithmetic.yaml").read_text().replace(
        '      value: {from: "${sum.result}", unit: "1", compare: record}\n',
        '      value: {from: "${sum.result}", unit: "1", compare: record}\n'
        '    evidence: ["${sum.doesNotExist}"]\n',
    )
    (root / "bin" / "arithmetic.yaml").write_text(text)
    missing = _fail(root / "bin" / "arithmetic.yaml", plan="check")
    assert any(
        item.code == "graph.unknown-port" and item.location is not None
        and item.location.pointer == "/cases/addition/evidence/0"
        for item in missing
    )

    write_text(
        tmp_path,
        "modules/box.yaml",
        "schema_version: 1\nkind: module\nname: box\nrevision: \"1\"\n"
        "inputs: {value: {type: json}}\n"
        "modules:\n  inner:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.value}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${inner.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/evidence.yaml",
        _record(
            "evidence-case",
            "imports:\n  box: {path: modules/box.yaml, revision: \"1\"}\n",
            "  wrapped:\n    type: box\n    inputs: {value: 1}\n"
            "  extra:\n    type: python.call\n    inputs: {function: pkg.extra}\n"
            "  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.sink, args: [\"${wrapped.result}\"]}\n",
            "  one:\n    title: One\n    target: sink\n"
            "    evidence: [\"${wrapped.inner.result}\"]\n"
            "  other:\n    title: Other\n    target: extra\n"
            "    evidence: [\"${extra.result}\"]\n",
            "  daily: [one]\n  check: [one, other]\n",
        ),
    )
    private = _fail(tmp_path / "bin" / "evidence.yaml", plan="daily")
    assert "graph.private" in {item.code for item in private}

    text = (tmp_path / "bin" / "evidence.yaml").read_text().replace(
        'evidence: ["${wrapped.inner.result}"]',
        'evidence: ["${extra.result}"]',
    )
    (tmp_path / "bin" / "evidence.yaml").write_text(text)
    outside = _fail(tmp_path / "bin" / "evidence.yaml", plan="daily")
    assert any(item.code == "graph.unreachable" and item.location is not None
               and "/cases/one/evidence/0" in item.location.pointer for item in outside)

    text = (tmp_path / "bin" / "evidence.yaml").read_text().replace(
        'evidence: ["${extra.result}"]',
        'evidence: ["${wrapped.result}"]',
        1,
    )
    (tmp_path / "bin" / "evidence.yaml").write_text(text)
    plan = compile_target(tmp_path / "bin" / "evidence.yaml", plan="daily")
    assert plan["cases"][0]["variants"][0]["evidence"][0]["ref"].endswith("wrapped.result")
    assert "extra" not in plan["order"]
    assert any(item["port"] == "result" and item["boundary"] == "wrapped" for item in plan["output_maps"])


def test_plan_draft_rejects_structural_and_dangling_edits(tmp_path):
    from jarvis_forge.verification.schemaio import audit_plan, audit_playlist, validate_instance

    root = write_arithmetic(tmp_path)
    plan = compile_target(root / "bin" / "arithmetic.yaml", plan="check")
    assert audit_plan(plan) == []

    def reseal(document):
        body = {key: value for key, value in document.items() if key != "digest"}
        document = dict(document)
        document["digest"] = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest()
        return document

    structural = {
        "nodes": [None, True],
        "edges": [7],
        "cases": [{}],
    }
    for field, value in structural.items():
        mutated = reseal({**plan, field: value})
        errors = validate_instance(mutated, "plan-draft")
        assert errors, field
        assert any(item.startswith(f"/{field}") for item in errors), errors

    dropped = reseal({key: value for key, value in plan.items() if key != "order"})
    assert any(item.startswith("/") and "order" in item for item in validate_instance(dropped, "plan-draft"))

    wrong_port = reseal(copy.deepcopy(plan))
    data = next(edge for edge in wrong_port["edges"] if edge["kind"] == "data")
    data["ports"]["target"] = "doesNotExist"
    port_errors = audit_plan(wrong_port)
    assert any("/edges" in item and "doesNotExist" in item for item in port_errors)
    assert not any(item.startswith("/digest") for item in port_errors)

    dangling = reseal(copy.deepcopy(plan))
    dangling["edges"][0]["source"] = "missing-node"
    dangling_errors = audit_plan(dangling)
    assert any("missing-node" in item for item in dangling_errors)

    reference = reseal(copy.deepcopy(plan))
    reference["nodes"][1]["inputs"][0]["ref"] = "missing.result"
    assert any("missing.result" in item for item in audit_plan(reference))

    playlist = compile_target(write_arithmetic(tmp_path / "list", playlist=True) / "jarvis.forge.yaml")
    assert audit_playlist(playlist) == []
    forged = reseal(copy.deepcopy(playlist))
    forged["members"][0]["plan"] = {**forged["members"][0]["plan"], "nodes": [None, True]}
    forged = reseal(forged)
    assert any("/members/0/plan/nodes" in item for item in audit_playlist(forged))
    invalid = reseal(copy.deepcopy(playlist))
    invalid["ok"] = True
    invalid["members"][0] = {"card": "bin/arithmetic.yaml", "status": "invalid", "diagnostics": [
        {"code": "path.invalid", "message": "Broken.", "location": {"path": "bin/arithmetic.yaml", "line": 1, "column": 1}},
    ]}
    invalid = reseal(invalid)
    assert audit_playlist(invalid)
    assert any("/ok" in item or item.startswith("/members/0") for item in audit_playlist(invalid))


def test_selection_identities_are_unique(tmp_path):
    root = write_arithmetic(tmp_path)
    assert _codes(root / "bin" / "arithmetic.yaml", plan="check", cases=[]) == {"select.empty"}
    assert "select.duplicate" in _codes(
        root / "bin" / "arithmetic.yaml", plan="check", cases=["addition", "addition"],
    )
    text = ARITHMETIC_RECORD.replace("check: [addition]\n", "check: [addition, addition]\n")
    write_text(root, "bin/arithmetic.yaml", text)
    assert "select.duplicate" in _codes(root / "bin" / "arithmetic.yaml", plan="check")
    write_text(
        tmp_path,
        "bin/axes.yaml",
        "schema_version: 1\nkind: record\nname: axes\nrevision: \"1\"\ntitle: Axes\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.scale, args: [\"${matrix.width}\", \"${matrix.height}\"]}\n"
        "cases:\n  one:\n    title: Axes\n    target: sink\n"
        "    matrix: {width: [1, 1], height: [3, 4]}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    assert "select.duplicate" in _codes(tmp_path / "bin" / "axes.yaml", plan="check")
    text = (tmp_path / "bin" / "axes.yaml").read_text().replace("width: [1, 1]", "width: [1, 2]")
    (tmp_path / "bin" / "axes.yaml").write_text(text)
    plan = compile_target(tmp_path / "bin" / "axes.yaml", plan="check")
    assert [item["key"] for item in plan["cases"][0]["variants"]] == [
        "height=3,width=1", "height=3,width=2", "height=4,width=1", "height=4,width=2",
    ]
    assert len(plan["nodes"]) == 4
    assert _input(plan, "sink@height=4,width=2", "args")["value"] == [2, 4]
    write_text(
        tmp_path,
        "bin/repeat.yaml",
        "schema_version: 1\nkind: record\nname: repeat-case\nrevision: \"1\"\ntitle: Repeat\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.scale, args: [\"${repeat}\"]}\n"
        "cases:\n  one: {title: Repeat, target: sink, repeat: 2}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    repeated = compile_target(tmp_path / "bin" / "repeat.yaml", plan="check")
    assert [item["path"] for item in repeated["nodes"]] == ["sink@repeat=1", "sink@repeat=2"]


def test_playlist_filename_is_not_a_record_short_name(tmp_path):
    root = write_arithmetic(tmp_path, playlist=True)
    write_text(root, "bin/jarvis.forge.yaml", "schema_version: 1\nkind: record\nname: decoy\n")
    drafts = [
        compile_target("jarvis.forge.yaml", cwd=root),
        compile_target("./jarvis.forge.yaml", cwd=root),
        compile_target(root / "jarvis.forge.yaml", cwd=root),
        compile_target(root, cwd=root),
    ]
    assert all(item["source"]["kind"] == "playlist" for item in drafts)
    assert all(item["source"]["path"] == "jarvis.forge.yaml" for item in drafts)
    assert len({item["digest"] for item in drafts}) == 1
    assert drafts[0]["members"][0]["name"] == "arithmetic"
    assert "decoy" not in json.dumps(drafts[0]["members"])


def test_yaml_and_expansion_budgets_stay_inside_verification_error():
    from jarvis_forge.verification.yamlutil import load_yaml_bytes as load

    quoted = load(b'value: "1e2e3"\n', "quoted.yaml")
    assert quoted.data == {"value": "1e2e3"}

    samples = {
        "yaml.control": b"value: [\x01]\n",
        "yaml.number": b"value: 1e2e3\n",
        "yaml.cycle": b"a: &id\n  b: *id\n",
    }
    for code, raw in samples.items():
        with pytest.raises(VerificationError) as caught:
            load(raw, "sample.yaml")
        assert caught.type is VerificationError
        assert any(item.code == code and item.location is not None and item.location.line >= 1
                   for item in caught.value.diagnostics)
        assert "ReaderError" not in str(caught.value)
        assert "ValueError" not in str(caught.value)
        assert "RecursionError" not in str(caught.value)

    deep = "value: " + ("{" * 8) + "leaf: 1" + ("}" * 8) + "\n"
    with pytest.raises(VerificationError) as caught:
        load(deep.encode(), "deep.yaml", limits=Limits(max_yaml_depth=4))
    assert any(item.code == "yaml.limit" and item.location is not None for item in caught.value.diagnostics)
    assert "RecursionError" not in str(caught.value)

    alias = (
        "a: &a [1]\n"
        "b: &b [*a, *a, *a, *a]\n"
        "c: &c [*b, *b, *b, *b]\n"
        "d: [*c, *c, *c, *c]\n"
    )
    with pytest.raises(VerificationError) as caught:
        load(alias.encode(), "alias.yaml", limits=Limits(max_yaml_nodes=8))
    assert any(item.code == "yaml.limit" for item in caught.value.diagnostics)


def test_import_module_and_matrix_budgets_stop(tmp_path):
    write_text(
        tmp_path,
        "modules/inner.yaml",
        "schema_version: 1\nkind: module\nname: inner\nrevision: \"1\"\n"
        "inputs: {value: {type: json}}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.value}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${sink.result}\"}\n",
    )
    write_text(
        tmp_path,
        "modules/outer.yaml",
        "schema_version: 1\nkind: module\nname: outer\nrevision: \"1\"\n"
        "imports:\n  inner: {path: modules/inner.yaml, revision: \"1\"}\n"
        "inputs: {value: {type: json}}\n"
        "modules:\n  box:\n    type: inner\n    inputs: {value: \"${inputs.value}\"}\n"
        "outputs:\n  result: {type: json, from: \"${box.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/chain.yaml",
        _record(
            "chain",
            "imports:\n  outer: {path: modules/outer.yaml, revision: \"1\"}\n",
            "  box:\n    type: outer\n    inputs: {value: 1}\n",
            "  one: {title: Chain, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    assert "graph.limit" in _codes(tmp_path / "bin" / "chain.yaml", plan="check", limits=Limits(max_depth=0))
    write_text(
        tmp_path,
        "bin/wide.yaml",
        "schema_version: 1\nkind: record\nname: wide\nrevision: \"1\"\ntitle: Wide\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.scale, args: [\"${matrix.factor}\"]}\n"
        "cases:\n  one:\n    title: Wide\n    target: sink\n"
        "    matrix: {factor: [1, 2, 3, 4]}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    assert "graph.limit" in _codes(tmp_path / "bin" / "wide.yaml", plan="check", limits=Limits(max_variants=2))


def test_optional_formal_omission_follows_the_receiver(tmp_path):
    write_text(
        tmp_path,
        "modules/gate.yaml",
        "schema_version: 1\nkind: module\nname: gate\nrevision: \"1\"\n"
        "tools:\n  bundle: {capability: package, required: true}\n"
        "inputs:\n  x: {type: string, required: false}\n"
        "modules:\n  look:\n    type: package.inspect\n    uses: {package: bundle}\n"
        "    inputs: {entry: \"${inputs.x}\"}\n"
        "outputs:\n  identity: {type: json, from: \"${look.identity}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/omit.yaml",
        _record(
            "omit",
            "tools:\n  demo: {kind: package, name: demo, version: \"1\"}\n"
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  box:\n    type: gate\n    uses: {bundle: demo}\n",
            "  one: {title: Omit, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    omitted = compile_target(tmp_path / "bin" / "omit.yaml", plan="check")
    look = _node(omitted, "box/look")
    assert [item["port"] for item in look["inputs"]] == []
    assert look["uses"][0]["tool"] == "demo"
    assert all(edge.get("ports", {}).get("target") != "entry" for edge in omitted["edges"])

    text = (tmp_path / "bin" / "omit.yaml").read_text().replace(
        "type: gate\n    uses: {bundle: demo}\n",
        "type: gate\n    uses: {bundle: demo}\n    inputs: {x: main}\n",
    )
    (tmp_path / "bin" / "omit.yaml").write_text(text)
    explicit = compile_target(tmp_path / "bin" / "omit.yaml", plan="check")
    assert _input(explicit, "box/look", "entry")["value"] == "main"

    text = text.replace("inputs: {x: main}", "inputs: {x: null}")
    (tmp_path / "bin" / "omit.yaml").write_text(text)
    assert "graph.type" in _codes(tmp_path / "bin" / "omit.yaml", plan="check")

    write_text(
        tmp_path,
        "modules/gate.yaml",
        "schema_version: 1\nkind: module\nname: gate\nrevision: \"1\"\n"
        "inputs:\n  items: {type: array, required: false, items: {type: json}}\n"
        "modules:\n  work:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: \"${inputs.items}\"}\n"
        "outputs:\n  result: {type: json, from: \"${work.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/defaulted.yaml",
        _record(
            "defaulted",
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  box:\n    type: gate\n",
            "  one: {title: Default, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    defaulted = compile_target(tmp_path / "bin" / "defaulted.yaml", plan="check")
    assert _input(defaulted, "box/work", "args") == {"port": "args", "origin": "default", "value": []}

    write_text(
        tmp_path,
        "modules/gate.yaml",
        "schema_version: 1\nkind: module\nname: gate\nrevision: \"1\"\n"
        "inputs:\n  x: {type: string, required: false}\n"
        "modules:\n  work:\n    type: python.call\n"
        "    inputs: {function: \"${inputs.x}\"}\n"
        "outputs:\n  result: {type: json, from: \"${work.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/required.yaml",
        _record(
            "required-case",
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  box:\n    type: gate\n",
            "  one: {title: Required, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    required = _fail(tmp_path / "bin" / "required.yaml", plan="check")
    assert any(
        item.code == "reference.invalid" and "x" in item.message and item.location is not None
        and "function" in item.location.pointer
        for item in required
    )
    assert any(related.path == "modules/gate.yaml" for diagnostic in required for related in diagnostic.related)

    write_text(
        tmp_path,
        "modules/gate.yaml",
        "schema_version: 1\nkind: module\nname: gate\nrevision: \"1\"\n"
        "inputs:\n  x: {type: json, required: false}\n"
        "modules:\n  work:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.x}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${work.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/element.yaml",
        _record(
            "element",
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  box:\n    type: gate\n",
            "  one: {title: Element, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    element = _fail(tmp_path / "bin" / "element.yaml", plan="check")
    assert any(
        item.code == "reference.invalid" and "x" in item.message and item.location is not None
        and "/args/" in item.location.pointer
        for item in element
    )
    assert all("null" not in item.message.lower() for item in element)

    write_text(
        tmp_path,
        "modules/gate.yaml",
        "schema_version: 1\nkind: module\nname: gate\nrevision: \"1\"\n"
        "tools:\n  bundle: {capability: package, required: true}\n"
        "inputs:\n  x: {type: string, required: false}\n"
        "modules:\n  look:\n    type: package.inspect\n    uses: {package: bundle}\n"
        "    inputs: {entry: \"${inputs.missing}\"}\n"
        "outputs:\n  identity: {type: json, from: \"${look.identity}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/unknown.yaml",
        _record(
            "unknown-formal",
            "tools:\n  demo: {kind: package, name: demo, version: \"1\"}\n"
            "imports:\n  gate: {path: modules/gate.yaml, revision: \"1\"}\n",
            "  box:\n    type: gate\n    uses: {bundle: demo}\n",
            "  one: {title: Unknown, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    unknown = _fail(tmp_path / "bin" / "unknown.yaml", plan="check")
    assert any(item.code == "reference.invalid" and "missing" in item.message for item in unknown)


def test_unbound_tool_slots_do_not_select_a_same_named_tool(tmp_path):
    write_text(
        tmp_path,
        "modules/slot.yaml",
        "schema_version: 1\nkind: module\nname: slot\nrevision: \"1\"\n"
        "tools:\n  artifact: {capability: package, required: false}\n"
        "inputs:\n  note: {type: string, required: false}\n"
        "modules:\n  look:\n    type: package.inspect\n    uses: {package: artifact}\n"
        "outputs:\n  identity: {type: json, from: \"${look.identity}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/bare.yaml",
        _record(
            "bare",
            "imports:\n  slot: {path: modules/slot.yaml, revision: \"1\"}\n",
            "  box:\n    type: slot\n",
            "  one: {title: Bare, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    bare = _fail(tmp_path / "bin" / "bare.yaml", plan="check")
    assert any(
        item.code == "graph.slot" and "package" in item.message and "artifact" in item.message
        and item.location is not None
        for item in bare
    )

    write_text(
        tmp_path,
        "bin/named.yaml",
        _record(
            "named",
            "tools:\n  artifact: {kind: package, name: demo, version: \"1\"}\n"
            "imports:\n  slot: {path: modules/slot.yaml, revision: \"1\"}\n",
            "  box:\n    type: slot\n",
            "  one: {title: Named, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    named = _fail(tmp_path / "bin" / "named.yaml", plan="check")
    assert any(
        item.code == "graph.slot" and "package" in item.message and "artifact" in item.message
        for item in named
    )

    write_text(
        tmp_path,
        "modules/soft.yaml",
        "schema_version: 1\nkind: module\nname: soft\nrevision: \"1\"\n"
        "tools:\n  runtime: {capability: python-interpreter, required: false}\n"
        "inputs:\n  note: {type: string, required: false}\n"
        "modules:\n  work:\n    type: python.call\n    uses: {python: runtime}\n"
        "    inputs: {function: pkg.id}\n"
        "outputs:\n  result: {type: json, from: \"${work.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/soft.yaml",
        _record(
            "soft-case",
            "imports:\n  soft: {path: modules/soft.yaml, revision: \"1\"}\n",
            "  box:\n    type: soft\n",
            "  one: {title: Soft, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    soft = compile_target(tmp_path / "bin" / "soft.yaml", plan="check")
    assert _node(soft, "box/work")["uses"] == []
    assert all(item["id"] != "runtime" for item in soft["tools"])
    assert all(item.get("id") != "runtime" for item in soft["pending"])

    write_text(
        tmp_path,
        "bin/same.yaml",
        _record(
            "same-tool",
            "tools:\n  artifact: {kind: package, name: demo, version: \"1\"}\n"
            "imports:\n  slot: {path: modules/slot.yaml, revision: \"1\"}\n",
            "  box:\n    type: slot\n    uses: {artifact: artifact}\n",
            "  one: {title: Same, target: box}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    same = compile_target(tmp_path / "bin" / "same.yaml", plan="check")
    assert _node(same, "box/look")["uses"][0]["tool"] == "artifact"

    write_text(
        tmp_path,
        "modules/inner.yaml",
        "schema_version: 1\nkind: module\nname: inner\nrevision: \"1\"\n"
        "tools:\n  artifact: {capability: package, required: true}\n"
        "inputs:\n  note: {type: string, required: false}\n"
        "modules:\n  look:\n    type: package.inspect\n    uses: {package: artifact}\n"
        "outputs:\n  identity: {type: json, from: \"${look.identity}\"}\n",
    )
    write_text(
        tmp_path,
        "modules/outer.yaml",
        "schema_version: 1\nkind: module\nname: outer\nrevision: \"1\"\n"
        "imports:\n  inner: {path: modules/inner.yaml, revision: \"1\"}\n"
        "tools:\n  pack: {capability: package, required: false}\n"
        "inputs:\n  note: {type: string, required: false}\n"
        "modules:\n  box:\n    type: inner\n    uses: {artifact: pack}\n"
        "outputs:\n  identity: {type: json, from: \"${box.identity}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/renamed.yaml",
        _record(
            "renamed",
            "tools:\n  bundle: {kind: package, name: demo, version: \"1\"}\n"
            "  other: {kind: package, name: other, version: \"1\"}\n"
            "imports:\n  outer: {path: modules/outer.yaml, revision: \"1\"}\n",
            "  left:\n    type: outer\n    uses: {pack: bundle}\n"
            "  right:\n    type: outer\n    uses: {pack: other}\n"
            "  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.sink, args: [\"${left.identity}\", \"${right.identity}\"]}\n",
            "  one: {title: Renamed, target: sink}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    renamed = compile_target(tmp_path / "bin" / "renamed.yaml", plan="check")
    assert _node(renamed, "left/box/look")["uses"][0]["tool"] == "bundle"
    assert _node(renamed, "right/box/look")["uses"][0]["tool"] == "other"
    assert _node(renamed, "left/box/look")["uses"][0]["tool"] != _node(renamed, "right/box/look")["uses"][0]["tool"]

    write_text(
        tmp_path,
        "bin/outer-omit.yaml",
        _record(
            "outer-omit",
            "tools:\n  pack: {kind: package, name: demo, version: \"1\"}\n"
            "imports:\n  outer: {path: modules/outer.yaml, revision: \"1\"}\n",
            "  shell:\n    type: outer\n",
            "  one: {title: Outer, target: shell}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    outer = _fail(tmp_path / "bin" / "outer-omit.yaml", plan="check")
    assert any(item.code == "graph.slot" and "package" in item.message and "pack" in item.message for item in outer)


def _walk_variant(plan, variant):
    """Follow one variant from its evidence to the upstream value it consumes."""
    evidence = variant["evidence"][0]["ref"]
    observe = variant["observe"][0]["from"]
    assert evidence == observe
    head, port = evidence.rsplit(".", 1)
    assert head == variant["target"]
    maps = [item for item in plan["output_maps"] if item["boundary"] == head and item["port"] == port]
    assert len(maps) == 1
    leaf = maps[0]["source"]
    args = _input(plan, leaf, "args")
    refs = [item["ref"] for item in args["bindings"]]
    assert refs
    [boundary] = [item for item in plan["boundaries"] if item["path"] == head]
    assert sorted(item["ref"] for item in boundary["inputs"]) == sorted(refs)
    vias = {edge["via"] for edge in plan["edges"] if edge["kind"] == "data" and edge["target"] == leaf}
    assert vias == {head}
    upstreams = []
    for ref in refs:
        node, _source_port = ref.rsplit(".", 1)
        upstreams.append((node, _input(plan, node, "args")["value"]))
        assert any(edge["source"] == node and edge["target"] == leaf and edge["via"] == head for edge in plan["edges"])
    return upstreams


def test_boundary_instances_follow_upstream_variants(tmp_path):
    write_text(
        tmp_path,
        "modules/box.yaml",
        "schema_version: 1\nkind: module\nname: box\nrevision: \"1\"\n"
        "inputs:\n  x: {type: json}\n  y: {type: json}\n"
        "modules:\n  f:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.x}\", \"${inputs.y}\"]}\n"
        "outputs:\n  out: {type: json, from: \"${f.result}\"}\n",
    )
    record = (
        "schema_version: 1\nkind: record\nname: wrapped\nrevision: \"1\"\ntitle: Wrapped\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "imports:\n  box: {path: modules/box.yaml, revision: \"1\"}\n"
        "modules:\n"
        "  fixed:\n    type: python.call\n    inputs: {function: pkg.fixed, args: [7]}\n"
        "  source:\n    type: python.call\n    inputs: {function: pkg.src, args: [\"${matrix.n}\"]}\n"
        "  wrapped:\n    type: box\n    inputs: {x: \"${source.result}\", y: \"${fixed.result}\"}\n"
        "cases:\n  one:\n    title: Wrapped\n    target: wrapped\n    matrix: {n: [1, 2]}\n"
        "    observe:\n      value: {from: \"${wrapped.out}\"}\n"
        "    evidence: [\"${wrapped.out}\"]\n"
        "plans: {daily: [one], check: [one]}\n"
    )
    write_text(tmp_path, "bin/wrapped.yaml", record)
    plan = compile_target(tmp_path / "bin" / "wrapped.yaml", plan="check")
    variants = plan["cases"][0]["variants"]
    assert len({item["target"] for item in variants}) == len(variants)
    fixed_nodes = set()
    varying = {}
    for variant in variants:
        found = dict(_walk_variant(plan, variant))
        assert [variant["matrix"]["n"]] in found.values()
        assert [7] in found.values()
        fixed_nodes.add(next(node for node, value in found.items() if value == [7]))
        varying[variant["matrix"]["n"]] = next(node for node, value in found.items() if value == [variant["matrix"]["n"]])
    assert len(fixed_nodes) == 1
    assert len(set(varying.values())) == 2

    changed = record.replace("matrix: {n: [1, 2]}", "matrix: {n: [1, 9]}")
    write_text(tmp_path, "bin/wrapped.yaml", changed)
    shifted = compile_target(tmp_path / "bin" / "wrapped.yaml", plan="check")
    seen = {}
    for variant in shifted["cases"][0]["variants"]:
        found = dict(_walk_variant(shifted, variant))
        seen[variant["matrix"]["n"]] = next(value for value in found.values() if value != [7])
    assert seen[1] == [1]
    assert seen[9] == [9]

    repeated = record.replace(
        "matrix: {n: [1, 2]}\n",
        "matrix: {n: [1, 2]}\n    repeat: 2\n",
    )
    write_text(tmp_path, "bin/wrapped.yaml", repeated)
    both = compile_target(tmp_path / "bin" / "wrapped.yaml", plan="check")
    group = both["cases"][0]["variants"]
    assert len(group) == 4
    assert len({item["evidence"][0]["ref"] for item in group}) == 4
    fixed_by_repeat = {}
    varying_nodes = set()
    for variant in group:
        found = dict(_walk_variant(both, variant))
        fixed_by_repeat.setdefault(variant["repeat"], set()).add(
            next(node for node, value in found.items() if value == [7])
        )
        varying_nodes.add(next(node for node, value in found.items() if value == [variant["matrix"]["n"]]))
    assert all(len(nodes) == 1 for nodes in fixed_by_repeat.values())
    assert len(fixed_by_repeat) == 2
    assert len(varying_nodes) == 4


def test_archive_source_kind_ignores_unpack(tmp_path):
    root = tmp_path / "pack"
    payload = root / "data" / "payload.tar.gz"
    payload.parent.mkdir(parents=True)
    content = io.BytesIO(b"payload")
    with tarfile.open(payload, "w:gz") as archive:
        info = tarfile.TarInfo("readme.txt")
        info.size = content.getbuffer().nbytes
        archive.addfile(info, content)
    sample = root / "data" / "sample"
    sample.mkdir()
    (sample / "marker.txt").write_text("kept")
    write_text(
        root,
        "bin/pack.yaml",
        "schema_version: 1\nkind: record\nname: pack\nrevision: \"1\"\ntitle: Pack\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "tools:\n"
        "  bundle: {kind: archive, name: bundle, input: payload}\n"
        "  folder: {kind: archive, name: folder, input: sample}\n"
        "  spare: {kind: archive, name: spare, input: missing}\n"
        "inputs:\n"
        "  payload: {path: data/payload.tar.gz, media_type: application/gzip, unpack: true}\n"
        "  sample: {path: data/sample, media_type: application/x-directory}\n"
        "  missing: {path: data/missing.bin, media_type: application/octet-stream}\n"
        "modules:\n"
        "  seen:\n    type: package.inspect\n    uses: {package: bundle}\n"
        "  tree:\n    type: package.inspect\n    uses: {package: folder}\n"
        "  hidden:\n    type: package.inspect\n    uses: {package: spare}\n"
        "cases:\n"
        "  held: {title: Held, target: seen}\n"
        "  directory: {title: Directory, target: tree}\n"
        "  other: {title: Other, target: hidden}\n"
        "plans: {daily: [held], check: [held, directory]}\n",
    )
    selected = compile_target(root / "bin" / "pack.yaml", plan="daily")
    resource = next(item for item in selected["resources"] if item["id"] == "payload")
    assert resource["kind"] == "tree"
    assert resource["unpack"] is True
    assert "missing" not in {item["id"] for item in selected["resources"]}

    directory = compile_target(root / "bin" / "pack.yaml", plan="check")
    kinds = {item["id"]: item["kind"] for item in directory["resources"]}
    assert kinds["sample"] == "tree"
    assert "missing" not in kinds

    payload.unlink()
    payload.mkdir()
    assert "path.invalid" in _codes(root / "bin" / "pack.yaml", plan="daily")
    shutil.rmtree(payload)
    assert "path.invalid" in _codes(root / "bin" / "pack.yaml", plan="daily")

    content = io.BytesIO(b"payload")
    with tarfile.open(payload, "w:gz") as archive:
        info = tarfile.TarInfo("readme.txt")
        info.size = content.getbuffer().nbytes
        archive.addfile(info, content)
    text = (root / "bin" / "pack.yaml").read_text().replace(", unpack: true", "")
    (root / "bin" / "pack.yaml").write_text(text)
    plain = compile_target(root / "bin" / "pack.yaml", plan="daily")
    plain_resource = next(item for item in plain["resources"] if item["id"] == "payload")
    assert plain_resource["kind"] == "file"
    assert "unpack" not in plain_resource
    payload.unlink()
    payload.mkdir()
    assert "path.invalid" in _codes(root / "bin" / "pack.yaml", plan="daily")

    sample_file = root / "data" / "sample"
    shutil.rmtree(sample_file)
    sample_file.write_text("not a directory")
    assert "path.invalid" in _codes(root / "bin" / "pack.yaml", plan="check")


def test_plan_audit_checks_ports_bindings_and_order(tmp_path):
    from jarvis_forge.verification.schemaio import audit_plan, audit_playlist

    root = write_arithmetic(tmp_path)
    plan = compile_target(root / "bin" / "arithmetic.yaml", plan="check")
    playlist = compile_target(write_arithmetic(tmp_path / "list", playlist=True) / "jarvis.forge.yaml")
    assert audit_plan(plan) == []
    assert audit_playlist(playlist) == []

    def mutated(**changes):
        document = copy.deepcopy(plan)
        for pointer, value in changes.items():
            _assign(document, pointer, value)
        return _reseal(document)

    def reject(document, marker):
        errors = audit_plan(document)
        assert any(marker in item for item in errors), errors
        assert not any(item.startswith("/digest") for item in errors)
        wrapped = copy.deepcopy(playlist)
        wrapped["members"][0]["plan"] = document
        wrapped = _reseal(wrapped)
        listed = audit_playlist(wrapped)
        assert any(item.startswith("/members/0/plan") and marker in item for item in listed), listed
        return errors

    edge_index = next(index for index, edge in enumerate(plan["edges"]) if edge["kind"] == "data")
    reject(mutated(**{f"/edges/{edge_index}/ports/source": "bogus"}), "bogus")
    verify_index = next(index for index, node in enumerate(plan["nodes"]) if node["path"] == "verify")
    actual_index = next(
        index for index, item in enumerate(plan["nodes"][verify_index]["inputs"]) if item["port"] == "actual"
    )
    reject(mutated(**{f"/nodes/{verify_index}/inputs/{actual_index}/ref": "sum.bogus"}), "sum.bogus")
    reject(mutated(**{"/cases/0/variants/0/observe/0/from": "sum.bogus"}), "sum.bogus")
    cleared = copy.deepcopy(plan)
    cleared["tools"] = []
    reject(_reseal(cleared), "/uses/")
    use_node = next(index for index, node in enumerate(plan["nodes"]) if node["uses"])
    reject(mutated(**{f"/nodes/{use_node}/uses/0/tool": "ghost"}), "ghost")
    reversed_order = copy.deepcopy(plan)
    reversed_order["order"] = list(reversed(plan["order"]))
    order_errors = reject(_reseal(reversed_order), "/order")
    assert any("sum" in item and "verify" in item for item in order_errors)
    reject(mutated(**{f"/edges/{edge_index}/ports/target": "doesNotExist"}), "doesNotExist")

    write_text(
        tmp_path,
        "bin/parallel.yaml",
        _record(
            "parallel",
            "",
            "  left:\n    type: python.call\n    inputs: {function: pkg.left}\n"
            "  right:\n    type: python.call\n    inputs: {function: pkg.right}\n"
            "  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.sink, args: [\"${left.result}\", \"${right.result}\"]}\n",
            "  one: {title: Parallel, target: sink}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    parallel = compile_target(tmp_path / "bin" / "parallel.yaml", plan="check")
    assert audit_plan(parallel) == []
    swapped = copy.deepcopy(parallel)
    left = swapped["order"].index("left")
    right = swapped["order"].index("right")
    swapped["order"][left], swapped["order"][right] = swapped["order"][right], swapped["order"][left]
    assert audit_plan(_reseal(swapped)) == []

    write_text(
        tmp_path,
        "modules/box.yaml",
        "schema_version: 1\nkind: module\nname: box\nrevision: \"1\"\n"
        "inputs:\n  x: {type: json}\n"
        "modules:\n  f:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.x}\"]}\n"
        "outputs:\n  out: {type: json, from: \"${f.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/wrapped.yaml",
        "schema_version: 1\nkind: record\nname: wrapped\nrevision: \"1\"\ntitle: Wrapped\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "imports:\n  box: {path: modules/box.yaml, revision: \"1\"}\n"
        "modules:\n"
        "  source:\n    type: python.call\n    inputs: {function: pkg.src, args: [\"${matrix.n}\"]}\n"
        "  wrapped:\n    type: box\n    inputs: {x: \"${source.result}\"}\n"
        "cases:\n  one:\n    title: Wrapped\n    target: wrapped\n    matrix: {n: [1, 2]}\n"
        "    observe:\n      value: {from: \"${wrapped.out}\"}\n"
        "    evidence: [\"${wrapped.out}\"]\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    composite = compile_target(tmp_path / "bin" / "wrapped.yaml", plan="check")
    assert audit_plan(composite) == []
    logical = composite["cases"][0]["target"]
    assert all(
        item["evidence"][0]["ref"].rsplit(".", 1)[0] == item["target"] != logical
        for item in composite["cases"][0]["variants"]
    )
    bad_port = copy.deepcopy(composite)
    bad_port["output_maps"][0]["source_port"] = "bogus"
    assert any("source_port" in item and "bogus" in item for item in audit_plan(_reseal(bad_port)))
    duplicated = copy.deepcopy(composite)
    first = dict(duplicated["output_maps"][0])
    alternate = next(item["source"] for item in duplicated["output_maps"] if item["source"] != first["source"])
    first["source"] = alternate
    duplicated["output_maps"].append(first)
    assert any("more than one source" in item for item in audit_plan(_reseal(duplicated)))
    logical_evidence = copy.deepcopy(composite)
    logical_evidence["cases"][0]["variants"][0]["evidence"][0]["ref"] = f"{logical}.out"
    assert any(
        f"{logical}.out" in item and "/variants/" in item
        for item in audit_plan(_reseal(logical_evidence))
    )


def test_signed_zero_matrix_values_keep_separate_bindings(tmp_path):
    def record(values):
        rendered = ", ".join(json.dumps(value) for value in values)
        return (
            "schema_version: 1\nkind: record\nname: signs\nrevision: \"1\"\ntitle: Signs\n"
            "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
            "modules:\n  sink:\n    type: python.call\n"
            "    inputs: {function: pkg.scale, args: [\"${matrix.n}\"]}\n"
            "cases:\n  one:\n    title: Signs\n    target: sink\n"
            f"    matrix: {{n: [{rendered}]}}\n"
            "    observe:\n      value: {from: \"${sink.result}\"}\n"
            "    evidence: [\"${sink.result}\"]\n"
            "plans: {daily: [one], check: [one]}\n"
        )

    for values in ((-0.0, 0.0), (0.0, -0.0)):
        write_text(tmp_path, "bin/signs.yaml", record(values))
        plan = compile_target(tmp_path / "bin" / "signs.yaml", plan="check")
        variants = plan["cases"][0]["variants"]
        assert len(variants) == 2
        assert len({item["target"] for item in variants}) == 2
        assert len({item["evidence"][0]["ref"] for item in variants}) == 2
        signs = []
        for variant in variants:
            args = _input(plan, variant["target"], "args")["value"]
            assert len(args) == 1
            assert json.dumps(args[0]) == json.dumps(variant["matrix"]["n"])
            assert math.copysign(1.0, args[0]) == math.copysign(1.0, variant["matrix"]["n"])
            assert variant["evidence"][0]["ref"].startswith(variant["target"] + ".")
            signs.append(math.copysign(1.0, args[0]))
        assert signs[0] != signs[1]


def test_yaml_controls_and_graph_budget_stay_contained(tmp_path):
    import yaml
    from jarvis_forge.verification.yamlutil import StrictLoader

    legal = load_yaml_bytes("value: 值\n".encode(), "legal.yaml")
    assert legal.data == {"value": "值"}
    # U+0085 is a YAML line break. Inside a double-quoted scalar it folds to a space.
    folded = load_yaml_bytes("note: \"a\u0085b\"\n".encode("utf-8"), "nel.yaml")
    assert folded.data == {"note": "a b"}

    for codepoint in (0x80, 0x9F, 0xFFFE, 0xFFFF):
        raw = f"value: [{chr(codepoint)}]\n".encode("utf-8")
        with pytest.raises(VerificationError) as caught:
            load_yaml_bytes(raw, "control.yaml")
        assert any(
            item.code == "yaml.control" and item.location is not None
            and item.location.path == "control.yaml" and item.location.line >= 1 and item.location.column >= 1
            for item in caught.value.diagnostics
        )
        assert "ReaderError" not in str(caught.value)

    def raise_on_init(self, stream):
        raise yaml.reader.ReaderError("control.yaml", 2, 0x80, "unicode", "special characters are not allowed")

    def raise_on_read(self):
        raise yaml.reader.ReaderError("control.yaml", 4, 0x80, "unicode", "special characters are not allowed")

    original_init = StrictLoader.__init__
    StrictLoader.__init__ = raise_on_init
    try:
        with pytest.raises(VerificationError) as caught:
            load_yaml_bytes(b"value: 1\n", "control.yaml")
        assert any(item.code == "yaml.control" and item.location is not None and item.location.column >= 1
                   for item in caught.value.diagnostics)
        assert "ReaderError" not in str(caught.value)
    finally:
        StrictLoader.__init__ = original_init
    original_read = StrictLoader.get_single_node
    StrictLoader.get_single_node = raise_on_read
    try:
        with pytest.raises(VerificationError) as caught:
            load_yaml_bytes(b"value: 1\n", "control.yaml")
        assert any(item.code == "yaml.control" and item.location is not None and item.location.line >= 1
                   for item in caught.value.diagnostics)
        assert "ReaderError" not in str(caught.value)
    finally:
        StrictLoader.get_single_node = original_read

    def chain(count, *, cycle=False):
        names = [f"n{index:04d}" for index in range(count)]
        modules = []
        for index, name in enumerate(names):
            needs = ""
            if cycle and index == count - 1:
                needs = f"    needs: [{names[index - 1]}, {name}]\n"
            elif index:
                needs = f"    needs: [{names[index - 1]}]\n"
            modules.append(
                f"  {name}:\n{needs}    type: python.call\n    inputs: {{function: pkg.step}}\n"
            )
        return (
            "schema_version: 1\nkind: record\nname: chain\nrevision: \"1\"\ntitle: Chain\n"
            "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
            "modules:\n" + "".join(modules) +
            f"cases:\n  one: {{title: Chain, target: {names[-1]}}}\n"
            "plans: {daily: [one], check: [one]}\n"
        ), names

    limit = sys.getrecursionlimit()
    text, names = chain(1005)
    write_text(tmp_path, "bin/chain.yaml", text)
    plan = compile_target(tmp_path / "bin" / "chain.yaml", plan="check")
    assert sys.getrecursionlimit() == limit
    assert plan["order"] == names

    wide, _wide_names = chain(1005, cycle=True)
    write_text(tmp_path, "bin/chain.yaml", wide)
    with pytest.raises(VerificationError) as caught:
        compile_target(tmp_path / "bin" / "chain.yaml", plan="check", limits=Limits(max_nodes=2))
    assert {item.code for item in caught.value.diagnostics} == {"graph.limit"}
    assert any(item.location is not None and "n0002" in item.location.pointer for item in caught.value.diagnostics)
    assert "RecursionError" not in str(caught.value)
    assert sys.getrecursionlimit() == limit

    small, small_names = chain(2)
    write_text(tmp_path, "bin/small.yaml", small)
    exact = compile_target(tmp_path / "bin" / "small.yaml", plan="check", limits=Limits(max_nodes=2))
    assert exact["order"] == small_names
    over, _over_names = chain(3)
    write_text(tmp_path, "bin/small.yaml", over)
    assert "graph.limit" in _codes(tmp_path / "bin" / "small.yaml", plan="check", limits=Limits(max_nodes=2))
    write_text(
        tmp_path,
        "bin/cycle.yaml",
        _record(
            "cycle-case",
            "",
            "  left:\n    type: python.call\n    needs: [right]\n    inputs: {function: pkg.left}\n"
            "  right:\n    type: python.call\n    needs: [left]\n    inputs: {function: pkg.right}\n",
            "  one: {title: Cycle, target: left}\n",
            "  daily: [one]\n  check: [one]\n",
        ),
    )
    assert "graph.cycle" in _codes(tmp_path / "bin" / "cycle.yaml", plan="check", limits=Limits(max_nodes=10))


def test_nested_defaults_reach_the_actual_receiver(tmp_path):
    write_text(tmp_path, "modules/box.yaml", """
schema_version: 1
kind: module
name: box
revision: "1"
inputs:
  name: {type: string, required: false, default: pkg.default}
  args: {type: array, items: {type: json}, required: false, default: [7]}
modules:
  work:
    type: python.call
    inputs: {function: "${inputs.name}", args: "${inputs.args}"}
outputs:
  out: {type: json, from: "${work.result}"}
""")
    write_text(tmp_path, "modules/outer.yaml", """
schema_version: 1
kind: module
name: outer
revision: "1"
imports:
  box: {path: modules/box.yaml, revision: "1"}
inputs:
  fn: {type: string, required: false}
  items: {type: array, items: {type: json}, required: false}
modules:
  nested:
    type: box
    inputs: {name: "${inputs.fn}", args: "${inputs.items}"}
outputs:
  out: {type: json, from: "${nested.out}"}
""")
    write_text(tmp_path, "bin/defaults.yaml", _record(
        "defaults", 'imports: {outer: {path: modules/outer.yaml, revision: "1"}}\n',
        '  omitted: {type: outer}\n'
        '  supplied: {type: outer, inputs: {fn: pkg.other, items: []}}\n'
        '  sink: {type: python.call, inputs: {function: pkg.collect, '
        'args: ["${omitted.out}", "${supplied.out}"]}}\n',
        "  one: {title: Defaults, target: sink}\n", "  daily: [one]\n",
    ))
    plan = compile_target(tmp_path / "bin/defaults.yaml")
    for name, function, args in (("omitted", "pkg.default", [7]), ("supplied", "pkg.other", [])):
        path = name + "/nested"
        assert _boundary_input(plan, path, "name")["value"] == function
        assert _input(plan, path + "/work", "function")["value"] == function
        for item in (_boundary_input(plan, path, "args"), _input(plan, path + "/work", "args")):
            assert item["value"] == args
            assert item["origin"] == ("default" if name == "omitted" else "literal")


def test_exclusive_inputs_use_effective_bindings(tmp_path):
    write_text(tmp_path, "modules/select.yaml", """
schema_version: 1
kind: module
name: select
revision: "1"
inputs:
  x: {type: json, required: false}
modules:
  read:
    type: json.select
    inputs: {pointer: /v, value: "${inputs.x}"}
outputs:
  out: {type: json, from: "${read.value}"}
""")
    card = tmp_path / "bin/read.yaml"
    raw = _record("read", 'imports: {select: {path: modules/select.yaml, revision: "1"}}\n',
                  "  box: {type: select}\n", "  one: {title: Read, target: box}\n", "  daily: [one]\n")
    write_text(tmp_path, "bin/read.yaml", raw)
    assert any(d.code == "graph.exclusive" and d.location.path == "modules/select.yaml" for d in _fail(card))
    card.write_text(raw.replace("type: select}", "type: select, inputs: {x: {v: 5}}}"))
    assert _input(compile_target(card), "box/read", "value")["value"] == {"v": 5}


def _variant_playlist(root, *, control=False):
    write_text(root, "modules/box.yaml", """
schema_version: 1
kind: module
name: box
revision: "1"
inputs:
  x: {type: json}
modules:
  f: {type: python.call, inputs: {function: pkg.val, args: ["${inputs.x}"]}}
outputs:
  out: {type: json, from: "${f.result}"}
""")
    raw = _record(
        "grid", 'imports: {box: {path: modules/box.yaml, revision: "1"}}\n',
        '  source: {type: python.call, uses: {python: subject}, '
        'inputs: {function: pkg.scale, args: ["${matrix.n}"]}}\n'
        '  wrapped: {type: box, inputs: {x: "${source.result}"}}\n',
        '  one:\n    title: Measure\n    target: wrapped\n    matrix: {n: [1, 2]}\n'
        '    observe: {metric: {from: "${wrapped.out}"}}\n    evidence: ["${wrapped.out}"]\n',
        '  daily: [one]\n',
    )
    if control:
        raw = raw.replace('inputs: {x: "${source.result}"}', 'needs: [source], inputs: {x: 7}')
    write_text(root, "bin/grid.yaml", raw)
    write_text(root, "jarvis.forge.yaml", """
schema_version: 1
kind: playlist
name: grid
revision: "1"
title: Grid
records: [{card: bin/grid.yaml}]
""")
    return compile_target(root)


def test_composite_identity_includes_control_predecessors(tmp_path):
    plan = _variant_playlist(tmp_path, control=True)["members"][0]["plan"]
    variants = plan["cases"][0]["variants"]
    assert len({v["target"] for v in variants}) == 2
    for v in variants:
        boundary = v["target"]
        assert v["observe"][0]["from"] == v["evidence"][0]["ref"] == boundary + ".out"
        [leaf] = [m["source"] for m in plan["output_maps"] if m["boundary"] == boundary]
        [pred] = _node(plan, leaf)["needs"]
        assert _input(plan, pred, "args")["value"] == [v["matrix"]["n"]]
        assert _input(plan, leaf, "args")["value"] == [7]
        assert any(e["kind"] == "control" and e["source"] == pred and e["target"] == leaf
                   and e["via"] == boundary for e in plan["edges"])
    card = tmp_path / "bin/grid.yaml"
    card.write_text(card.read_text().replace('"${matrix.n}"', "42"))
    shared = compile_target(card)
    assert len(shared["boundaries"]) == len(shared["output_maps"]) == 1


def test_draft_rejects_cross_variant_links_and_missing_dependencies(tmp_path):
    from jarvis_forge.verification.schemaio import audit_plan, audit_playlist

    playlist = json.loads(json.dumps(_variant_playlist(tmp_path)))
    plan = playlist["members"][0]["plan"]
    assert audit_plan(plan) == audit_playlist(playlist) == []
    variants = plan["cases"][0]["variants"]
    other = variants[1]["target"]
    for v in variants:
        [(node, value)] = _walk_variant(plan, v)
        assert _boundary_input(plan, v["target"], "x")["ref"] == node + ".result"
        assert value == [v["matrix"]["n"]]

    def reject(path, value):
        wrapped = copy.deepcopy(playlist)
        member = wrapped["members"][0]
        _assign(member["plan"], path, value)
        member["plan"] = _reseal(member["plan"])
        errors = audit_plan(member["plan"])
        assert errors, path
        assert any(e.startswith("/members/0/plan/") for e in audit_playlist(_reseal(wrapped))), path

    reject("/cases/0/variants/0/target", other)
    reject("/cases/0/variants/0/matrix/n", 3)
    reject("/cases/0/variants/0/repeat", 2)
    reject("/cases/0/variants/0/instances/source", variants[1]["instances"]["source"])
    reject("/cases/0/variants/0/evidence/0/ref", other + ".out")
    reject("/cases/0/variants/0/observe/0/from", other + ".out")
    reject("/cases/0/variants/0/evidence/0/ref", plan["output_maps"][0]["source"] + ".result")
    reject("/output_maps/0/source", plan["output_maps"][1]["source"])
    reject("/boundaries/0/inputs/0/ref", plan["boundaries"][1]["inputs"][0]["ref"])
    reject("/boundaries/0/inputs/0", {"port": "x", "origin": "reference"})
    reject("/boundaries/0/inputs/0/origin", "literal")
    reject("/edges/0/via", plan["edges"][1]["via"])
    reject("/edges/0", {k: v for k, v in plan["edges"][0].items() if k != "via"})
    reject("/edges/0/source", plan["edges"][1]["source"])
    reject("/edges", plan["edges"][1:])
    reject("/pending/0/reasons/0", "unknown")
    reject("/pending", [])
    reject("/tools/0/reasons/0/node", "unknown")
    reject("/output_maps/0/source_port", "bogus")
    reject("/cases/0/variants/0/evidence/0/ref", "wrapped.out")
    reject("/output_maps", plan["output_maps"] + [dict(plan["output_maps"][0], source=plan["output_maps"][1]["source"])])


def test_sdist_collects_verification_tests_away_from_the_worktree(tmp_path):
    source = Path(__file__).resolve().parents[1]
    root = tmp_path / "package"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info", ".DS_Store", ".jforge")
    for folder in ("src", "tests", "examples/cbs-test-atlas", "examples/forge-validation",
                   "examples/calculator-validation", "examples/events-validation", "examples/cbs-validation",
                   "tools/validation", ".github/workflows"):
        shutil.copytree(source / folder, root / folder, ignore=ignore)
    for name in ("pyproject.toml", "MANIFEST.in", "LICENSE", "README.md", "CHANGELOG.md",
                 "tools/build_validation_catalog.py"):
        origin = source / name
        if origin.exists():
            shutil.copyfile(origin, root / name)
    built = subprocess.run(
        [sys.executable, "-m", "build", "--no-isolation"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert built.returncode == 0, built.stdout[-2000:] + built.stderr
    archive_path = next((root / "dist").glob("*.tar.gz"))
    with tarfile.open(archive_path) as archive:
        names = {member.name.split("/", 1)[1] for member in archive if member.isfile()}
        # Early Python 3.10 releases lack extraction filters.
        options = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        archive.extractall(tmp_path / "unpacked", **options)
    assert {"tools/build_validation_catalog.py", "tools/validation/cli.yaml",
            "tools/validation/reference.py", "tools/validation/verify.py", "tools/validation/compare_ci.py",
            "tools/validation/prepare.py", "tools/validation/gates.py",
            ".github/workflows/hep-validation.yml",
            "tools/validation/hep/project.yaml", "tools/validation/hep/reference.yaml",
            "tools/validation/hep/runtime.yaml", "tools/validation/hep/resume.py",
            "tools/validation/hep/live_read.py",
            "tools/validation/hep/contracts.py", "tools/validation/hep/scan.py",
            "tools/validation/hep/scaling.py", "tools/validation/hep/calculator.py",
            "tools/validation/sampling.yaml", "tools/validation/feedback.yaml", "tools/validation/eggbox.yaml",
            "examples/forge-validation/bin/cli.yaml", "tests/metadata/verification-phase-e.yaml"} <= names
    assert {"examples/calculator-validation/jarvis.forge.yaml",
            "examples/calculator-validation/bin/roundtrip.yaml",
            "examples/calculator-validation/recipes/roundtrip.yaml",
            "examples/calculator-validation/cards/sample.json",
            "examples/cbs-validation/bin/atlas.yaml",
            "examples/cbs-validation/cards/native/param_card.dat",
            "examples/cbs-validation/cards/native/pythia8_card.dat",
            "examples/cbs-validation/cards/native/run_card.dat",
            "examples/cbs-validation/cards/pdfsets.index",
            "examples/cbs-validation/cards/proc_card.dat",
            "examples/cbs-validation/cards/launch.mg5",
            "examples/events-validation/bin/example.yaml",
            "examples/events-validation/cards/events.txt",
            "examples/forge-validation/bin/foreach.yaml"} <= names
    assert "tests/verification_examples.py" in names
    checks = sorted("tests/" + path.name for path in (source / "tests").glob("test_verification*.py"))
    assert set(checks) <= names
    assert "tests/test_verification_plan.py" in names
    assert "tests/test_verification_deliver.py" in names
    assert "tests/metadata/verification-deliver.yaml" in names
    assert "tests/test_verification_phase_a.py" in names
    assert "tests/metadata/verification-phase-a.yaml" in names
    unpacked = next((tmp_path / "unpacked").iterdir())
    env = os.environ.copy()
    env["PYTHONPATH"] = str(unpacked / "src")
    env.pop("PYTHONSAFEPATH", None)
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         *checks, "-k", "not sdist"],
        cwd=unpacked,
        capture_output=True,
        text=True,
        # This subprocess runs the entire verification suite, including native
        # commands and isolated workers. Give it a separate budget from the build.
        timeout=600,
        env=env,
    )
    assert run.returncode == 0, run.stdout[-2000:] + run.stderr[-2000:]
    with zipfile.ZipFile(next((root / "dist").glob("*.whl"))) as wheel:
        packaged = set(wheel.namelist())
        wheel_tree = tmp_path / "installed"
        wheel.extractall(wheel_tree)
        assert "jarvis_forge/verification/__init__.py" in packaged
        assert "jarvis_forge/verification/plan_links.py" in packaged
        assert {"jarvis_forge/verification/legacy.py", "jarvis_forge/verification/handoff.py",
                "jarvis_forge/case_index.py"} <= packaged
        assert not any(name.startswith(("examples/", "tools/")) for name in packaged)
        assert "compile_target" in wheel.read("jarvis_forge/verification/__init__.py").decode()
        descriptor = wheel.read("jarvis_forge/verification/descriptors/forge.yaml").decode()
        assert "python.call" in descriptor
        assert "command.run" in descriptor
        assert "json.select" in descriptor
        assert "package.inspect" in descriptor
        for name in (
            "jarvis_forge/verification/adapters/calculator.py",
            "jarvis_forge/verification/calculator/recipe.py",
            "jarvis_forge/verification/descriptors/calculator.yaml",
            "jarvis_forge/verification/descriptors/events.yaml",
            "jarvis_forge/verification/adapters/events.py",
            "jarvis_forge/verification/adapters/command_run.py",
            "jarvis_forge/verification/adapters/json_select.py",
            "jarvis_forge/verification/adapters/package_inspect.py",
            "jarvis_forge/verification/package_probe.py",
            "jarvis_forge/verification/checkpoint.py",
            "jarvis_forge/verification_cli.py",
            "jarvis_forge/verification/scaffold.py",
            "jarvis_forge/schemas/execution-plan.schema.json",
        ):
            assert name in packaged
        schema = wheel.read("jarvis_forge/schemas/plan-draft.schema.json").decode()
        assert "jforge.verification.plan-draft/1" in schema
        assert "jforge.verification.playlist-draft/1" in wheel.read(
            "jarvis_forge/schemas/playlist-draft.schema.json").decode()
        assert all(not name.startswith("tests/") for name in packaged)
    env["PYTHONPATH"] = str(wheel_tree)
    script = tmp_path / "outside_arithmetic.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "import jarvis_forge.verification as verification\n"
        "assert Path(verification.__file__).resolve().is_relative_to(Path.cwd() / 'installed')\n"
        "from jarvis_forge.verification import create_project, run_target\n"
        "root = Path(sys.argv[1])\n"
        "project = create_project(root / 'demo')\n"
        "result = run_target(project / 'bin' / 'arithmetic.yaml', cwd=project, root=root / 'runs')\n"
        "observed = result['cases'][0]['observations']['value']['value']\n"
        "assert observed == 3, observed\n"
        "assert 'pytest' not in sys.modules\n"
        "assert 'jarvis_hep' not in sys.modules\n",
        encoding="utf-8",
    )
    outside = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "subject")],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    assert outside.returncode == 0, outside.stdout[-2000:] + outside.stderr[-2000:]
