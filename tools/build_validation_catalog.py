"""Build a local, versioned validation catalog without importing any product under test."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import tempfile

import yaml

from jarvis_forge.verification.delivery import fetch_project, pack_tree
from jarvis_forge.verification.handoff import pin
from jarvis_forge.verification.identity import file_digest
from jarvis_forge.verification.migration import _dump, _suite

ROOT = Path(__file__).resolve().parents[1]
CARDS = ROOT / "tools/validation"
PRODUCTS = {
    "hep": ("Jarvis", "Jarvis-HEP", "2.1.6"),
    "sampler": ("jsampler", "Jarvis-HEP-Sampler", "1.2.2"),
    "operas": ("jopera", "Jarvis-Operas", "1.6.1"),
    "plot": ("jplot", "Jarvis-PLOT", "2.2.1"),
    "portal": ("jportal", "Jarvis-HEP-Portal", "1.5.6"),
}


def _read(path):
    return yaml.safe_load(path.read_text(encoding="utf8"))


def _cli(key):
    command, name, version = PRODUCTS[key]
    card = _read(CARDS / "cli.yaml")
    card["name"] = key + "-cli"
    card["title"] = name + " command line"
    card["subject"].update(id=key, name=command)
    nodes = card["modules"]
    nodes["installed"]["inputs"]["args"] = ["JarvisPLOT" if key == "plot" else name]
    props = nodes["document"]["inputs"]["schema"]["properties"]
    props["name"]["const"] = name
    props["version"]["const"] = version
    if key == "portal":
        # Portal takes a YAML filename. A nonexistent file is an input error.
        nodes["reject"]["inputs"]["exit_codes"] = [1]
        nodes["invalid"]["inputs"]["expected"] = 1
    return card


def _eggbox(root, archive):
    original = ROOT / "tests/acceptance/eggbox"
    digest = _read(original / "jforge-tests.yaml")["subject"]["sha256"]
    if archive.is_symlink() or not archive.is_file() or file_digest(archive) != digest:
        raise ValueError("Provide the original Eggbox archive with its approved digest.")
    with tempfile.TemporaryDirectory(dir=root.parent) as directory:
        source = Path(directory)
        suite = _read(CARDS / "eggbox.yaml")
        suite["steps"][0]["argv"].append(digest)
        path = source / "suite.yaml"
        path.write_text(_dump(suite), encoding="utf8")
        shutil.copyfile(archive, source / "eggbox.tar.gz")
        shutil.copyfile(original / "eggbox_smoke.py", source / "eggbox_smoke.py")
        if file_digest(source / "eggbox.tar.gz") != digest:
            raise ValueError("Eggbox archive changed during staging.")
        card = _suite(path, root / "data/source", "eggbox-bridson")
    card["title"] = "Archived Eggbox fixed points"
    card["plans"].update(check=["bridson"], acceptance=["bridson"])
    return card


def _extend(root, key, cards):
    """Attach reviewed product suites. Each suite owns a separate input tree."""
    directory = CARDS / key
    spec = _read(directory / "project.yaml")
    template = directory / "report.yaml"
    if template.is_file():
        shutil.copyfile(template, root / template.name)
    for name in spec.get("cards", []):
        if name in cards:
            raise ValueError(f"Duplicate card: {name}")
        cards[name] = _read(CARDS / f"{name}.yaml")
    for name, scripts in spec.get("experiments", {}).items():
        if name in cards:
            raise ValueError(f"Duplicate card: {name}")
        record = _read(directory / f"{name}.yaml")
        for parameter, filename in scripts.items():
            record.setdefault("parameters", {})[parameter] = (directory / filename).read_text(encoding="utf8")
        cards[name] = record
    for name, config in spec.get("suites", {}).items():
        if name in cards:
            raise ValueError(f"Duplicate card: {name}")
        tree = f"data/{name}"
        record = _suite(directory / f"{name}.yaml", root / tree, f"{key}-{name}")
        record["inputs"]["source"]["path"] = tree
        record["title"] = config["title"]
        record["environment"] = {"python": {"modules": config["modules"]}}
        plans = config["plans"]
        cases = set(record["cases"])
        if (set(plans["release"]) != cases or set(plans["acceptance"]) != cases
                or any(not ids or len(set(ids)) != len(ids) or set(ids) - cases for ids in plans.values())):
            raise ValueError(f"Missing, duplicate or unknown cases in {name}")
        record["plans"] = plans
        cards[name] = record
    for card in cards.values():
        card["revision"] = spec["revision"]
        card["plans"].setdefault("release", list(card["plans"]["acceptance"]))
    return spec["revision"]


def _write_project(root, key, eggbox):
    revision = "1.0.0"
    (root / "bin").mkdir(parents=True)
    if key == "forge":
        example = ROOT / "examples/forge-validation"
        for name in ("jarvis.forge.yaml", "bin/cli.yaml", "bin/arithmetic.yaml"):
            shutil.copyfile(example / name, root / name)
        return
    if key == "eggbox":
        cards = {"bridson": _eggbox(root, eggbox)}
    else:
        cards = {"cli": _cli(key)}
        if (CARDS / key / "project.yaml").is_file():
            revision = _extend(root, key, cards)
    for name, card in cards.items():
        (root / "bin" / f"{name}.yaml").write_text(_dump(card), encoding="utf8")
    playlist = {"schema_version": 1, "kind": "playlist", "name": root.name,
                "revision": revision, "title": root.name,
                "records": [{"card": f"bin/{name}.yaml"} for name in cards]}
    (root / "jarvis.forge.yaml").write_text(_dump(playlist), encoding="utf8")


def build(output, *, eggbox=None):
    """Publish only after a round trip through the real fetcher and scope verifier."""
    output = Path(output).absolute()
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    keys = [*PRODUCTS, "forge"]
    if eggbox:
        keys.append("eggbox")
    with tempfile.TemporaryDirectory(dir=output.parent) as directory:
        stage = Path(directory)
        catalog = stage / "catalog"
        catalog.mkdir()
        projects = []
        for key in keys:
            root = stage / (key + "-validation")
            _write_project(root, key, eggbox)
            revision = _read(root / "jarvis.forge.yaml")["revision"]
            entry = pack_tree(root, catalog / f"{root.name}-{revision}.tar")
            entry.pop("files")
            entry.update(name=root.name, revision=revision, origin="local",
                         acceptance_digest=pin(root, "acceptance")["digest"])
            projects.append(entry)
        index = {"schema_version": 1, "projects": projects}
        (catalog / "index.json").write_text(json.dumps(index, sort_keys=True, indent=2) + "\n", encoding="utf8")
        for entry in projects:
            name = entry["name"]
            result = fetch_project(name, stage / ("copy-" + name), catalog)
            if pin(result, "acceptance")["digest"] != entry["acceptance_digest"]:
                raise ValueError(f"Acceptance scope changed during delivery of {name}.")
        if output.exists() or output.is_symlink():
            raise FileExistsError(output)
        catalog.rename(output)
    return index


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--eggbox", type=Path, help="Include the original Eggbox release archive.")
    args = parser.parse_args()
    print(json.dumps(build(args.output, eggbox=args.eggbox), indent=2))
