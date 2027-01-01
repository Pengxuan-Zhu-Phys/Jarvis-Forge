"""Calculator leaves use the same request, attempt and outcome protocol as ordinary calls."""

import asyncio
import json
from copy import deepcopy
from pathlib import Path
import time

from ... import numeric
from ..calculator import artifacts, commands, reader, recipe, reference, validation
from ..calculator.providers import ProviderError
from ..identity import canonical, digest_text, file_digest
from .protocol import request_document, result_document, write_json


class _Adapter:
    capability: str

    def implementation(self, node, bindings):
        sources = [Path(__file__), Path(numeric.__file__), *sorted(Path(recipe.__file__).parent.glob("*.py"))]
        return {
            "id": f"forge.{self.capability}",
            "protocol": "jforge.module.request/1",
            "digest": digest_text(canonical({p.name: file_digest(p) for p in sources})),
        }


class Gather(_Adapter):
    capability = recipe.GATHER

    def bind_runtime(self, uses, bindings):
        return {}

    def reject(self, call):
        return None

    def execute(self, call):
        directory = Path(call["directory"])
        request = request_document(call)
        write_json(directory / "request.json", request)
        response = result_document(request, "succeeded", {"values": call["inputs"]["items"]}, [])
        write_json(directory / "response.json", response)
        for key in ("stdout", "stderr"):
            (directory / f"{key}.log").touch()
        return {"started": True, "returncode": 0, "killed": None, "response": response}


class Calculator(_Adapter):
    capability = recipe.STEP
    specialize = staticmethod(recipe.specialize)
    restore_saved = staticmethod(artifacts.restore_saved)

    def implementation(self, node, bindings):
        implementation = super().implementation(node, bindings)
        here = Path(__file__).parents[1]
        implementation["bridge"] = {k: file_digest(here / k) for k in ("portal_io.py", "formulas.py")}
        layout = next(i["value"] for i in node["inputs"] if i["port"] == "layout")
        step = next(i["value"] for i in node["inputs"] if i["port"] == "step")
        try:
            implementation["providers"] = validation.providers(step)
        except ProviderError as exc:
            implementation["problem"] = {"code": exc.code, "message": str(exc)}
            return implementation
        if implementation["providers"] != layout["providers"]:
            implementation["problem"] = {"code": "module.contract", "message": "Calculator provider changed"}
        return implementation

    def bind_runtime(self, uses, bindings):
        programs = {}
        for use in uses:
            binding = bindings[use["tool"]]
            path = binding.get("executable")
            if not path or not Path(path).is_file() or file_digest(Path(path)) != binding["digest"]:
                return {
                    "diagnostic": {
                        "code": "software.missing",
                        "message": f"Cannot verify command {use['slot']}",
                    }
                }
            programs[use["slot"]] = path
        return {"programs": programs}

    def reject(self, call):
        try:
            step = call["inputs"]["step"]
            if validation.providers(step) != call["inputs"]["layout"]["providers"]:
                raise ValueError("Calculator dependencies changed since planning")
        except ProviderError as exc:
            return {"code": exc.code, "message": str(exc)}
        except Exception as exc:
            return {"code": "module.contract", "message": str(exc)}
        return None

    def execute(self, call):
        directory = Path(call["directory"])
        request = request_document(call)
        write_json(directory / "request.json", request)
        (directory / "stdout.log").touch()
        (directory / "stderr.log").touch()
        attempt = Attempt(call)
        killed = None
        try:
            outputs = asyncio.run(attempt.run())
            response = result_document(request, "succeeded", outputs, [])
        except Exception as exc:
            if isinstance(exc, commands.Halt):
                killed = exc.reason
            message = f"{call['instance']} {attempt.phase}: {exc}"
            (directory / "stderr.log").write_text(message + "\n", encoding="utf-8")
            code = "command.exit" if isinstance(exc, commands.CommandExit) else "calculator.failed"
            response = result_document(request, "failed", {}, [{"code": code, "message": message}])
        write_json(directory / "response.json", response)
        files = (
            {"trace.json": file_digest(directory / "trace.json")}
            if (directory / "trace.json").is_file()
            else {}
        )
        for p in (directory / "commands").glob("*/*"):
            if p.is_file() and not p.is_symlink():
                files[p.relative_to(directory).as_posix()] = file_digest(p)
        if response["status"] == "succeeded":
            if attempt.workspace.bound and (directory / "bindings.json").is_file():
                files["bindings.json"] = file_digest(directory / "bindings.json")
            files["saved.json"] = file_digest(directory / "saved.json")
            for name, kind in attempt.workspace.manifest.items():
                if kind != "dir":
                    files[name] = file_digest(directory / name)
        return {"started": True, "returncode": 0, "killed": killed, "response": response, "artifacts": files}


