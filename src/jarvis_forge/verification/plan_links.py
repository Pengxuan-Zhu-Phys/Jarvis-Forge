"""Relational checks on a serialized static plan. No registry or project files required."""

from __future__ import annotations

from collections import Counter, defaultdict
import json


def variant_key(matrix, repeat, repeated):
    parts = [f"repeat={repeat}"] if repeated else []
    for axis, value in sorted(matrix.items()):
        parts.append(axis + "=" + json.dumps(value, separators=(",", ":")))
    return ",".join(parts) or "1"


def _template(path):
    # Only the template precedes '@'. Matrix values in the suffix are opaque.
    return path.partition("@")[0]


def _root(path):
    return _template(path).partition("/")[0]


def boundary_members(document):
    """Use the compiler's bindings, never parse matrix values out of display names."""
    members = {item["path"]: set() for item in document["boundaries"]}
    if not members:
        return members
    leaves = set(document["order"])
    for case in document["cases"]:
        for variant in case["variants"]:
            instances = variant["instances"]
            for path, instance in instances.items():
                if instance not in leaves:
                    continue
                parent = path.rpartition("/")[0]
                while parent:
                    members[instances[parent]].add(instance)
                    parent = parent.rpartition("/")[0]
    return members


DEFAULT_TIMEOUT_SECONDS = 60.0


def module_timeouts(draft, default=DEFAULT_TIMEOUT_SECONDS):
    """Resolve leaf budgets once, before subtracting elapsed job time at dispatch."""
    job = draft["execution"].get("timeout_seconds")
    inherited = {}
    limits = {b["path"]: b["timeout_seconds"] for b in draft["boundaries"] if "timeout_seconds" in b}
    if limits:
        members = boundary_members(draft)
        # Inner declarations override outer defaults, independent of expansion order.
        for name in sorted(limits, key=lambda path: _template(path).count("/")):
            for path in members[name]:
                inherited[path] = limits[name], "composite"
    resolved = {}
    for node in draft["nodes"]:
        path = node["path"]
        seconds, source = inherited.get(path, (default, "default") if job is None else (job, "execution"))
        if "timeout_seconds" in node:
            seconds, source = node["timeout_seconds"], "module"
        if job is not None and seconds > job:
            seconds, source = job, "execution"
        resolved[path] = {"timeout_seconds": seconds, "timeout_source": source}
    return resolved


def _index(document, section, field, errors):
    result = {}
    for i, item in enumerate(document[section]):
        key = item[field]
        if key in result:
            errors.append(f"/{section}/{i}/{field}: duplicate {key}.")
        result[key] = item
    return result


def _check_foreach(nodes, errors):
    """Check coordinates used for recovery against the logical call paths."""
    axes = {}
    positions = defaultdict(set)
    for path, node in nodes.items():
        template = _template(path)
        parent = ""
        for coordinate in node.get("foreach", []):
            group, index = coordinate["group"], coordinate["index"]
            member = f"{group}--{index}"
            if (not member.startswith(parent) or
                    (template != member and not template.startswith(member + "/"))):
                errors.append(f"/nodes/{path}/foreach: {member!r} is not an enclosing batch member.")
            if axes.setdefault(group, coordinate["axis"]) != coordinate["axis"]:
                errors.append(f"/nodes/{path}/foreach: conflicting axes for {group!r}.")
            positions[group].add(index)
            parent = member + "/"
    for group, indices in positions.items():
        if max(indices) != len(indices):
            errors.append(f"/nodes: missing batch members for {group!r}.")


