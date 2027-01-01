"""Versioned event contracts. Only consume structured, verified Portal readouts."""

from decimal import Decimal
import math

from . import consistency
from .calculator.reference import matches
from .identity import seal


def require(condition, message):
    if not condition:
        raise ValueError(message)


def fields(row, required, optional=()):
    require(isinstance(row, dict), "Expected a mapping")
    missing = set(required) - row.keys()
    extra = row.keys() - set(required) - set(optional)
    require(
        not missing and not extra, f"Missing {sorted(missing)}, unknown {sorted(extra)}"
    )


def label(value):
    require(
        isinstance(value, str) and value and value == value.strip(),
        f"Invalid name {value!r}",
    )
    return value


def sequence(items):
    require(isinstance(items, list) and items, "Expected a nonempty list")
    return items


def count(value):
    require(
        type(value) is int and value > 0, f"Expected a positive integer, got {value!r}"
    )
    return value


def number(value, *, positive=False, signed=False):
    require(
        type(value) in (float, int) and math.isfinite(value),
        f"Not a finite number: {value!r}",
    )
    require(value > 0 if positive else signed or value >= 0, f"Out of range: {value!r}")
    return value


def check_values(sample, checks):
    require(isinstance(checks, list), "checks must be a list")
    for rule in checks:
        fields(rule, ("slot", "name", "equal"), ("rtol",))
        slot, key, expected = rule["slot"], rule["name"], rule["equal"]
        actual = sample[slot]["values"][key]
        matched = matches(expected, actual, rule)
        require(matched, f"{slot}.{key}: expected {expected!r}, got {actual!r}")


def read_random_streams(sample, expected, streams, counts):
    """Stream names are role names. Keys on actual cards are chosen by the recipe."""
    require(
        isinstance(streams, dict)
        and streams
        and not ({"events", "id", "retained"} & streams.keys()),
        "Declare independent random streams",
    )
    fields(expected, ("id", "events", *streams), ("retained",))
    for key in streams:
        label(key)
    measured = {}
    seen = set()
    for key, paths in [("events", counts), *streams.items()]:
        wanted = count(expected[key])
        for path in sequence(paths):
            slot, field = label(path).split(".")
            require(path not in seen, f"Repeated readout {path}")
            seen.add(path)
            actual = count(sample[slot]["values"][field])
            require(actual == wanted, f"{path}: expected {wanted}, got {actual}")
        if key != "events":
            measured[key] = wanted
    return measured


def weights(readout, policy):
    fields(policy, ("name", "require"))
    mode = policy["require"]
    require(
        mode in ("constant_positive_per_file", "positive", "signed"),
        "Unsupported weight policy",
    )
    require(readout["weight_name"] == label(policy["name"]), "Wrong nominal weight")
    n = count(readout["events"])
    signed = mode == "signed"
    low, high = [
        number(readout[k], positive=not signed, signed=signed)
        for k in ("min_weight", "max_weight")
    ]
    require(low <= high, "Invalid weight range")
    if mode == "constant_positive_per_file":
        require(low == high, "Variable nominal weights")
    total = number(readout["sum_weights"], signed=signed)
    squares = number(readout["sum_weights_squared"])
    # Remove the two measured extrema. Bound the remaining moments using
    # Cauchy-Schwarz. The maximum occurs at the endpoints except for
    # at most one residual weight. This handles small signed samples too.
    if low == high:
        for key, value, expected in (
            ("sum_weights", total, n * low),
            ("sum_weights_squared", squares, n * low * low),
        ):
            require(
                math.isclose(value, number(expected, signed=True), rel_tol=1e-9),
                f"Inconsistent {key}",
            )
    else:
        require(n >= 2, "Different weight extrema for one event")
        m = n - 2
        rest = total - low - high
        rest2 = squares - low**2 - high**2
        eps = 1e-9 * max(abs(low), abs(high)) * n
        eps2 = 1e-9 * squares
        require(m * low - eps <= rest <= m * high + eps, "Inconsistent weight sum")
        minimum = rest**2 / m if m else 0
        maximum = 0
        if m:
            above = min(m, max(0, (rest - m * low) / (high - low)))
            upper = min(m - 1, math.floor(above))
            residual = low + (above - upper) * (high - low)
            maximum = upper * high**2 + (m - 1 - upper) * low**2 + residual**2
        require(
            minimum - eps2 <= rest2 <= maximum + eps2, "Inconsistent squared weights"
        )
    return {
        k: readout[k]
        for k in (
            "weight_name",
            "min_weight",
            "max_weight",
            "sum_weights",
            "sum_weights_squared",
        )
    }


