"""Import explicit suite and bench definitions into independently runnable records."""
from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
from .identity import canonical, file_digest, seal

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
    if dest.exists():
        if file_digest(dest) != file_digest(path):
            raise ForgeError(f"Conflicting files at {relative}.")
        return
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


def _bench(path, output, name, plan, *, cases=()):
    card = bench_cards.load(path)
    wanted = list(cases)
    selected, cases = bench_cards.select_cases(card, profile=plan, cases=wanted)
    if wanted and [c["name"] for c in cases] != wanted:
        raise ForgeError("The benchmark would change case order or membership. Split the selection.")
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
    doc["execution"] = {"require": selected.get("require") or "complete"}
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
    from .playlists import _ManifestDumper
    class CardDumper(_ManifestDumper):
        def represent_scalar(self, tag, value, style=None):
            if "\n" in value and style is None:
                style = "|"
            return super().represent_scalar(tag, value, style)

    return yaml.dump(data, Dumper=CardDumper, sort_keys=False)


def _checker_records(path, folder, selected, *, alias=None, cases=(), env=None):
    from .. import testing
    from .adapters.checker import definition

    testing.validate(path)
    entries = testing.load_target(path)["entries"]
    records = []
    if alias and len(entries) != 1:
        raise ForgeError("A library source must refer to one checker.")
    for i, item in enumerate(entries, 1):
        card = item["card"]
        name = re.sub("[^a-z0-9]+", "-", (item["id"] or card["id"]).lower()).strip("-")
        if not name or not name[0].isalpha():
            name = f"card-{i}"
        name = alias or name
        if len(name) > 64:
            raise ForgeError("Use a shorter checker ID.")
        source = folder / ".jforge/sources" / (name + ".json")
        source.parent.mkdir(exist_ok=True, parents=True)
        if source.exists() or (folder / "data" / (name + ".json")).exists():
            raise ForgeError("Two checker IDs produce the same record name.")
        source.write_text(json.dumps({"path": str(item["path"])}))
        snapshot = folder / "data" / (name + ".json")
        snapshot.parent.mkdir(exist_ok=True)
        snapshot.write_text(canonical({"name": name, **definition(card, env or item["env"])}), encoding="utf-8")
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
        if cases:
            if testing.select(card, groups=cases)["ids"] != list(cases):
                raise ForgeError("Checker dependency order differs from the selection. Split the playlist.")
            profiles, default = {"selected": list(cases)}, "selected"
        if default not in profiles:
            raise ForgeError(f"Unknown checker plan {default!r}.")
        doc["default"] = default
        doc["modules"]["suite"] = {"type": "checker.run", "timeout_seconds": 86400,
                                   "uses": {"program": "subject"},
                                   "inputs": {"definition": "${inputs.definition}", "profiles": profiles}}
        doc["cases"]["suite"] = {"title": card["id"], "target": "suite"}
        doc["plans"] = {key: ["suite"] for key in profiles}
        records.append((name, doc))
    return records



def _slug(value):
    token = re.sub("[^a-z0-9]+", "-", value.lower()).strip("-")
    return token if token and token[0].isalpha() else "record-" + token


def _benchmark(path, folder, name, plan, cases=(), env=None):
    location = "data/" + name
    output = folder / location
    if output.exists():
        raise ForgeError(f"Conflicting input tree for {name}.")
    doc = _bench(path, output, name, plan, cases=cases)
    doc["inputs"]["source"]["path"] = location
    if env:
        if doc.get("environment", {}).get("recipe", env) != env:
            raise ForgeError(f"Conflicting environments for {name}.")
        doc["environment"] = {"recipe": env}
    return name, doc


def _bench_project(path, folder, raw, plan):
    from ..playlist_library import _fields

    _fields(raw, "Bench project", ("project",))
    descriptor = raw["project"]
    if not isinstance(descriptor, dict) or descriptor.get("format") != bench_project.FORMAT:
        raise ForgeError("Only an explicit jforge-bench manifest can be imported. Leave HEP projects in place.")
    _fields(descriptor, "Bench descriptor", ("format", "version", "name", "runtime", "entrypoints"),
            ("defaults", "artifact_roots"))
    _fields(descriptor.get("defaults", {}), "Bench defaults", (), ("main_config",))
    project = bench_project.discover(path.parent)
    if not project or project["root"] != path.parent or not project["entries"]:
        raise ForgeError("No benchmark entry points found.")
    return [_benchmark(item, folder, _slug(item.stem), plan) for item in project["entries"]]


