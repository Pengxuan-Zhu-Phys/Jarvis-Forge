"""jforge test: schema 2 checker cards, test catalogs, profile selection and sharding.

Design: Jarvis-Books Docs/Jarvis-Forge/TEST_CATALOG_DESIGN.md. Loading, validation
and planning never import the project, run pytest or touch the Forge home.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re

import yaml

from . import checker, env_runtime
from .storage import ForgeError, identifier
from .recipe_values import UniqueLoader


CARD_FIELDS = frozenset({"schema_version", "kind", "id", "project", "environment", "checks", "groups",
                         "profiles", "default_profile", "coverage", "subject", "card_inputs",
                         "features", "feature_sets", "feature_gate"})
GROUP_FIELDS = frozenset({"id", "isolate", "import_mode", "match", "omit", "markers", "pythonpath",
                          "distributions", "env", "inputs", "needs", "cache", "timeout_seconds",
                          "pytest_args", "workers", "skip_allow", "allow_empty", "exclusive", "artifacts"})
CATALOG_FIELDS = frozenset({"schema_version", "kind", "id", "root", "cards"})
PYTEST_EXECUTOR = 3  # Bump when argv assembly or evidence parsing changes what a pass means.
GATE_PROFILES = ("acceptance", "release")
OUTPUT_KINDS = frozenset({"figure", "json", "table", "html", "pdf", "text"})
FEATURE_GATES = frozenset({"acceptance", "release"})
GROUP_ID_LIMIT = 96
BATCH_LIMIT = 9999
RESERVED_VARIABLES = frozenset({"JFORGE_RUN_DIR", "JFORGE_STEP_DIR", "PYTHONPATH"})
_DISTRIBUTION = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?")
_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_TRACEBACKS = ("short", "long", "line", "no", "native")


# Reading and field helpers

def _read(path):
    path = Path(path).expanduser().resolve()
    try:
        text = path.read_text(encoding="utf-8")
        config = yaml.load(text, Loader=UniqueLoader)
    except (OSError, yaml.YAMLError) as exc:
        raise ForgeError(f"Cannot read test configuration {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ForgeError(f"Test configuration must be a YAML mapping: {path}")
    return path, text, config


def _strings(value, what, *, nonempty=False):
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value) or (nonempty and not value):
        raise ForgeError(f"{what} must be a {'nonempty ' if nonempty else ''}list of nonempty strings.")
    return list(value)


def _relative(patterns, what):
    for pattern in patterns:
        if Path(pattern).is_absolute() or ".." in Path(pattern).parts:
            raise ForgeError(f"{what} must be relative to the project without '..': {pattern}")
    return patterns


def _identifiers(values, what):
    return [identifier(value) for value in _strings(values, what)]


def _positive_number(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ForgeError(f"{what} must be finite and positive.")
    return value


def _pytest_args(values, group_id):
    """Keep a short whitelist; the executor owns every other pytest option."""
    values = _strings(values, f"Group {group_id} pytest_args")
    allowed = "-q, -vv, --tb=short|long|line|no|native, -p no:cacheprovider, --maxfail=N"
    result, seen, index = [], set(), 0
    while index < len(values):
        arg = values[index]
        flag, _, value = arg.partition("=") if arg.startswith("--") else (arg, "", "")
        if flag in {"--tb", "--maxfail", "-p"} and not value:
            index += 1
            if index >= len(values):
                raise ForgeError(f"Group {group_id} pytest_args: {flag} needs a value.")
            value = values[index]
        key = "verbosity" if flag in {"-q", "-vv"} else flag
        if flag in {"-q", "-vv"} and not value:
            result.append(flag)
        elif flag == "--tb" and value in _TRACEBACKS:
            result.append(f"--tb={value}")
        elif flag == "--maxfail" and value.isdigit() and int(value) > 0:
            result.append(f"--maxfail={int(value)}")
        elif flag == "-p" and value == "no:cacheprovider":
            result.extend(["-p", "no:cacheprovider"])
        else:
            raise ForgeError(f"Group {group_id} pytest_args does not allow {arg!r}.", hint=f"Allowed: {allowed}.")
        if key in seen:
            raise ForgeError(f"Group {group_id} pytest_args repeats {flag}.")
        seen.add(key)
        index += 1
    return result


def _package(spec):
    if not isinstance(spec, dict) or set(spec) - {"distribution", "modules", "commands"}:
        raise ForgeError("Package checks accept distribution, modules and commands.")
    distribution = spec.get("distribution")
    if not isinstance(distribution, str) or not _DISTRIBUTION.fullmatch(distribution):
        raise ForgeError(f"Package check needs a valid distribution name: {distribution!r}")
    for module in _strings(spec.get("modules", []), "Package check modules"):
        if not _MODULE.fullmatch(module):
            raise ForgeError(f"Invalid Python module name: {module}")
    commands = spec.get("commands", [])
    if not isinstance(commands, list):
        raise ForgeError("Package check commands must be a list of argv lists.")
    for command in commands:
        _strings(command, "Each package check command", nonempty=True)


def _standard(spec):
    if isinstance(spec, dict) and "package" in spec:
        if set(spec) != {"package"}:
            raise ForgeError("A package check cannot be combined with python or tools checks.")
        _package(spec["package"])
    else:
        from .standard_checks import validate
        validate(spec)


def check_kind(check):
    if "uses" in check:
        return "bench"
    if "argv" in check:
        return "argv"
    if "build" in check:
        return "build"
    return "package" if "package" in check["check"] else "standard"


def _group(raw):
    if not isinstance(raw, dict):
        raise ForgeError("Each test group must be a mapping.")
    unknown = set(raw) - GROUP_FIELDS
    if unknown:
        raise ForgeError("Unknown test group fields: " + ", ".join(sorted(unknown)))
    group_id = identifier(raw.get("id", ""))
    if len(group_id) > GROUP_ID_LIMIT:
        raise ForgeError(f"Group ID is longer than {GROUP_ID_LIMIT} characters: {group_id}")
    label = f"Group {group_id}"
    isolate = raw.get("isolate", "source")
    if isolate not in {"source", "workspace", "installed"}:
        raise ForgeError(f"{label} isolate must be source, workspace or installed.")
    import_mode = raw.get("import_mode", "importlib" if isolate == "installed" else "prepend")
    if import_mode not in {"prepend", "importlib"}:
        raise ForgeError(f"{label} import_mode must be prepend or importlib.")
    markers = raw.get("markers", "")
    if not isinstance(markers, str):
        raise ForgeError(f"{label} markers must be a string.")
    distributions = _strings(raw.get("distributions", []), f"{label} distributions")
    for name in distributions:
        if not _DISTRIBUTION.fullmatch(name):
            raise ForgeError(f"{label} has an invalid distribution name: {name}")
    env = raw.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
        raise ForgeError(f"{label} env must map variable names to strings; quote numbers such as \"1\".")
    for name in env:
        if not _VARIABLE.fullmatch(name):
            raise ForgeError(f"{label} env has an invalid variable name: {name}")
        if name in RESERVED_VARIABLES:
            raise ForgeError(f"{label} env cannot set {name}; Forge sets it." if name != "PYTHONPATH"
                             else f"{label} env cannot set PYTHONPATH; use the pythonpath field.")
    cache = raw.get("cache", True)
    if not isinstance(cache, bool):
        raise ForgeError(f"{label} cache must be true or false.")
    inputs = _relative(_strings(raw.get("inputs", []), f"{label} inputs"), f"{label} inputs")
    if cache and not inputs:
        raise ForgeError(f"{label} is cached and must declare inputs; use cache: false for always-run groups.")
    workers = raw.get("workers")
    if workers is not None and workers != "auto" and (isinstance(workers, bool) or not isinstance(workers, int) or workers < 1):
        raise ForgeError(f"{label} workers must be auto or a positive integer.")
    allow_empty = raw.get("allow_empty", False)
    if not isinstance(allow_empty, bool):
        raise ForgeError(f"{label} allow_empty must be true or false.")
    skip_allow = raw.get("skip_allow")
    if skip_allow is not None:
        for pattern in _strings(skip_allow, f"{label} skip_allow"):
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ForgeError(f"{label} skip_allow has an invalid pattern {pattern!r}: {exc}") from exc
        skip_allow = list(skip_allow)
    group = {
        "id": group_id, "kind": "pytest", "isolate": isolate, "import_mode": import_mode,
        "match": _relative(_strings(raw.get("match"), f"{label} match", nonempty=True), f"{label} match"),
        "omit": _relative(_strings(raw.get("omit", []), f"{label} omit"), f"{label} omit"),
        "markers": markers.strip(),
        "pythonpath": _relative(_strings(raw.get("pythonpath", []), f"{label} pythonpath"), f"{label} pythonpath"),
        "distributions": distributions, "env": dict(env), "inputs": inputs,
        "needs": _identifiers(raw.get("needs", []), f"{label} needs"), "cache": cache,
        "timeout_seconds": _positive_number(raw.get("timeout_seconds", 3600), f"{label} timeout_seconds"),
        "pytest_args": _pytest_args(raw.get("pytest_args", []), group_id), "workers": workers,
        "allow_empty": allow_empty, "skip_allow": skip_allow,
        "exclusive": _identifiers(raw.get("exclusive", []), f"{label} exclusive"),
        "artifacts": _relative(_strings(raw.get("artifacts", []), f"{label} artifacts"), f"{label} artifacts"),
    }
    if isolate == "installed":
        if not distributions:
            raise ForgeError(f"{label} uses isolate: installed and must list distributions.")
        if group["pythonpath"]:
            raise ForgeError(f"{label} uses isolate: installed and cannot set pythonpath.")
    return group


def _order(items):
    """Return IDs in prerequisite order; within a round keep card order."""
    known = {item_id for item_id, _ in items}
    for item_id, needs in items:
        missing = sorted(set(needs) - known)
        if missing:
            raise ForgeError(f"{item_id} needs unknown IDs: " + ", ".join(missing))
    pending, ordered, done = list(items), [], set()
    while pending:
        ready = [item for item in pending if set(item[1]) <= done]
        if not ready:
            raise ForgeError("Dependency cycle among: " + ", ".join(item_id for item_id, _ in pending))
        for item in ready:
            pending.remove(item)
            done.add(item[0])
            ordered.append(item[0])
    return ordered


def _feature_outputs(feature_id, raw):
    if not isinstance(raw, list):
        raise ForgeError(f"Feature {feature_id} outputs must be a list.")
    outputs, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict) or set(entry) - {"id", "kind", "required"}:
            raise ForgeError(f"Feature {feature_id} outputs accept id, kind and required.")
        output_id = identifier(entry.get("id", ""))
        if output_id in seen:
            raise ForgeError(f"Feature {feature_id} repeats output {output_id}.")
        seen.add(output_id)
        kind = entry.get("kind")
        if kind not in OUTPUT_KINDS:
            raise ForgeError(f"Feature {feature_id} output {output_id} kind must be "
                             "figure, json, table, html, pdf or text.",
                             hint="There is no log kind. css and js files do not satisfy an output.")
        required = entry.get("required", False)
        if not isinstance(required, bool):
            raise ForgeError(f"Feature {feature_id} output {output_id} required must be true or false.")
        outputs.append({"id": output_id, "kind": kind, "required": required})
    return outputs


def _feature_gates(feature_id, raw):
    if "gates" not in raw:
        return ["acceptance"]
    gates = raw["gates"]
    if not isinstance(gates, list) or any(gate not in FEATURE_GATES for gate in gates):
        raise ForgeError(f"Feature {feature_id} gates must be a list of acceptance and/or release.")
    if len(gates) != len(set(gates)):
        raise ForgeError(f"Feature {feature_id} repeats a gate.")
    return list(gates)


def _features(config, groups, checks):
    """Parse the optional feature catalog. Cards that omit it keep today's shape."""
    raw_features = config.get("features", [])
    if not isinstance(raw_features, list):
        raise ForgeError("features must be a list.")
    features, seen, group_owner, check_owner = [], set(), {}, {}
    for raw in raw_features:
        if not isinstance(raw, dict) or set(raw) - {"id", "title", "groups", "checks", "inputs", "outputs", "gates"}:
            raise ForgeError("Each feature accepts id, title, groups, checks, inputs, outputs and gates.")
        feature_id = identifier(raw.get("id", ""))
        if len(feature_id) > GROUP_ID_LIMIT:
            raise ForgeError(f"Feature ID is longer than {GROUP_ID_LIMIT} characters: {feature_id}")
        if feature_id in seen:
            raise ForgeError(f"Feature IDs must be unique: {feature_id}")
        seen.add(feature_id)
        title = raw.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ForgeError(f"Feature {feature_id} needs a nonempty title.")
        group_ids = _identifiers(raw.get("groups", []), f"Feature {feature_id} groups")
        check_ids = _identifiers(raw.get("checks", []), f"Feature {feature_id} checks")
        if len(group_ids) != len(set(group_ids)) or len(check_ids) != len(set(check_ids)):
            raise ForgeError(f"Feature {feature_id} repeats a group or check.")
        if not group_ids and not check_ids:
            raise ForgeError(f"Feature {feature_id} needs at least one group or check.")
        for group_id in group_ids:
            if group_id not in groups:
                raise ForgeError(f"Feature {feature_id} groups must be pytest groups: {group_id}")
            if group_id in group_owner:
                raise ForgeError(f"Group {group_id} belongs to more than one feature.")
            group_owner[group_id] = feature_id
        for check_id in check_ids:
            if check_id not in checks:
                raise ForgeError(f"Feature {feature_id} checks must be checks: {check_id}")
            if check_id in check_owner:
                raise ForgeError(f"Check {check_id} is named by more than one feature.")
            check_owner[check_id] = feature_id
        if "inputs" in raw:
            inputs = _relative(_strings(raw["inputs"], f"Feature {feature_id} inputs"), f"Feature {feature_id} inputs")
        else:
            inputs = None
        features.append({"id": feature_id, "title": title.strip(), "groups": group_ids, "checks": check_ids,
                         "inputs": inputs, "outputs": _feature_outputs(feature_id, raw.get("outputs", [])),
                         "gates": _feature_gates(feature_id, raw)})
    feature_gate = config.get("feature_gate", False)
    if not isinstance(feature_gate, bool):
        raise ForgeError("feature_gate must be true or false.")
    if feature_gate and not features:
        raise ForgeError("feature_gate requires a nonempty features list.")
    raw_sets = config.get("feature_sets", {})
    if not isinstance(raw_sets, dict):
        raise ForgeError("feature_sets must be a mapping.")
    feature_sets = {}
    for set_id, spec in raw_sets.items():
        set_id = identifier(set_id)
        if not isinstance(spec, dict) or set(spec) - {"title", "features"} or "features" not in spec:
            raise ForgeError(f"Feature set {set_id} accepts title and features.")
        title = spec.get("title")
        if not isinstance(title, str) or not title.strip():
            raise ForgeError(f"Feature set {set_id} needs a nonempty title.")
        members = _identifiers(spec["features"], f"Feature set {set_id}", )
        if not members:
            raise ForgeError(f"Feature set {set_id} needs at least one feature.")
        if len(members) != len(set(members)):
            raise ForgeError(f"Feature set {set_id} repeats a feature.")
        unknown = [item for item in members if item not in seen]
        if unknown:
            raise ForgeError(f"Feature set {set_id} names unknown features: " + ", ".join(unknown))
        feature_sets[set_id] = {"id": set_id, "title": title.strip(), "features": members}
    return features, feature_sets, feature_gate


