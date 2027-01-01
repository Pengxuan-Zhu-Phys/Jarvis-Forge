"""Validate executable steps after static binding and again at dispatch."""

from __future__ import annotations

import math
from pathlib import Path
import re

from ..errors import Diagnostic, VerificationError
from ..formulas import uses_functions
from ..paths import relative_parts
from ..portal_io import PortalIO
from . import reference
from .providers import OPERAS, PORTAL, ProviderError
from .recipe import fields, ident

# This is worker policy, not a function list controlled by a recipe.
FUNCTIONS = frozenset({"math.add", "math.identity"})
SECRET = re.compile(
    r"(?:^|[_-])(?:token|secret|password|passwd|api[_-]?key|private[_-]?key)(?:$|[_=.-])", re.I
)


def _path(value, *, dot=False):
    if not (dot and value == ".") and not relative_parts(value):
        raise ValueError(f"Expected a private relative path, got {value!r}")
    if isinstance(value, str) and value.split("/")[0] == ".bindings":
        raise ValueError("Reserved .bindings path")


def _command(cmd, i, planned):
    fields(
        cmd,
        ["tool", "cwd"],
        ["argv", "env", "id", "stdin", "stdout", "stderr", "timeout_seconds", "exit_codes"],
    )
    _path(cmd["cwd"], dot=True)
    args = cmd.get("argv", [])
    if not isinstance(args, list) or any(not _string(v, planned) for v in args):
        raise ValueError("argv must be a string list")
    env = cmd.get("env", {})
    if not isinstance(env, dict):
        raise ValueError("env must be a mapping")
    for key, value in env.items():
        if not re.fullmatch("[A-Za-z_][A-Za-z0-9_]*", key) or SECRET.search(key):
            raise ValueError("Use inherited credentials instead of inline environment secrets")
        if not _string(value, planned):
            fields(value, ["path"])
            _path(value["path"], dot=True)
    if any(isinstance(v, str) and v.startswith("-") and SECRET.search(v) for v in args):
        raise ValueError("Do not pass credentials as command arguments")
    for key in ("stdin", "stdout", "stderr"):
        if key in cmd:
            _path(cmd[key])
    paths = [cmd[k] for k in ("stdin", "stdout", "stderr") if k in cmd]
    if len(set(paths)) != len(paths):
        raise ValueError("Conflicting redirections")
    codes = cmd.get("exit_codes", [0])
    if (
        not isinstance(codes, list)
        or not codes
        or any(type(x) is not int or not 0 <= x <= 255 for x in codes)
    ):
        raise ValueError("Expected non-empty exit_codes with integer process statuses")
    timeout = cmd.get("timeout_seconds", 1)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Expected positive timeout_seconds")
    return ident(cmd["id"]) if "id" in cmd else f"command-{i}"


def _string(v, planned):
    return (isinstance(v, str) and "\0" not in v) or (planned and isinstance(v, dict) and set(v) == {"$ref"})


def providers(step):
    result = {}
    if any("type" in slot for side in ("input", "output") for slot in step[side]):
        result["portal"] = PORTAL.identity()
    if any(
        "expression" in var and uses_functions(str(var["expression"]))
        for slot in step["input"]
        for action in slot.get("actions", [])
        for var in action.get("variables", [])
    ):
        result["operas"] = OPERAS.identity()
    return result


def validate(step, layout, root, *, planned=False):
    data = step["data"]
    if not isinstance(data, dict):
        raise ValueError("Step data must be a mapping")
    seen = set()
    for i, cmd in enumerate(step["command"], 1):
        key = _command(cmd, i, planned)
        if key in seen or cmd["tool"] not in layout["tools"]:
            raise ValueError(f"Duplicate command or undeclared tool at {key}")
        seen.add(key)
    # A commandless step can only inspect supplied read-only artifacts via Portal.
    importing = not step["command"]
    if importing:
        if not step["input"] or not step["output"] or any(
            s.get("kind") not in ("file", "tree") or s.get("writable") for s in step["input"]
        ):
            raise ValueError("An import requires read-only artifacts and typed outputs")
        for out in step["output"]:
            path = out["path"]
            if "type" not in out or "kind" in out or not any(
                path.startswith(src["path"] + "/") if src["kind"] == "tree" else path == src["path"]
                for src in step["input"]
            ):
                raise ValueError(f"Import output must read a declared input through Portal: {path}")
    io = None
    paths = set()
    for side in ("input", "output"):
        names = set()
        if importing and side == "output":
            paths.clear()
        for slot in step[side]:
            name = ident(slot["name"])
            _path(slot["path"])
            if name in names or slot["path"] in paths:
                raise ValueError(f"Duplicate {side} name or path at {name}")
            names.add(name)
            paths.add(slot["path"])
            if "kind" in slot:
                if slot["kind"] not in ("file", "tree"):
                    raise ValueError(f"Unknown artifact kind at {name}")
                if side == "input":
                    fields(slot, ("name", "path", "kind", "source"), ("writable",))
                    if type(slot.get("writable", False)) is not bool:
                        raise ValueError("writable must be boolean")
                else:
                    fields(slot, ("name", "path", "kind"), ("require", "links") if slot["kind"] == "tree" else ())
                    if "links" in slot and slot["links"] != "internal":
                        raise ValueError("Only internal file links are supported")
                    if not isinstance(slot.get("require", []), list):
                        raise ValueError("require must be a list")
                    for path in slot.get("require", []):
                        _path(path)
                continue
            try:
                io = io or PortalIO(root, functions=FUNCTIONS)
                if side == "output" and "against" in slot:
                    slot, original = reference.resolve(slot, step["input"])
                    io.check(side, original, data, planned=planned)
                io.check(side, slot, data, planned=planned)
                for action in slot.get("actions", []):
                    for var in action.get("variables", []):
                        if "expression" in var:
                            text = str(var["expression"])
                            try:
                                names_used, _ = io.evaluate.check(text, data)
                                if planned and not any(
                                    isinstance(data[k], dict) and "$ref" in data[k] for k in names_used
                                ):
                                    io.evaluate(text, data)
                            except ProviderError:
                                raise
                            except Exception as exc:
                                raise ValueError(f"{var.get('name')}: {exc}") from exc
            except ProviderError as exc:
                raise ProviderError(exc.code, f"{side}.{name}: {exc}") from exc
            except Exception as exc:
                raise ValueError(f"{side}.{name}: {exc}") from exc
    return io


def preflight(node, location):
    args = {row["port"]: row.get("value") for row in node["inputs"]}
    try:
        validate(args["step"], args["layout"], Path.cwd(), planned=True)
        args["layout"]["providers"] = providers(args["step"])
    except ProviderError as exc:
        raise VerificationError([Diagnostic(exc.code, f"{node['path']}: {exc}", location)]) from exc
    except Exception as exc:
        raise VerificationError([Diagnostic("schema.invalid", f"{node['path']}: {exc}", location)]) from exc