_PB_EXPONENT = {"pb": 0, "fb": -3, "nb": 3}


def _to_pb(value, unit):
    # Decimal scaling avoids false disagreements at zero tolerance (350 fb vs 0.35 pb).
    converted = float(Decimal(str(number(value))).scaleb(_PB_EXPONENT[unit]))
    require(not value or converted, "Cross-section conversion underflow")
    return number(converted)


def _measurement(values, declared, *, error_required):
    """Each Portal readout must carry one unambiguous unit for value and error."""
    units = [unit for unit in _PB_EXPONENT if f"cross_section_{unit}" in values]
    require(len(units) == 1, "Expected one cross section in pb, fb or nb")
    (unit,) = units
    require(declared in ("auto", unit), f"Expected {declared}, got cross section in {unit}")
    error_key = f"cross_section_uncert_{unit}"
    require(not any(key.startswith("cross_section_uncert_") and key != error_key for key in values),
            "Cross-section uncertainty has a different unit")
    pb = number(_to_pb(values[f"cross_section_{unit}"], unit), positive=True)
    error = None
    if error_required or error_key in values:
        require(error_key in values, f"Missing {error_key}")
        error = _to_pb(values[error_key], unit)
    return pb, error, unit


def cross_section(sample, policy):
    fields(policy, ("sample", "source", "unit"), ("verify", "rtol", "max_pull"))
    unit = label(policy["unit"])
    require(unit == "auto" or unit in _PB_EXPONENT, "Unsupported cross-section unit")
    source = label(policy["source"])
    pb, error, actual_unit = _measurement(sample[source]["values"], unit, error_required=True)
    others = policy.get("verify", [])
    require(
        isinstance(others, list)
        and source not in others
        and len(others) == len(set(others)),
        "Invalid cross-section cross-check",
    )
    tol = number(policy.get("rtol", 0))
    for other in others:
        observed, uncertainty, _ = _measurement(sample[other]["values"], unit, error_required=False)
        require(matches(pb, observed, {"rtol": tol}), f"{other}: conflicting cross section")
        if uncertainty is not None:
            require(matches(error, uncertainty, {"rtol": tol}), f"{other}: conflicting uncertainty")
    return {"source": source, "input_unit": actual_unit, "pb": pb, "uncert_pb": error}


class CrossSectionConflict(ValueError):
    """Keep the rejected diagnostic without publishing usable processes."""

    def __init__(self, process, diagnostic):
        self.evidence = {"process": process, "consistency": diagnostic}
        worst = max(diagnostic["samples"], key=lambda row: abs(row["pull"]))
        super().__init__(
            f"{process}: conflicting cross sections, shard {worst['id']} pull {worst['pull']:.6g} "
            f"exceeds ±{diagnostic['max_pull']}, chi2={diagnostic['chi2']:.6g}, ndof={diagnostic['ndof']}"
        )


def _consistency(process, rows):
    estimates = []
    for row in rows:
        xs = row["cross_section"]
        require(len(rows) == 1 or xs["uncert_pb"] > 0,
                f"{process['name']} shard {row['id']}: independent estimates need positive uncertainties")
        estimates.append((xs["pb"], xs["uncert_pb"]))
    try:
        test = consistency.independent(estimates, max_pull=process["cross_section"].get("max_pull", 5))
    except ValueError as exc:
        raise ValueError(f"{process['name']}: {exc}") from exc
    test["mean_pb"] = test.pop("mean")
    test["samples"] = [
        {"id": row["id"], **row["cross_section"], "pull": pull}
        for row, pull in zip(rows, test.pop("pulls"), strict=True)
    ]
    if test["status"] == "failed":
        raise CrossSectionConflict(process["name"], test)
    return test