def _closure(card, seeds):
    wanted, pending = set(), list(seeds)
    while pending:
        item_id = pending.pop()
        if item_id in wanted:
            continue
        wanted.add(item_id)
        pending.extend(_needs(card, item_id))
    return [item_id for item_id in card["order"] if item_id in wanted]


def _bind_feature_inputs(card):
    for feature in card["features"]:
        feature["closure"] = _closure(card, [*feature["groups"], *feature["checks"]])
        if feature["inputs"] is None:
            continue
        declared = expand(card, feature["inputs"])
        allowed = set()
        for group_id in feature["groups"]:
            allowed |= expand(card, card["groups"][group_id]["inputs"])
        for check_id in feature["checks"]:
            allowed |= expand(card, card["checks"][check_id].get("inputs", []))
        extra = sorted(declared - allowed)
        if extra:
            shown = ", ".join(extra[:5])
            raise ForgeError(f"Feature {feature['id']} inputs are outside its groups and checks: {shown}",
                             hint="A feature glob must resolve to a subset of those proofs' input globs.")


def feature_seed_ids(card, profile):
    """Group and direct check ids for one gate. release is cumulative, not profile-symmetric."""
    wanted = []
    for feature in card.get("features") or []:
        gates = feature["gates"]
        if profile == "acceptance":
            take = "acceptance" in gates
        elif profile == "release":
            take = "acceptance" in gates or "release" in gates
        else:
            take = False
        if not take:
            continue
        for item_id in [*feature["groups"], *feature["checks"]]:
            if item_id not in wanted:
                wanted.append(item_id)
    order = card.get("order") or wanted
    return [item_id for item_id in order if item_id in set(wanted)]


