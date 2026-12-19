"""Select one JSON Pointer from a value or a verified JSON file.

A missing pointer or a wrong type fails the call. The adapter never fills
the output with zero.
"""

from __future__ import annotations

from pathlib import Path

from jsonschema import Draft202012Validator, SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from ..identity import digest_bytes, file_digest, strict_loads
from ..paths import contained
from ..values import get_pointer
from .protocol import request_document, result_document, write_json


class JsonSelect:
    capability = "json.select"

    def implementation(self, node, bindings) -> dict:
        del node, bindings
        return {
            "id": "forge.json.select",
            "protocol": "jforge.module.request/1",
            "digest": file_digest(Path(__file__)),
        }

    def reject(self, call: dict) -> dict | None:
        pointer = call["inputs"].get("pointer")
        if not isinstance(pointer, str):
            return {"code": "module.port", "message": "pointer must be a string.", "port": "pointer"}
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
        document, problem = _load(call)
        if problem is None:
            try:
                selected = get_pointer(document, call["inputs"].get("pointer") or "")
            except ValueError:
                problem = {
                    "code": "json.pointer",
                    "message": f"Pointer {call['inputs'].get('pointer')!r} is not a JSON Pointer.",
                    "port": "pointer",
                }
            except (KeyError, IndexError, TypeError):
                problem = {
                    "code": "json.pointer",
                    "message": f"Pointer {call['inputs'].get('pointer')!r} does not exist.",
                    "port": "pointer",
                }
            else:
                problem = _type_problem(selected, call["inputs"].get("schema"))
        if problem is None:
            response = result_document(request, "succeeded", {"value": selected}, [])
        else:
            response = result_document(request, "failed", {}, [problem])
        write_json(directory / "response.json", response)
        return {"started": True, "returncode": 0, "killed": None, "response": response}


def _load(call: dict):
    inputs = call["inputs"]
    if "document" in inputs and inputs.get("document") is not None:
        artifact = inputs["document"]
        if not isinstance(artifact, dict) or not isinstance(artifact.get("path"), str):
            return None, {"code": "json.document", "message": "JSON document has no verified project path.", "port": "document"}
        project = call.get("run_dir") if artifact.get("uri", "").startswith("artifact://") else call.get("project")
        if not project:
            return None, {"code": "json.document", "message": "JSON document has no project.", "port": "document"}
        path, code = contained(Path(project), artifact["path"])
        if code is not None or path is None or not path.is_file():
            return None, {"code": "json.document", "message": "JSON document is outside the project or missing.", "port": "document"}
        try:
            data = path.read_bytes()
            if digest_bytes(data) != artifact.get("sha256"):
                return None, {"code": "json.digest", "message": "JSON document changed after it was bound.", "port": "document"}
            return strict_loads(data.decode("utf-8")), None
        except (OSError, ValueError, RecursionError):
            return None, {"code": "json.parse", "message": "JSON document is not valid JSON.", "port": "document"}
    if "value" not in inputs:
        return None, {"code": "module.port", "message": "json.select needs a value or a document.", "port": "value"}
    return inputs["value"], None


def _type_problem(value, schema):
    if schema is None:
        return None
    try:
        Draft202012Validator.check_schema(schema)
        # A project may use internal references, never download another schema.
        validator = Draft202012Validator(schema, registry=Registry())
        error = next(validator.iter_errors(value), None)
    except (SchemaError, Unresolvable, ValueError, TypeError, RecursionError) as exc:
        return {"code": "json.schema", "message": f"Cannot validate the local schema: {exc}", "port": "schema"}
    if error is None:
        return None
    return {
        "code": "json.type", "message": f"{error.json_path}: {error.message}", "port": "value",
        "actual": _kind(error.instance) if error.validator == "type" else error.instance,
        "expected": error.validator_value,
    }


def _kind(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unsupported"
