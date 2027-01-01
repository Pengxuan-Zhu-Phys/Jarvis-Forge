"""Calculator integration through ordinary record imports, execution and archive replay."""

import json
from pathlib import Path

import pytest
import yaml

from jarvis_forge.verification import VerificationError, compile_target, run_target
from jarvis_forge.verification.evidence import read_result
from verification_examples import ARITHMETIC_RECORD


def recipe():
    return {
        "kind": "calculator",
        "name": "measure",
        "revision": "1",
        "tools": {"program": {"capability": "command"}},
        "inputs": {"job": {"type": "object"}, "card": {"type": "artifact", "kind": "file"}},
        "steps": [
            {
                "id": "run",
                "reuse": True,
                "data": {"n": "${inputs.job.n}", "offset": 10},
                "input": [
                    {
                        "name": "card",
                        "type": "Text",
                        "path": "seed",
                        "source": "${inputs.card}",
                        "save": True,
                        "actions": [
                            {
                                "type": "Replace",
                                "mode": "typed",
                                "variables": [
                                    {
                                        "name": "seed",
                                        "placeholder": ">>>N<<<",
                                        "expression": "math.add(n, offset)",
                                    }
                                ],
                            }
                        ],
                    }
                ],
                "command": [
                    {
                        "id": "setup",
                        "tool": "program",
                        "cwd": ".",
                        "argv": [
                            "-c",
                            "import os; os.mkdir('nested'); assert os.environ['X']==os.getcwd(); print(open('seed').read())",
                        ],
                        "env": {"X": {"path": "."}},
                        "stdout": "nested.in",
                    },
                    {
                        "tool": "program",
                        "cwd": ".",
                        "argv": ["-c", "import os; assert 'X' not in os.environ; print(int(input()))"],
                        "stdin": "nested.in",
                        "stdout": "nested/in",
                    },
                    {
                        "tool": "program",
                        "cwd": "nested",
                        "argv": [
                            "-c",
                            "import json; print(json.dumps({'answer':int(input())})); raise SystemExit(7)",
                        ],
                        "exit_codes": [7],
                        "stdin": "in",
                        "stdout": "result.json",
                    },
                ],
                "output": [
                    {
                        "name": "result",
                        "type": "JSON",
                        "path": "nested/result.json",
                        "save": True,
                        "strict": True,
                        "variables": [{"name": "answer", "entry": "answer"}],
                    }
                ],
            }
        ],
        "outputs": {"value": "${steps.run.output.result.values.answer}"},
    }


def record(tmp_path, definition, numbers=(1,)):
    card = tmp_path / "template"
    card.write_text(">>>N<<<")
    (tmp_path / "recipe.yaml").write_text(json.dumps(definition, indent=2))
    data = yaml.safe_load(ARITHMETIC_RECORD)
    data["parameters"] = {"jobs": [{"n": n} for n in numbers]}
    data["inputs"] = {"template": {"path": "template"}}
    data["imports"] = {"measure": {"path": "recipe.yaml", "revision": "1"}}
    data["modules"] = {
        f"sample{i}": {
            "type": "measure",
            "uses": {"program": "subject"},
            "inputs": {"card": "${inputs.template}", "job": f"${{parameters.jobs[{i}]}}"},
        }
        for i in range(len(numbers))
    }
    data["modules"]["verify"] = {
        "type": "assert.equal",
        "inputs": {
            "actual": [f"${{sample{i}.value}}" for i in range(len(numbers))],
            "expected": [n + 10 for n in numbers],
        },
    }
    data["cases"]["addition"].pop("observe")
    data["execution"]["max_concurrency"] = 3
    return data


def write(tmp_path, data):
    path = tmp_path / "bin/test.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data, indent=2))
    return path


def execute(tmp_path, data):
    result = run_target(write(tmp_path, data), root=tmp_path / ".jforge/runs")
    directory = Path(result["directory"])
    return read_result(directory), directory


def test_explicit_steps(tmp_path):
    data = record(tmp_path, recipe(), [4, 3, 1, 5, 2])
    result, directory = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed", result["cases"]
    assert len(list(directory.rglob("command.json"))) == 15
    assert (tmp_path / "template").read_text() == ">>>N<<<"
    traces = [json.loads(p.read_text()) for p in directory.rglob("trace.json")]
    assert all(t["expressions"][0]["type"] == "int" for t in traces)
    assert len(traces) == 5
    result, reused = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert len(list(reused.rglob("reuse.json"))) == 5