def required_feature_ids(card, profile):
    ids = []
    for feature in card.get("features") or []:
        gates = feature["gates"]
        if profile == "acceptance" and "acceptance" in gates:
            ids.append(feature["id"])
        elif profile == "release" and ("acceptance" in gates or "release" in gates):
            ids.append(feature["id"])
    return ids


def check_feature_gate(card):
    """When the switch is on, gate profile seeds are the feature closure, not a separate list."""
    if not card.get("feature_gate"):
        return
    if not card.get("features"):
        raise ForgeError("feature_gate requires a nonempty features list.")
    for name in GATE_PROFILES:
        if name not in (card.get("profiles") or {}):
            continue
        expected = feature_seed_ids(card, name)
        actual = list(card["profiles"][name])
        if set(actual) != set(expected):
            raise ForgeError(f"Profile {name} must list the {name} feature groups and checks: "
                             + (", ".join(expected) or "none") + ".",
                             hint="release includes every feature gated acceptance or release. "
                                  "An overlapping unit group cannot stay in that profile.")


def _step_features(card, feature_ids, item_id):
    by_id = {feature["id"]: feature for feature in card.get("features") or []}
    selected = [by_id[feature_id] for feature_id in feature_ids if feature_id in by_id]
    owners = [feature["id"] for feature in selected
              if item_id in feature["groups"] or item_id in feature["checks"]]
    if owners:
        return {"features": owners, "shared": False}
    shared = [feature["id"] for feature in selected
              if item_id in feature.get("closure", []) and item_id not in feature["groups"]
              and item_id not in feature["checks"]]
    if shared:
        return {"features": shared, "shared": True}
    return {"features": [], "shared": False}


