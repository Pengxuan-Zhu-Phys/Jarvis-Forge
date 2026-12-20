"""Run one ``python.call`` request inside the bound interpreter.

The controller starts this file by path. It imports only the standard
library plus the function named in the request.
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import json
import math
import sys
import traceback


def _digest(value) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key.")
    return result


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        return 2
    request_path, response_path = argv[1], argv[2]
    try:
        request = json.loads(_read(request_path), object_pairs_hook=_unique)
        if not isinstance(request, dict) or not isinstance(request.get("inputs"), dict):
            return 2
        inputs = request["inputs"]
        body = {k: v for k, v in request.items() if k != "request_digest"}
        if request.get("request_digest") != _digest(body) or request.get("input_digest") != _digest(inputs):
            return 2
    except (OSError, ValueError, RecursionError):
        return 2
    try:
        value = _call(inputs, request["implementation"]["source"])
        origin = _origin(inputs.get("function"))
        payload = _result(request, "succeeded", {"result": value}, [], origin)
    except Exception as exc:
        code = "module.return" if isinstance(exc, _ReturnError) else "module.exception"
        payload = _result(request, "failed", {}, [{
            "code": code,
            "message": _message(exc),
        }])
    _write(response_path, payload)
    return 0


class _ReturnError(TypeError):
    """The function returned a value that is not JSON."""


def _call(inputs: dict, source: dict):
    function = inputs.get("function")
    args = inputs.get("args", [])
    kwargs = inputs.get("kwargs", {})
    if not isinstance(function, str) or not isinstance(args, list) or not isinstance(kwargs, dict):
        raise TypeError("python.call inputs are not a function name, args array, and kwargs object.")
    module_name, dot, attribute = function.rpartition(".")
    if not dot or not module_name or not attribute:
        raise TypeError(f"Function {function!r} is not a module attribute.")
    spec = importlib.util.find_spec(module_name)
    if spec is None or spec.origin != source["origin"]:
        raise ImportError(f"The selected source of {module_name} has changed.")
    if spec.origin not in ("built-in", "frozen"):
        digest = hashlib.sha256()
        with open(spec.origin, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != source["digest"]:
            raise ImportError(f"The contents of {module_name} have changed.")
    module = importlib.import_module(module_name)
    func = getattr(module, attribute)
    return _strict_json(func(*args, **kwargs))


def _strict_json(value):
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _ReturnError("non-finite number is not JSON.")
        return value
    if isinstance(value, list):
        return [_strict_json(item) for item in value]
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise _ReturnError("a JSON object key must be a string.")
        return {key: _strict_json(item) for key, item in value.items()}
    raise _ReturnError(f"{type(value).__name__} is not JSON.")


def _origin(function) -> str:
    if not isinstance(function, str) or "." not in function:
        return ""
    module_name, _, _attribute = function.rpartition(".")
    module = sys.modules.get(module_name)
    return getattr(module, "__file__", "") or ""


def _message(exc: BaseException) -> str:
    if isinstance(exc, _ReturnError):
        return str(exc)
    text = "".join(traceback.format_exception_only(type(exc), exc)).strip()
    return text or type(exc).__name__


def _result(request, status: str, outputs: dict, diagnostics: list, origin: str = "") -> dict:
    body = {
        "schema": "jforge.module.result/1",
        "instance": request.get("instance", ""),
        "attempt": request.get("attempt", 0),
        "status": status,
        "outputs": outputs,
        "diagnostics": diagnostics,
        "input_digest": request.get("input_digest", ""),
        "request_digest": request["request_digest"],
    }
    if origin:
        body["origin"] = origin
    return body


def _read(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def _write(path: str, payload: dict) -> None:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
    import os
    os.replace(temporary, path)


if __name__ == "__main__":
    # Running this file by path must not shadow the target's stdlib queue.
    from pathlib import Path
    if sys.path and Path(sys.path[0]).resolve() == Path(__file__).resolve().parent:
        sys.path.pop(0)
    try:
        sys.exit(main(sys.argv))
    except BrokenPipeError:
        sys.exit(1)
