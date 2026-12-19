"""Parse one record into a static graph.

Schema failures stop the graph build. Later semantic failures are collected
together. Jarvis-Books Docs/Jarvis-Forge/RECORD_DESIGN.md.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .errors import Diagnostics, Location, VerificationError
from .exprs import locator, parse_expr
from .model import Limits, ParsedRecord, ResourceDecl
from .modules.compiler import build_graph
from .modules.registry import Registry, parse_call_map
from .paths import opens_inside, prefix_entry, reject_path
from .schemaio import validate_document
from .yamlutil import Document, load_yaml


@dataclass
class CaseView:
    id: str
    target: str
    title: str
    observe: list
    evidence: list
    matrix: dict
    repeat: int
    location: Location | None
    raw: dict = field(default_factory=dict)


def load_record(root: Path, path: Path, logical: str, diagnostics: Diagnostics,
                limits: Limits) -> ParsedRecord | None:
    code = opens_inside(root, path)
    if code == "path.symlink":
        diagnostics.add("path.symlink", "Record symlink leaves the project.", Location(logical, 1, 1))
        return None
    if code is not None:
        diagnostics.add("path.invalid", "Record path is not inside the project.", Location(logical, 1, 1))
        return None
    try:
        document = load_yaml(path, logical_path=logical, limits=limits)
    except VerificationError as exc:
        diagnostics.extend(exc)
        return None
    if not isinstance(document.data, dict) or not validate_document(document, "record", diagnostics):
        return None
    data = document.data
    _names(data, document, diagnostics)
    _plans(data, document, diagnostics)
    parameters = data.get("parameters") or {}
    _sizes(parameters, document, diagnostics, limits, "/parameters")
    resources = _resources(data.get("inputs") or {}, root, document, diagnostics)
    subject = data["subject"]
    tools = data.get("tools") or {}
    _software(subject, tools, resources, document, diagnostics)
    if diagnostics:
        # Structural faults make the graph unreliable. Keep them and stop.
        if any(item.code.startswith(("schema.", "yaml.", "path.", "select.")) for item in diagnostics.items):
            return None
    registry = Registry.open(root, diagnostics)
    registry.limits = limits
    registry.load_imports(data.get("imports") or {}, document, "/imports")
    calls = parse_call_map(data["modules"], document, "/modules", "record", diagnostics)
    cases = _cases(data["cases"], document, diagnostics)
    _variants(cases, diagnostics, limits)
    _features(data, document, diagnostics)
    if any(item.code.startswith(("schema.", "yaml.")) for item in diagnostics.items):
        return None
    graph = build_graph(
        calls,
        registry,
        diagnostics,
        limits,
        cases=cases,
        parameters=parameters,
        resources=resources,
        tool_ids=set(tools),
    )
    return ParsedRecord(
        root=root,
        document=document,
        name=data["name"],
        revision=data["revision"],
        graph=graph,
        parameters=parameters,
        parameter_order=tuple(parameters),
        resources=resources,
        resource_order=tuple(data.get("inputs") or {}),
        subject=subject,
        tools=tools,
        tool_order=tuple(tools),
        environment=data.get("environment"),
        cases={case.id: case for case in cases},
        case_order=tuple(case.id for case in cases),
        plans=data["plans"],
        features=data.get("features") or {},
        feature_sets=data.get("feature_sets") or {},
        execution=data.get("execution") or {},
        report=data.get("report"),
        default=data["default"],
    )


def _names(data, document: Document, diagnostics: Diagnostics):
    if data["default"] == "check":
        diagnostics.add("select.no-check", "default must not be the check plan.", document.locate("/default"))
    elif data["default"] not in data["plans"]:
        diagnostics.add("select.unknown-plan", f"default plan {data['default']!r} is not declared.",
                        document.locate("/default"))


def _plans(data, document: Document, diagnostics: Diagnostics):
    cases = data["cases"]
    for name, members in data["plans"].items():
        where = document.locate(f"/plans/{name}")
        seen = []
        for case_id in members:
            if case_id in seen:
                diagnostics.add("select.duplicate", f"Plan {name!r} repeats case {case_id!r}.", where)
            seen.append(case_id)
            if case_id not in cases:
                diagnostics.add("select.unknown-plan", f"Plan {name!r} names unknown case {case_id!r}.", where)
        if name in {"acceptance", "release"} and set(members) != set(cases):
            diagnostics.add(
                "schema.invalid",
                f"Plan {name!r} must include every case.",
                where,
            )


def _features(data, document: Document, diagnostics: Diagnostics):
    cases = set(data["cases"])
    features = data.get("features") or {}
    for name, feature in features.items():
        where = document.locate(f"/features/{name}")
        for case_id in feature["cases"]:
            if case_id not in cases:
                diagnostics.add("schema.invalid", f"Feature {name!r} names unknown case {case_id!r}.", where)
    for name, members in (data.get("feature_sets") or {}).items():
        where = document.locate(f"/feature_sets/{name}")
        for feature_id in members:
            if feature_id not in features:
                diagnostics.add("schema.invalid", f"Feature set {name!r} names unknown feature {feature_id!r}.", where)


def _resources(raw: dict, root: Path, document: Document, diagnostics: Diagnostics) -> dict[str, ResourceDecl]:
    found = {}
    for name, body in raw.items():
        where = document.locate(f"/inputs/{name}")
        forms = [key for key in ("path", "asset", "url") if key in body]
        if len(forms) != 1:
            diagnostics.add("schema.invalid", f"Resource {name!r} must declare exactly one of path, asset or url.", where)
            continue
        form = forms[0]
        if form == "url" and "sha256" not in body:
            diagnostics.add("schema.invalid", f"Resource {name!r} URL requires sha256.", where)
        media = body.get("media_type")
        # ``unpack`` describes the tree the archive will provide. The path on
        # disk is still the archive file, unless the resource itself is a directory.
        source_kind = "tree" if media == "application/x-directory" else "file"
        kind = "tree" if body.get("unpack") or source_kind == "tree" else "file"
        absolute = None
        if form == "path":
            absolute = reject_path(diagnostics, root, body["path"], where, label=f"Resource {name}")
        found[name] = ResourceDecl(
            id=name,
            form=form,
            locator=body[form],
            kind=kind,
            source_kind=source_kind,
            media_type=media,
            sha256=body.get("sha256"),
            unpack=bool(body.get("unpack", False)),
            declared={key: value for key, value in body.items() if key not in {"path", "asset", "url"}},
            location=where,
            absolute=absolute,
        )
    return found


def _software(subject: dict, tools: dict, resources: dict, document: Document, diagnostics: Diagnostics):
    _one_software(subject, document.locate("/subject"), resources, diagnostics, require_id=True)
    if subject["id"] == "subject":
        diagnostics.add("schema.invalid", "subject.id must not be the reserved token subject.", document.locate("/subject/id"))
    for name, body in tools.items():
        where = document.locate(f"/tools/{name}")
        if name == "subject" or name == subject["id"]:
            diagnostics.add("schema.invalid", f"Tool id {name!r} collides with the subject.", where)
        if "id" in body and body["id"] != name:
            diagnostics.add("schema.invalid", f"Tool id {body['id']!r} does not match its name.", where)
        _one_software(body, where, resources, diagnostics, require_id=False)


def _one_software(body: dict, where: Location | None, resources: dict, diagnostics: Diagnostics, *, require_id: bool):
    if require_id and "id" not in body:
        diagnostics.add("schema.invalid", "subject.id is required.", where)
    kind = body.get("kind")
    if kind == "python" and "module" not in body:
        diagnostics.add("schema.invalid", "A python subject or tool requires module.", where)
    if kind == "archive":
        if "input" not in body:
            diagnostics.add("schema.invalid", "An archive requires input.", where)
        elif body["input"] not in resources:
            diagnostics.add("reference.invalid", f"Unknown archive input {body['input']!r}.", where)
    for key in ("entry", "package"):
        if key not in body:
            continue
        if not prefix_entry(body[key]):
            diagnostics.add(
                "path.invalid",
                f"{key} must be a relative path inside its prefix.",
                where,
            )


def _cases(raw: dict, document: Document, diagnostics: Diagnostics) -> list[CaseView]:
    cases = []
    for name, body in raw.items():
        where = document.locate(f"/cases/{name}")
        observe = []
        for item, spec in (body.get("observe") or {}).items():
            expr = parse_expr(spec.get("from"), locator(document, f"/cases/{name}/observe/{item}/from"),
                              "record", diagnostics)
            observe.append((item, expr, spec))
        evidence = [
            parse_expr(item, locator(document, f"/cases/{name}/evidence/{index}"), "record", diagnostics)
            for index, item in enumerate(body.get("evidence") or [])
        ]
        matrix = body.get("matrix") or {}
        for axis, values in matrix.items():
            kinds = set()
            seen_values = []
            for value in values:
                kinds.add("boolean" if isinstance(value, bool) else type(value).__name__)
                token = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
                if token in seen_values:
                    diagnostics.add(
                        "select.duplicate",
                        f"Matrix axis {axis!r} repeats a value.",
                        document.locate(f"/cases/{name}/matrix/{axis}"),
                    )
                seen_values.append(token)
            if len(kinds) > 1:
                diagnostics.add("graph.type", f"Matrix axis {axis!r} mixes value types.",
                                document.locate(f"/cases/{name}/matrix/{axis}"))
        cases.append(CaseView(
            id=name,
            target=body["target"],
            title=body["title"],
            observe=observe,
            evidence=evidence,
            matrix=matrix,
            repeat=body.get("repeat", 1),
            location=where,
            raw=body,
        ))
    return cases


def _variants(cases: list[CaseView], diagnostics: Diagnostics, limits: Limits):
    total = 0
    for case in cases:
        count = 1
        for values in case.matrix.values():
            count *= len(values)
        total += count * case.repeat
        if total > limits.max_variants:
            diagnostics.add("graph.limit", "The record exceeds the variant limit.", case.location)
            return


def _sizes(values: dict, document: Document, diagnostics: Diagnostics, limits: Limits, pointer: str):
    for name, value in values.items():
        try:
            size = len(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
        except (TypeError, ValueError):
            continue
        if size > limits.max_literal:
            diagnostics.add("graph.limit", f"Parameter {name!r} exceeds the literal size limit.",
                            document.locate(f"{pointer}/{name}"))