def test_cancelled_steps_keep_their_saved_tree(tmp_path):
    """Continue after a finished step that saved an empty directory and an executable."""
    import threading
    import time
    from jarvis_forge.verification import resume_run
    definition = recipe()
    step = definition["steps"][0]
    step["reuse"] = False
    step["input"].insert(0, {"name": "work", "path": "PROC", "kind": "tree", "writable": True,
                             "source": "${steps.prepare.output.folder.file}"})
    log, gate = tmp_path / "log", tmp_path / "gate"
    log.touch()
    note = f"import os,pathlib,time; open({str(log)!r},'a').write('%s ');"
    step["command"][0]["argv"][1] = (
        note % "run" + f"\nwhile not os.path.exists({str(gate)!r}): time.sleep(.05)\n"
        "assert os.path.isdir('PROC/empty') and os.access('PROC/run', os.X_OK)\n"
        "os.rename('PROC', 'nested'); print(open('seed').read())")
    definition["steps"].insert(0, {
        "id": "prepare", "input": [],
        "command": [{"tool": "program", "cwd": ".", "argv": ["-c", note % "prepare" + (
            "p=pathlib.Path('PROC/empty'); p.mkdir(parents=True); p=p.parent/'run'; p.write_text('data'); p.chmod(0o700)")]}],
        "output": [{"name": "folder", "kind": "tree", "path": "PROC", "require": ["empty", "run"]}],
    })
    path = write(tmp_path, record(tmp_path, definition))
    cancel = threading.Event()

    def trip():
        while "run" not in log.read_text():
            time.sleep(0.02)
        cancel.set()

    threading.Thread(target=trip, daemon=True).start()
    stopped = run_target(path, root=tmp_path / ".jforge/runs", cancel=cancel)
    assert stopped["summary"]["status"] == "cancelled", stopped["cases"]
    gate.touch()
    result = resume_run(stopped["directory"], project=tmp_path)
    assert result["summary"]["status"] == "passed", result["cases"]
    assert log.read_text().split() == ["prepare", "run", "run"]
    assert read_result(result["directory"])["digest"] == result["digest"]


def test_tree_and_foreach(tmp_path):
    definition = recipe()
    loop = definition["steps"][0]
    loop["foreach"] = {"sample": "${inputs.jobs}"}
    loop["data"]["n"] = "${item.sample.n}"
    loop["input"].insert(
        0,
        {
            "name": "work",
            "path": "PROC",
            "kind": "tree",
            "writable": True,
            "source": "${steps.prepare.output.folder.file}",
        },
    )
    loop["command"][0]["argv"][1] = "import os; os.rename('PROC','nested'); print(open('seed').read())"
    definition["inputs"] = {"jobs": {"type": "array"}, "card": {"type": "artifact", "kind": "file"}}
    definition["steps"].insert(
        0,
        {
            "id": "prepare",
            "input": [],
            "reuse": True,
            "command": [
                {
                    "tool": "program",
                    "cwd": ".",
                    "argv": [
                        "-c",
                        "import pathlib; p=pathlib.Path('PROC/empty'); p.mkdir(parents=True);"
                        "p=p.parent/'run'; p.write_text('data'); p.chmod(0o700)",
                    ],
                }
            ],
            "output": [{"name": "folder", "kind": "tree", "path": "PROC", "require": ["empty", "run"]}],
        },
    )
    definition["outputs"]["value"] = "${steps.run[*].output.result.values.answer}"
    data = record(tmp_path, definition)
    data["modules"]["sample0"]["inputs"] = {"card": "${inputs.template}", "jobs": "${parameters.jobs}"}
    data["parameters"]["jobs"] = [{"n": 3}, {"n": 1}, {"n": 3}]
    data["modules"]["verify"]["inputs"] = {"actual": "${sample0.value}", "expected": [13, 11, 13]}
    result, directory = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed", result["cases"]
    assert len(list(directory.rglob("work/nested/empty"))) == 3
    data["parameters"]["jobs"][1]["n"] = 6
    data["modules"]["verify"]["inputs"]["expected"][1] = 16
    result, replay = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed", result["cases"]
    assert len(list(replay.rglob("reuse.json"))) == 3
    assert next(replay.rglob("work/nested/run")).stat().st_mode & 0o100
    assert next(replay.rglob("work/nested/empty")).is_dir()