# Cards and catalogs

def load_card(path):
    path, text, config = _read(path)
    if config.get("kind") != "checker" or config.get("schema_version") not in (1, 2):
        raise ForgeError(f"Test cards require kind: checker and schema_version 1 or 2: {path}")
    if config["schema_version"] == 1:
        loaded = checker.load(path)
        checks = {check["id"]: check for check in loaded["ordered"]}
        return {"schema_version": 1, "id": loaded["config"]["id"], "path": str(path), "text": text,
                "project": loaded["project"], "environment": loaded["config"].get("environment", {}),
                "groups": {}, "checks": checks, "order": list(checks),
                "profiles": {}, "default_profile": None, "coverage": None, "_files": {}}
    unknown = set(config) - CARD_FIELDS
    if unknown:
        raise ForgeError("Unknown test card fields: " + ", ".join(sorted(unknown)))
    card_id = identifier(config.get("id", ""))
    project = (path.parent / config.get("project", ".")).resolve()
    if not project.is_dir():
        raise ForgeError(f"Test card project directory missing: {project}")
    environment = checker.validate_environment(config.get("environment", {}))
    subject = config.get("subject")
    if subject is not None:
        if (not isinstance(subject, dict) or set(subject) != {"archive", "sha256"}
                or not isinstance(subject["archive"], str) or not subject["archive"].strip()
                or not isinstance(subject["sha256"], str) or not re.fullmatch("[a-f0-9]{64}", subject["sha256"])):
            raise ForgeError("subject requires an archive path and a lowercase SHA-256.")
        subject = {**subject, "archive": str((path.parent / subject["archive"]).resolve())}
        # Archive evidence covers every file in the extracted tree. Keep
        # imports in probes, checks and test workers from adding bytecode.
        variables = environment.get("variables", {})
        if not isinstance(variables, dict):
            raise ForgeError("Checker environment variables must be a mapping.")
        environment = {**environment, "variables": {"PYTHONDONTWRITEBYTECODE": "1", **variables}}
    card_inputs = _relative(_strings(config.get("card_inputs", []), "card_inputs"), "card_inputs")
    raw_checks, raw_groups = config.get("checks", []), config.get("groups", [])
    if not isinstance(raw_checks, list) or not isinstance(raw_groups, list):
        raise ForgeError("checks and groups must be lists.")
    if not raw_checks and not raw_groups:
        raise ForgeError("A schema 2 card needs at least one group or check.")
    checker.validate_checks(raw_checks, extra_fields={"exclusive"}, standard=_standard)
    for check in raw_checks:
        _identifiers(check.get("exclusive", []), f"Check {check['id']} exclusive")
    groups = [_group(raw) for raw in raw_groups]
    ids = [check["id"] for check in raw_checks] + [group["id"] for group in groups]
    duplicates = sorted({item_id for item_id in ids if ids.count(item_id) > 1})
    if duplicates:
        raise ForgeError("Group and check IDs must be unique: " + ", ".join(duplicates))
    sections = {"checks": [(c["id"], c.get("needs", [])) for c in raw_checks],
                "groups": [(g["id"], g["needs"]) for g in groups]}
    order = _order([item for key in config if key in sections for item in sections[key]])

    profiles, default = config.get("profiles"), config.get("default_profile")
    if profiles is None:
        if default is not None:
            raise ForgeError("default_profile requires profiles.")
        profiles = {}
    else:
        if not isinstance(profiles, dict) or not profiles:
            raise ForgeError("profiles must map profile names to lists of group or check IDs.")
        for name, members in profiles.items():
            identifier(name)
            members = _strings(members, f"Profile {name}", nonempty=True)
            unknown_ids = sorted(set(members) - set(ids))
            if unknown_ids:
                raise ForgeError(f"Profile {name} names unknown IDs: " + ", ".join(unknown_ids))
            if len(members) != len(set(members)):
                raise ForgeError(f"Profile {name} repeats an ID.")
        if default is None:
            raise ForgeError("Cards with profiles must set default_profile.")
        if default not in profiles:
            raise ForgeError(f"default_profile {default!r} is not a profile of this card.")
        profiles = {name: list(members) for name, members in profiles.items()}

    coverage = config.get("coverage")
    if coverage is not None:
        if not isinstance(coverage, dict) or set(coverage) - {"paths", "exclude"}:
            raise ForgeError("coverage accepts paths and exclude.")
        paths = _relative(_strings(coverage.get("paths"), "coverage.paths", nonempty=True), "coverage.paths")
        exclude = coverage.get("exclude", [])
        if not isinstance(exclude, list):
            raise ForgeError("coverage.exclude must be a list of path and reason entries.")
        entries = []
        for entry in exclude:
            if not isinstance(entry, dict) or set(entry) != {"path", "reason"}:
                raise ForgeError("Each coverage.exclude entry needs exactly path and reason.")
            if not isinstance(entry["path"], str) or not entry["path"]:
                raise ForgeError("coverage.exclude path must be a nonempty string.")
            _relative([entry["path"]], "coverage.exclude path")
            if not isinstance(entry["reason"], str) or not entry["reason"].strip():
                raise ForgeError(f"coverage.exclude {entry['path']} needs a reason.")
            entries.append({"path": Path(entry["path"]).as_posix(), "reason": entry["reason"].strip()})
        if len({e["path"] for e in entries}) != len(entries):
            raise ForgeError("coverage.exclude repeats a path.")
        coverage = {"paths": paths, "exclude": entries}

    loaded = {"schema_version": 2, "id": card_id, "path": str(path), "text": text, "project": str(project),
              "environment": environment, "groups": {group["id"]: group for group in groups},
              "checks": {c["id"]: c for c in raw_checks},
              "order": order, "profiles": profiles, "default_profile": default, "coverage": coverage,
              "subject": subject, "card_inputs": card_inputs, "_files": {}}
    features, feature_sets, feature_gate = _features(config, loaded["groups"], loaded["checks"])
    loaded.update(features=features, feature_sets=feature_sets, feature_gate=feature_gate)
    _bind_feature_inputs(loaded)
    return loaded


