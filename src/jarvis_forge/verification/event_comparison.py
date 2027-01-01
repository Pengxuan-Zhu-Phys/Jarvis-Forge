"""Evaluate declared comparisons on already selected Portal values. No scientific file IO."""

from .. import numeric
from .event_samples import fields, label, number, require, sequence


def verdict(rows):
    states = {row["status"] for row in sequence(rows)}
    require(states <= {"failed", "missing", "incompatible", "reported", "passed"}, "Invalid comparison status")
    return next(
        (s for s in ("failed", "missing", "incompatible", "reported") if s in states),
        "passed",
    )


def scalar(value, ref, *, error=None):
    """Only an explicit, predeclared absolute and/or relative tolerance can pass."""
    fields(ref, ("value",), ("uncertainty", "atol", "rtol", "combine", "approximate"))
    expected = number(ref["value"], signed=True)
    if "uncertainty" in ref:
        number(ref["uncertainty"])
    require(type(ref.get("approximate", False)) is bool, "Invalid approximation flag")
    actual = number(value, signed=True)
    bounds = {k: ref[key] for key, k in (("atol", "abs"), ("rtol", "rel"), ("combine", "combine")) if key in ref}
    diff = numeric.compare(expected, actual, bounds, default="sum")
    row = dict(
        actual=actual,
        reference=ref,
        difference=diff["delta"],
        ratio=number(actual / expected, signed=True) if expected else None,
        status="reported",
    )
    if error is not None:
        row["error"] = number(error)
    if "passed" in diff:
        row.update(limit=diff["limit"], combine=diff["combine"])
        if not ref.get("approximate"):
            row["status"] = "passed" if diff["passed"] else "failed"
    return row


def series(kind, spec, data):
    """Match a complete cut path or a complete finite-bin spectrum in declared order."""
    name = label(spec["name"])
    matches = [item for item in data if item["name"] == name]
    require(len(matches) <= 1, f"Ambiguous {kind} {name}")
    if not matches:
        return {"status": "missing", "reason": "No recorded series"}
    found = matches[0]
    if "incompatible" in spec:
        return {"status": "incompatible", "reason": label(spec["incompatible"])}
    if kind == "cutflow":
        rows = sequence(found["cuts"])
        axes = [[row["cut_name"], row["parent"]] for row in rows]
        value, error = "yield", "mc_stat"
    else:
        rows = sequence(found["bins"])
        axes = [[row["x_low"], row["x_high"]] for row in rows]
        value, error = "count", "error"
        for left, right in axes:
            require(
                number(left, signed=True) < number(right, signed=True),
                "Invalid bin edges",
            )
        require(all(a[1] == b[0] for a, b in zip(axes, axes[1:])), "Noncontiguous bins")
        if found["underflow"] != 0 or found["overflow"] != 0:
            return {"status": "incompatible", "reason": "Unresolved flow bins"}
    refs = spec.get("rows")
    if not refs:
        return {"status": "missing", "reason": "Missing reference rows"}
    if axes != [r["axis"] for r in sequence(refs)]:
        return {
            "status": "incompatible",
            "reason": "Selection order or bin boundaries differ",
        }
    comparisons = [
        dict(axis=axis, **scalar(row[value], ref["reference"], error=row[error]))
        for axis, row, ref in zip(axes, rows, refs, strict=True)
    ]
    return {"status": verdict(comparisons), "rows": comparisons}


def compare(signal, values, entries, reference):
    fields(
        reference,
        ("analysis", "point", "region", "luminosity_fb_inverse", "source", "items"),
    )
    for key in ("analysis", "point", "region", "luminosity_fb_inverse"):
        require(reference[key] == signal[key], f"Different benchmark {key}")
    label(reference["source"])
    prefix = "analyses." + signal["analysis"]
    items = []
    for item in sequence(reference["items"]):
        fields(
            item,
            ("id", "kind", "locator", "unit"),
            ("name", "reference", "rows", "incompatible", "required"),
        )
        require(type(item.get("required", False)) is bool, "required must be true or false")
        key = label(item["id"])
        require(not any(r["id"] == key for r in items), "Repeated comparison ID")
        kind = item["kind"]
        label(item["locator"])
        unit = "fraction" if kind == "efficiency" else "events"
        require(item["unit"] == unit, f"Expected {unit} for {key}")
        if kind in ("efficiency", "yield", "n_obs", "n_bkg", "n_bkg_err"):
            if kind in ("yield", "efficiency"):
                actual = signal[kind]
                error = signal[
                    "yield_error"
                    if kind == "yield"
                    else "efficiency_error_fixed_normalization"
                ]
            else:
                require(
                    entries.get("regions") == prefix + ".signal_regions",
                    "Incorrect region selector",
                )
                actual = values["regions"][signal["region"]][kind]
                error = None
            outcome = (
                scalar(actual, item["reference"], error=error)
                if "reference" in item
                else {"status": "missing", "actual": actual, "reason": "No reference"}
            )
        else:
            require(kind in ("histogram", "cutflow"), f"Unknown comparison {kind}")
            alias = kind + "s"
            suffix = ".histograms.1d" if kind == "histogram" else ".cutflows"
            require(
                entries.get(alias) == prefix + suffix, "Incorrect diagnostic selector"
            )
            outcome = series(kind, item, values[alias])
        if "incompatible" in item and outcome["status"] != "missing":
            outcome.update(status="incompatible", reason=label(item["incompatible"]))
        # Only evaluated series contain measurements. A missing or incompatible
        # series must never export the requested reference bins as actual rows.
        definition = {k: v for k, v in item.items() if k != "rows"}
        items.append({**definition, **outcome})
    result = {"status": verdict(items), "source": reference["source"], "items": items}
    # The overall status keeps every gap visible. A card can gate on the items
    # that it declares required, which still pass only as a complete set.
    required = [row for row in items if row.get("required")]
    if required:
        result["required_status"] = verdict(required)
    return result