def event_sample(point, process, expected, sample, provenance):
    identity = provenance["data"]
    sample_id = label(expected["id"])
    name = process["name"]
    require(
        (identity["id"], identity["point"], identity["process"])
        == (sample_id, point, name),
        "Wrong sample, benchmark or process",
    )
    slot = process.get("event_slot", "events")
    require(
        provenance["slot"] == slot and provenance["slots"][slot]["type"] == "HepMC",
        "Expected a saved HepMC output",
    )
    spec = provenance["slots"][slot]
    bindings = {v["name"]: v["entry"] for v in spec["variables"]}
    entries = {
        "events": "events",
        "weight_name": "nominal.name",
        "min_weight": "nominal.min",
        "max_weight": "nominal.max",
        "sum_weights": "nominal.sum",
        "sum_weights_squared": "nominal.sum_squared",
    }
    require(
        spec.get("weight_name") == process["weights"]["name"]
        and all(bindings.get(k) == path for k, path in entries.items()),
        "Incorrect nominal weight selectors",
    )
    readout = sample[slot]["values"]
    streams = read_random_streams(
        sample, expected, process["streams"], process["counts"]
    )
    check_values(sample, process.get("checks", []))
    nominal = weights(readout, process["weights"])
    require(
        readout["events"] <= expected["events"],
        "More output events than generated events",
    )
    retained = count(expected.get("retained", expected["events"]))
    require(retained <= expected["events"], "Retained count exceeds generated count")
    if retained < expected["events"]:
        require(process["normalization"]["filter"] == "included",
                "Declared event loss requires a filter-inclusive cross section")
    require(readout["events"] == retained,
            f"Unaccounted event loss: expected {retained} retained, got {readout['events']}")
    return {
        "schema": "events.sample/1",
        "id": sample_id,
        "point": point,
        "process": name,
        "producer": {
            k: provenance[k]
            for k in ("instance", "attempt", "recipe", "tools", "sources")
        },
        "file": sample[slot]["file"],
        "format": "HepMC",
        "streams": streams,
        "generated": expected["events"],
        "retained": retained,
        "lost": expected["events"] - retained,
        "events": readout["events"],
        "weights": nominal,
        "cross_section": cross_section(sample, process["cross_section"]),
        "evidence": sample,
    }


def collect(point, processes, verify):
    """Normalize each independent process once. Preserve the declared shard order."""
    label(point)
    seen = set()
    groups = []
    native = []
    nominal = None

    def unique(key):
        require(key not in seen, f"Duplicate {key!r}")
        seen.add(key)

    for proc in sequence(processes):
        fields(
            proc,
            (
                "name",
                "mode",
                "expected",
                "samples",
                "streams",
                "counts",
                "cross_section",
                "weights",
                "normalization",
            ),
            ("checks", "shared_inputs", "event_slot"),
        )
        name = label(proc["name"])
        unique(("process", name))
        require(
            isinstance(proc["cross_section"], dict), "Expected a cross-section policy"
        )
        require(proc["mode"] == "shards", f"{name}: unsupported grouping")
        normalization = proc["normalization"]
        fields(normalization, ("branching", "filter"))
        require(
            all(v in ("included", "not_applicable") for v in normalization.values()),
            "Cross section must already include applicable branching and filter factors",
        )
        expected, samples = sequence(proc["expected"]), sequence(proc["samples"])
        require(len(samples) == len(expected), f"{name}: missing or extra shards")
        shared = proc.get("shared_inputs", [])
        require(isinstance(shared, list), "shared_inputs must be a list")
        rows = []
        common = None
        selected = label(proc["cross_section"]["sample"])
        for i, (wanted, data) in enumerate(zip(expected, samples), 1):
            try:
                proof = verify(data, data[proc.get("event_slot", "events")]["file"])
                row = event_sample(point, proc, wanted, data, proof)
                unique(("sample", name, row["id"]))
                unique(("producer", proof["instance"]))
                unique(("file", row["file"]["sha256"]))
                for key, seed in row["streams"].items():
                    unique(("stream", key, seed))
                signature = (
                    proof["recipe"],
                    proof["tools"],
                    [proof["sources"][k] for k in shared],
                )
                require(
                    common is None or signature == common,
                    "Incompatible recipe, tools or shared inputs",
                )
                common = signature
                weight_name = row["weights"]["weight_name"]
                require(
                    nominal is None or nominal == weight_name,
                    "Mixed nominal weight names",
                )
                nominal = weight_name
                rows.append(row)
            except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
                raise ValueError(f"{name} shard {i}: {exc}") from exc
        chosen = next((row for row in rows if row["id"] == selected), None)
        require(
            chosen is not None, f"{name}: missing cross-section source {selected!r}"
        )
        check = _consistency(proc, rows)
        # CBS scales each independent component by its total nominal sum.
        number(math.fsum(row["weights"]["sum_weights"] for row in rows), positive=True)
        xs = chosen["cross_section"]
        groups.append(
            {
                "name": name,
                "samples": rows,
                "normalization": normalization,
                "consistency": check,
                "cross_section": {"sample": selected, **xs},
            }
        )
        native.append(
            {
                "name": name,
                "files": [row["file"] for row in rows],
                "cross_section_pb": xs["pb"],
                "cross_section_uncert_pb": xs["uncert_pb"],
            }
        )
    total = sum(row["events"] for group in groups for row in group["samples"])
    collection = seal(
        {
            "schema": "events.collection/1",
            "point": point,
            "events": total,
            "weight_name": nominal,
            "groups": groups,
            "processes": native,
        }
    )
    return {"collection": collection, "processes": native, "events": total}