def load_catalog(path, root=None):
    path, _, config = _read(path)
    if config.get("kind") != "test-catalog" or config.get("schema_version") != 2:
        raise ForgeError(f"Test catalogs require kind: test-catalog and schema_version: 2: {path}")
    unknown = set(config) - CATALOG_FIELDS
    if unknown:
        raise ForgeError("Unknown test catalog fields: " + ", ".join(sorted(unknown)))
    catalog_id = identifier(config.get("id", ""))
    if root is not None:
        base = Path(root).expanduser().resolve()
    else:
        value = config.get("root", ".")
        if not isinstance(value, str) or not value:
            raise ForgeError("Catalog root must be a nonempty path string.")
        base = (path.parent / Path(value).expanduser()).resolve()
    if not base.is_dir():
        raise ForgeError(f"Catalog root directory missing: {base}", hint="Pass --root <dir> to point at the repositories.")
    cards = config.get("cards")
    if not isinstance(cards, list) or not cards:
        raise ForgeError("A test catalog needs a nonempty cards list.")
    entries = []
    for raw in cards:
        if not isinstance(raw, dict) or set(raw) - {"id", "path", "env"} or not {"id", "path"} <= set(raw):
            raise ForgeError("Each catalog card needs id and path, and may set env.")
        entry_id = identifier(raw["id"])
        if not isinstance(raw["path"], str) or not raw["path"] or Path(raw["path"]).is_absolute():
            raise ForgeError(f"Catalog card {entry_id} path must be relative to the catalog root.")
        card_path = (base / raw["path"]).resolve()
        if not card_path.is_relative_to(base):
            raise ForgeError(f"Catalog card {entry_id} path leaves the catalog root: {raw['path']}")
        if not card_path.is_file():
            raise ForgeError(f"Catalog card {entry_id} file missing: {card_path}",
                             hint="Pass --root <dir> if the repositories live elsewhere.")
        env = raw.get("env")
        if env is not None:
            env_runtime.validate_reference(env)
        try:
            card = load_card(card_path)
        except ForgeError as exc:
            raise ForgeError(f"Catalog card {entry_id}: {exc}", hint=exc.hint) from exc
        entries.append({"id": entry_id, "path": str(card_path), "env": env, "card": card})
    ids = [entry["id"] for entry in entries]
    if len(ids) != len(set(ids)):
        raise ForgeError("Catalog card IDs must be unique.")
    return {"kind": "catalog", "id": catalog_id, "path": str(path), "root": str(base), "entries": entries}


