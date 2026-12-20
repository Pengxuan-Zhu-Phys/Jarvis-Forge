"""ATLAS single-B benchmark provider. No scheduler or project imports."""

from __future__ import annotations

import gzip
import math
from pathlib import Path
import re
import shutil
import zlib

import yaml

from ..identity import canonical, file_digest, strict_loads
from .extension import Extension
from .protocol import write_json

_GRID = "NNPDF23_lo_as_0130_qed"
_MODEL = "VLQ_v4_4FNS_UFO"
_PROCESS = {"W": "14e118808d3b2c68f956bf7476f59ca6bb6cf75f1d0351c8e19ae4a117b51c32",
            "Z": "d1037ce01651913e516289d62b04bef2029cf8aa62d1711b9fefcbc81d57b914"}
_TEMPLATE = "e65d9307f6438507848da9a6cc6938f3bd7a18671a09cd517e78cf764938f736"
_FIXED = "7c33d38998e1097736870d0706ac9ff4190c032fc1fc44d8abf89f467c6d4b15"


def number(value, *, positive=False):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or positive and value == 0):
        raise ValueError("Expected a finite physical quantity in range.")
    return value


def cross_section(text, seed, expected):
    matches = re.findall(r"(?mi)^\s*#\s*Integrated weight \(pb\)\s*:\s*(.*?)\s*$", text)
    if len(matches) != 1:
        raise ValueError("Expected one integrated weight in pb.")
    for field, target in (("iseed", seed), ("nevents", expected)):
        values = re.findall(rf"(?mi)^\s*(\S+)\s*=\s*{field}\b", text)
        if len(values) != 1 or int(values[0]) != target:
            raise ValueError(f"Banner {field} differs from the requested sample.")
    return number(float(matches[0].lower().replace("d", "e")), positive=True)


def check_events(path, expected):
    state, count, particles = "header", 0, 0
    try:
        with gzip.open(path, "rb") as stream:
            for raw in stream:
                line = raw.strip()
                if line.endswith(b"-START_EVENT_LISTING"):
                    prefix = line.split(b"-", 1)[0]
                    if state != "header" or prefix not in (b"HepMC::IO_GenEvent", b"HepMC::Asciiv3"):
                        raise ValueError("Unexpected HepMC listing.")
                    state = "reading"
                elif line.endswith(b"-END_EVENT_LISTING"):
                    if state != "reading" or line != prefix + b"-END_EVENT_LISTING" or not particles:
                        raise ValueError("Incomplete HepMC event.")
                    state = "done"
                elif line.startswith(b"E "):
                    if state != "reading" or count and not particles:
                        raise ValueError("Invalid HepMC event boundary.")
                    int(line.split()[1])
                    count += 1
                    particles = 0
                elif line.startswith(b"P "):
                    if state != "reading" or not count:
                        raise ValueError("Particle outside a HepMC event.")
                    particles += 1
                elif state == "done" and line:
                    raise ValueError("Data after the HepMC listing.")
    except (zlib.error, EOFError, OSError) as exc:
        raise ValueError("Damaged HepMC stream.") from exc
    if state != "done" or count != expected or expected <= 0:
        raise ValueError(f"Expected {expected} complete HepMC events, read {count}.")


def fixture(ctx, events, expected):
    if events["sha256"] != _FIXED or expected != 1:
        raise ValueError("Unrecognized fixed HepMC fixture.")
    check_events(ctx.source(events), expected)
    return {"sample": {"schema": "collider.fixed-sample/1", "events": events, "count": 1, "pb": 1.0}}


def prepare(ctx, channel, process, template, model, pdf, events, seed):
    # Pin the full four-flavour process (including the charge conjugate) and
    # launch settings. A changed physics definition needs a provider revision.
    if process["sha256"] != _PROCESS[channel] or template["sha256"] != _TEMPLATE:
        raise ValueError("Process channel or launch settings differ from the ATLAS four-flavour definition.")
    proc = ctx.source(process).read_text()
    launch = ctx.source(template).read_text().replace("${settings.events}", str(events)).replace("${seed}", str(seed))
    if not (ctx.source(model) / _MODEL / "particles.py").is_file():
        raise ValueError("Missing four-flavour UFO model.")
    grid = ctx.source(pdf) / _GRID
    if not all((grid / (_GRID + suffix)).is_file() for suffix in ("_0000.dat", ".info")):
        raise ValueError("Missing central LHAPDF grid.")
    cards = {"channel": channel, "events": events, "seed": seed, "process": proc, "launch": launch,
             "model": model["sha256"], "pdf": pdf["sha256"], "mass_GeV": 1200, "kappa": 0.4}
    for name, text in (("proc_card.dat", proc), ("launch.mg5", launch), ("cards.json", canonical(cards))):
        (ctx.work / name).write_text(text)
        ctx.publish(name)
    return {"cards": cards}


