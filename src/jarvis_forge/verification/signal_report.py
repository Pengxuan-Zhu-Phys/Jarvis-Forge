"""Report an archived event validation using only sealed Forge request/response pairs."""

from .identity import digest_matches, strict_loads
from .layout import attempt_path
from .record_report import Evidence
from ..storage import ForgeError


def snapshots(root, view, spec, sources):
    archive = Evidence(root, view)
    for row in view["cases"]:
        if row["case"] != spec["case"] or row["execution"] != "succeeded":
            continue
        key = row["case"], row["variant"]
        instance = archive.variants[key][1]["instances"][spec["step"]]
        event = archive.events[instance][-1]
        attempt = attempt_path(archive.paths[instance], event["attempt"])

        def read(name):
            path = (attempt / name).as_posix()
            content = archive.read(path)
            sources.append(dict(path=path, sha256=archive.files[path]))
            return strict_loads(content)

        request = read("request.json")
        response = read("response.json")
        signal = response["outputs"]["metrics"]
        inputs = request["inputs"]
        collection = inputs["collection"]
        if (
            request["contract"]["provider"] != "events"
            or request["contract"]["capability"] != "signal"
            or event["status"] != "succeeded"
            or response["status"] != "succeeded"
            or response["request_digest"] != request["request_digest"]
            or not digest_matches(collection)
            or signal["collection_digest"] != collection["digest"]
            or signal["schema"] != "events.signal/1"
            or not isinstance(signal["comparison"], dict)
        ):
            raise ForgeError(
                "A validated signal and its reference comparison are required."
            )
        (subject,) = [
            t for t in archive.plan["bindings"].values() if t["role"] == "subject"
        ]
        yield dict(
            signal=signal,
            collection=collection,
            subject=subject,
            run_id=view["run_id"],
            timing=archive.timing(archive.paths),
            result=inputs["metrics"]["file"]["sha256"],
        )


def display(value):
    return str(value) if type(value) is not float else f"{value:.6g}"


def measurement(value, error=None):
    return display(value) if error is None else display(value) + " ± " + display(error)


