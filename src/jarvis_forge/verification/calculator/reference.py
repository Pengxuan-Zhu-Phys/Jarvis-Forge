"""Compare an output with the same Portal selectors on the pre-command input."""

import math

from ... import numeric
from ..identity import canonical
from ..paths import relative_parts
from .recipe import fields


def resolve(slot, inputs):
    """Return the Portal output spec and its original, before commands can run."""
    spec = dict(slot)
    rule = spec.pop("against")
    fields(rule, ["input"], ["path", "fields", "rtol"])
    source = next((s for s in inputs if s["name"] == rule["input"]), {})
    if source.get("kind") not in ("file", "tree"):
        raise ValueError("against requires a staged file or tree input")
    path = source["path"]
    if source["kind"] == "tree":
        if not relative_parts(rule.get("path")):
            raise ValueError("against needs a relative file path inside the tree")
        path += "/" + rule["path"]
    elif "path" in rule:
        raise ValueError("against.path is only valid for a tree")
    if path == spec["path"]:
        raise ValueError("An output cannot be its own reference")
    variables = spec.get("variables", [])
    selected = rule.get("fields", [v["name"] for v in variables])
    if (
        not isinstance(selected, list)
        or not selected
        or not all(isinstance(k, str) for k in selected)
        or len(set(selected)) != len(selected)
        or set(selected) - {v["name"] for v in variables}
    ):
        raise ValueError("against.fields must select distinct output variables")
    tol = rule.get("rtol", 0)
    if type(tol) not in (int, float) or not math.isfinite(tol) or tol < 0:
        raise ValueError("against.rtol must be finite and nonnegative")
    return spec, {
        **spec,
        "path": path,
        "variables": [v for v in variables if v["name"] in selected],
    }


def matches(expected, observed, rule):
    """Use the same numeric semantics for literal and file-backed expectations."""
    pair = numeric.finite(expected) and numeric.finite(observed)
    if "rtol" in rule:
        if not pair:
            raise ValueError("rtol needs finite numeric fields and a nonnegative tolerance")
        return numeric.compare(expected, observed, {"rel": rule["rtol"]}, default="any")["passed"]
    return (
        observed == expected if pair else canonical(observed) == canonical(expected)
    )


def compare(slot, expected, actual):
    rule = slot["against"]
    for key, value in expected.items():
        observed = actual[key]
        if not matches(value, observed, rule):
            raise ValueError(
                f"{slot['name']}.{key}: expected {value!r} from {rule['input']}, got {observed!r}"
            )
