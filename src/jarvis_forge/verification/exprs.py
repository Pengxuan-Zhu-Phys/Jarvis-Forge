"""Reference syntax for call inputs.

A reference occupies a whole scalar. Lists and objects may contain references
at any depth. Composite bodies see only their own inputs and sibling ports.
Jarvis-Books Docs/Jarvis-Forge/MODULE_DESIGN.md section 4.
"""

from __future__ import annotations

import json
import re

from .errors import Diagnostics, Location
from .model import Expr


_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_EXACT = re.compile(r"^\$\{([^{}]+)\}$")
_ROOT = re.compile(r"(parameters|inputs|item)\.([A-Za-z][A-Za-z0-9_-]*)")
_STEP = re.compile(r'\.([A-Za-z][A-Za-z0-9_-]*)|\[(0|[1-9][0-9]*)\]|\[("(?:[^"\\]|\\.)*")\]')
_RESERVED_CALLS = {"inputs", "parameters", "matrix", "repeat", "tools", "subject"}


def reserved_call(name: str) -> bool:
    return name in _RESERVED_CALLS


def parse_expr(value: object, locate, scope: str, diagnostics: Diagnostics, pointer: str = "") -> Expr:
    """Parse one input value. ``scope`` is ``record`` or ``composite``.

    ``locate`` maps a JSON pointer to a source location. Pointers are relative
    to the value being parsed.
    """
    where = locate(pointer)
    if isinstance(value, str):
        if "${" in value:
            match = _EXACT.fullmatch(value)
            if match is None:
                diagnostics.add(
                    "reference.invalid",
                    "A reference must occupy the whole scalar, with no interpolation.",
                    where,
                )
                return Expr("literal", value, location=where)
            return _reference(match.group(1), where, scope, diagnostics)
        return Expr("literal", value, location=where)
    if isinstance(value, list):
        items = tuple(
            parse_expr(item, locate, scope, diagnostics, f"{pointer}/{index}")
            for index, item in enumerate(value)
        )
        return Expr("list", items=items, location=where)
    if isinstance(value, dict):
        items = tuple(
            (key, parse_expr(item, locate, scope, diagnostics, f"{pointer}/{_escape(key)}"))
            for key, item in value.items()
        )
        return Expr("object", items=items, location=where)
    if value is None or isinstance(value, (bool, int, float)):
        return Expr("literal", value, location=where)
    diagnostics.add("reference.invalid", "An input value must be JSON.", where)
    return Expr("literal", None, location=where)


def walk_refs(expr: Expr):
    if expr.kind == "ref":
        yield expr
        return
    if expr.kind == "list":
        for item in expr.items:
            yield from walk_refs(item)
    elif expr.kind == "object":
        for _key, item in expr.items:
            yield from walk_refs(item)


def _selectors(body: str, offset: int) -> tuple[str | int, ...]:
    """Parse only dictionary keys and zero-based indices, never expressions."""
    steps = []
    while offset < len(body):
        match = _STEP.match(body, offset)
        if not match:
            raise ValueError("expected .key, [index] or a JSON string key in brackets")
        key, index, quoted = match.groups()
        if quoted is not None:
            key = json.loads(quoted)
            key.encode("utf-8")  # Reject unpaired surrogates.
        steps.append(int(index) if index is not None else key)
        offset = match.end()
    return tuple(steps)


def _reference(body: str, location: Location | None, scope: str, diagnostics: Diagnostics) -> Expr:
    if body == "repeat":
        if scope != "record":
            diagnostics.add("reference.scope", "repeat is not visible inside a composite module.", location)
            return Expr("literal", None, location=location)
        return Expr("ref", namespace="repeat", location=location)
    root = _ROOT.match(body)
    # A two-part item reference can also be a legacy call named "item".
    # Only a local foreach declaration can disambiguate it.
    if root and (root[1] != "item" or root.end() < len(body)):
        head, name = root.groups()
        if head == "parameters" and scope != "record":
            diagnostics.add("reference.scope", "parameters are not visible inside a composite module.", location)
            return Expr("literal", None, location=location)
        try:
            steps = _selectors(body, root.end())
        except ValueError as exc:
            diagnostics.add("reference.invalid", f"Invalid reference ${{{body}}}: {exc}.", location)
            return Expr("literal", None, location=location)
        namespace = {"parameters": "parameter", "inputs": "formal", "item": "item"}[head]
        if head == "inputs" and scope == "record":
            if steps:
                diagnostics.add("reference.invalid", "Input resources cannot be traversed.", location)
                return Expr("literal", None, location=location)
            namespace = "resource"
        return Expr("ref", namespace=namespace, name=name, selectors=steps, location=location)
    if "/" in body:
        diagnostics.add("graph.private", f"Private path ${{{body}}} is not a public port.", location)
        return Expr("literal", None, location=location)
    parts = body.split(".")
    if len(parts) == 2 and parts[0].endswith("[*]"):
        name = parts[0][:-3]
        if _IDENT.fullmatch(name) and _IDENT.fullmatch(parts[1]) and not reserved_call(name):
            return Expr("ref", namespace="gather", name=name, port=parts[1], location=location)
    if len(parts) > 2 or any(_IDENT.fullmatch(part) is None for part in parts):
        if len(parts) > 2 and all(_IDENT.fullmatch(part) for part in parts):
            diagnostics.add("graph.private", f"Private port ${{{body}}} is not visible.", location)
        else:
            diagnostics.add("reference.invalid", f"Invalid reference ${{{body}}}.", location)
        return Expr("literal", None, location=location)
    if len(parts) != 2:
        diagnostics.add("reference.invalid", f"Invalid reference ${{{body}}}.", location)
        return Expr("literal", None, location=location)
    head, tail = parts
    if head == "matrix":
        if scope != "record":
            diagnostics.add("reference.scope", "matrix is not visible inside a composite module.", location)
            return Expr("literal", None, location=location)
        return Expr("ref", namespace="matrix", name=tail, location=location)
    return Expr("ref", namespace="port", name=head, port=tail, location=location)


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def locator(document, base: str):
    """Return a pointer locator rooted at ``base`` in ``document``."""

    def locate(pointer: str = "") -> Location | None:
        full = f"{base}{pointer}" if pointer else base
        return document.locate(full)

    return locate