def test_failure_retry_and_timeout(tmp_path):
    definition = recipe()
    commands = definition["steps"][0]["command"]
    commands.insert(
        1,
        {
            "tool": "program",
            "id": "fragile",
            "cwd": ".",
            "argv": [
                "-c",
                "import sys,pathlib; p=pathlib.Path(sys.argv[1]); first=not p.exists(); p.touch();"
                "print('deliberate failure',file=sys.stderr); sys.exit(int(first))",
                str(tmp_path / "counter"),
            ],
        },
    )
    data = record(tmp_path, definition)
    data["modules"]["sample0"].update(retries=1, timeout_seconds=120)
    data["execution"]["timeout_seconds"] = 7200
    result, folder = execute(tmp_path, data)
    plan = json.loads((folder / "plan.json").read_text())
    module, = [m for m in plan["modules"] if m["instance"].startswith("sample0/")]
    assert (module["timeout_seconds"], module["timeout_source"]) == (120, "composite")
    assert result["summary"]["status"] == "passed", result["cases"]
    logs = sorted(folder.rglob("commands/0002/command.json"))
    assert [json.loads(f.read_text())["exit"] for f in logs] == [1, 0]
    assert "deliberate failure" in (logs[0].parent / "stderr.log").read_text()
    assert not (logs[0].parents[1] / "0003").exists()
    commands[1].update(argv=["-c", "import time;time.sleep(10)"], timeout_seconds=0.1)
    data = record(tmp_path, definition)
    result, folder = execute(tmp_path, data)
    assert result["summary"]["status"] != "passed"
    assert len(list(folder.rglob("command.json"))) == 2
    assert not list(folder.rglob("saved.json"))


def test_independent_tools(tmp_path):
    definition = recipe()
    definition["tools"]["copy"] = {"capability": "command"}
    definition["steps"][0]["command"] = [
        {"tool": "copy", "argv": ["seed", "data"], "cwd": "."},
        {"tool": "program", "argv": ["data"], "cwd": ".", "stdout": "result.json"},
    ]
    definition["steps"][0]["output"][0].update(
        path="result.json", variables=[{"name": "answer", "entry": "n"}]
    )
    data = record(tmp_path, definition)
    (tmp_path / "template").write_text('{"n":>>>N<<<}')
    data["tools"] = {
        "reader": {"kind": "command", "name": "cat"},
        "transfer": {"kind": "command", "name": "cp"},
    }
    data["modules"]["sample0"]["uses"] = {"program": "reader", "copy": "transfer"}
    result, directory = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed", result["cases"]
    assert len(list(directory.rglob("command.json"))) == 2


def test_bad_calculator_plans(tmp_path):
    def reject(edit):
        definition = recipe()
        edit(definition["steps"][0])
        data = record(tmp_path, definition)
        with pytest.raises(VerificationError):
            compile_target(write(tmp_path, data))

    for bad in ["ls", [], ["ls"], {"tool": "program"}, [{"cwd": "."}], [{"tool": "program"}]]:
        reject(lambda s: s.update(command=bad))
    for bad in [
        dict(cwd="../escape"),
        dict(argv="ls"),
        dict(argv=[False]),
        dict(stdin="/tmp/file"),
        dict(stdout="same", stderr="same"),
        dict(timeout_seconds=0),
        dict(exit_codes=[True]),
        dict(env={"X": 1}),
        dict(tool="unknown"),
        dict(env={"API_TOKEN": "no"}),
    ]:
        reject(lambda s: s["command"][0].update(bad))
    for bad in ["add(n,offset)", "math.unknown(n,offset)", "math.add(n)", "math.add(n,absent)", "n/0"]:
        reject(lambda s: s["input"][0]["actions"][0]["variables"][0].update(expression=bad))
    reject(lambda s: s["input"][0].update(source="${steps.run.output.result.file}"))
    reject(lambda s: s["input"][0].update(path="../escape"))
    reject(lambda s: s["output"][0].update(type="NoReader"))
    reject(lambda s: s["output"][0].update(kind="file"))
    reject(lambda s: s["data"].update(n="${steps.later.output.x.values.n}"))


