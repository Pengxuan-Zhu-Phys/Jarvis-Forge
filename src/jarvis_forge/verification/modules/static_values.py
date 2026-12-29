"""Bind static input data without evaluating expressions inside parameter values."""
from __future__ import annotations

from dataclasses import replace

from ..errors import Diagnostic, VerificationError
from ..model import Expr


def _invalid(message, where):
    raise VerificationError([Diagnostic("reference.invalid", message, where)])


def select(source: Expr, steps, where) -> Expr:
    """Select from either a typed literal or a tree of bound input expressions."""
    for step in steps:
        index = isinstance(step, int)
        if source.kind == "literal":
            value = source.value
        elif source.kind == "object":
            value = dict(source.items)
        elif source.kind == "list":
            value = source.items
        else:
            _invalid("Only static inputs support nested references.", where)
        if index:
            if not isinstance(value, (list, tuple)):
                _invalid(f"Index [{step}] requires a list.", where)
            if step >= len(value):
                _invalid(f"Index [{step}] is out of range for a list of length {len(value)}.", where)
        else:
            if not isinstance(value, dict):
                _invalid(f"Key {step!r} requires a dictionary.", where)
            if step not in value:
                _invalid(f"Missing dictionary key {step!r}.", where)
        source = replace(source, value=value[step]) if source.kind == "literal" else value[step]
    return replace(source, location=where)


class StaticInputs:
    """Resolve only selected data, following each formal in its caller's scope."""

    def __init__(self, parameters, limits):
        self.parameters = parameters
        self.limits = limits
        self.remaining = limits.max_yaml_nodes

    def charge(self, count, where):
        self.remaining -= count
        if self.remaining < 0:
            raise VerificationError([Diagnostic("graph.limit", "Expanded inputs exceed the graph budget.", where)])

    def resolve(self, expr: Expr, parents: tuple, depth=0) -> Expr:
        where = expr.location
        if depth > self.limits.max_yaml_depth:
            raise VerificationError([Diagnostic("graph.limit", "Static input exceeds the depth limit.", where)])
        while expr.kind == "ref":
            self.charge(1, where)
            if expr.namespace == "parameter":
                if expr.name not in self.parameters:
                    _invalid(f"Unknown parameter {expr.name!r}.", where)
                source = Expr("literal", self.parameters[expr.name], namespace="parameter", name=expr.name)
            elif expr.namespace == "formal" and parents:
                supplied, ports = parents[-1]
                parents = parents[:-1]
                name = expr.name
                if name in supplied:
                    source = supplied[name]
                elif name in ports and ports[name].has_default:
                    source = Expr("literal", ports[name].default)
                else:
                    _invalid(f"Missing static input {name!r}.", where)
            else:
                _invalid("Static inputs cannot depend on runtime values.", where)
            # An unprojected formal may forward another formal through several layers.
            if source.kind == "ref" and expr.selectors:
                source = self.resolve(source, parents, depth)
            expr = select(source, expr.selectors, where)
        if expr.kind == "literal":
            return expr
        self.charge(len(expr.items), where)
        if expr.kind == "list":
            return replace(expr, items=tuple(self.resolve(e, parents, depth + 1) for e in expr.items))
        return replace(expr, items=tuple((k, self.resolve(e, parents, depth + 1)) for k, e in expr.items))