class Attempt:
    def __init__(self, call):
        self.call = call
        self.phase = "prepare"
        self.trace = {"instance": call["instance"], "attempt": call["attempt"], "expressions": []}
        self.deadline = time.monotonic() + call["timeout"] if call.get("timeout") else None

    def record_expression(self, text, inputs, functions, result):
        self.trace["expressions"].append(
            {
                "slot": self.phase,
                "expression": text,
                "functions": functions,
                "inputs": inputs,
                "value": result,
                "type": type(result).__name__,
            }
        )

    async def run(self):
        call = self.call
        args = call["inputs"]
        step, layout = args["step"], args["layout"]
        workspace = self.workspace = artifacts.Workspace(call)
        result = {"input": {}, "output": {}}
        io = validation.validate(step, layout, workspace.work)
        if io:
            io.evaluate.trace = self.record_expression
        try:
            data = deepcopy(step["data"])
            for key, path in layout.get("data_sources", {}).items():
                target = data
                for part in path[:-1]:
                    target = target[part]
                target[path[-1]] = args[key]
            data = workspace.bind_data(data)
            if workspace.bound:
                write_json(workspace.directory / "bindings.json", {
                    path: json.loads(key)["sha256"] for key, path in workspace.bound.items()
                })
            for slot in step["input"]:
                commands.remaining(call, self.deadline)
                self.phase = "input." + slot["name"]
                entry = result["input"][slot["name"]] = {}
                if "kind" in slot:
                    workspace.materialize(
                        args[slot["source"]], slot["path"], writable=slot.get("writable", False)
                    )
                else:
                    if "source" in slot:
                        slot = {**slot, "source": workspace.materialize(args[slot["source"]])}
                    entry["values"] = await io.write(slot, data)
                exported = any(
                    x["path"][0] == "input" and (len(x["path"]) == 1 or x["path"][1] == slot["name"])
                    for x in layout["exports"].values()
                )
                if slot.get("save") or ("kind" in slot and exported):
                    entry["file"] = workspace.freeze("input", slot)
            references = {}
            for slot in step["output"]:
                if "against" in slot:
                    self.phase = "reference." + slot["name"]
                    commands.remaining(call, self.deadline)
                    spec, original = reference.resolve(slot, step["input"])
                    expected = await io.read(original)
                    references[slot["name"]] = spec, expected
                    self.trace.setdefault("references", {})[slot["name"]] = {
                        "path": original["path"],
                        "expected": expected,
                    }
            for index, command in enumerate(step["command"], 1):
                self.phase = f"command.{command.get('id', index)}"
                commands.run_command(call, command, index, workspace, self.deadline)
            self.phase = "check inputs"
            workspace.check_readonly()
            for slot in step["output"]:
                commands.remaining(call, self.deadline)
                self.phase = "output." + slot["name"]
                entry = result["output"][slot["name"]] = {}
                if "type" in slot:
                    spec, expected = references.get(slot["name"], (slot, None))
                    entry["values"] = await reader.read(io, spec, call, self.deadline)
                    if expected is not None:
                        self.trace["references"][slot["name"]]["actual"] = {
                            key: entry["values"][key] for key in expected
                        }
                        reference.compare(slot, expected, entry["values"])
                if "kind" in slot or slot.get("save"):
                    entry["file"] = workspace.freeze("output", slot)
            self.phase = "publish"
            outputs = {}
            for name, export in layout["exports"].items():
                value = result
                for key in export["path"]:
                    value = value[key]
                outputs[name] = value
            commands.remaining(call, self.deadline)
            write_json(workspace.directory / "saved.json", workspace.manifest)
            return outputs
        finally:
            write_json(workspace.directory / "trace.json", {**self.trace, "phase": self.phase})
