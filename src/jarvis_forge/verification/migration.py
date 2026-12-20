"""Import explicit suite and bench definitions into independently runnable records."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import tempfile

import yaml

from .. import bench_cards, bench_project, suite
from ..recipe_values import UniqueLoader
from ..storage import ForgeError
from .paths import contained
from .planning import compile_target


def _copy(root, relative, destination):
    path, error = contained(root, str(relative))
    if error or not path or not path.is_file():
        raise ForgeError(f"Use a regular input file under the card root: {relative}.")
    dest = destination / relative
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(path, dest)


def _copy_folder(root, directory, destination):
    if directory == root or directory.is_symlink() or not directory.is_relative_to(root):
        raise ForgeError(f"Choose a dedicated input directory under {root}.")
    for item in directory.rglob("*"):
        relative = item.relative_to(root)
        if item.is_symlink() or any(part.startswith(".") for part in relative.parts):
            raise ForgeError(f"Remove links and hidden files from the input directory: {relative}.")
        if not item.is_dir():
            _copy(root, relative, destination)


def _base(name):
    return {"schema_version": 1, "kind": "record", "name": name, "revision": "1.0.0",
            "title": name, "subject": {"id": "shell", "kind": "command", "name": "bash"},
            "inputs": {"source": {"path": "data/source", "media_type": "application/x-directory"}},
            "modules": {}, "cases": {}, "plans": {}, "default": "daily"}


def _suite(path, output, name):
    loaded = suite.load_suite(path)
    config = loaded["config"]
    doc = _base(name)
    _copy(path.parent, path.name, output)
    environment = config.get("environment", {})
    if environment.get("name"):
        doc["environment"] = {"recipe": environment["name"]}
        if environment.get("revision"):
            doc["environment"]["revision"] = environment["revision"]
    if environment.get("shell"):
        _copy(path.parent, environment["shell"], output)
    for item in config.get("inputs", {}).values():
        _copy(path.parent, item, output)
    for task in loaded["ordered"]:
        key = task["id"]
        doc["modules"][key] = {
            "type": "suite.step", "uses": {"program": "subject"}, "exclusive": ["workspace"],
            "inputs": {"suite": path.name, "tree": "${inputs.source}", "step": key},
            "timeout_seconds": task.get("timeout_seconds", 600),
        }
        if task.get("needs"):
            doc["modules"][key]["needs"] = task["needs"]
        doc["cases"][key] = {"title": key, "target": key}
    doc["plans"]["daily"] = list(doc["cases"])
    return doc


def _software(card, doc):
    for name, spec in card["software"].items():
        entry = spec.get("entrypoint")
        if not entry or any(spec.get(k) for k in ("features", "set", "artifact", "source")):
            raise ForgeError(f"Bind software {name} to a specific app or package entry before importing.")
        tool = {"kind": "app" if spec["build"] else "package",
                "name": spec["build"] or spec["package"], "entry": entry}
        if spec.get("version"):
            tool["version"] = spec["version"]
        if name == card.get("subject"):
            doc["subject"] = {"id": name, **tool}
            token = "subject"
        else:
            doc.setdefault("tools", {})[name] = tool
            token = name
        doc["modules"]["tool-" + name] = {"type": "software.entry", "uses": {"program": token}, "inputs": {}}


def _bench(path, output, name, plan):
    card = bench_cards.load(path)
    selected, cases = bench_cards.select_cases(card, profile=plan)
    root = bench_cards.card_root(card)
    relative = path.relative_to(root)
    _copy(root, relative, output)
    if card["project"]:
        _copy(root, bench_project.MANIFEST, output)
    for key in ("deps", "data"):
        if (root / key).exists():
            _copy_folder(root, root / key, output)
    doc = _base(name)
    if card.get("environment"):
        doc["environment"] = {"recipe": card["environment"]}
    _software(card, doc)
    for resource in card["fetch"]:
        doc["inputs"]["fetch-" + resource["id"]] = {k: v for k, v in resource.items() if k != "id"}
    doc["execution"] = {"require": "complete"}
    doc["default"] = selected["name"] if selected["name"] != "default" else "daily"
    parents = {p for s in card["steps"] for p in s["after"]}
    for number, case in enumerate(cases, 1):
        if case.get("skip"):
            raise ForgeError(f"Resolve the skipped case {case['name']} before importing its plan.")
        if case.get("dir"):
            _copy_folder(root, Path(case["dir"]), output)
        outputs = {}
        for task in card["steps"]:
            step = task["name"]
            bindings = bench_cards.bindings_for(card, case, task, index=0, count=1, task=None,
                                                 upstream={}, software={})
            count = bench_cards.step_repeat(task, bindings)
            outputs[step] = []
            for index in range(count):
                key = f"c{number}-{step}-{index+1}"
                params = {"card": relative.as_posix(), "tree": "${inputs.source}", "step": step,
                          "case": case["name"], "plan": selected["name"], "index": index, "count": count,
                          "software": {t: "${tool-" + t + ".software}" for t in task["software"]},
                          "upstream": {p: ["${" + token + ".summary}" for token in outputs[p]] for p in task["after"]},
                          "fetch": {r["id"]: "${inputs.fetch-" + r["id"] + "}" for r in card["fetch"]}}
                module = {"type": "bench.step", "inputs": params, "reuse": task["reuse"] and count == 1,
                          "retries": task["retries"]}
                if task["resources"].get("gpus"):
                    raise ForgeError("Choose a GPU-capable executor before importing this benchmark.")
                module["resources"] = {k: v for k, v in task["resources"].items() if k != "gpus"}
                if task["resources"].get("time"):
                    module["timeout_seconds"] = bench_cards.duration_seconds(task["resources"]["time"])
                doc["modules"][key] = module
                outputs[step].append(key)
                if step not in parents:
                    doc["cases"][key] = {
                        "title": f"{case['name']} / {step} / {index + 1}", "target": key,
                        "observe": {"metrics": {"from": "${" + key + ".metrics}", "unit": "1", "compare": "record"}}}
    doc["plans"][doc["default"]] = list(doc["cases"])
    if doc["default"] == "check":
        doc["default"] = "daily"
        doc["plans"]["daily"] = list(doc["cases"])
    return doc


def _dump(data):
    return yaml.safe_dump(data, sort_keys=False).replace("revision: 1.0.0\n", 'revision: "1.0.0"\n', 1)


def _checker_records(path, folder, selected):
    from .. import testing
    from .adapters.checker import definition

    testing.validate(path)
    entries = testing.load_target(path)["entries"]
    records = []
    for i, item in enumerate(entries, 1):
        card = item["card"]
        name = re.sub("[^a-z0-9]+", "-", (item["id"] or card["id"]).lower()).strip("-")
        if not name or not name[0].isalpha():
            name = f"card-{i}"
        source = folder / ".jforge/sources" / (name + ".json")
        source.parent.mkdir(exist_ok=True, parents=True)
        if source.exists():
            raise ForgeError("Two checker IDs produce the same record name.")
        source.write_text(json.dumps({"path": str(item["path"])}))
        snapshot = folder / "data" / (name + ".json")
        snapshot.parent.mkdir(exist_ok=True)
        snapshot.write_text(json.dumps({"name": name, **definition(card, item["env"])}, allow_nan=False))
        doc = _base(name)
        doc["subject"] = {"id": "controller", "kind": "command", "name": "python3"}
        doc["inputs"] = {"definition": {"path": "data/" + snapshot.name, "media_type": "application/json"}}
        # A checker is one complete case with several ways to execute it.
        # A separate case per profile would shrink an acceptance plan.
        profiles = {key: key for key in card["profiles"]} or {"daily": ""}
        if card["schema_version"] == 1:
            profiles["check"] = ""
        default = selected or ("acceptance" if len(entries) > 1 else card["default_profile"] or "daily")
        if default == "check" and "check" in profiles:
            default = "daily" if "daily" not in profiles else "standard"
            if default in profiles:
                raise ForgeError("Choose a named default profile other than check.")
            profiles[default] = profiles["check"]
        doc["default"] = default
        doc["modules"]["suite"] = {"type": "checker.run", "timeout_seconds": 86400,
                                   "uses": {"program": "subject"},
                                   "inputs": {"definition": "${inputs.definition}", "profiles": profiles}}
        doc["cases"]["suite"] = {"title": card["id"], "target": "suite"}
        doc["plans"] = {key: ["suite"] for key in profiles}
        records.append((name, doc))
    return records


def convert(path, target, *, plan=None):
    path, target = Path(path), Path(target)
    if not re.fullmatch("[a-z][a-z0-9]*(?:-[a-z0-9]+)*", target.name) or target.exists() or target.is_symlink():
        raise ForgeError("Choose a new lowercase project directory.")
    if path.is_symlink() or not path.is_file():
        raise ForgeError("Choose a regular suite or bench card.")
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=UniqueLoader)
    except (yaml.YAMLError, UnicodeError) as exc:
        raise ForgeError(f"Cannot read the original card. {exc}") from exc
    with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
        folder = Path(scratch) / target.name
        output = folder / "data/source"
        if isinstance(raw, dict) and raw.get("kind") in {"checker", "test-catalog"}:
            records = _checker_records(path.resolve(), folder, plan)
        elif isinstance(raw, dict) and raw.get("kind") == "bench":
            records = [("imported", _bench(path.resolve(), output, target.name, plan))]
        elif plan:
            raise ForgeError("--plan applies to a benchmark card.")
        else:
            records = [("imported", _suite(path.resolve(), output, target.name))]
        (folder / "bin").mkdir()
        members = []
        for filename, doc in records:
            filename = f"bin/{filename}.yaml"
            (folder / filename).write_text(_dump(doc), encoding="utf-8")
            members.append({"card": filename})
        playlist = {"schema_version": 1, "kind": "playlist", "name": target.name,
                    "revision": "1.0.0", "title": target.name, "records": members}
        (folder / "jarvis.forge.yaml").write_text(_dump(playlist), encoding="utf-8")
        for member in members:
            compile_target(member["card"], cwd=folder)
        if target.exists() or target.is_symlink():
            raise ForgeError("Project directory already exists.")
        folder.rename(target)
    return target
