"""Package JSON Schemas for playlists, records, modules, descriptors and plans."""

from __future__ import annotations

import ast
from functools import lru_cache

from importlib.resources import files
import json

from jsonschema import Draft202012Validator

from .errors import Diagnostics
from .plan_links import audit_links
from .yamlutil import Document


SCHEMAS = {
    "playlist": "schemas/playlist.schema.json",
    "record": "schemas/record.schema.json",
    "module": "schemas/module.schema.json",
    "descriptor": "schemas/descriptor.schema.json",
    "plan-draft": "schemas/plan-draft.schema.json",
    "playlist-draft": "schemas/playlist-draft.schema.json",
}


# Execution documents are a separate contract from the static drafts. They stay
# out of ``schema_texts`` so the read-only compiler's schema set does not change.
EXECUTION_SCHEMAS = {
    "execution-plan": "schemas/execution-plan.schema.json",
    "module-request": "schemas/module-request.schema.json",
    "module-result": "schemas/module-result.schema.json",
    "execution-result": "schemas/execution-result.schema.json",
    "playlist-result": "schemas/playlist-result.schema.json",
    "execution-event": "schemas/execution-event.schema.json",
}


def schema_texts() -> dict[str, str]:
    """Return every static verification schema as text, keyed by its short name."""
    return {name: _raw(name) for name in SCHEMAS}


def execution_schema_texts() -> dict[str, str]:
    """Return the local-execution schemas as text."""
    return {name: _execution_raw(name) for name in EXECUTION_SCHEMAS}


@lru_cache(maxsize=None)
def _raw(name: str) -> str:
    return files("jarvis_forge").joinpath(SCHEMAS[name]).read_text(encoding="utf-8")


@lru_cache(maxsize=None)
def validator(name: str) -> Draft202012Validator:
    schema = json.loads(_raw(name))
    if name == "playlist-draft":
        plan = json.loads(_raw("plan-draft"))
        plan.pop("$schema", None)
        plan.pop("$id", None)
        # JSON Schema ``#/$defs/...`` resolves from the document root. The
        # embedded plan's definitions have to live on the playlist schema.
        defs = plan.pop("$defs", {})
        schema.setdefault("$defs", {}).update(defs)
        schema = _embed_plan(schema, plan)
    return Draft202012Validator(schema)


def _embed_plan(node, plan: dict):
    if isinstance(node, dict):
        if node.get("$anchor") == "embed-plan-draft" and set(node) == {"$anchor"}:
            return plan
        return {key: _embed_plan(value, plan) for key, value in node.items()}
    if isinstance(node, list):
        return [_embed_plan(item, plan) for item in node]
    return node


def _error_path(error) -> list:
    """Point a missing-property error at the property, not only its parent."""
    path = list(error.absolute_path)
    if error.validator != "required" or not error.message.endswith(" is a required property"):
        return path
    shown = error.message[: -len(" is a required property")]
    try:
        name = ast.literal_eval(shown)
    except (SyntaxError, ValueError):
        return path
    if isinstance(name, str):
        path.append(name)
    return path


def pointer(path) -> str:
    parts = []
    for item in path:
        text = str(item).replace("~", "~0").replace("/", "~1")
        parts.append(text)
    return "/" + "/".join(parts) if parts else ""


def validate_document(document: Document, name: str, diagnostics: Diagnostics) -> bool:
    errors = sorted(validator(name).iter_errors(document.data), key=lambda item: list(item.absolute_path))
    if not errors:
        return True
    for error in errors[:20]:
        where = pointer(_error_path(error))
        location = document.locate(where)
        message = error.message
        code = "schema.invalid"
        if error.validator == "additionalProperties":
            message = f"Unknown field: {message}"
        elif list(error.absolute_path) == ["schema_version"]:
            code = "schema.version"
            message = "schema_version must be integer 1."
        diagnostics.add(code, message, location)
    return False


def validate_instance(instance: dict, name: str) -> list[str]:
    """Validate a plan draft produced by this package. Messages are internal faults."""
    return [f"{pointer(_error_path(error))}: {error.message}"
            for error in validator(name).iter_errors(instance)]


@lru_cache(maxsize=None)
def _execution_raw(name: str) -> str:
    return files("jarvis_forge").joinpath(EXECUTION_SCHEMAS[name]).read_text(encoding="utf-8")


@lru_cache(maxsize=None)
def execution_validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads(_execution_raw(name)))


def validate_execution(instance: dict, name: str) -> list[str]:
    """Validate one frozen execution document. Messages are internal faults."""
    return [f"{pointer(_error_path(error))}: {error.message}"
            for error in execution_validator(name).iter_errors(instance)]


def audit_plan(document: dict) -> list[str]:
    """Schema faults first, then references that the schema cannot see.

    A digest change alone does not hide a dangling node, port or input.
    """
    errors = validate_instance(document, "plan-draft")
    if errors or not isinstance(document, dict):
        return errors
    return audit_links(document)


def audit_playlist(document: dict) -> list[str]:
    """Audit a playlist draft and every plan embedded in a planned member."""
    errors = validate_instance(document, "playlist-draft")
    if not isinstance(document, dict):
        return errors
    members = document.get("members")
    if not isinstance(members, list):
        return errors
    for index, member in enumerate(members):
        if not isinstance(member, dict):
            continue
        plan = member.get("plan")
        if member.get("status") == "planned" and isinstance(plan, dict):
            for item in audit_plan(plan):
                if item.startswith("/"):
                    errors.append(f"/members/{index}/plan{item}")
                else:
                    errors.append(f"/members/{index}/plan: {item}")
        if document.get("ok") is True and member.get("status") != "planned":
            errors.append(f"/ok: member {index} is not planned.")
    return list(dict.fromkeys(errors))
