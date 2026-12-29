"""Translate Calculator syntax to standard composite calls and typed graph edges."""

from dataclasses import replace
import re

from ..exprs import _selectors
from ..model import Port, ToolSlot

STEP = "calculator.step"
GATHER = "calculator.gather"
_ID = r"[A-Za-z][A-Za-z0-9_-]*"
_REFERENCE = re.compile(r"\$\{steps\.(" + _ID + r")(\[\*\])?(\..+)\}")
_FORMAL = re.compile(r"\$\{inputs\.(" + _ID + r")\}")


def fields(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise ValueError("Expected a mapping")
    missing = set(required) - obj.keys()
    extra = obj.keys() - set(required) - set(optional)
    if missing or extra:
        raise ValueError(f"Missing fields {sorted(missing)}, unexpected fields {sorted(extra)}")


def ident(value):
    if not isinstance(value, str) or not re.fullmatch(_ID, value):
        raise ValueError(f"Invalid identifier {value!r}")
    return value


def _artifact(kind):
    if kind not in ("file", "tree"):
        raise ValueError("Expected file or tree")
    return {"type": "artifact", "kind": kind, "media_type": "*/*"}


def specialize(base, layout):
    """The same private contract is used when checking the graph and delivering results."""
    return replace(
        base,
        tools={key: ToolSlot("command", True) for key in layout["tools"]},
        inputs={**base.inputs, **{k: Port(**_artifact(v)) for k, v in layout["sources"].items()}},
        outputs={key: Port(**item["port"]) for key, item in layout["exports"].items()},
    )


def _port(step, path):
    direction, *parts = path
    if direction not in ("input", "output"):
        raise ValueError(f"Unknown step port {path}")
    if not parts:
        return {"type": "json"}
    slot = next((x for x in step[direction] if x["name"] == parts[0]), None)
    if not slot:
        raise ValueError(f"Unknown {direction} slot {parts[0]!r}")
    if len(parts) > 1:
        if parts[1] == "file" and len(parts) == 2 and ("kind" in slot or slot.get("save") is True):
            return _artifact(slot.get("kind", "file"))
        if parts[1] != "values" or "type" not in slot:
            raise ValueError(f"Unavailable slot field {path}")
        variables = slot.get("variables")
        if direction == "output" and len(parts) > 2 and isinstance(variables, list):
            if not any(isinstance(v, dict) and v.get("name") == parts[2] for v in variables):
                raise ValueError(f"Undeclared result {parts[2]!r}")
    return {"type": "json"}


def _rewrite(value, reference):
    if isinstance(value, list):
        return [_rewrite(x, reference) for x in value]
    if isinstance(value, dict):
        return {k: _rewrite(v, reference) for k, v in value.items()}
    if isinstance(value, str) and "${" in value:
        if value.startswith("${steps."):
            return reference(value)[0]
        if not value.startswith(("${inputs.", "${item.")):
            raise ValueError(f"Unknown Calculator input scope {value!r}")
    return value


def lower(document):
    data = document.data
    fields(
        data,
        ("kind", "name", "revision", "tools", "steps", "outputs"),
        ("schema_version", "inputs", "description"),
    )
    if not isinstance(data["steps"], list) or not data["steps"]:
        raise ValueError("steps must be a non-empty list")
    formals = {}
    for name, port in data.get("inputs", {}).items():
        port = dict(port)
        if port.get("type") == "artifact":
            port.setdefault("media_type", "*/*")
        if port.get("type") == "object" and "properties" not in port:
            port.setdefault("open", True)
        formals[name] = port
    modules, previous, locations = {}, {}, dict(document.locations)
    outputs = {}

    def reference(value):
        match = _REFERENCE.fullmatch(value) if isinstance(value, str) else None
        if not match or match[1] not in previous:
            raise ValueError(f"Expected a reference to an earlier step, got {value!r}")
        name, gather, suffix = match.groups()
        step = previous[name]
        if bool(gather) != ("foreach" in step):
            raise ValueError(f"Use [*] only and always on a foreach step: {name}")
        path = list(_selectors(suffix, 0))
        port = _port(step, path)
        exports = modules[name]["inputs"]["layout"]["exports"]
        key = next((k for k, spec in exports.items() if spec["path"] == path), None)
        if gather and port["type"] == "artifact":
            # Batch handles travel as structured values and are materialized
            # recursively by a downstream data binding.
            port = {"type": "json"}
        if key is None:
            key = f"field{len(exports)}"
            exports[key] = {"path": path, "port": port}
        return "${" + name + (gather or "") + "." + key + "}", port

    prior = None
    for index, row in enumerate(data["steps"]):
        fields(row, ("id", "input", "command", "output"), ("data", "foreach", "reuse"))
        name = ident(row["id"])
        if name in modules:
            raise ValueError(f"Duplicate step {name}")
        if not all(isinstance(row[k], list) for k in ("input", "command", "output")) or not row["command"]:
            raise ValueError(f"{name} needs input, non-empty command and output lists")
        if not all(isinstance(s, dict) for k in ("input", "output") for s in row[k]):
            raise ValueError(f"{name} needs file slot mappings")
        tools = {}
        for cmd in row["command"]:
            if not isinstance(cmd, dict):
                raise ValueError(f"{name} command must be a mapping")
            tool = ident(cmd.get("tool"))
            tools[tool] = tool
        layout = {"recipe": document.digest, "tools": list(tools), "sources": {}, "exports": {}}
        args = {"layout": layout}
        step = {k: row.get(k, {}) for k in ("id", "data", "command", "output")}
        step["input"] = []
        for slot in row["input"]:
            slot = dict(slot)
            if "source" in slot:
                key = f"source{len(layout['sources'])}"
                source = slot.pop("source")
                if not isinstance(source, str) or not (
                    _FORMAL.fullmatch(source) or _REFERENCE.fullmatch(source)
                ):
                    raise ValueError("An input source must reference an artifact")
                args[key] = _rewrite(source, reference)
                layout["sources"][key] = slot.get("kind", "file")
                _artifact(layout["sources"][key])
                slot["source"] = key
            step["input"].append(slot)

        # File handles travel over typed graph edges, even inside a JSON-shaped
        # data binding. Preserve their positions without accepting literal paths.
        def extract(value, path):
            if isinstance(value, list):
                return [extract(v, [*path, i]) for i, v in enumerate(value)]
            if isinstance(value, dict):
                return {k: extract(v, [*path, k]) for k, v in value.items()}
            if not isinstance(value, str):
                return value
            formal = _FORMAL.fullmatch(value)
            if formal:
                port = formals.get(formal[1], {})
                origin = value
            elif _REFERENCE.fullmatch(value):
                origin, port = reference(value)
            else:
                return value
            if port.get("type") != "artifact" or "[*]" in origin:
                return value
            key = f"source{len(layout['sources'])}"
            args[key] = origin
            layout["sources"][key] = port["kind"]
            layout.setdefault("data_sources", {})[key] = path
            return None

        step["data"] = extract(step["data"], [])
        args["step"] = _rewrite(step, reference)
        call = {"type": STEP, "inputs": args, "uses": tools, "needs": [prior] if prior else []}
        if "foreach" in row:
            call["foreach"] = row["foreach"]
        if "reuse" in row:
            call["reuse"] = row["reuse"]
        modules[name] = call
        locations[f"/modules/{name}"] = document.locations.get(f"/steps/{index}", (1, 1))
        previous[name] = row
        prior = name

    for name, ref in data["outputs"].items():
        origin, port = reference(ref)
        if "[*]" in origin:
            helper = "gather--" + ident(name)
            if helper in modules:
                raise ValueError(f"Reserved gather name: {helper}")
            modules[helper] = {"type": GATHER, "inputs": {"items": origin}, "needs": [prior]}
            origin, port = "${" + helper + ".values}", {"type": "array"}
        outputs[name] = {**port, "from": origin}
    body = {k: v for k, v in data.items() if k != "steps"}
    body.setdefault("schema_version", 1)
    body.update(kind="module", inputs=formals, outputs=outputs, modules=modules)
    return replace(document, data=body, locations=locations)
