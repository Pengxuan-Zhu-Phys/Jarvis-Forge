"""Static plans for the arithmetic example, the CBS benchmark and generic modules."""

from __future__ import annotations

import json

import pytest

from jarvis_forge.verification import Limits, VerificationError, compile_target
from verification_examples import write_arithmetic, write_atlas, write_text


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


def _assert_topo(plan):
    order = plan["order"]
    assert order == [item["path"] for item in plan["nodes"]]
    index = {path: position for position, path in enumerate(order)}
    for edge in plan["edges"]:
        assert index[edge["source"]] < index[edge["target"]]


def _no_nulls(value):
    if isinstance(value, dict):
        for item in value.values():
            assert item is not None
            _no_nulls(item)
    elif isinstance(value, list):
        for item in value:
            assert item is not None
            _no_nulls(item)


def _record(name, body, plans, modules):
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
        "  one: {title: One, target: sink}\n"
        "plans:\n"
        f"{plans}"
    )


def test_arithmetic_plans_select_the_addition_case(tmp_path):
    root = write_arithmetic(tmp_path)
    check = compile_target(root / "bin" / "arithmetic.yaml", plan="check")
    daily = compile_target(root / "bin" / "arithmetic.yaml", plan="daily")
    for plan in (check, daily):
        _no_nulls(plan)
        _assert_topo(plan)
        assert plan["order"] == ["sum", "verify"]
        assert plan["selection"]["cases"] == ["addition"]
        assert plan["calls"][0]["type"] == "python.call"
        assert plan["calls"][1]["type"] == "assert.equal"
        assert _input(plan, "sum", "function")["value"] == "operator.add"
        assert _input(plan, "sum", "args")["value"] == [1, 2]
        assert _input(plan, "sum", "kwargs") == {"port": "kwargs", "origin": "default", "value": {}}
        assert _input(plan, "verify", "actual") == {"port": "actual", "origin": "reference", "ref": "sum.result"}
        assert _input(plan, "verify", "expected")["value"] == 3
        assert [(item["id"], item["value"]) for item in plan["parameters"]] == [
            ("left", 1), ("right", 2), ("expected", 3),
        ]
        assert plan["tools"][0]["id"] == "runtime"
        assert plan["tools"][0]["status"] == "pending"
        assert plan["environment"]["status"] == "pending"
        assert plan["environment"]["python"] == {"version": ">=3.11"}
        assert plan["execution"] == {"require": "passed", "place": "local", "status": "pending"}
        assert plan["cases"][0]["observe"][0]["unit"] == "1"
        assert {item["kind"] for item in plan["pending"]} == {"implementation", "software", "environment"}
    assert check["selection"]["plan"] == "check"
    assert daily["selection"]["plan"] == "daily"
    edge = check["edges"][0]
    assert edge["kind"] == "data"
    assert edge["source"] == "sum" and edge["target"] == "verify"
    assert edge["ports"] == {"source": "result", "target": "actual"}
    assert edge["location"]["pointer"] == "/modules/verify/inputs/actual"


def test_unknown_port_is_reported_at_the_input(tmp_path):
    root = write_arithmetic(tmp_path)
    text = (root / "bin" / "arithmetic.yaml").read_text().replace(
        'actual: "${sum.result}"',
        'actual: "${sum.total}"',
    )
    (root / "bin" / "arithmetic.yaml").write_text(text)
    diagnostics = _fail(root / "bin" / "arithmetic.yaml", plan="check")
    located = [
        item for item in diagnostics
        if item.code == "graph.unknown-port" and item.location is not None
        and item.location.pointer == "/modules/verify/inputs/actual"
    ]
    assert located


def test_cbs_check_selects_the_smoke_closure(tmp_path):
    root = write_atlas(tmp_path)
    plan = compile_target(root / "bin" / "atlas.yaml", plan="check")
    _assert_topo(plan)
    _no_nulls(plan)
    assert plan["order"] == ["fixture", "quick", "check-count"]
    assert [item["id"] for item in plan["tools"]] == ["cbs"]
    assert plan["tools"][0]["entry"] == "CBS"
    assert [item["id"] for item in plan["resources"]] == ["fixed", "settings"]
    assert plan["resources"][0]["sha256"] == "7c33d38998e1097736870d0706ac9ff4190c032fc1fc44d8abf89f467c6d4b15"
    assert plan["resources"][0]["content"] == "pending"
    assert [item["id"] for item in plan["parameters"]] == ["analysis", "region", "seed_cbs"]
    assert plan["environment"]["reasons"] == ["cbs"]
    assert plan["environment"]["profiles"] == ["ubuntu24", "ubuntu26"]
    assert plan["environment"]["exclude"] == ["rivet"]
    assert _input(plan, "quick", "fixture")["ref"] == "fixture.sample"
    assert "generator" not in json.dumps([item["id"] for item in plan["tools"]])
    assert plan["boundaries"] == []


