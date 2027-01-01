"""Build a local source-backed edition of a validation project from a pinned snapshot."""
from __future__ import annotations

import argparse
from collections import defaultdict
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml

from jarvis_forge.verification.handoff import pin
from jarvis_forge.verification.migration import _dump

COLLECT = """
import json, pathlib, sys, pytest
class Catalog:
    def pytest_collection_finish(self, session):
        entries = [{"nodeid": i.nodeid, "slow": bool(i.get_closest_marker("slow")),
                    "description": (getattr(i.obj, "__doc__", "") or "").strip()}
                   for i in session.items]
        pathlib.Path(sys.argv[1]).write_text(json.dumps(entries), encoding="utf-8")
sys.exit(pytest.main(["-p", "no:cacheprovider", "-o", "addopts=", "--collect-only", "-q",
                      "--", sys.argv[2]], plugins=[Catalog()]))
"""


def collect(source, root):
    with tempfile.TemporaryDirectory() as scratch:
        output = Path(scratch) / "inventory.json"
        env = dict(os.environ, HOME=scratch, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1", MPLBACKEND="Agg",
                   JARVIS_SAMPLERS_HOME=scratch + "/samplers", MPLCONFIGDIR=scratch + "/mpl",
                   JARVIS_SCAN_REF_REGISTRY=scratch + "/refs.json", XDG_CACHE_HOME=scratch + "/cache")
        for key in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTHONPATH"):
            env.pop(key, None)
        subprocess.run([sys.executable, "-B", "-c", COLLECT, str(output), root],
                       cwd=source, env=env, check=True, stdout=subprocess.DEVNULL)
        return json.loads(output.read_text(encoding="utf8"))


def assign(entries, policy):
    groups = defaultdict(list)
    seen = set()
    for entry in entries:
        name = entry["nodeid"]
        filename = name.split("::")[0]
        owners = [key for key, group in policy["records"].items()
                  if any(fnmatch.fnmatchcase(filename, mask) for mask in group["match"])]
        if name in seen or len(owners) != 1:
            raise ValueError(f"Missing or ambiguous ownership: {name} {owners}")
        groups[owners[0]].append(entry)
        seen.add(name)
    if set(policy["records"]) != groups.keys() or set(policy.get("skip_allow", {})) - seen:
        raise ValueError("Empty record or unknown skip allowance")
    return groups


def attach(record, entries, folder, policy):
    """One selected batch per record. Preserve the original id including parameter suffixes."""
    record.setdefault("inputs", {})["snapshot"] = {"path": "data/native", "media_type": "application/x-directory"}
    record.setdefault("environment", {}).setdefault("python", {}).setdefault("modules", ["pytest"])
    inputs = {"tree": "${inputs.snapshot}", "tests": [], "project": folder}
    allowed = policy.get("skip_allow", {})
    ids = {item["nodeid"] for item in entries}
    if ids & allowed.keys():
        inputs["allow_skips"] = {name: allowed[name] for name in sorted(ids & allowed.keys())}
    record["modules"]["native"] = {"type": "pytest.run", "uses": {"python": "subject"},
                                   "timeout_seconds": 7200, "inputs": inputs}
    fast, all_ids = [], []
    for item in entries:
        name = item["nodeid"]
        stem = name.split("::")[-1].split("[")[0].removeprefix("test_")
        key = "test-" + re.sub("[^a-zA-Z0-9]+", "-", stem)[:48] + "-" + hashlib.sha256(name.encode()).hexdigest()[:12]
        if key in record["cases"]:
            raise ValueError(f"Duplicate case: {key}")
        title = name.split("::")[-1].removeprefix("test_").replace("_", " ")
        case = {"title": title[0].upper() + title[1:], "target": "native", "native": name,
                "tags": ["pytest", "slow" if item["slow"] else "fast"]}
        if item["description"]:
            case["description"] = item["description"]
        record["cases"][key] = case
        if not item["slow"]:
            fast.append(key)
        all_ids.append(key)
    for plan, items in {"check": (fast or all_ids)[:1], "daily": fast or all_ids,
                        "acceptance": all_ids, "release": all_ids}.items():
        record["plans"][plan] = [*record["plans"].get(plan, []), *items]


def build(source, output, directory):
    from reference import snapshot
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from build_validation_catalog import _write_project

    policy = yaml.safe_load((directory / "pytest.yaml").read_text())
    spec = yaml.safe_load((directory / "reference.yaml").read_text())
    if source.name != policy["checkout"] or subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=source, text=True).strip() != spec["commit"]:
        raise ValueError("Select the reviewed source revision")
    if output.exists() or output.is_symlink():
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.parent) as scratch:
        root = Path(scratch) / spec["project"]
        _write_project(root, directory.name, None)
        for name in policy.get("product_suites", []):
            suite = root / "data" / name / (name + ".yaml")
            value = yaml.safe_load(suite.read_text())
            if value.get("environment"):
                raise ValueError("Do not replace an existing suite environment")
            value["environment"] = {"shell": "product.sh"}
            suite.write_text(_dump(value), encoding="utf8")
            suite.with_name("product.sh").write_text(
                'test -x "${JFORGE_PRODUCT_PREFIX:?Select a product prefix}/bin/python3"\n'
                'export PATH="$JFORGE_PRODUCT_PREFIX/bin:$PATH"\n', encoding="utf8")
        native = root / "data/native"
        native.mkdir()
        target, _ = snapshot(source, spec, native, True)
        entries = collect(target, policy["root"])
        groups = assign(entries, policy)
        from importlib.metadata import version
        if version(spec["package"]["distribution"]) != spec["version"]:
            raise ValueError("The selected test interpreter has a different product version")
        path = root / "jarvis.forge.yaml"
        manifest = yaml.safe_load(path.read_text())
        template = root / "report.yaml"
        style = yaml.safe_load(template.read_text()) if template.exists() else None
        if style and policy.get("description"):
            style["description"] = policy["description"]
        for key, item in policy["records"].items():
            card = "bin/" + key + ".yaml"
            file = root / card
            if file.exists():
                record = yaml.safe_load(file.read_text())
            else:
                record = {"schema_version": 1, "kind": "record", "name": directory.name + "-" + key,
                          "revision": policy["revision"], "title": item["title"], "default": "acceptance",
                          "subject": {"id": "runtime", "kind": "command", "name": "python3"},
                          "plans": {}, "modules": {}, "cases": {}}
                manifest["records"].append({"card": card})
            attach(record, groups[key], source.name, policy)
            if style:
                section = style.setdefault("records", {}).setdefault(record["name"], {})
                section.setdefault("title", item["title"])
                section.setdefault("description", f"Collected from {source.name} at revision {spec['commit'][:12]}. "
                                   "Each parameter selection is evaluated separately.")
            file.write_text(_dump(record), encoding="utf8")
        if style:
            template.write_text(_dump(style), encoding="utf8")
        if policy.get("default_plan"):
            for member in manifest["records"]:
                member["plan"] = policy["default_plan"]
        path.write_text(_dump(manifest), encoding="utf8")
        report = {"source": spec["commit"], "total": len(entries), "slow": sum(i["slow"] for i in entries),
                  "records": {name: len(items) for name, items in groups.items()},
                  "digest": pin(root, "acceptance")["digest"]}
        root.rename(output)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--config", type=Path, default=Path(__file__).parent / "hep")
    args = parser.parse_args()
    print(json.dumps(build(args.source.resolve(), args.output.absolute(), args.config), indent=2))
