"""One-step formal resolution shared by the graph builder and the planner.

A formal name is resolved on the boundary that encloses the reference, then
the caller walks the resulting expression in that boundary's parent scope.
The same layer is never consulted again. A missing source stays unresolved
and is never rewritten as null.
"""

from __future__ import annotations

from dataclasses import replace

from .model import CallSpec, Expr, Port


def parent_scope(scope: str) -> str:
    if "/" not in scope:
        return ""
    return scope.rsplit("/", 1)[0]


def follow_tool(token: str, forwards: tuple) -> tuple[str, str]:
    """Resolve one tool token through enclosing ``uses`` tables.

    Tables are stored outermost first. Each step has to name the token it
    received. A missing step is an unbound formal, not a concrete tool, even
    when a declared tool uses the same name. A record-level token has no
    tables and stays bound.
    """
    current = token
    for table in reversed(forwards):
        if current not in table:
            return "absent", current
        current = table[current]
    return "bound", current


def bind_inputs(call: CallSpec, ports: dict[str, Port], supplied: dict[str, Expr],
                formals: dict[str, Port]) -> CallSpec:
    """Apply whole-port omissions before checking or expanding this invocation.

    The parent's own omissions have already been resolved. Retain references
    to defaults and keep required, nested and unknown references for diagnostics.
    Module definitions can be used by other invocations with different inputs.
    """
    omitted = set()
    for name, expr in call.inputs.items():
        if expr.namespace != "formal" or expr.name in supplied:
            continue
        sender, receiver = formals.get(expr.name), ports.get(name)
        if (sender is not None and not sender.required and not sender.has_default
                and receiver is not None and not receiver.required):
            omitted.add(name)
    if not omitted:
        return call
    return replace(call, inputs={k: v for k, v in call.inputs.items() if k not in omitted})


def formal_source(boundary, name: str):
    """Return the one-step meaning of formal ``name`` on ``boundary``.

    The result is ``("expr", expression)``, ``("default", value)``,
    ``("absent", port)`` or ``("unknown", None)``.
    """
    if name in boundary.call.inputs:
        return "expr", boundary.call.inputs[name]
    port = boundary.module.inputs.get(name)
    if port is None:
        return "unknown", None
    if port.has_default:
        return "default", port.default
    return "absent", port