def test_cbs_physics_selects_the_generated_closure(tmp_path):
    root = write_atlas(tmp_path)
    plan = compile_target(root / "bin" / "atlas.yaml", plan="physics")
    again = compile_target(root / "bin" / "atlas.yaml", plan="physics")
    assert json.dumps(plan) == json.dumps(again)
    _assert_topo(plan)
    _no_nulls(plan)
    assert set(plan["order"]) == {
        "w/prepare", "w/simulate", "w/verify",
        "z/prepare", "z/simulate", "z/verify",
        "analyze", "normalize",
    }
    assert [item["id"] for item in plan["tools"]] == ["cbs", "generator"]
    assert plan["tools"][1]["package"] == "jforge-mg5amc"
    assert plan["tools"][1]["status"] == "pending"
    assert [item["id"] for item in plan["resources"]] == [
        "settings", "proc_w", "proc_z", "template", "model", "pdf",
    ]
    assert {item["id"] for item in plan["resources"] if item["form"] == "url"} == {"model", "pdf"}
    assert [item["id"] for item in plan["parameters"]] == [
        "analysis", "region", "events", "seed_w", "seed_z", "seed_cbs",
    ]
    assert _input(plan, "w/prepare", "seed")["value"] == 4242
    assert _input(plan, "z/prepare", "seed")["value"] == 4243
    assert _input(plan, "w/prepare", "channel")["value"] == "W"
    assert _node(plan, "w/simulate")["resources"] == {"cores": 1, "memory": "8G", "time": "4h"}
    assert _node(plan, "w/simulate")["uses"][0]["capability"] == "mg5-pythia8"
    assert _node(plan, "analyze")["resources"]["time"] == "2h"
    boundaries = {item["path"]: item for item in plan["boundaries"]}
    assert boundaries["w"]["reuse"] is True and boundaries["z"]["reuse"] is True
    assert {(item["boundary"], item["source"]) for item in plan["output_maps"]} == {
        ("w", "w/verify"), ("z", "z/verify"),
    }
    data = {(edge["source"], edge["target"], edge["ports"]["target"]) for edge in plan["edges"] if edge["kind"] == "data"}
    assert ("w/verify", "analyze", "samples") in data
    assert ("z/verify", "analyze", "samples") in data
    assert ("analyze", "normalize", "summary") in data
    assert any(edge["kind"] == "control" and edge["via"] == "w" for edge in plan["edges"])
    assert plan["cases"][0]["observe"][0]["unit"] == "events"
    assert plan["cases"][0]["observe"][1]["unit"] == "1"
    assert "fixture" not in plan["order"]
    assert str(tmp_path) not in json.dumps(plan)


def test_changing_seed_w_touches_only_that_branch(tmp_path):
    root = write_atlas(tmp_path)
    original = compile_target(root / "bin" / "atlas.yaml", plan="physics")
    text = (root / "bin" / "atlas.yaml").read_text().replace("seed_w: 4242", "seed_w: 9999")
    (root / "bin" / "atlas.yaml").write_text(text)
    changed = compile_target(root / "bin" / "atlas.yaml", plan="physics")
    assert original["order"] == changed["order"]
    assert _input(changed, "w/prepare", "seed")["value"] == 9999
    assert _input(changed, "w/verify", "seed")["value"] == 9999
    assert _input(changed, "z/prepare", "seed")["value"] == 4243
    assert _input(changed, "z/verify", "seed")["value"] == 4243
    analyze = json.dumps(_node(changed, "analyze")["inputs"])
    assert "9999" not in analyze and "4242" not in analyze


def test_unselected_missing_file_does_not_block_physics(tmp_path):
    root = write_atlas(tmp_path, smoke=False)
    plan = compile_target(root / "bin" / "atlas.yaml", plan="physics")
    assert "fixture" not in plan["order"]
    assert "fixed" not in {item["id"] for item in plan["resources"]}


def test_selected_missing_file_blocks_check(tmp_path):
    root = write_atlas(tmp_path, smoke=False)
    diagnostics = _fail(root / "bin" / "atlas.yaml", plan="check")
    assert any(item.code == "path.invalid" for item in diagnostics)
    assert all("proc_card" not in item.message for item in diagnostics)


