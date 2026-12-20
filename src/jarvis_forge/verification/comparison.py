"""Pure comparison of observed values. Callers resolve and validate both archives."""
from __future__ import annotations

from decimal import Decimal, localcontext
import math


def _numeric(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


def _json_number(value):
    number = float(value)
    if math.isfinite(number) and (not value or number):
        return number
    return str(value)


def compare_value(old, new, *, reference=None, policy=None):
    row = {"old": old, "new": new, "review": True}
    if old is None or new is None or old.get("missing") or new.get("missing"):
        return dict(row, verdict="missing", reason="Missing measurement.")
    if old.get("unit") != new.get("unit"):
        return dict(row, verdict="incomparable", reason="The measurement units differ.")
    a, b = old["value"], new["value"]
    rule = policy if policy is not None else new.get("compare", "record")
    numeric = _numeric(a) and _numeric(b)
    if any(type(x) is float and not math.isfinite(x) for x in (a, b)):
        return dict(row, verdict="incomparable", reason="Non-finite measurement.")
    if numeric:
        left, right = Decimal(str(a)), Decimal(str(b))
        base = left.copy_abs()
        # Keep the least significant digit when operands have different scales.
        with localcontext() as ctx:
            ctx.prec = max(34, max(left.adjusted(), right.adjusted()) -
                           min(left.as_tuple().exponent, right.as_tuple().exponent) + 3)
            change = abs(right - left)
            row.update(absolute=_json_number(change), relative=_json_number(change / base) if base else None)
    if rule == "record":
        changed = (type(a) != type(b) and not numeric) or a != b or old.get("uncertainty") != new.get("uncertainty")
        return dict(row, changed=changed, review=changed, verdict="recorded")
    if isinstance(rule, dict) and "unit" in rule and rule["unit"] != new.get("unit"):
        return dict(row, verdict="incomparable", reason="The rule uses a different measurement unit.")
    if not isinstance(rule, dict) or not numeric or not {"abs", "rel"}.intersection(rule):
        return dict(row, verdict="incomparable", reason="A tolerance needs a numeric pair and a bound.")
    if any(not _numeric(v) or v < 0 for k, v in rule.items() if k in {"abs", "rel"}):
        return dict(row, verdict="incomparable", reason="Invalid tolerance.")
    if rule.get("reference") and reference != rule["reference"]:
        return dict(row, verdict="no_reference", reason="The selected run does not identify the requested reference.")
    relative = Decimal(str(rule.get("rel", 0)))
    with localcontext() as ctx:
        ctx.prec = max(34, len(relative.as_tuple().digits) + len(base.as_tuple().digits))
        limit = max(Decimal(str(rule.get("abs", 0))), base * relative)
    matched = change <= limit
    return dict(row, verdict="passed" if matched else "failed", review=not matched,
                limit=_json_number(limit), policy=rule)


def align(old, new, *, reference=None, policies=None):
    rows = {}
    for name in sorted(old.keys() | new.keys() | (policies or {}).keys()):
        rows[name] = compare_value(old.get(name), new.get(name), reference=reference,
                                   policy=(policies or {}).get(name))
    return rows


def policies(document):
    """Bind external thresholds to explicit cases, measurements and units."""
    body = document.data
    if (not isinstance(body, dict) or set(body) != {"schema_version", "kind", "cases"}
            or type(body["schema_version"]) is not int or body["schema_version"] != 1
            or body["kind"] != "comparison" or not isinstance(body["cases"], dict)
            or not body["cases"]):
        raise ValueError("Expected a comparison document with schema_version 1 and cases.")
    for case, items in body["cases"].items():
        if not isinstance(items, dict) or not items:
            raise ValueError(f"No measurement rules for {case!r}.")
        for name, rule in items.items():
            if (not isinstance(rule, dict) or set(rule) - {"unit", "abs", "rel"}
                    or not set(rule).intersection({"abs", "rel"}) or not isinstance(rule.get("unit"), str)
                    or not rule["unit"]
                    or any(not _numeric(v) or v < 0 for k, v in rule.items() if k != "unit")):
                raise ValueError(f"Specify a unit and a finite, nonnegative bound for {case}/{name}.")
    return body["cases"]
