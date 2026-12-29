"""Lower static module batches to ordinary calls before graph construction.

Only call inputs see the local item. A gather becomes a list of public port
references in declaration order, never in scheduler completion order.
"""

from __future__ import annotations

from dataclasses import replace

from ..errors import Diagnostic, VerificationError
from ..exprs import walk_refs
from ..model import CallSpec, Expr, Limits
from .static_values import StaticInputs, select


def _fail(message, location, code="reference.invalid"):
    raise VerificationError([Diagnostic(code, message, location)])


def _item_name(expr):
    if expr.namespace == "item":
        return expr.name
    if expr.namespace == "port" and expr.name == "item":
        return expr.port
    return None


class Expansion:
    """Keep one expansion budget across all invocations of composite modules."""

    def __init__(self, parameters: dict, limits: Limits):
        self.static = StaticInputs(parameters, limits)
        self.limits = limits

    def lower(self, calls: dict[str, CallSpec], parents, external):
        groups = {}
        sources = {}
        generated = set()
        for name, call in calls.items():
            if not call.foreach:
                continue
            axis, expr = call.foreach
            if "item" in calls:
                _fail("A call named 'item' conflicts with the foreach binding.", call.location)
            source = self.static.resolve(expr, parents)
            if source.kind == "list":
                values = source.items
            elif source.kind == "literal" and isinstance(source.value, list):
                values = source.value
            else:
                values = ()
            if not values:
                _fail("foreach requires a non-empty static list.", expr.location)
            if len(values) + len(generated) > self.limits.max_nodes:
                _fail("foreach exceeds the node limit.", expr.location, "graph.limit")
            names = tuple(f"{name}--{i}" for i in range(1, len(values) + 1))
            for member in names:
                if member in calls or member in generated:
                    _fail(f"Expanded call {member!r} conflicts with another call.", call.location)
            generated.update(names)
            groups[name] = names
            if source.kind == "literal":
                values = tuple(replace(source, value=item) for item in values)
            sources[name] = (axis, values)
        for name, location in external:
            if name in generated or name in groups:
                _fail("A batch must be consumed through an explicit gather before export or observation.", location)

        result = {}
        for name, call in calls.items():
            members = groups.get(name, (name,))
            axis, values = sources.get(name, ("", (None,)))
            if axis and not any(_item_name(ref) is not None
                                for expr in call.inputs.values() for ref in walk_refs(expr)):
                _fail(f"Unused foreach variable {axis!r}.", call.location)
            needs = []
            for need in call.needs:
                if need in generated:
                    _fail("Use the batch name in needs.", call.location)
                dependencies = groups.get(need, (need,))
                self.static.charge(len(dependencies) * len(members), call.location)
                needs.extend(dependencies)
            for index, (member, value) in enumerate(zip(members, values, strict=True), 1):
                self.static.charge(1, call.location)
                inputs = {
                    key: self._bind(expr, axis, value, parents, groups, generated)
                    for key, expr in call.inputs.items()
                }
                result[member] = replace(
                    call, id=member, inputs=inputs, needs=tuple(needs), foreach=None,
                    batch_member=(name, axis, index) if axis else None,
                )
        return result

    def _bind(self, expr, axis, value, parents, groups, generated):
        self.static.charge(1, expr.location)
        if expr.kind in {"object", "list"}:
            def bind(child):
                return self._bind(child, axis, value, parents, groups, generated)

            if expr.kind == "list":
                return replace(expr, items=tuple(bind(child) for child in expr.items))
            return replace(expr, items=tuple((key, bind(child)) for key, child in expr.items))
        if expr.namespace == "gather":
            if expr.name not in groups:
                _fail(f"{expr.name!r} has no foreach declaration.", expr.location)
            members = groups[expr.name]
            self.static.charge(len(members), expr.location)
            items = tuple(replace(expr, namespace="port", name=name) for name in members)
            return Expr("list", items=items, location=expr.location)
        if expr.namespace == "parameter" or (expr.namespace == "formal" and expr.selectors):
            return self.static.resolve(expr, parents)
        item = _item_name(expr)
        if item is not None and (groups or expr.namespace == "item"):
            if item != axis:
                _fail(f"Unknown foreach variable {item!r} in this call.", expr.location)
            return select(value, expr.selectors, expr.location)
        if expr.namespace == "port" and (expr.name in groups or expr.name in generated):
            _fail("Use ${call[*].port} to gather a batch.", expr.location)
        return expr
