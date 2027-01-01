"""Installed event capabilities for Calculator records. All scientific IO is upstream."""

import math
from pathlib import Path

from ... import numeric
from .. import consistency, event_comparison, event_samples, producer
from ..calculator import reference
from ..event_samples import count, label, number, require
from ..identity import canonical, digest_matches, digest_text, file_digest
from .extension import Extension


def collect(ctx, point, processes):
    try:
        return event_samples.collect(point, processes, producer.Producers(ctx.call).verify)
    except event_samples.CrossSectionConflict as exc:
        name = "consistency.json"
        (ctx.work / name).write_text(canonical(exc.evidence), encoding="utf-8")
        ctx.publish(name)
        raise


def signal(
    ctx,
    collection,
    metrics,
    analysis,
    region,
    luminosity_fb_inverse,
    fields=None,
    run_field=None,
    benchmark=None,
):
    """Check one Portal-selected SR against its actual Calculator inputs."""
    require(
        collection.get("schema") == "events.collection/1"
        and digest_matches(collection),
        "Expected an intact event collection",
    )
    require(
        ctx.call["origins"]["collection"]["origin"] == "reference",
        "Use a validated collection output",
    )
    proof = producer.Producers(ctx.call).verify(metrics, metrics["file"])
    require(
        canonical(proof["data"]["processes"]) == canonical(collection["processes"]),
        "Different processes were bound to the analysis",
    )
    slot = proof["slots"][proof["slot"]]
    require(slot["type"] == "JSON", "Expected JSON analysis results")
    entries = {var["name"]: var["entry"] for var in slot["variables"]}
    require(
        "." not in analysis and "." not in region,
        "Ambiguous JSON analysis or region name",
    )
    prefix = "analyses." + label(analysis)
    sr = prefix + ".signal_regions." + label(region)
    paths = {
        "count": "run.n_events",
        "luminosity": prefix + ".luminosity",
        "yield": sr + ".n_sig_scaled",
        "yield_error": sr + ".n_sig_scaled_err",
    }
    names = {key: key for key in paths}
    if fields is not None:
        require(fields.keys() <= names.keys(), "Unknown readout field")
        names.update(fields)
    require(
        all(entries.get(names[k]) == v for k, v in paths.items()),
        "Analysis or SR readout mismatch",
    )
    values = {k: metrics["values"][alias] for k, alias in names.items()}
    n = count(values["count"])
    require(
        n == collection["events"], "Analysis did not process the validated event count"
    )
    lumi = number(values["luminosity"], positive=True)
    require(lumi == number(luminosity_fb_inverse, positive=True), "Luminosity mismatch")
    pb = number(
        math.fsum(
            number(p["cross_section_pb"], positive=True)
            for p in collection["processes"]
        ),
        positive=True,
    )
    normalization = number(pb * 1000 * lumi, positive=True)
    audit = {}
    if run_field is not None:
        require(entries.get(label(run_field)) == "run", "Incorrect run selector")
        audit = event_samples.audit_run(
            collection, metrics["values"][run_field], proof["bindings"]
        )
    signed = any(
        s["weights"]["min_weight"] < 0
        for g in collection["groups"]
        for s in g["samples"]
    )
    yield_ = number(values["yield"], signed=signed)
    error = number(values["yield_error"])
    require(signed or yield_ <= normalization, "Signal efficiency exceeds one")
    signal = {
        "schema": "events.signal/1",
        "point": collection["point"],
        "analysis": analysis,
        "region": region,
        "collection_digest": collection["digest"],
        "events": n,
        "cross_section_pb": pb,
        "luminosity_fb_inverse": lumi,
        "normalization": normalization,
        "yield": yield_,
        "yield_error": error,
        "efficiency": yield_ / normalization,
        "efficiency_error_fixed_normalization": number(error / normalization),
        "comparison": "record_only",
        "accounting": audit,
    }
    if benchmark is not None:
        require(audit, "Physical comparison requires a verified run")
        signal["comparison"] = event_comparison.compare(
            signal, metrics["values"], entries, benchmark
        )
    return {"metrics": signal}


class EventAdapter(Extension):
    def implementation(self, node, bindings):
        info = super().implementation(node, bindings)
        info["digest"] = digest_text(
            canonical(
                [
                    info["digest"],
                    file_digest(Path(event_samples.__file__)),
                    file_digest(Path(consistency.__file__)),
                    file_digest(Path(event_comparison.__file__)),
                    file_digest(Path(numeric.__file__)),
                    file_digest(Path(producer.__file__)),
                    file_digest(Path(reference.__file__)),
                ]
            )
        )
        return info


ADAPTERS = {"collect": EventAdapter(collect), "signal": EventAdapter(signal)}