def generate(ctx, cards, model, pdf):
    if cards["model"] != model["sha256"] or cards["pdf"] != pdf["sha256"]:
        raise ValueError("Generator inputs differ from the prepared cards.")
    work = ctx.work
    shutil.copytree(ctx.source(model) / _MODEL, work / _MODEL)
    grids = work / "pdf"
    grids.mkdir()
    (grids / _GRID).symlink_to(ctx.source(pdf) / _GRID, target_is_directory=True)
    (grids / "pdfsets.index").write_text(f"247000 {_GRID} 1\n")
    (work / "proc_card.dat").write_text(cards["process"])
    (work / "launch.mg5").write_text(cards["launch"])
    for name in ("proc_card.dat", "launch.mg5"):
        ctx.invoke([name], env={"LHAPDF_DATA_PATH": str(grids)})
    folder = "PROC/Events/run_01/"
    outputs = {
        "events": ctx.publish(folder + "tag_1_pythia8_events.hepmc.gz", "application/gzip"),
        "banner": ctx.publish(folder + "run_01_tag_1_banner.txt", "text/plain"),
    }
    for item in outputs.values():
        item["generator"] = file_digest(ctx.call["program"])
        item["cards"] = cards
    return outputs


def verify(ctx, channel, expected, seed, events, banner, cards):
    if (cards["channel"], cards["events"], cards["seed"]) != (channel, expected, seed):
        raise ValueError("Generated channel, count or seed does not match.")
    if (any(x.get("cards") != cards or not x.get("generator") or not x["uri"].startswith("artifact://")
            for x in (events, banner)) or events["generator"] != banner["generator"]
            or Path(events["path"]).parent != Path(banner["path"]).parent):
        raise ValueError("Events and banner are not from the same generation.")
    check_events(ctx.source(events), expected)
    pb = cross_section(ctx.source(banner).read_text(), seed, expected)
    return {"sample": {"schema": "collider.generated-sample/1", "channel": channel, "count": expected,
                       "seed": seed, "pb": pb, "events": events, "banner": banner, "cards": cards}}


def analyze(ctx, settings, analysis, region, seed, fixture=None, samples=None):
    try:
        config = yaml.safe_load(ctx.source(settings).read_text())["settings"]
    except yaml.YAMLError as exc:
        raise ValueError("Invalid CBS settings.") from exc
    if not isinstance(config, dict) or set(config) & {"processes", "event_file", "cross_section_pb"}:
        raise ValueError("CBS input files must come from the selected samples.")
    config.update(seed=seed, output="./CBS_result.json")
    if samples is not None:
        if (fixture is not None or set(samples) != {"W", "Z"} or samples["W"]["seed"] == samples["Z"]["seed"]
                or samples["W"]["count"] != samples["Z"]["count"]):
            raise ValueError("Expected two independent W and Z samples.")
        processes = []
        for key in ("W", "Z"):
            item = samples[key]
            checked = verify(ctx, key, item["count"], item["seed"], item["events"], item["banner"], item["cards"])
            if item != checked["sample"]:
                raise ValueError("Generated sample identity changed.")
            processes.append({"name": key, "files": [str(ctx.source(item["events"]))],
                              "cross_section_pb": item["pb"], "cross_section_fractional_uncert": 0.0})
        config["processes"] = processes
        count = sum(item["count"] for item in samples.values())
        pb = math.fsum(item["pb"] for item in samples.values())
    else:
        if fixture["schema"] != "collider.fixed-sample/1" or fixture["events"]["sha256"] != _FIXED:
            raise ValueError("Invalid fixture.")
        count, pb = 1, 1.0
        config.update(event_file=str(ctx.source(fixture["events"])), cross_section_pb=pb,
                      cross_section_fractional_uncert=0.0)
    write_json(ctx.work / "run.yaml", {"analyses": [analysis], "settings": config})
    config_ref = ctx.publish("run.yaml", "application/yaml")
    ctx.invoke(["--report", "full", "run.yaml"])
    ref = ctx.publish("CBS_result.json")
    raw = strict_loads(ctx.source(ref).read_text())
    actual = raw["run"]["n_events"]
    if type(actual) is not int or actual != count:
        raise ValueError(f"CBS analyzed {actual} events, expected {count}.")
    report = raw["analyses"][analysis]
    sr = report["signal_regions"][region]
    summary = {"analysis": analysis, "region": region, "events": count, "cross_section_pb": pb,
               "mode": "generated" if samples else "fixture", "processes": config.get("processes", []),
               "yield": number(sr["n_sig_scaled"]), "yield_error": number(sr["n_sig_scaled_err"]),
               "luminosity_fb_inverse": number(report["luminosity"], positive=True)}
    if "cutflow" in report:
        summary["cutflow"] = report["cutflow"]
    return {"count": count, "config": config_ref, "result": ref, "summary": summary}


def normalize(ctx, summary):
    processes = summary["processes"]
    if summary["mode"] != "generated" or [p["name"] for p in processes] != ["W", "Z"]:
        raise ValueError("Only a complete generated sample can be normalized.")
    pb = math.fsum(number(p["cross_section_pb"], positive=True) for p in processes)
    if pb != summary["cross_section_pb"]:
        raise ValueError("Inconsistent total cross section.")
    denominator = number(pb * 1000 * number(summary["luminosity_fb_inverse"], positive=True), positive=True)
    value = number(summary["yield"]) / denominator
    error = number(summary["yield_error"]) / denominator
    if not 0 <= value <= 1 or not math.isfinite(error):
        raise ValueError("Unphysical signal efficiency.")
    metrics = {**summary, "normalization": denominator, "metrics": {"efficiency": {"value": value, "error": error}}}
    write_json(ctx.work / "metrics.json", metrics)
    ctx.publish("metrics.json")
    return {"metrics": metrics}


ADAPTERS = {handler.__name__: Extension(handler)
            for handler in (fixture, prepare, generate, verify, analyze, normalize)}
