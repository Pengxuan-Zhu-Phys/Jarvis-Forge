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
    if isinstance(rule, dict) and "key" in rule:
        return _table(row, a, b, rule)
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


def align(old, new, *, reference=None, policies=None, aliases=()):
    rows = {}
    for name in sorted(old.keys() | new.keys() | (policies or {}).keys()):
        rule = new.get(name, {}).get("compare")
        alias = rule.get("reference") if isinstance(rule, dict) else None
        rows[name] = compare_value(old.get(name), new.get(name), reference=alias if alias in aliases else reference,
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
            if isinstance(rule, dict) and "key" in rule:
                if (set(rule) != {"key", "columns"} or not isinstance(rule["key"], str)
                        or not rule["key"] or not isinstance(rule["columns"], dict) or not rule["columns"]
                        or rule["key"] in rule["columns"]):
                    raise ValueError(f"Expected a row key and numeric columns for {case}/{name}.")
                for column, bounds in rule["columns"].items():
                    _validate_rule(bounds, case, column)
            else:
                _validate_rule(rule, case, name)
    return body["cases"]


def _validate_rule(rule, case, name):
    if (not isinstance(rule, dict) or set(rule) - {"unit", "abs", "rel"}
                    or not set(rule).intersection({"abs", "rel"}) or not isinstance(rule.get("unit"), str)
                    or not rule["unit"]
                    or any(not _numeric(v) or v < 0 for k, v in rule.items() if k != "unit")):
        raise ValueError(f"Specify a unit and a finite, nonnegative bound for {case}/{name}.")


def _table(row, a, b, policy):
    key, columns = policy["key"], policy["columns"]

    def index(data):
        if not isinstance(data, list) or not data:
            raise ValueError("Expected a nonempty table.")
        rows = {}
        for item in data:
            if not isinstance(item, dict) or type(item.get(key)) not in (str, int) or item[key] in rows:
                raise ValueError(f"Missing or duplicate row key {key!r}.")
            rows[item[key]] = item
        return rows

    def measurement(item, name, rule):
        if name not in item:
            return None
        value = item[name]
        if isinstance(value, dict):
            if "value" not in value or "unit" not in value:
                raise ValueError(f"Invalid quantity in {name}.")
            return value
        return {"value": value, "unit": rule["unit"]}

    rows = []
    try:
        left, right = index(a), index(b)
        for ident in dict.fromkeys([*left, *right]):
            cells = {name: compare_value(measurement(left.get(ident, {}), name, rule),
                                         measurement(right.get(ident, {}), name, rule), policy=rule)
                     for name, rule in columns.items()}
            rows.append({"key": ident, "columns": cells})
    except ValueError as exc:
        return dict(row, verdict="incomparable", reason=str(exc))
    verdicts = {cell["verdict"] for item in rows for cell in item["columns"].values()}
    verdict = next(v for v in ("missing", "incomparable", "failed", "passed") if v in verdicts)
    return dict(row, rows=rows, verdict=verdict, review=verdict != "passed",
                reason="Keyed measurements differ." if verdict != "passed" else "")