def _check_variants(document, nodes, boundaries, ports, errors):
    """Index every consumer of a shared instance and check public references."""
    calls = _index(document, "calls", "id", errors)
    members = defaultdict(set)
    for path in (*nodes, *boundaries):
        members[_root(path)].add(_template(path))
    if set(calls) != set(members):
        errors.append("/calls: calls disagree with the selected instances.")
    predecessors = defaultdict(set)
    for edge in document["edges"]:
        predecessors[_root(edge["target"])].add(_root(edge["source"]))

    owners = defaultdict(set)
    cases = _index(document, "cases", "id", errors)
    if not cases or list(cases) != document["selection"]["cases"]:
        errors.append("/selection/cases: inconsistent case selection.")
    for i, case in enumerate(document["cases"]):
        target = case["target"]
        if target not in calls:
            errors.append(f"/cases/{i}/target: unknown call {target}.")
        # A selected composite includes all internal calls needed by its exports.
        expected = set()
        todo = [target]
        seen = set()
        while todo:
            call = todo.pop()
            if call not in seen:
                seen.add(call)
                expected.update(members[call])
                todo.extend(predecessors[call])
        keys = set()
        repeated = any(v["repeat"] > 1 for v in case["variants"])
        for j, variant in enumerate(case["variants"]):
            prefix = f"/cases/{i}/variants/{j}"
            if variant["key"] != variant_key(variant.get("matrix", {}), variant["repeat"], repeated):
                errors.append(f"{prefix}/key: inconsistent matrix coordinates or repeat number.")
            if variant["key"] in keys:
                errors.append(f"{prefix}/key: duplicate variant key.")
            keys.add(variant["key"])
            instances = variant["instances"]
            if set(instances) != expected:
                errors.append(f"{prefix}/instances: inconsistent dependency closure.")
            for template, path in instances.items():
                if path not in ports or _template(path) != template:
                    errors.append(f"{prefix}/instances: invalid binding for {template}: {path}.")
                owners[path].add((i, j))
            if instances.get(target) != variant["target"]:
                errors.append(f"{prefix}/target: wrong instance {variant['target']}.")
            for field, attr in (("observe", "from"), ("evidence", "ref")):
                if len(case[field]) != len(variant[field]):
                    errors.append(f"{prefix}/{field}: inconsistent number of references.")
                for k, (spec, actual) in enumerate(zip(case[field], variant[field])):
                    name, _, port = spec[attr].rpartition(".")
                    source = instances.get(name)
                    if name not in calls or port not in ports.get(source, ()):
                        errors.append(f"/cases/{i}/{field}/{k}/{attr}: invalid public reference {spec[attr]}.")
                    if actual != {**spec, attr: f"{source}.{port}"}:
                        errors.append(f"{prefix}/{field}/{k}/{attr}: inconsistent reference {actual[attr]}.")
    for path in ports:
        if not owners[path]:
            errors.append(f"/cases: unbound instance {path}.")
    return owners


def _exports(document, nodes, boundaries, ports, errors):
    exports = {}
    for i, item in enumerate(document["output_maps"]):
        prefix = f"/output_maps/{i}"
        boundary, source = item["boundary"], item["source"]
        if boundary not in boundaries:
            errors.append(f"{prefix}/boundary: dangling boundary {boundary}.")
            continue
        if source not in nodes or not _template(source).startswith(_template(boundary) + "/"):
            errors.append(f"{prefix}/source: invalid exported node {source}.")
            continue
        if item["source_port"] not in ports[source]:
            errors.append(f"{prefix}/source_port: unknown port {item['source_port']}.")
        key = (boundary, item["port"])
        if key in exports:
            errors.append(f"{prefix}: port {item['port']!r} has more than one source.")
        exports[key] = source
        ports[boundary].add(item["port"])
    for boundary in boundaries:
        if not ports[boundary]:
            errors.append(f"/output_maps: no public outputs for {boundary}.")
    return exports