def test_nested_module_matches_the_flat_closure(tmp_path):
    write_text(
        tmp_path,
        "modules/pair.yaml",
        "schema_version: 1\nkind: module\nname: pair\nrevision: \"1\"\n"
        "inputs:\n"
        "  left: {type: json}\n  right: {type: json}\n  expected: {type: json}\n"
        "modules:\n"
        "  total:\n    type: python.call\n"
        "    inputs: {function: pkg.add, args: [\"${inputs.left}\", \"${inputs.right}\"]}\n"
        "  judge:\n    type: assert.equal\n"
        "    inputs: {actual: \"${total.result}\", expected: \"${inputs.expected}\"}\n"
        "outputs:\n  matched: {type: boolean, from: \"${judge.matched}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/nested.yaml",
        "schema_version: 1\nkind: record\nname: nested\nrevision: \"1\"\ntitle: Nested\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "imports:\n  pair: {path: modules/pair.yaml, revision: \"1\"}\n"
        "parameters: {left: 1, right: 2, expected: 3}\n"
        "modules:\n  box:\n    type: pair\n"
        "    inputs: {left: \"${parameters.left}\", right: \"${parameters.right}\", expected: \"${parameters.expected}\"}\n"
        "cases:\n  addition: {title: Add, target: box}\n"
        "plans: {daily: [addition], check: [addition]}\n",
    )
    write_text(
        tmp_path,
        "bin/flat.yaml",
        "schema_version: 1\nkind: record\nname: flat\nrevision: \"1\"\ntitle: Flat\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "parameters: {left: 1, right: 2, expected: 3}\n"
        "modules:\n"
        "  judge:\n    type: assert.equal\n"
        "    inputs: {actual: \"${total.result}\", expected: \"${parameters.expected}\"}\n"
        "  total:\n    type: python.call\n"
        "    inputs: {function: pkg.add, args: [\"${parameters.left}\", \"${parameters.right}\"]}\n"
        "cases:\n  addition: {title: Add, target: judge}\n"
        "plans: {daily: [addition], check: [addition]}\n",
    )
    nested = compile_target(tmp_path / "bin" / "nested.yaml", plan="check")
    flat = compile_target(tmp_path / "bin" / "flat.yaml", plan="check")
    assert [item["capability"] for item in nested["nodes"]] == ["python.call", "assert.equal"]
    assert [item["capability"] for item in flat["nodes"]] == ["python.call", "assert.equal"]
    assert _input(nested, "box/total", "args")["value"] == _input(flat, "total", "args")["value"] == [1, 2]
    assert _input(nested, "box/judge", "expected")["value"] == _input(flat, "judge", "expected")["value"] == 3
    assert nested["edges"][0]["ports"] == flat["edges"][0]["ports"] == {"source": "result", "target": "actual"}
    assert nested["nodes"][0]["path"] != flat["nodes"][0]["path"]
    assert nested["output_maps"][0]["source"] == "box/judge"


def test_shared_predecessor_and_nested_references(tmp_path):
    write_text(
        tmp_path,
        "bin/join.yaml",
        "schema_version: 1\nkind: record\nname: join\nrevision: \"1\"\ntitle: Join\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n"
        "  sink:\n    type: python.call\n"
        "    inputs:\n      function: pkg.sink\n"
        "      args: [\"${left.result}\", \"${right.result}\"]\n"
        "      kwargs: {shared: \"${source.result}\"}\n"
        "  left:\n    type: python.call\n"
        "    inputs: {function: pkg.left, args: [\"${source.result}\"]}\n"
        "  right:\n    type: python.call\n"
        "    inputs: {function: pkg.right, args: [\"${source.result}\"]}\n"
        "  source:\n    type: python.call\n"
        "    inputs: {function: pkg.source, args: [7]}\n"
        "cases:\n  one: {title: Join, target: sink}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    plan = compile_target(tmp_path / "bin" / "join.yaml", plan="check")
    _assert_topo(plan)
    assert plan["order"].count("source") == 1
    assert plan["order"][0] == "source"
    assert plan["order"][-1] == "sink"
    pointers = {(edge["target"], edge.get("pointer")) for edge in plan["edges"] if edge["source"] == "source"}
    assert ("left", "/0") in pointers
    assert ("right", "/0") in pointers
    assert ("sink", "/shared") in pointers
    assert _input(plan, "sink", "args")["origin"] == "literal"
    assert _input(plan, "sink", "args")["bindings"][0]["ref"] == "left.result"


def test_needs_add_control_edges_and_cycles(tmp_path):
    write_text(
        tmp_path,
        "bin/order.yaml",
        "schema_version: 1\nkind: record\nname: order\nrevision: \"1\"\ntitle: Order\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n"
        "  sink:\n    type: python.call\n    needs: [earlier]\n"
        "    inputs: {function: pkg.sink}\n"
        "  earlier:\n    type: python.call\n    inputs: {function: pkg.earlier}\n"
        "cases:\n  one: {title: Order, target: sink}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    plan = compile_target(tmp_path / "bin" / "order.yaml", plan="check")
    _assert_topo(plan)
    assert plan["order"] == ["earlier", "sink"]
    assert plan["edges"][0]["kind"] == "control"
    write_text(
        tmp_path,
        "bin/cycle.yaml",
        "schema_version: 1\nkind: record\nname: cycle-case\nrevision: \"1\"\ntitle: Cycle\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: echo}\n"
        "modules:\n"
        "  left:\n    type: command.run\n    uses: {program: subject}\n    needs: [right]\n"
        "    inputs: {argv: [left]}\n"
        "  right:\n    type: command.run\n    uses: {program: subject}\n    needs: [left]\n"
        "    inputs: {argv: [right]}\n"
        "cases:\n  one: {title: Cycle, target: left}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    assert "graph.cycle" in _codes(tmp_path / "bin" / "cycle.yaml", plan="check")


def test_units_slots_booleans_and_duplicate_keys(tmp_path):
    write_text(
        tmp_path,
        "modules/kinds.yaml",
        "schema_version: 1\nprovider: kinds\nrevision: \"1\"\n"
        "capabilities:\n"
        "  take:\n    inputs: {value: {type: integer}}\n    outputs: {value: {type: integer}}\n"
        "  maybe:\n"
        "    inputs: {value: {type: integer, required: false, nullable: true}}\n"
        "    outputs: {value: {type: integer, required: false}}\n"
        "  measured:\n    inputs: {}\n    outputs: {value: {type: number, unit: events}}\n"
        "  consume:\n"
        "    inputs: {value: {type: number, unit: pb}}\n"
        "    outputs: {ok: {type: boolean}}\n"
        "  choose:\n"
        "    one_of: [[left], [right]]\n"
        "    inputs:\n"
        "      left: {type: integer, required: false}\n"
        "      right: {type: integer, required: false}\n"
        "    outputs: {value: {type: integer}}\n",
    )
    write_text(
        tmp_path,
        "bin/typed.yaml",
        "schema_version: 1\nkind: record\nname: typed\nrevision: \"1\"\ntitle: Typed\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "imports:\n  kinds: {provider: kinds, revision: \"1\", descriptor: modules/kinds.yaml}\n"
        "modules:\n"
        "  sink:\n    type: kinds.take\n    inputs: {value: true}\n"
        "  empty:\n    type: kinds.maybe\n"
        "  later:\n    type: kinds.take\n    inputs: {value: \"${empty.value}\"}\n"
        "  src:\n    type: kinds.measured\n"
        "  dst:\n    type: kinds.consume\n    inputs: {value: \"${src.value}\"}\n"
        "  both:\n    type: kinds.choose\n    inputs: {left: 1, right: 2}\n"
        "  none:\n    type: kinds.choose\n"
        "  run:\n    type: command.run\n    inputs: {argv: [echo]}\n"
        "cases:\n  one: {title: Typed, target: sink}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    codes = _codes(tmp_path / "bin" / "typed.yaml", plan="check")
    assert {"graph.type", "graph.unit", "graph.exclusive", "graph.slot"} <= codes
    write_text(tmp_path, "bin/dup.yaml", "schema_version: 1\nkind: record\nname: dup\nrevision: \"1\"\n"
               "title: Dup\ndefault: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
               "modules:\n  sink: {type: python.call, inputs: {function: pkg.a}}\n"
               "  sink: {type: python.call, inputs: {function: pkg.b}}\n"
               "cases:\n  one: {title: Dup, target: sink}\nplans: {daily: [one], check: [one]}\n")
    assert "yaml.duplicate-key" in _codes(tmp_path / "bin" / "dup.yaml", plan="check")


def test_import_cycle_private_port_and_parameter_scope(tmp_path):
    write_text(
        tmp_path,
        "modules/loop.yaml",
        "schema_version: 1\nkind: module\nname: loop\nrevision: \"1\"\n"
        "imports:\n  loop: {path: modules/loop.yaml, revision: \"1\"}\n"
        "inputs: {value: {type: integer}}\n"
        "modules:\n  inner:\n    type: loop\n    inputs: {value: \"${inputs.value}\"}\n"
        "outputs:\n  value: {type: integer, from: \"${inner.value}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/loop.yaml",
        "schema_version: 1\nkind: record\nname: loop-case\nrevision: \"1\"\ntitle: Loop\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "imports:\n  loop: {path: modules/loop.yaml, revision: \"1\"}\n"
        "modules:\n  sink:\n    type: loop\n    inputs: {value: 1}\n"
        "cases:\n  one: {title: Loop, target: sink}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    assert "graph.import-cycle" in _codes(tmp_path / "bin" / "loop.yaml", plan="check")
    write_text(
        tmp_path,
        "modules/box.yaml",
        "schema_version: 1\nkind: module\nname: box\nrevision: \"1\"\n"
        "inputs: {left: {type: integer}}\n"
        "modules:\n  inner:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.left}\", \"${parameters.left}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${inner.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/private.yaml",
        "schema_version: 1\nkind: record\nname: private-case\nrevision: \"1\"\ntitle: Private\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "parameters: {left: 1}\n"
        "imports:\n  box: {path: modules/box.yaml, revision: \"1\"}\n"
        "modules:\n"
        "  wrapped:\n    type: box\n    inputs: {left: 1}\n"
        "  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.peek, args: [\"${wrapped.inner.result}\"]}\n"
        "cases:\n  one: {title: Private, target: sink}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    codes = _codes(tmp_path / "bin" / "private.yaml", plan="check")
    assert "reference.scope" in codes
    assert "graph.private" in codes


def test_matrix_and_repeat_create_distinct_instances(tmp_path):
    write_text(
        tmp_path,
        "bin/sweep.yaml",
        "schema_version: 1\nkind: record\nname: sweep\nrevision: \"1\"\ntitle: Sweep\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.scale, args: [\"${matrix.factor}\", \"${repeat}\"]}\n"
        "cases:\n  one:\n    title: Sweep\n    target: sink\n"
        "    matrix: {factor: [1, 2]}\n    repeat: 2\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    plan = compile_target(tmp_path / "bin" / "sweep.yaml", plan="check")
    assert [item["key"] for item in plan["cases"][0]["variants"]] == [
        "repeat=1,factor=1", "repeat=2,factor=1", "repeat=1,factor=2", "repeat=2,factor=2",
    ]
    assert _input(plan, "sink@repeat=1,factor=2", "args")["value"] == [2, 1]
    assert _input(plan, "sink@repeat=2,factor=1", "args")["value"] == [1, 2]
    assert len(plan["nodes"]) == 4


def test_caller_limits_stop_expansion(tmp_path):
    root = write_arithmetic(tmp_path)
    assert "graph.limit" in _codes(root / "bin" / "arithmetic.yaml", plan="check", limits=Limits(max_nodes=1))
    write_text(
        tmp_path,
        "modules/pair.yaml",
        "schema_version: 1\nkind: module\nname: pair\nrevision: \"1\"\n"
        "inputs: {value: {type: json}}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.id, args: [\"${inputs.value}\"]}\n"
        "outputs:\n  result: {type: json, from: \"${sink.result}\"}\n",
    )
    write_text(
        tmp_path,
        "bin/deep.yaml",
        "schema_version: 1\nkind: record\nname: deep\nrevision: \"1\"\ntitle: Deep\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "imports:\n  pair: {path: modules/pair.yaml, revision: \"1\"}\n"
        "modules:\n  sink:\n    type: pair\n    inputs: {value: 1}\n"
        "cases:\n  one: {title: Deep, target: sink}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    assert "graph.limit" in _codes(tmp_path / "bin" / "deep.yaml", plan="check", limits=Limits(max_depth=0))
    write_text(
        tmp_path,
        "bin/sweep.yaml",
        "schema_version: 1\nkind: record\nname: sweep\nrevision: \"1\"\ntitle: Sweep\n"
        "default: daily\nsubject: {id: runtime, kind: command, name: python3}\n"
        "modules:\n  sink:\n    type: python.call\n"
        "    inputs: {function: pkg.scale, args: [\"${matrix.factor}\"]}\n"
        "cases:\n  one:\n    title: Sweep\n    target: sink\n    matrix: {factor: [1, 2]}\n"
        "plans: {daily: [one], check: [one]}\n",
    )
    assert "graph.limit" in _codes(tmp_path / "bin" / "sweep.yaml", plan="check", limits=Limits(max_variants=1))