def load_target(path, *, root=None, project=None):
    _, _, config = _read(path)
    if config.get("kind") == "test-catalog":
        catalog = load_catalog(path, root)
        if project is not None:
            entries = [entry for entry in catalog["entries"] if entry["id"] == project]
            if not entries:
                raise ForgeError(f"Catalog has no card {project!r}.",
                                 hint="Catalog cards: " + ", ".join(e["id"] for e in catalog["entries"]))
            catalog["entries"] = entries
        return catalog
    if root is not None or project is not None:
        raise ForgeError("--root and --project apply to test catalogs only.")
    card = load_card(path)
    return {"kind": "card", "id": None, "path": card["path"], "root": None,
            "entries": [{"id": None, "path": card["path"], "env": None, "card": card}]}


def project_card(path=None):
    """Find the nearest standard card without crossing a project boundary."""
    start = Path(path or Path.cwd()).expanduser().resolve()
    if path is not None and not start.is_dir():
        return start
    for directory in (start, *start.parents):
        candidates = [directory / "tests" / name for name in ("jforge-tests.yaml", "checker.yaml")]
        found = [card for card in candidates if card.is_file() and Path(load_card(card)["project"]) == directory]
        if len(found) == 1:
            return found[0]
        if found:
            raise ForgeError(f"Multiple test cards in {directory}. Pass a card path.")
        if any((directory / name).exists() for name in (".git", "jarvis.project.yaml", "pyproject.toml")):
            break
    raise ForgeError(f"No project test card found at {start}.",
                     hint="Pass a test card path or add tests/jforge-tests.yaml.")


# Selection, files and shards

def _needs(card, item_id):
    item = card["groups"].get(item_id) or card["checks"][item_id]
    return item.get("needs", [])