def _check_edges(document, nodes, boundaries, owners, errors):
    order = document["order"]
    if len(order) != len(nodes) or set(order) != set(nodes):
        errors.append("/order: order is not a permutation of the node paths.")
    positions = {name: i for i, name in enumerate(order)}
    # Edges between shared leaves may be repeated through different boundaries.
    # Together they must supply the input in every variant that uses the target.
    supplied = defaultdict(set)
    for i, edge in enumerate(document["edges"]):
        prefix = f"/edges/{i}"
        source, target = edge["source"], edge["target"]
        for field in ("source", "target"):
            if edge[field] not in nodes:
                errors.append(f"{prefix}/{field}: dangling node {edge[field]}.")
        if source not in nodes or target not in nodes:
            continue
        if source in positions and target in positions and positions[source] >= positions[target]:
            errors.append(f"/order: {source} must precede {target}.")
        active = owners[target] & owners[source]
        via = edge.get("via")
        if via:
            parent = _template(via) + "/"
            crosses = _template(source).startswith(parent) != _template(target).startswith(parent)
            if via not in boundaries or not crosses:
                errors.append(f"{prefix}/via: invalid boundary {via}.")
            active &= owners[via]
        elif edge["kind"] == "data" and _template(source).rpartition("/")[0] != _template(target).rpartition("/")[0]:
            errors.append(f"{prefix}/via: cross-scope data must identify its boundary.")
        if not active:
            errors.append(f"{prefix}: endpoints and boundary have no common variant.")
        if edge["kind"] == "data":
            ports = edge.get("ports", {})
            if ports.get("source") not in nodes[source]["outputs"]:
                errors.append(f"{prefix}/ports/source: unknown port {ports.get('source')}.")
            if ports.get("target") not in {item["port"] for item in nodes[target]["inputs"]}:
                errors.append(f"{prefix}/ports/target: unknown port {ports.get('target')}.")
            key = (target, ports.get("target"), edge.get("pointer", ""), f"{source}.{ports.get('source')}")
        else:
            key = (target, None, "", source)
        supplied[key].update(active)
    return supplied


def _input_refs(item, prefix, errors):
    if "ref" in item:
        yield "", item["ref"], prefix + "/ref"
    for i, binding in enumerate(item.get("bindings", [])):
        pointer, ref = binding["pointer"], binding["ref"]
        path = f"{prefix}/bindings/{i}"
        value = item.get("value")
        try:
            for raw in pointer.split("/")[1:]:
                key = raw.replace("~1", "/").replace("~0", "~")
                if isinstance(value, list) and key.isdecimal():
                    value = value[int(key)]
                else:
                    value = value[key]
        except (KeyError, TypeError, ValueError, IndexError):
            value = None
        if not pointer.startswith("/") or value != {"$ref": ref}:
            errors.append(f"{path}/pointer: binding does not match the input value.")
        yield pointer, ref, path + "/ref"


