"""Finite scalar comparisons. Adapters choose the policy of their existing file format."""

from decimal import Decimal, localcontext
import math

COMBINATIONS = ("all", "any", "sum")


def finite(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _json(value):
    # Keep the established Record encoding for offline digest verification.
    number = float(value)
    if math.isfinite(number) and (not value or number):
        return number
    return str(value)


def validate(bounds):
    if bounds.get("combine", "any") not in COMBINATIONS:
        raise ValueError("combine must be all, any or sum")
    if "combine" in bounds and not {"abs", "rel"}.intersection(bounds):
        raise ValueError("combine needs an absolute or relative bound")
    for key in ("abs", "rel"):
        if key in bounds and (not finite(bounds[key]) or bounds[key] < 0):
            raise ValueError(f"{key} must be finite and nonnegative")


def compare(expected, actual, bounds, *, default):
    """Reference-relative limits. Omitted bounds are absent, not zero constraints."""
    validate(bounds)
    if not finite(expected) or not finite(actual):
        raise ValueError("Expected finite numeric measurements")
    combine = bounds.get("combine", default)
    if combine not in COMBINATIONS:
        raise ValueError("Unknown tolerance combination")
    left, right = Decimal(str(expected)), Decimal(str(actual))
    base = left.copy_abs()
    limits = {k: Decimal(str(bounds[k])) for k in ("abs", "rel") if k in bounds}
    # Include the full product and all significant digits across widely separated scales.
    with localcontext() as ctx:
        if "rel" in limits:
            ctx.prec = max(34, len(base.as_tuple().digits) + len(limits["rel"].as_tuple().digits))
            limits["rel"] *= base
        values = [left, right, *limits.values()]
        ctx.prec = max(34, max(x.adjusted() for x in values) - min(x.as_tuple().exponent for x in values) + 3)
        delta = right - left
        change = abs(delta)
        result = dict(delta=int(delta) if delta == delta.to_integral_value() else _json(delta), absolute=_json(change),
                      relative=_json(change / base) if base else None)
        if limits:
            limit = {"all": min, "any": max, "sum": sum}[combine](limits.values())
            result.update(combine=combine, limit=_json(limit), passed=change <= limit)
        return result
