"""Shared request and response checks for every local adapter.

A receipt is published only when the instance, attempt, protocol, and input
digest all match the request that was just dispatched. A late file from an
older attempt fails this check and stays unpublished.
"""

from __future__ import annotations

import json
from pathlib import Path

from ..errors import Diagnostic, Location, VerificationError
from ..identity import canonical, digest_text, strict_loads
from ..schemaio import validate_execution


def invocation(node, implementation, values, origins, run_id, plan_digest, attempt=1):
    """The same immutable fields are used at dispatch and offline read-back."""
    return {
        "instance": node["path"], "attempt": attempt, "capability": node["capability"],
        "inputs": values, "origins": origins,
        "uses": {use["slot"]: f"binding:{use['tool']}" for use in node["uses"]},
        "contract": {key: node[key] for key in (
            "capability", "provider", "revision", "descriptor", "descriptor_digest"
        )},
        "implementation": implementation,
        "context": {"run": run_id, "plan_digest": plan_digest, "work": "work"},
    }


def request_document(call: dict) -> dict:
    inputs = call["inputs"]
    document = {
        "schema": "jforge.module.request/1",
        "instance": call["instance"],
        "attempt": call["attempt"],
        "type": call["capability"],
        "inputs": inputs,
        "uses": call["uses"],
        "contract": call["contract"],
        "implementation": call["implementation"],
        "context": call["context"],
        "input_digest": digest_text(canonical(inputs)),
        "origins": call["origins"],
    }
    document["request_digest"] = digest_text(canonical(document))
    problems = validate_execution(document, "module-request")
    if problems:
        raise VerificationError([Diagnostic(
            "plan.internal",
            "Module request failed its schema: " + problems[0],
            Location("request.json", 1, 1),
        )])
    return document


def write_json(path: Path, document: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False),
        encoding="utf-8",
    )
    temporary.replace(path)


def read_json(path: Path):
    try:
        return strict_loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None


def verify_response(payload, request) -> list[dict]:
    """Return diagnostics. An empty list means the receipt may be published."""
    if not isinstance(payload, dict):
        return [_diagnostic("module.response", "Module response is missing or is not JSON.")]
    problems = validate_execution(payload, "module-result")
    if problems:
        return [_diagnostic("module.response", "Module response does not match the protocol: " + problems[0])]
    instance, attempt = request["instance"], request["attempt"]
    if payload["instance"] != instance or payload["attempt"] != attempt:
        return [_diagnostic(
            "module.late",
            f"Response for {payload.get('instance')!r} attempt {payload.get('attempt')!r} "
            f"does not match {instance!r} attempt {attempt}.",
        )]
    if payload["request_digest"] != request["request_digest"]:
        return [_diagnostic("module.late", "The response belongs to a different request or run.")]
    if payload["input_digest"] != request["input_digest"]:
        return [_diagnostic("module.response", "Response input digest does not match the request.")]
    if payload["status"] == "succeeded" and not isinstance(payload["outputs"], dict):
        return [_diagnostic("module.response", "A succeeded response needs an output object.")]
    return []


def result_document(request: dict, status: str, outputs: dict, diagnostics: list) -> dict:
    """Build one protocol response from the request that was just dispatched."""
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


def _diagnostic(code: str, message: str) -> dict:
    return {"code": code, "message": message}