def test_failed_explicit_member(tmp_path):
    definition = recipe()
    definition["steps"][0]["command"].insert(
        0,
        {
            "tool": "program",
            "cwd": ".",
            "argv": ["-c", "import sys; sys.exit(int(int(open('seed').read())==10))"],
        },
    )
    data = record(tmp_path, definition, [4, 3, 0, 5, 2])
    failed, folder = execute(tmp_path, data)
    assert failed["cases"][0]["error"]["source"] == "sample2/run"
    assert len(list(folder.rglob("saved.json"))) == 4
    data["parameters"]["jobs"][2]["n"] = 9
    data["modules"]["verify"]["inputs"]["expected"][2] = 19
    passed, folder = execute(tmp_path, data)
    assert passed["summary"]["status"] == "passed"
    assert len(list(folder.rglob("reuse.json"))) == 4
    assert len(list(folder.rglob("command.json"))) == 4


def test_nested_handles_and_dynamic_readout(tmp_path):
    definition = recipe()
    step = definition["steps"][0]
    step["data"] = {"jobs": [{"events": ["${inputs.card}"]}]}
    step["input"] = [
        {
            "name": "config",
            "source": "${inputs.config}",
            "type": "YAML",
            "path": "in.yaml",
            "save": True,
            "actions": [{"type": "Replace", "mode": "typed", "variables": "${inputs.bindings}"}],
        }
    ]
    step["command"] = [
        {"tool": "program", "cwd": ".", "argv": ["-c", "import shutil;shutil.copyfile('in.yaml','out.yaml')"]}
    ]
    step["output"] = [
        {"name": "result", "path": "out.yaml", "type": "YAML", "variables": "${inputs.readout}"}
    ]
    definition["inputs"].update(
        config={"type": "artifact", "kind": "file"}, bindings={"type": "array"}, readout={"type": "array"}
    )
    data = record(tmp_path, definition)
    (tmp_path / "config").write_text('jobs: ">>>JOBS<<<" # keep\n')
    data["inputs"]["config"] = {"path": "config"}
    data["modules"]["sample0"]["inputs"].update(
        config="${inputs.config}",
        bindings=[{"name": "jobs", "placeholder": ">>>JOBS<<<"}],
        readout=[{"name": "answer", "entry": ["jobs", 0, "events", 0]}],
    )
    data["modules"]["verify"]["inputs"]["expected"] = [".bindings/0/template"]
    result, folder = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed", result["cases"]
    assert next(folder.rglob("saved/input/config/in.yaml")).read_text().endswith("# keep\n")
    assert next(folder.rglob("work/.bindings/0/template")).read_text() == ">>>N<<<"
    data["modules"]["sample0"]["inputs"]["readout"] = [{"name": "answer", "entry": "absent"}]
    result, folder = execute(tmp_path, data)
    assert result["summary"]["status"] == "failed"
    assert not list(folder.rglob("saved.json"))


def test_path_and_archive_guards(tmp_path):
    definition = recipe()
    commands = definition["steps"][0]["command"]
    commands[0]["argv"][1] = "import os;os.symlink('..','nested')"
    data = record(tmp_path, definition)
    failed, folder = execute(tmp_path, data)
    assert failed["summary"]["status"] == "failed"
    assert not (folder / "result.json").is_symlink()
    assert not list(folder.rglob("saved.json"))
    definition = recipe()
    commands = definition["steps"][0]["command"]
    commands[0]["stdout"] = "seed"
    data = record(tmp_path, definition)
    failed, folder = execute(tmp_path, data)
    assert failed["summary"]["status"] == "failed"
    assert next(folder.rglob("work/seed")).read_text() == "11"
    data = record(tmp_path, recipe())
    result, folder = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    next(folder.rglob("commands/0001/stdout.log")).write_text("edited")
    with pytest.raises(VerificationError):
        read_result(folder)
    result, rerun = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert not list(rerun.rglob("reuse.json"))


