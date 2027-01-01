"""Check independent estimates of the same quantity without changing normalization."""

from decimal import Decimal, localcontext
import math

from .. import numeric


def _finite(value):
    result = float(value)
    if not math.isfinite(result) or (value and not result):
        raise ValueError("Unrepresentable consistency statistic")
    return result


def independent(estimates, *, max_pull):
    """Return a common-mean diagnostic and each estimate's pull against the others.

    Prefix and suffix sums avoid subtracting a dominant weight from the total.
    Work and storage are linear in the number of independent estimates.
    """
    if not numeric.finite(max_pull) or max_pull <= 0:
        raise ValueError("max_pull must be finite and positive")
    if not estimates:
        raise ValueError("No estimates to check")
    if any(not numeric.finite(x) or not numeric.finite(u) or u < 0 for x, u in estimates):
        raise ValueError("Expected finite estimates and nonnegative uncertainties")
    result = {"method": "independent_leave_one_out", "max_pull": max_pull,
              "ndof": len(estimates) - 1}
    if len(estimates) == 1:
        return dict(result, status="not_applicable", mean=None, chi2=None, pulls=[None])
    if any(u == 0 for _, u in estimates):
        raise ValueError("Independent estimates need positive uncertainties")
    with localcontext() as ctx:
        ctx.prec = 64
        values = [(Decimal(str(x)), Decimal(str(u))) for x, u in estimates]
        anchor = min(x for x, _ in values)
        shifted = [(x - anchor, u) for x, u in values]
        weights = [1 / (u * u) for _, u in shifted]
        prefix = [(Decimal(0), Decimal(0))]
        for (x, _), weight in zip(shifted, weights):
            total, moment = prefix[-1]
            prefix.append((total + weight, moment + x * weight))
        total, moment = prefix[-1]
        mean = moment / total
        chi2 = sum(((x - mean) / u) ** 2 for x, u in shifted)
        right_weight = right_moment = Decimal(0)
        pulls = []
        for i in reversed(range(len(shifted))):
            x, u = shifted[i]
            left_weight, left_moment = prefix[i]
            others = left_weight + right_weight
            reference = (left_moment + right_moment) / others
            pull = (x - reference) / (u * u + 1 / others).sqrt()
            pulls.append(_finite(pull))
            right_weight += weights[i]
            right_moment += x * weights[i]
        pulls.reverse()
        decision = numeric.compare(0, max(map(abs, pulls)), {"abs": max_pull}, default="all")
        return dict(result, status="passed" if decision["passed"] else "failed",
                    mean=_finite(anchor + mean), chi2=_finite(chi2), pulls=pulls)
