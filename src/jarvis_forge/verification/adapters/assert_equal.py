"""Compare two JSON values without coercing booleans and numbers.

The adapter runs inside Forge and still writes the same request and response
files as an external program. Unequal values are an assertion failure: the
output port is not published.
"""

from __future__ import annotations

from pathlib import Path

from ..identity import canonical, file_digest
from .protocol import request_document, write_json


class AssertEqual:
    capability = "assert.equal"

    def implementation(self, node, bindings) -> dict:
        return {
            "id": "forge.assert.equal",
            "protocol": "jforge.module.request/1",
            "digest": file_digest(Path(__file__)),
        }

    def reject(self, call: dict) -> dict | None:
        del call
        return None

    def bind_runtime(self, uses, bindings) -> dict:
        del uses, bindings
        return {}

    def execute(self, call: dict) -> dict:
        directory = Path(call["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        request = request_document(call)
        write_json(directory / "request.json", request)
        (directory / "stdout.log").write_text("", encoding="utf-8")
        (directory / "stderr.log").write_text("", encoding="utf-8")
        actual = call["inputs"].get("actual")
        expected = call["inputs"].get("expected")
        same = _json_equal(actual, expected)
        if same:
            response = _response(request, "succeeded", {"matched": True}, [])
        else:
            response = _response(request, "failed", {}, [{
                "code": "assert.unequal",
                "message": "actual and expected differ.",
                "actual": actual,
                "expected": expected,
            }])
        write_json(directory / "response.json", response)
        return {
            "started": True,
            "returncode": 0,
            "response": response,
        }


def _json_equal(left, right) -> bool:
    try:
        return canonical(left) == canonical(right)
    except (TypeError, ValueError):
        return False


def _response(request: dict, status: str, outputs: dict, diagnostics: list) -> dict:
    return {
        "schema": "jforge.module.result/1",
        "instance": request["instance"],
        "attempt": request["attempt"],
        "status": status,
        "outputs": outputs,
        "diagnostics": diagnostics,
        "input_digest": request["input_digest"],
        "request_digest": request["request_digest"],
    }