def audit_run(collection, run, bindings):
    """Close file and process sums against the exact staged handles, for one collider."""

    def equal(actual, expected, key):
        if key in ("n_events", "n_files"):
            ok = type(actual) is int and actual == expected
        else:
            ok = math.isclose(
                number(actual, signed=True),
                number(expected, signed=True),
                rel_tol=1e-8,
                abs_tol=1e-12,
            )
        require(ok, f"Run accounting mismatch for {key}: {actual!r} vs {expected!r}")

    def check(row, **expected):
        for key, value in expected.items():
            equal(row[key], value, key)

    require(run["status"] == "complete", "Incomplete analysis run")
    require(
        run["weight_normalization"] == "process_sigma_over_sum_nominal_weights",
        "Unknown normalization",
    )
    groups = collection["groups"]
    n = collection["events"]
    sigma = math.fsum(g["cross_section"]["pb"] * 1000 for g in groups)
    check(run, n_events=n)
    (collider,) = sequence(run["colliders"])
    files = sequence(run["input_files"])
    check(collider, n_events=n, n_files=len(files), cross_section_fb=sigma)
    by_handle = {}
    for file in files:
        key = bindings[file["file"]]
        require(key not in by_handle, "Repeated file in analysis output")
        by_handle[key] = file
    processes = sequence(run["processes"])
    summaries = {p["name"]: p for p in processes}
    require(len(summaries) == len(processes) == len(groups), "Wrong process inventory")
    for group in groups:
        name = group["name"]
        samples = group["samples"]
        xs = group["cross_section"]["pb"] * 1000
        err = group["cross_section"]["uncert_pb"] * 1000
        total = math.fsum(s["weights"]["sum_weights"] for s in samples)
        squared = math.fsum(s["weights"]["sum_weights_squared"] for s in samples)
        scale = (n / total) * (xs / sigma)
        summary = summaries.pop(name)
        require(summary["collider"] == collider["name"], "Wrong process collider")
        check(
            summary,
            cross_section_fb=xs,
            cross_section_uncert_fb=err,
            n_events=sum(s["events"] for s in samples),
            sum_weights=total,
            sum_weights2=squared,
            normalized_sum_weights=scale * total,
            normalized_sum_weights2=scale**2 * squared,
        )
        for s in samples:
            handle = s["file"]["sha256"]
            require(handle in by_handle, "Missing or substituted analysis input")
            row = by_handle.pop(handle)
            require(
                row["process"] == name and row["collider"] == collider["name"],
                "Wrong file association",
            )
            w = s["weights"]
            require(row["nominal_name"] == w["weight_name"], "Wrong nominal weight")
            check(
                row,
                n_events=s["events"],
                sum_weights=w["sum_weights"],
                sum_weights2=w["sum_weights_squared"],
                weight_scale=scale,
                process_cross_section_fb=xs,
                process_cross_section_uncert_fb=err,
            )
    require(not by_handle, "Extra analysis input")
    return {
        "files": len(files),
        "processes": len(groups),
        "events": n,
        "cross_section_fb": sigma,
    }
