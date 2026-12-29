"""Resolve frozen inputs and check them against a capability's ports.

Reference slots stay unresolved until a predecessor publishes a real value.
An unresolved source is never replaced with null.
"""

from __future__ import annotations

from .modules.ports import value_problems


_MISSING = object()


def resolve_inputs(items, published) -> tuple[dict | None, dict | None, dict | None]:
    """Return ``(values, origins, diagnostic)``. One of the values or the diagnostic is None."""
    values = {}
    origins = {}
    for item in items:
        port = item["port"]
        if item["origin"] == "reference":
            found = lookup(published, item["ref"])
            if found is _MISSING:
                return None, None, _unresolved(item["ref"], port)
            values[port] = found
            origins[port] = {"origin": "reference", "ref": item["ref"]}
            continue
        value = item.get("value")
        for binding in item.get("bindings") or []:
            found = lookup(published, binding["ref"])
            if found is _MISSING:
                return None, None, _unresolved(binding["ref"], port)
            try:
                value = replace_pointer(value, binding["pointer"], found)
            except (KeyError, IndexError, TypeError, ValueError):
                return None, None, {
                    "code": "reference.unresolved",
                    "message": f"Reference {binding['ref']!r} does not match pointer {binding['pointer']!r}.",
                    "port": port,
                }
        values[port] = value
        origins[port] = {"origin": item["origin"]}
    return values, origins, None


def lookup(published, ref):
    path, separator, port = ref.rpartition(".")
    if not separator or not path:
        return _MISSING
    return published.get((path, port), _MISSING)


def published_value(published, ref):
    found = lookup(published, ref)
    return None if found is _MISSING else found


def is_published(published, ref) -> bool:
    return lookup(published, ref) is not _MISSING


def input_problems(capability, values: dict) -> list[dict]:
    problems = []
    for name in values:
        if name not in capability.inputs:
            problems.append({
                "code": "module.port",
                "message": f"Undeclared input {name!r}.",
                "port": name,
            })
    for name, port in capability.inputs.items():
        if name not in values:
            if port.required:
                problems.append({
                    "code": "module.port",
                    "message": f"Missing required input {name!r}.",
                    "port": name,
                })
            continue
        if port.type == "artifact":
            if not _artifact_value(values[name], port):
                problems.append({
                    "code": "module.port",
                    "message": f"Input {name!r} is not a verified artifact.",
                    "port": name,
                })
            continue
        for _code, message in value_problems(values[name], port):
            problems.append({"code": "module.port", "message": message, "port": name})
    return problems


def _artifact_value(value, port) -> bool:
    """Accept a bound resource document. Literals are still rejected at compile time."""
    if not isinstance(value, dict):
        return False
    digest = value.get("sha256")
    if (value.get("kind") != port.kind or not isinstance(value.get("uri"), str)
            or not isinstance(digest, str) or len(digest) != 64
            or not isinstance(value.get("size"), int) or isinstance(value.get("size"), bool)):
        return False
    if port.media_type not in (None, "*/*") and value.get("media_type") not in (None, port.media_type):
        return False
    path = value.get("path")
    return path is None or isinstance(path, str)


def output_problems(capability, outputs: dict) -> list[dict]:
    problems = []
    for name in outputs:
        if name not in capability.outputs:
            problems.append({
                "code": "module.port",
                "message": f"Undeclared output {name!r}.",
                "port": name,
            })
    for name, port in capability.outputs.items():
        if name not in outputs:
            if port.required:
                problems.append({
                    "code": "module.port",
                    "message": f"Missing required output {name!r}.",
                    "port": name,
                })
            continue
        if port.type == "artifact":
            if not _artifact_value(outputs[name], port):
                problems.append({"code": "module.port", "message": f"Invalid artifact {name!r}.", "port": name})
            continue
        for _code, message in value_problems(outputs[name], port):
            problems.append({"code": "module.port", "message": message, "port": name})
    return problems


def replace_pointer(value, pointer: str, replacement):
    if pointer == "":
        return replacement
    if not pointer.startswith("/"):
        raise ValueError(pointer)
    return _replace(value, [_unescape(part) for part in pointer[1:].split("/")], replacement)


def get_pointer(value, pointer: str):
    if pointer == "":
        return value
    if not pointer.startswith("/"):
        raise ValueError(pointer)
    current = value
    for part in [_unescape(part) for part in pointer[1:].split("/")]:
        if isinstance(current, list):
            if not part.isascii() or not part.isdecimal() or (len(part) > 1 and part[0] == "0"):
                raise ValueError(pointer)
            current = current[int(part)]
        elif isinstance(current, dict):
            current = current[part]
        else:
            raise KeyError(pointer)
    return current


def _replace(value, parts, replacement):
    head, *rest = parts
    if isinstance(value, list):
        index = int(head)
        copy = list(value)
        copy[index] = replacement if not rest else _replace(value[index], rest, replacement)
        return copy
    if isinstance(value, dict):
        copy = dict(value)
        copy[head] = replacement if not rest else _replace(value[head], rest, replacement)
        return copy
    raise KeyError(head)


def _unescape(part: str) -> str:
    if "~" in part.replace("~0", "").replace("~1", ""):
        raise ValueError(part)
    return part.replace("~1", "/").replace("~0", "~")


def _unresolved(ref: str, port: str) -> dict:
    return {
        "code": "reference.unresolved",
        "message": f"Reference {ref!r} is not published.",
        "port": port,
    }
