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
    data["modules"]["sample0"]["retries"] = 1
    result, folder = execute(tmp_path, data)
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