def compose(pages, page, data, spec):
    """The frame, typography and tables are the common report components."""
    s, coll = data["signal"], data["collection"]
    comparison = s["comparison"]
    subject = data["subject"]
    timing = data["timing"]
    tag = s["analysis"] + "   ·   " + s["region"] + "   ·   " + s["point"]
    add = page(pages, "Analysis and event samples", tag)
    add("paragraph", spec["description"])
    add("heading_2", "1   Event production")
    add("paragraph", spec["production"])
    rows = []
    for key, path in spec.get("fields", {}).items():
        slot, name = path.split(".")
        measured = [
            sample["evidence"][slot]["values"][name]
            for group in coll["groups"]
            for sample in group["samples"]
        ]
        if any(v != measured[0] for v in measured[1:]):
            raise ForgeError(f"{key} differs across files. Select per-sample fields.")
        rows.append([key, display(measured[0]), slot])
    if rows:
        add(
            "table", header=["Parameter", "Verified value", "Portal readout"], rows=rows
        )
    add("heading_2", "2   Reconstruction and selection")
    add("paragraph", spec["selection"])
    add("caption", "Reference   " + comparison["source"])
    add("caption", "Run   " + data["run_id"])
    if timing:
        add(
            "caption",
            f"Started {timing['start'][:19]} UTC    Elapsed {timing['elapsed']:.2f} s",
        )
    add(
        "caption",
        f"{subject['name']} {subject.get('version', 'unversioned')}    Binary SHA-256   {subject['digest'][:20]}",
    )
    add("caption", "Result SHA-256   " + data["result"])

    for group in coll["groups"]:
        samples = group["samples"]
        for i in range(0, len(samples), 8):
            batch = samples[i : i + 8]
            add = page(pages, "Event accounting", tag)
            add("heading_2", "3   " + group["name"])
            streams = list(batch[0]["streams"])
            add("caption", "Random streams in order   " + ", ".join(streams))
            add(
                "table",
                header=["Sample", "Random seeds", "Generated → read"],
                rows=[
                    [
                        r["id"],
                        ", ".join(str(r["streams"][k]) for k in streams),
                        f"{r['generated']:,} → {r['events']:,}",
                    ]
                    for r in batch
                ],
            )
            add(
                "table",
                header=["Sample", "Cross section [fb]", "Nominal weight sum"],
                rows=[
                    [
                        r["id"],
                        measurement(
                            1000 * r["cross_section"]["pb"],
                            1000 * r["cross_section"]["uncert_pb"],
                        ),
                        display(r["weights"]["sum_weights"]),
                    ]
                    for r in batch
                ],
            )
            xs = group["cross_section"]
            add(
                "paragraph",
                f"Normalization uses {xs['sample']} once for this process. "
                f"The {xs['source']} cross section is {display(xs['pb'] * 1000)} fb. "
                f"The nominal weight field is {coll['weight_name']}.",
            )
            check = group.get("consistency")
            if check and check["ndof"]:
                largest = max(check["samples"], key=lambda r: abs(r["pull"]))
                add("caption", f"Cross sections   χ² = {display(check['chi2'])}   "
                    f"Degrees of freedom = {check['ndof']}   "
                    f"Largest |pull| = {display(abs(largest['pull']))} ({largest['id']})   "
                    f"Limit = {display(check['max_pull'])}")
            audit = s["accounting"]
            add(
                "caption",
                f"Run totals   {audit['processes']} processes    {audit['files']} files    {s['events']:,} events",
            )
            add("caption", "Collection SHA-256   " + coll["digest"])
    items = comparison["items"]
    for start in range(0, len(items), 7):
        group = items[start : start + 7]
        add = page(pages, "Signal region results", tag)
        add("heading_2", "4   Reference comparison")
        add(
            "paragraph",
            f"Integrated luminosity {display(s['luminosity_fb_inverse'])} inverse fb. "
            f"The expected count before selection is {display(s['normalization'])}. "
            "Simulation errors use a fixed normalization denominator.",
        )
        values = []
        for row in group:
            if "actual" in row:
                ref = row.get("reference", {})
                expected = (
                    measurement(ref["value"], ref.get("uncertainty"))
                    if ref
                    else "Missing"
                )
                if ref.get("approximate"):
                    expected = "Approx. " + expected
                values.append(
                    [row["id"], measurement(row["actual"], row.get("error")), expected]
                )
        if values:
            add("table", header=["Quantity", "Recorded", "Reference"], rows=values)
        add(
            "caption",
            "Efficiency is a fraction. Yields and their uncertainties are in events.",
        )
        add(
            "table",
            header=["Check", "Source", "Status"],
            rows=[[r["id"], r["locator"], r["status"]] for r in group],
        )
        for r in group:
            if "reason" in r:
                add("caption", r["id"] + "   " + r["reason"])
        add("heading_2", "Physical comparison   " + comparison["status"].upper())
        add(
            "caption",
            "Reported values have no applicable pass threshold. Missing and incompatible checks prevent approval.",
        )
    for r in items:
        if r["status"] in ("missing", "incompatible"):
            continue
        for start in range(0, len(r.get("rows", [])), 10):
            batch = r["rows"][start : start + 10]
            add = page(pages, r["id"], tag)
            add("caption", r["locator"])
            add("figure", series={"comparison": batch})
            add(
                "caption",
                "Numbers follow the table order. Error bars show the MC and quoted reference uncertainties.",
            )
            add(
                "table",
                header=["Selection or bin", "Recorded", "Reference"],
                rows=[
                    [
                        f"{index}    " + ", ".join(map(str, row["axis"])),
                        measurement(row["actual"], row["error"]),
                        measurement(
                            row["reference"]["value"],
                            row["reference"].get("uncertainty"),
                        ),
                    ]
                    for index, row in enumerate(batch, 1)
                ],
            )