def _check_inputs(document, nodes, owners, supplied, errors):
    tools = _index(document, "tools", "id", errors)
    resources = _index(document, "resources", "id", errors)
    tool_uses, resource_uses = defaultdict(set), defaultdict(set)
    expected_edges = set()
    for section in ("nodes", "boundaries"):
        for i, row in enumerate(document[section]):
            prefix = f"/{section}/{i}"
            path = row["path"]
            for j, use in enumerate(row["uses"]):
                if use["tool"] not in tools:
                    errors.append(f"{prefix}/uses/{j}/tool: unknown tool {use['tool']}.")
                tool_uses[use["tool"]].add((path, use["slot"]))
            for j, need in enumerate(row.get("needs", [])):
                if need not in nodes:
                    errors.append(f"{prefix}/needs/{j}: dangling node {need}.")
                expected_edges.add((path, None, "", need))
            for j, item in enumerate(row["inputs"]):
                for pointer, ref, location in _input_refs(item, f"{prefix}/inputs/{j}", errors):
                    if ref.startswith("inputs."):
                        name = ref.split(".", 1)[1]
                        if name not in resources:
                            errors.append(f"{location}: dangling resource {ref}.")
                        if section == "nodes":
                            resource_uses[name].add((path, item["port"], pointer))
                        continue
                    source, _, port = ref.rpartition(".")
                    if source not in nodes or port not in nodes[source]["outputs"]:
                        errors.append(f"{location}: dangling reference {ref}.")
                    elif not owners[path] <= owners[source]:
                        errors.append(f"{location}: {ref} belongs to a different variant.")
                    if section == "nodes":
                        expected_edges.add((path, item["port"], pointer, ref))
    for key in sorted(expected_edges | supplied.keys(), key=str):
        path, port, pointer, source = key
        target = f"{path}.{port}{pointer}" if port else f"{path}.needs"
        if key not in expected_edges:
            errors.append(f"/edges: {target} does not request {source}.")
        elif supplied.get(key) != owners[path]:
            errors.append(f"/edges: missing dependency from {source} to {target}.")

    for i, tool in enumerate(document["tools"]):
        name = tool["id"]
        actual = {(r["node"], r.get("slot")) for r in tool["reasons"]}
        if not actual or actual != tool_uses[name]:
            errors.append(f"/tools/{i}/reasons: inconsistent consumers of {name}.")
        if tool["kind"] == "archive":
            if tool.get("input") not in resources:
                errors.append(f"/tools/{i}/input: missing archive resource.")
            else:
                resource_uses[tool["input"]].add((name, "input", ""))
    for i, resource in enumerate(document["resources"]):
        actual = {(r["node"], r.get("port"), r.get("pointer", "")) for r in resource["reasons"]}
        if not actual or actual != resource_uses[resource["id"]]:
            errors.append(f"/resources/{i}/reasons: inconsistent resource consumers.")
    for i, parameter in enumerate(document["parameters"]):
        for j, reason in enumerate(parameter["reasons"]):
            if reason["node"] not in nodes:
                errors.append(f"/parameters/{i}/reasons/{j}/node: unknown node {reason['node']}.")
    if set(document["environment"]["reasons"]) != set(tools):
        errors.append("/environment/reasons: inconsistent tool selection.")


def pending_items(nodes, tools, resources, environment):
    """Project the software, implementation and resource checks still required."""
    reasons = defaultdict(list)
    for node in nodes:
        ident = f"{node['provider']}.{node['capability']}"
        reasons["implementation", ident].append(node["path"])
    for kind, group in (("software", tools), ("resource", resources)):
        for item in group:
            reasons[kind, item["id"]] = [r["node"] for r in item["reasons"]]
    if environment["reasons"] or environment["form"] != "unspecified":
        reasons["environment", "environment"] = list(environment["reasons"])
    return [{"kind": kind, "id": name, "reasons": why} for (kind, name), why in reasons.items()]


def audit_links(document):
    """Run after JSON Schema validation, on both single and embedded plans."""
    errors = []
    nodes = _index(document, "nodes", "path", errors)
    boundaries = _index(document, "boundaries", "path", errors)
    if nodes.keys() & boundaries.keys():
        errors.append("/boundaries: an instance cannot also be a leaf.")
    ports = {path: set(node["outputs"]) for path, node in nodes.items()}
    ports.update({path: set() for path in boundaries})
    exports = _exports(document, nodes, boundaries, ports, errors)
    _check_foreach(nodes, errors)
    owners = _check_variants(document, nodes, boundaries, ports, errors)
    for (boundary, port), source in exports.items():
        if not owners[boundary] <= owners[source]:
            errors.append(f"/output_maps: {boundary}.{port} points to a different variant.")
    supplied = _check_edges(document, nodes, boundaries, owners, errors)
    _check_inputs(document, nodes, owners, supplied, errors)
    pending = pending_items(document["nodes"], document["tools"], document["resources"], document["environment"])
    expected = {(r["kind"], r["id"]): Counter(r["reasons"]) for r in pending}
    for i, row in enumerate(document["pending"]):
        key = (row["kind"], row["id"])
        if expected.pop(key, None) != Counter(row["reasons"]):
            errors.append(f"/pending/{i}/reasons: inconsistent pending check {key}.")
    if expected:
        errors.append("/pending: missing pending checks.")
    return errors