def test_step_value_binding(tmp_path):
    definition = recipe()
    prepare = definition["steps"][0]
    second = json.loads(json.dumps(prepare))
    second["id"] = "finish"
    second["data"] = {"n": "${steps.run.output.result.values.answer}", "offset": 2}
    second["input"][0]["source"] = "${steps.run.input.card.file}"
    second["input"][0]["actions"][0]["variables"][0]["placeholder"] = "11"
    definition["steps"].append(second)
    definition["outputs"]["value"] = "${steps.finish.output.result.values.answer}"
    data = record(tmp_path, definition)
    data["modules"]["verify"]["inputs"]["expected"] = [13]
    result, folder = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed", result["cases"]
    assert len(list(folder.rglob("trace.json"))) == 2
    result, folder = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    assert len(list(folder.rglob("reuse.json"))) == 2


def test_private_tree_identity(tmp_path):
    definition = recipe()
    definition["inputs"]["assets"] = {"type": "artifact", "kind": "tree"}
    step = definition["steps"][0]
    step["input"].insert(
        0, {"name": "assets", "kind": "tree", "source": "${inputs.assets}", "path": "assets"}
    )
    data = record(tmp_path, definition)
    data["inputs"]["assets"] = {"path": "assets", "media_type": "application/x-directory"}
    data["modules"]["sample0"]["inputs"]["assets"] = "${inputs.assets}"
    tree = tmp_path / "assets"
    tree.mkdir()
    tool = tree / "tool"
    tool.write_text("unchanged")
    tool.chmod(0o600)
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"
    _, cached = execute(tmp_path, data)
    assert list(cached.rglob("reuse.json"))
    tool.chmod(0o700)
    result, changed = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed" and not list(changed.rglob("reuse.json"))
    assert next(changed.rglob("work/assets/tool")).stat().st_mode & 0o100
    (tree / "empty").mkdir()
    result, changed = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed" and not list(changed.rglob("reuse.json"))
    assert next(changed.rglob("work/assets/empty")).is_dir()


def test_reference_readback(tmp_path):
    definition = recipe()
    step = definition["steps"][0]
    definition["inputs"]["base"] = {"type": "artifact", "kind": "tree"}
    source = {
        "name": "base",
        "kind": "tree",
        "source": "${inputs.base}",
        "path": "original",
    }
    step["input"].append(source)
    rule = {
        "input": "base",
        "path": "original.json",
        "fields": ["answer"],
        "rtol": 1e-6,
    }
    output = step["output"][0]
    output["against"] = rule
    output["variables"].append({"name": "extra", "entry": "extra"})
    step["command"][-1]["argv"][1] = (
        'print(\'{"answer":11,"extra":2}\'); raise SystemExit(7)'
    )
    base = tmp_path / "base"
    base.mkdir()
    original = base / "original.json"
    original.write_text('{"answer":11.000001}')

    def bound():
        data = record(tmp_path, definition)
        data["inputs"]["base"] = {
            "path": "base",
            "media_type": "application/x-directory",
        }
        data["modules"]["sample0"]["inputs"]["base"] = "${inputs.base}"
        return data

    result, directory = execute(tmp_path, bound())
    assert result["summary"]["status"] == "passed", result["cases"]
    trace = json.loads(next(directory.rglob("trace.json")).read_text())
    assert trace["references"]["result"] == {
        "path": "original/original.json",
        "expected": {"answer": 11.000001},
        "actual": {"answer": 11},
    }
    original.write_text('{"answer":12}')
    failed, directory = execute(tmp_path, bound())
    assert failed["summary"]["status"] == "failed"
    assert any("result.answer" in p.read_text() for p in directory.rglob("stderr.log"))
    original.write_text('{"other":11}')
    failed, directory = execute(tmp_path, bound())
    assert failed["summary"]["status"] == "failed"
    assert not list(directory.rglob("command.json"))
    for change in [
        {"input": "card"},
        {"input": "unknown"},
        {"path": "../other"},
        {"fields": []},
        {"fields": ["bad"]},
        {"fields": ["answer", "answer"]},
        {"rtol": True},
        {"rtol": -1},
    ]:
        output["against"] = {**rule, **change}
        with pytest.raises(VerificationError):
            compile_target(write(tmp_path, bound()))
    output["against"] = rule
    # A program may edit its private copy. It cannot change the pre-command baseline.
    source["writable"] = True
    original.write_text('{"answer":12}')
    argv = step["command"][0]["argv"]
    saved = argv[1]
    argv[1] = """open('original/original.json', 'w').write('{"answer":11}'); """ + saved
    failed, directory = execute(tmp_path, bound())
    assert failed["summary"]["status"] == "failed"
    assert any("expected 12" in p.read_text() for p in directory.rglob("stderr.log"))
    assert original.read_text() == '{"answer":12}'
    argv[1] = saved
    source.update(kind="file", writable=False)
    definition["inputs"]["base"]["kind"] = "file"
    output["against"] = {"input": "base", "fields": ["answer"]}
    original.write_text('{"answer":11}')
    data = bound()
    data["inputs"]["base"] = {"path": "base/original.json"}
    result, _ = execute(tmp_path, data)
    assert result["summary"]["status"] == "passed"


