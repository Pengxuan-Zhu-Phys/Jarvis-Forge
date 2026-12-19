"""Reference syntax for call inputs.

A reference occupies a whole scalar. Lists and objects may contain references
at any depth. Composite bodies see only their own inputs and sibling ports.
Jarvis-Books Docs/Jarvis-Forge/MODULE_DESIGN.md section 4.
"""

from __future__ import annotations

import re

from .errors import Diagnostics, Location
from .model import Expr


_IDENT = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_EXACT = re.compile(r"^\$\{([^{}]+)\}$")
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


def _reference(body: str, location: Location | None, scope: str, diagnostics: Diagnostics) -> Expr:
    if body == "repeat":
        if scope != "record":
            diagnostics.add("reference.scope", "repeat is not visible inside a composite module.", location)
            return Expr("literal", None, location=location)
        return Expr("ref", namespace="repeat", location=location)
    if "/" in body:
        diagnostics.add("graph.private", f"Private path ${{{body}}} is not a public port.", location)
        return Expr("literal", None, location=location)
    parts = body.split(".")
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
    if head in {"parameters", "matrix"}:
        if scope != "record":
            diagnostics.add("reference.scope", f"{head} are not visible inside a composite module.", location)
            return Expr("literal", None, location=location)
        namespace = "parameter" if head == "parameters" else "matrix"
        return Expr("ref", namespace=namespace, name=tail, location=location)
    if head == "inputs":
        namespace = "resource" if scope == "record" else "formal"
        return Expr("ref", namespace=namespace, name=tail, location=location)
    return Expr("ref", namespace="port", name=head, port=tail, location=location)


def _escape(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


def locator(document, base: str):
    """Return a pointer locator rooted at ``base`` in ``document``."""

    def locate(pointer: str = "") -> Location | None:
        full = f"{base}{pointer}" if pointer else base
        return document.locate(full)

    return locate