def _library(path, folder, home):
    """Use the legacy resolver for closure and ordering. Never run a discovery command."""
    from .. import playlist_library as lib, playlist_collections as albums
    from .identity import strict_loads
    from itertools import groupby

    saved = path.suffix == ".json"
    root = path.parent.parent if saved else path.parent
    if saved and path.parent.name != "playlists" or not saved and path.name != "library.yaml":
        raise ForgeError("Use library.yaml or playlists/NAME.json under that library.")
    if home is None:
        raise ForgeError("Select the Forge home containing the original library registration.")
    selected = lib.load(root)
    if selected.get("standalone") or (root / "library.yaml").is_symlink():
        raise ForgeError("Select an original library without a shadowing Forge playlist.")
    projects = {p["id"]: p for p in lib.projects(home, selected)}
    sources = {p["id"] + "/" + s["id"]: (p, s) for p in projects.values() for s in p["sources"]}
    groups = []
    common_env = None
    if saved:
        spec = strict_loads(path.read_text(encoding="utf8"))
        albums._validate(spec, path.stem, selected)
        if spec["frozen"]:
            raise ForgeError("Frozen membership requires separate approval. Import an unfrozen copy.")
        info = lib.inventory(home, selected, discover=False)
        if info["errors"]:
            raise ForgeError("Fix the original library before converting it.\n" + "\n".join(info["errors"]),
                             details={"blockers": info["errors"]})
        item = albums.resolve(spec, selected, info, albums.derive(selected, info))
        common_env = spec.get("environment")
        for prefix, rows in groupby(item["members"], lambda k: k.rsplit("/", 1)[0]):
            groups.append((prefix, [r.rsplit("/", 1)[1] for r in rows]))
    else:
        groups = [(prefix, []) for prefix in sources]
    issues, records, seen = [], [], set()
    for prefix, choices in groups:
        project, source = sources[prefix]
        try:
            if prefix in seen:
                raise ForgeError("Interleaved sources would change execution order. Split the playlist.")
            seen.add(prefix)
            if not project["available"]:
                raise ForgeError("Register the local checkout first.")
            base = Path(project["root"])
            original, error = contained(base, source["path"])
            if error or not original or original.is_symlink() or not original.is_file():
                raise ForgeError("Missing or unsafe source card.")
            alias = _slug(prefix)
            env = common_env or source.get("env") or project.get("environment")
            if source["kind"] == "test":
                records.extend(_checker_records(original, folder, source.get("profile"),
                                                alias=alias, cases=choices, env=env))
            elif source["kind"] == "bench" and source.get("executor", "local") == "local":
                records.append(_benchmark(original, folder, alias, source.get("profile"), choices, env))
            else:
                raise ForgeError("Keep this source in the original library. An independent local conversion is unavailable.")
            records[-1][1]["description"] = prefix
        except (ForgeError, ValueError, OSError) as exc:
            issues.append(f"{prefix}: {exc}")
    if issues:
        raise ForgeError("Cannot convert this selection.\n" + "\n".join(issues), details={"blockers": issues})
    return records


def _records(path, folder, plan, home):
    raw = yaml.load(path.read_text(encoding="utf8"), Loader=UniqueLoader)
    if not isinstance(raw, dict):
        raise ForgeError("Expected a card or project mapping.")
    kind = raw.get("kind")
    if path.name == bench_project.MANIFEST:
        return "bench-project", _bench_project(path, folder, raw, plan)
    if kind in {"checker", "test-catalog"}:
        return kind, _checker_records(path, folder, plan)
    if kind == "bench":
        return kind, [("imported", _bench(path, folder / "data/source", folder.name, plan))]
    if plan:
        raise ForgeError("--plan applies to a benchmark or checker card.")
    if kind == "playlist-library" or (path.suffix == ".json" and path.parent.name == "playlists"):
        return "playlist" if path.suffix == ".json" else kind, _library(path, folder, home)
    return "suite", [("imported", _suite(path, folder / "data/source", folder.name))]