def test_internal_links(tmp_path):
    """Replay a prepared tree with relocatable, live references inside each private copy."""
    definition = recipe()
    step = definition["steps"][0]
    step["input"].insert(0, {
        "name": "base", "path": "private", "kind": "tree", "writable": True,
        "source": "${steps.prepare.output.base.file}",
    })
    argv = step["command"][0]["argv"]
    original = argv[1]
    argv[1] = (
        "from pathlib import Path; f=Path('private/shared'); "
        "assert f.read_text()=='before'; f.write_text('after'); "
        "assert Path('private/sub/ref').read_text()=='after'; " + argv[1]
    )
    build = (
        "from pathlib import Path; d=Path('base/sub'); d.mkdir(parents=True); "
        "Path('base/shared').write_text('before'); "
        "Path('base/link').symlink_to('shared'); (d/'ref').symlink_to('../link')"
    )
    slot = {"name": "base", "kind": "tree", "path": "base", "links": "internal"}
    definition["steps"].insert(0, {
        "id": "prepare", "reuse": True, "input": [],
        "command": [{"tool": "program", "cwd": ".", "argv": ["-c", build]}],
        "output": [slot],
    })
    data = record(tmp_path, definition)
    for n in (1, 2):
        data["parameters"]["jobs"][0]["n"] = n
        data["modules"]["verify"]["inputs"]["expected"] = [n + 10]
        result, directory = execute(tmp_path, data)
        assert result["summary"]["status"] == "passed", result["cases"]
        assert next(directory.rglob("work/private/sub/ref")).is_symlink()
        assert next(directory.rglob("saved/output/base/base/shared")).read_text() == "before"
        assert not any(p.is_symlink() for p in next(directory.rglob("saved/output/base/base")).rglob("*"))
        assert len(list(directory.rglob("reuse.json"))) == n - 1
    slot.pop("links")
    failed, _ = execute(tmp_path, record(tmp_path, definition))
    assert failed["summary"]["status"] == "failed"
    slot["links"] = "internal"
    step["input"][0]["writable"] = False
    argv[1] = "from pathlib import Path; assert Path('private/sub/ref').read_text()=='before'; " + original
    result, _ = execute(tmp_path, record(tmp_path, definition))
    assert result["summary"]["status"] == "passed", result["cases"]
    for target in ["/etc/hosts", "../../outer", "../../base/shared", "../absent", "../sub", "ref"]:
        definition["steps"][0]["command"][0]["argv"][1] = (
            "open('outer','w').close(); " + build.replace("'../link'", repr(target))
        )
        failed, directory = execute(tmp_path, record(tmp_path, definition))
        assert failed["summary"]["status"] == "failed"
        assert not list(directory.rglob("work/private"))


def test_calculator_example_contracts():
    """All reference projects must validate against the actual installed adapters."""
    from jarvis_forge.verification.commands import validate_target

    examples = Path(__file__).resolve().parents[1] / "examples"
    projects = sorted(path.parent for path in examples.glob("*/jarvis.forge.yaml")
                      if (path.parent / "recipes").is_dir())
    assert projects
    for project in projects:
        result = validate_target(cwd=project)
        assert result["exit"] == 0, (project.name, result)


def test_portal_base_roundtrip(tmp_path):
    """Exercise the public input and output API without optional formats or Operas."""
    import asyncio
    from jarvis_forge.verification.portal_io import PortalIO

    io = PortalIO(tmp_path)
    slot = {"name": "sample", "type": "JSON", "path": "sample.json"}
    fields = [{"name": "x"}]
    asyncio.run(io.write(dict(slot, actions=[{"type": "Dump", "variables": fields}]), {"x": 7}))
    assert asyncio.run(io.read(dict(slot, variables=fields))) == {"x": 7}