def select(card, profile=None, groups=(), features=(), feature_set=None):
    groups, features = list(groups), list(features)
    if feature_set and features:
        raise ForgeError("--feature-set and --feature are mutually exclusive.")
    if bool(profile) + bool(groups) + bool(features or feature_set) > 1:
        raise ForgeError("--profile, --group and --feature are mutually exclusive.")
    selected_set = None
    catalog = {feature["id"]: feature for feature in card.get("features") or []}
    if feature_set:
        chosen = (card.get("feature_sets") or {}).get(feature_set)
        if chosen is None:
            names = ", ".join(card.get("feature_sets") or {}) or "none"
            raise ForgeError(f"Card {card['id']} has no feature set {feature_set!r}.", hint=f"Feature sets: {names}.")
        features = list(chosen["features"])
        selected_set = feature_set
    if features or feature_set:
        if not catalog:
            raise ForgeError(f"Card {card['id']} has no features.")
        unknown = [item for item in features if item not in catalog]
        if unknown:
            raise ForgeError(f"Card {card['id']} has no feature " + ", ".join(unknown) + ".")
        ordered = []
        for item in features:
            if item not in ordered:
                ordered.append(item)
        features = ordered
        direct = []
        for feature_id in features:
            feature = catalog[feature_id]
            for item_id in [*feature["groups"], *feature["checks"]]:
                if item_id not in direct:
                    direct.append(item_id)
        seeds = [item_id for item_id in card["order"] if item_id in set(direct)]
        profile = None
    elif groups:
        unknown = [item_id for item_id in groups if item_id not in card["order"]]
        if unknown:
            raise ForgeError(f"Card {card['id']} has no group or check " + ", ".join(unknown) + ".")
        seeds = groups
    elif profile:
        if profile not in card["profiles"]:
            names = ", ".join(card["profiles"]) or "none"
            raise ForgeError(f"Card {card['id']} has no profile {profile!r}.", hint=f"Profiles: {names}.")
        seeds = card["profiles"][profile]
    elif card["profiles"]:
        profile = card["default_profile"]
        seeds = card["profiles"][profile]
    else:
        seeds = card["order"]
    wanted, pending = set(), list(seeds)
    while pending:
        item_id = pending.pop()
        if item_id not in wanted:
            wanted.add(item_id)
            pending.extend(_needs(card, item_id))
    ids = [item_id for item_id in card["order"] if item_id in wanted]
    if not ids:
        raise ForgeError(f"Card {card['id']} selects nothing.")
    return {"profile": profile, "seeds": list(seeds), "ids": ids, "features": features, "feature_set": selected_set}


def expand(card, patterns):
    project = Path(card["project"])
    found = set()
    for pattern in patterns:
        if pattern not in card["_files"]:
            matches = []
            for path in project.glob(pattern):
                if path.is_file():
                    if not path.resolve().is_relative_to(project):
                        raise ForgeError(f"Test path symlink leaves the project: {path}")
                    matches.append(path.relative_to(project).as_posix())
            card["_files"][pattern] = matches
        found.update(card["_files"][pattern])
    return found


def group_files(card, group):
    return sorted(expand(card, group["match"]) - expand(card, group["omit"]))


def python_environment(base, project, group=None):
    values = dict(base)
    if group is None:
        return values
    values.update(group["env"])
    if group["isolate"] == "installed":
        for name in ("PYTHONPATH", "PYTHONHOME", "PYTEST_ADDOPTS"):
            values.pop(name, None)
    elif group["pythonpath"] or group["isolate"] == "workspace":
        parts = [str(project / path) for path in group["pythonpath"]]
        if group["isolate"] == "workspace":
            parts.insert(0, str(project))
        if values.get("PYTHONPATH"):
            parts.append(values["PYTHONPATH"])
        values["PYTHONPATH"] = os.pathsep.join(parts)
    return values


def check_intersections(card, ids, profile=None):
    owners = {}
    for item_id in ids:
        group = card["groups"].get(item_id)
        if group is None:
            continue
        for path in group_files(card, group):
            other = owners.setdefault((path, group["markers"]), item_id)
            if other != item_id:
                where = f" in profile {profile}" if profile else ""
                raise ForgeError(f"Groups {other} and {item_id} both select {path} with markers {group['markers']!r}{where}.",
                                 hint="Select one of them, give them different markers, or omit the file from one group.")


def parse_batch(text):
    if text is None:
        return 1, 1
    match = re.fullmatch(r"([1-9][0-9]*)/([1-9][0-9]*)", text.strip())
    if not match or int(match[1]) > int(match[2]) or int(match[2]) > BATCH_LIMIT:
        raise ForgeError(f"--batch takes k/n with 1 <= k <= n <= {BATCH_LIMIT}: {text!r}")
    return int(match[1]), int(match[2])


def bucket(path, count):
    """Stable shard bucket: adding a file never moves other files between shards."""
    return int(hashlib.sha256(path.encode("utf-8")).hexdigest()[:8], 16) % count


def shard_set_digest(paths, count, markers):
    value = {"count": count, "paths": sorted(paths), "markers": markers}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def step_id(group_id, index, count):
    return group_id if count == 1 else f"{group_id}--{index}of{count}"


# Validation and plans