def _mapping(folder, filename, doc):
    """Keep the original selector even when a native test has no static parameter matrix."""
    from .. import testing
    module = doc["modules"].get("suite", {})
    scopes, native = {}, []
    if module.get("type") == "checker.run":
        location = folder / ".jforge/sources" / (doc["name"] + ".json")
        original = Path(json.loads(location.read_text())["path"])
        card = testing.load_card(original)
        snapshot = json.loads((folder / doc["inputs"]["definition"]["path"]).read_text())
        native = [{"id": d["id"], **d["binding"]} for d in snapshot["definitions"] if d.get("binding")]
        for key, profile in module["inputs"]["profiles"].items():
            opts = {"groups": profile} if isinstance(profile, list) else {"profile": profile or None}
            scopes[key] = testing.select(card, **opts)["ids"]
        old_id = card["id"]
    elif doc["inputs"].get("source"):
        first = next(m for m in doc["modules"].values() if m["type"] in {"bench.step", "suite.step"})
        source = folder / doc["inputs"]["source"]["path"]
        data = first["inputs"]
        if first["type"] == "suite.step":
            old_id = suite.load_suite(source / data["suite"])["config"]["id"]
        else:
            old_id = bench_cards.load(source / data["card"])["name"]
    else:
        raise ForgeError("Missing original source definition.")
    rows = []
    for plan in doc["plans"]:
        draft = compile_target(filename, cwd=folder, plan=plan)
        for case in draft["cases"]:
            module = doc["modules"][doc["cases"][case["id"]]["target"]]
            inputs = module["inputs"]
            for old in scopes.get(plan, [inputs.get("case", case["id"])]):
                row = {"old_id": old, "case": case["id"], "plan": plan,
                       "variants": [v["key"] for v in case["variants"]]}
                if module["type"] == "bench.step":
                    row.update(step=inputs["step"], repeat=inputs["index"] + 1)
                rows.append(row)
    return {"source": old_id, "record": doc["name"], "card": filename, "revision": doc["revision"],
            "cases": rows, "native": native, "requires_original": bool(scopes)}


def _stage(path, folder, plan, home):
    original = file_digest(path)
    kind, records = _records(path, folder, plan, home)
    if not records:
        raise ForgeError("The selection contains no convertible records.")
    (folder / "bin").mkdir()
    members, mapping = [], []
    for name, doc in records:
        filename = f"bin/{name}.yaml"
        card = folder / filename
        if card.exists():
            raise ForgeError(f"Two records would write {filename}. Rename a source first.")
        card.write_text(_dump(doc), encoding="utf8")
        members.append({"card": filename})
        record = _mapping(folder, filename, doc)
        if kind in {"playlist", "playlist-library"}:
            record["prefix"] = doc["description"]
            if kind == "playlist":
                record["playlist"] = path.stem
        mapping.append(record)
    playlist = {"schema_version": 1, "kind": "playlist", "name": folder.name,
                "revision": "1.0.0", "title": folder.name, "records": members}
    (folder / "jarvis.forge.yaml").write_text(_dump(playlist), encoding="utf8")
    compiled = compile_target("jarvis.forge.yaml", cwd=folder)
    if not compiled.get("ok") or file_digest(path) != original:
        raise ForgeError("Incomplete conversion or source changed during import.")
    files = {p.relative_to(folder).as_posix(): file_digest(p) for p in sorted(folder.rglob("*"))
             if p.is_file() and ".jforge" not in p.relative_to(folder).parts}
    receipt = seal({"schema": "jforge.migration/1", "source": {"kind": kind, "sha256": original},
                    "project": folder.name, "records": mapping, "files": files, "accepted": False})
    (folder / "data/migration.json").write_text(canonical(receipt) + "\n", encoding="utf8")
    return receipt


def migrate(path, target, *, plan=None, home=None, preview=False, expected=None):
    """Build and compile in private staging. Never update an existing destination."""
    import tempfile
    path, target = Path(path).absolute(), Path(target).absolute()
    if not re.fullmatch("[a-z][a-z0-9]*(?:-[a-z0-9]+)*", target.name) or target.exists() or target.is_symlink():
        raise ForgeError("Choose a new lowercase project directory.")
    if path.is_symlink() or not path.is_file():
        raise ForgeError("Choose an existing regular input card or manifest.")
    path = path.resolve()
    root = path.parent
    if path.parent.name in {"tests", "bin", "playlists"}:
        root = root.parent
    repository = next((parent for parent in path.parents if (parent / ".git").exists()), None)
    if repository and target.resolve().is_relative_to(repository):
        raise ForgeError("Choose an external destination outside the source checkout.")
    if ((path.name in {bench_project.MANIFEST, "library.yaml"}
         or path.parent.name in {"tests", "bin", "playlists"}) and target.resolve().is_relative_to(root)):
        raise ForgeError("Choose an external destination outside the source project.")
    with tempfile.TemporaryDirectory(dir=None if preview else target.parent) as scratch:
        folder = Path(scratch) / target.name
        folder.mkdir()
        try:
            receipt = _stage(path, folder, plan, home)
        except (ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
            raise ForgeError(f"Cannot import {path.name}. {exc}") from exc
        if expected is not None and expected != receipt["digest"]:
            raise ForgeError("The conversion changed. Preview again before creating the project.")
        if not preview:
            if target.exists() or target.is_symlink():
                raise ForgeError("Project directory already exists.")
            folder.rename(target)
    return receipt


def convert(path, target, *, plan=None):
    migrate(path, target, plan=plan)
    return Path(target)
