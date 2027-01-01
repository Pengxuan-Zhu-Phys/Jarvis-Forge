"""Small numeric expression language for Forge file bindings."""

from __future__ import annotations

import ast
import math
import operator
from functools import lru_cache
from numbers import Integral, Real

_BINARY = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_UNARY = {ast.USub: operator.neg, ast.UAdd: operator.pos}


def _number(value):
    if isinstance(value, Real) and not isinstance(value, bool):
        if isinstance(value, Integral):
            if int(value).bit_length() <= 256:
                return int(value)
        elif math.isfinite(value):
            return float(value)
    raise ValueError("Expected a finite real scalar or an integer of at most 256 bits")


@lru_cache(maxsize=256)
def _parse(text):
    """Compile to a small immutable instruction tree. Never execute Python source."""
    if not isinstance(text, str) or len(text) > 1024:
        raise ValueError("Expected an expression of at most 1024 characters")
    try:
        tree = ast.parse(text.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"Invalid numeric expression: {text!r}") from exc
    if sum(1 for _ in ast.walk(tree)) > 128:
        raise ValueError("Expression is too large")

    def lower(node):
        if isinstance(node, ast.Constant):
            return ("constant", _number(node.value), ())
        if isinstance(node, ast.Name) and not node.id.startswith("_"):
            return ("variable", node.id, ())
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            return (
                "arithmetic",
                _BINARY[type(node.op)],
                (lower(node.left), lower(node.right)),
            )
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
            return ("arithmetic", _UNARY[type(node.op)], (lower(node.operand),))
        if isinstance(node, ast.Call) and not node.keywords:
            fn = node.func
            if (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and not fn.attr.startswith("_")
                and not fn.value.id.startswith("_")
            ):
                return (
                    "call",
                    f"{fn.value.id}.{fn.attr}",
                    tuple(lower(a) for a in node.args),
                )
        raise ValueError("Only arithmetic and qualified Operas calls are supported")

    return lower(tree.body)


def uses_functions(text):
    """Inspect the same parsed instructions used by evaluation, without importing Operas."""
    def calls(instruction):
        kind, _, args = instruction
        return kind == "call" or any(calls(arg) for arg in args)

    return calls(_parse(text))


class NumericBindings:
    """Resolve only functions approved for this worker, using their full registry names."""

    def __init__(self, allowed=(), *, registry=None):
        self.allowed = frozenset(allowed)
        self._registry = registry
        self.trace = None

    def _resolve(self, name, argc):
        if name not in self.allowed:
            raise ValueError(f"Operas function is not enabled: {name}")
        if self._registry is None:
            from .calculator.providers import OPERAS

            version = OPERAS.version()
            factory = OPERAS.load(attribute="get_global_operas_registry", version=version)
            self._registry = OPERAS.registry(factory, ("get", "call"), version=version)
        declaration = self._registry.get(name)
        if declaration.full_name != name or not declaration.supports_numpy:
            raise ValueError(f"Unsupported Operas function: {name}")
        if declaration.arity is not None and declaration.arity != argc:
            raise ValueError(f"{name} expects {declaration.arity} arguments")

    def check(self, text, names):
        variables, functions = set(), set()

        def visit(instruction):
            kind, target, args = instruction
            if kind == "variable":
                variables.add(target)
            if kind == "variable" and target not in names:
                raise ValueError(f"Unknown expression variable: {target}")
            if kind == "call":
                if target.partition(".")[0] in names:
                    raise ValueError(f"Expression namespace conflict: {target}")
                self._resolve(target, len(args))
                functions.add(target)
            for arg in args:
                visit(arg)

        visit(_parse(text))
        return sorted(variables), sorted(functions)

    def __call__(self, text, values):
        names, functions = self.check(text, values)

        def compute(instruction):
            kind, target, args = instruction
            if kind == "constant":
                return target
            if kind == "variable":
                return _number(values[target])
            args = tuple(compute(arg) for arg in args)
            if kind == "call":
                return _number(self._registry.call(target, *args))
            return _number(target(*args))

        result = compute(_parse(text))
        if self.trace is not None:
            self.trace(text, {k: values[k] for k in names}, functions, result)
        return result