def check_coverage(card):
    coverage = card["coverage"]
    project = Path(card["project"])
    for entry in coverage["exclude"]:
        if not (project / entry["path"]).is_file():
            raise ForgeError(f"coverage.exclude names a missing file: {entry['path']}")
    if "acceptance" in card["profiles"]:
        scope, ids = "acceptance", select(card, profile="acceptance")["ids"]
    else:
        scope, ids = "card", card["order"]
    covered = set()
    for item_id in ids:
        if item_id in card["groups"]:
            covered.update(group_files(card, card["groups"][item_id]))
    missing = sorted(expand(card, coverage["paths"]) - covered - {e["path"] for e in coverage["exclude"]})
    if missing:
        shown = ", ".join(missing[:10]) + (f" and {len(missing) - 10} more" if len(missing) > 10 else "")
        raise ForgeError(f"Card {card['id']}: test files outside every {scope} group: {shown}",
                         hint="Add them to a group's match, or list them under coverage.exclude with a reason.")


def validate_card(card, *, require_acceptance=False):
    if card["schema_version"] == 1:
        if require_acceptance:
            raise ForgeError(f"Card {card['id']} uses schema 1; catalog cards need schema 2 with an acceptance profile.")
        return []
    if require_acceptance and "acceptance" not in card["profiles"]:
        raise ForgeError(f"Card {card['id']} has no acceptance profile; every catalog card needs one.")
    for name in card["profiles"] or [None]:
        check_intersections(card, select(card, profile=name)["ids"], name)
    gates = [name for name in GATE_PROFILES if name in card["profiles"]]
    for name in gates:
        for item_id in select(card, profile=name)["ids"]:
            group = card["groups"].get(item_id)
            if group is not None and group["skip_allow"] is None:
                raise ForgeError(f"Group {item_id} is in gate profile {name} and must declare skip_allow.",
                                 hint="Use skip_allow: [] to allow no skips.")
    if gates and card["groups"] and card["coverage"] is None:
        raise ForgeError(f"Card {card['id']} has a gate profile and pytest groups, so it must declare coverage.")
    if card["coverage"] is not None:
        check_coverage(card)
    check_feature_gate(card)
    return [f"Group {group_id} matches no files." for group_id, group in card["groups"].items()
            if not group_files(card, group)]


def _context(entry, catalog):
    return f"Catalog card {entry['id']}: " if catalog else ""


def validate(path, *, root=None):
    target = load_target(path, root=root)
    catalog = target["kind"] == "catalog"
    cards = []
    for entry in target["entries"]:
        card = entry["card"]
        try:
            warnings = validate_card(card, require_acceptance=catalog)
        except ForgeError as exc:
            raise ForgeError(_context(entry, catalog) + str(exc), hint=exc.hint) from exc
        cards.append({"project_id": entry["id"], "suite_id": card["id"], "path": card["path"],
                      "project": card["project"], "env": entry["env"], "schema_version": card["schema_version"],
                      "groups": len(card["groups"]), "checks": len(card["checks"]),
                      "profiles": card["profiles"], "default_profile": card["default_profile"],
                      "coverage": card["coverage"] is not None, "warnings": warnings})
    return {"target": target["kind"], "path": target["path"], "catalog_id": target["id"],
            "root": target["root"], "cards": cards}


def plan(path, *, profile=None, groups=(), batch=None, root=None, project=None, features=(), feature_set=None):
    index, count = parse_batch(batch)
    target = load_target(path, root=root, project=project)
    catalog = target["kind"] == "catalog"
    cards = []
    for entry in target["entries"]:
        card = entry["card"]
        try:
            selection = select(card, profile, groups, features=features, feature_set=feature_set)
            check_intersections(card, selection["ids"], selection["profile"])
            steps = []
            for item_id in selection["ids"]:
                group = card["groups"].get(item_id)
                if group is None:
                    check = card["checks"][item_id]
                    steps.append({"id": item_id, "kind": check_kind(check), "needs": check.get("needs", []),
                                  **_step_features(card, selection["features"], item_id)})
                    continue
                files = group_files(card, group)
                if not files:
                    raise ForgeError(f"Selected group {item_id} matches no files after omit.")
                paths = [file for file in files if bucket(file, count) == index - 1]
                steps.append({"id": step_id(item_id, index, count), "kind": "pytest", "group_id": item_id,
                              "batch": {"index": index, "count": count}, "isolate": group["isolate"],
                              "import_mode": group["import_mode"], "markers": group["markers"],
                              "allow_empty": group["allow_empty"],
                              "needs": group["needs"], "files": len(files), "paths": paths,
                              "reason": None if paths else "empty batch",
                              "shard_set_digest": shard_set_digest(files, count, group["markers"]),
                              **_step_features(card, selection["features"], item_id)})
        except ForgeError as exc:
            raise ForgeError(_context(entry, catalog) + str(exc), hint=exc.hint) from exc
        warnings = [f"Group {group_id} matches no files." for group_id, group in card["groups"].items()
                    if group_id not in selection["ids"] and not group_files(card, group)]
        cards.append({"project_id": entry["id"], "suite_id": card["id"], "path": card["path"],
                      "env": entry["env"], "profile": selection["profile"], "features": selection["features"],
                      "feature_set": selection["feature_set"], "steps": steps, "warnings": warnings})
    return {"target": target["kind"], "path": target["path"], "catalog_id": target["id"],
            "batch": {"index": index, "count": count}, "cards": cards}
