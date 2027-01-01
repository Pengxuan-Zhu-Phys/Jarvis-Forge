"""Select a plan and freeze a serializable static draft.

The draft stays in memory. Software, resource bytes and the environment are
pending. Nothing is installed, imported, executed or written.
Jarvis-Books Docs/Jarvis-Forge/VERIFICATION_LEDGER.md batch A1.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import itertools
import json
from pathlib import Path

from .errors import Diagnostic, Diagnostics, VerificationError
from .model import Limits
from .modules.compiler import _call_closure, _leaf_closure
from .plan_links import pending_items, variant_key
from .project import locate
from .record import load_record
from .schemaio import audit_plan, audit_playlist, validate_document
from .scope import follow_tool, formal_source, parent_scope
from .yamlutil import load_yaml


def compile_target(target, *, plan=None, cases=None, cwd=None, limits=None) -> dict:
    """Compile a record or playlist. Raises ``VerificationError`` for a record.

    A playlist returns one draft. A broken member is ``invalid`` and does not
    discard the other members.
    """
    budget = limits or Limits()
    diagnostics = Diagnostics()
    found = locate(target, Path(cwd) if cwd is not None else None, diagnostics)
    if found is None:
        diagnostics.raise_if_any()
    if found.kind == "playlist":
        return _compile_playlist(found, plan, cases, budget, diagnostics)
    parsed = load_record(found.root, found.path, found.logical, diagnostics, budget)
    if parsed is None or diagnostics:
        diagnostics.raise_if_any()
        raise VerificationError([_fault("Record compilation produced no plan.")])
    draft = _assemble(parsed, plan, cases, budget, diagnostics)
    if diagnostics:
        diagnostics.raise_if_any()
    return _seal(draft, "plan-draft")


def _compile_playlist(found, plan, cases, limits: Limits, diagnostics: Diagnostics) -> dict:
    try:
        document = load_yaml(found.path, logical_path=found.logical, limits=limits)
    except VerificationError as exc:
        raise exc
    if not validate_document(document, "playlist", diagnostics):
        diagnostics.raise_if_any()
    data = document.data
    notices = []
    members = []
    seen_cards = set()
    seen_names = set()
    if not data["records"]:
        notices.append({
            "code": "project.empty-playlist",
            "message": "Playlist has no records.",
            "location": document.locate("/records").to_dict() if document.locate("/records") else {"path": found.logical, "line": 1, "column": 1},
        })
    for index, member in enumerate(data["records"]):
        logical = member["card"]
        where = document.locate(f"/records/{index}")
        path = found.root / logical
        if logical in seen_cards:
            diagnostics.add("record.member", f"Duplicate playlist card {logical}.", where)
            continue
        seen_cards.add(logical)
        item_diagnostics = Diagnostics()
        parsed = load_record(found.root, path, logical, item_diagnostics, limits)
        if parsed is None or item_diagnostics:
            members.append({
                "card": logical,
                "status": "invalid",
                "diagnostics": [item.to_dict() for item in item_diagnostics.items],
            })
            continue
        if "revision" in member and member["revision"] != parsed.revision:
            members.append({
                "card": logical,
                "name": parsed.name,
                "revision": parsed.revision,
                "status": "invalid",
                "diagnostics": [{
                    "code": "record.member",
                    "message": f"Playlist revision {member['revision']!r} does not match record revision {parsed.revision!r}.",
                    "location": where.to_dict() if where else {"path": found.logical, "line": 1, "column": 1},
                }],
            })
            continue
        if parsed.name in seen_names:
            diagnostics.add("record.member", f"Duplicate record name {parsed.name!r}.", where)
            continue
        seen_names.add(parsed.name)
        member_plan = plan if plan is not None else member.get("plan")
        try:
            draft = _assemble(parsed, member_plan, cases, limits, Diagnostics())
        except VerificationError as exc:
            members.append({
                "card": logical,
                "name": parsed.name,
                "revision": parsed.revision,
                "status": "invalid",
                "diagnostics": [item.to_dict() for item in exc.diagnostics],
            })
            continue
        members.append({
            "card": logical,
            "name": parsed.name,
            "revision": parsed.revision,
            "status": "planned",
            "plan": _seal(draft, "plan-draft"),
        })
    if diagnostics:
        diagnostics.raise_if_any()
    body = {
        "schema": "jforge.verification.playlist-draft/1",
        "source": {
            "kind": "playlist",
            "name": data["name"],
            "revision": data["revision"],
            "path": found.logical,
            "digest": document.digest,
        },
        "notices": notices,
        "members": members,
        "ok": all(item["status"] == "planned" for item in members),
    }
    return _seal(body, "playlist-draft")


def _assemble(parsed, plan_name, case_ids, limits: Limits, diagnostics: Diagnostics) -> dict:
    selected_name = parsed.default if plan_name is None else plan_name
    if selected_name not in parsed.plans:
        code = "select.no-check" if selected_name == "check" else "select.unknown-plan"
        message = (f"Plan {selected_name!r} is not declared." if selected_name != "check"
                   else "Plan 'check' is not declared, and compilation will not fall back.")
        diagnostics.add(code, message, parsed.document.locate(f"/plans/{selected_name}"))
        diagnostics.raise_if_any()
    from .selection import Selection
    chosen = list(parsed.plans[selected_name])
    batch = None
    if isinstance(case_ids, Selection):
        chosen, batch = case_ids.resolve(parsed, selected_name, diagnostics)
    elif case_ids is not None:
        seen_ids = []
        for item in case_ids:
            if item in seen_ids:
                diagnostics.add(
                    "select.duplicate",
                    f"The selection repeats case {item!r}.",
                    parsed.document.locate(f"/plans/{selected_name}"),
                )
                diagnostics.raise_if_any()
            seen_ids.append(item)
        missing = [item for item in case_ids if item not in chosen]
        if missing:
            diagnostics.add("select.unknown-plan",
                            f"Cases {missing} are not in plan {selected_name!r}.",
                            parsed.document.locate(f"/plans/{selected_name}"))
            diagnostics.raise_if_any()
        chosen = list(case_ids)
    if not chosen:
        diagnostics.add("select.empty", "The selection has no cases.", parsed.document.locate("/plans"))
        diagnostics.raise_if_any()
    variants = _variants(parsed, chosen, limits)
    if variants is None:
        diagnostics.add("graph.limit", "The selection exceeds the variant limit.", None)
        diagnostics.raise_if_any()
    if len(variants) > limits.max_variants:
        diagnostics.add("graph.limit", "The selection exceeds the variant limit.", None)
        diagnostics.raise_if_any()
    closures = {case_id: _leaf_closure(parsed.graph, {parsed.cases[case_id].target}) for case_id in chosen}
    selected_leaves = set().union(*closures.values()) if closures else set()
    schedule = _schedule([path for path in _template_order(parsed.graph) if path in selected_leaves])
    built = _instantiate(parsed, variants, closures, schedule, limits, diagnostics)
    if diagnostics:
        diagnostics.raise_if_any()
    _require_files(parsed, built, diagnostics)
    _check_native(parsed, diagnostics)
    if diagnostics:
        diagnostics.raise_if_any()
    return _document(
        parsed, selected_name, chosen, variants, closures, built,
        partial=case_ids is not None, batch=batch,
    )


def _check_native(parsed, diagnostics):
    """A split pytest batch has exactly one owner per node id and no container case."""
    targets = {case.target for case in parsed.cases.values() if "native" in case.raw}
    seen = set()
    for case in parsed.cases.values():
        if case.target not in targets:
            continue
        leaf = parsed.graph.leaves.get(case.target)
        name = case.raw.get("native")
        if (not leaf or leaf.capability.name != "pytest.run" or not name
                or (case.target, name) in seen or case.repeat != 1 or case.matrix):
            diagnostics.add("select.invalid", "Use one distinct native id per pytest case.", case.location)
        seen.add((case.target, name))


def _variants(parsed, chosen: list[str], limits: Limits) -> list | None:
    """Expand selected cases. The product is counted before it is built."""
    found = []
    total = 0
    for case_id in chosen:
        case = parsed.cases[case_id]
        axes = sorted(case.matrix)
        count = 1
        for axis in axes:
            count *= len(case.matrix[axis])
        total += count * case.repeat
        if total > limits.max_variants:
            return None
        combinations = list(itertools.product(*(case.matrix[axis] for axis in axes))) if axes else [()]
        for combo in combinations:
            matrix = tuple((axis, value) for axis, value in zip(axes, combo))
            for index in range(1, case.repeat + 1):
                found.append(_Variant(case_id, index, case.repeat, matrix))
    return found


@dataclass(frozen=True)
class _Variant:
    case_id: str
    repeat_index: int
    repeat_count: int
    matrix: tuple

    @property
    def id(self):
        # Canonical JSON keeps -0.0 distinct from 0.0. Python equality does not.
        signed = tuple((axis, _canonical(value)) for axis, value in self.matrix)
        return (self.case_id, signed, self.repeat_index)

    def matrix_map(self) -> dict:
        return dict(self.matrix)


@dataclass
class _Instance:
    token: str
    template: str
    tree: list
    uses: dict
    repeat_tag: int | None
    matrix: dict
    reads: dict
    display: str = ""


@dataclass
class _BoundaryInstance:
    token: str
    template: str
    inputs: list
    uses: dict
    repeat_tag: int | None
    matrix: dict
    display: str = ""


@dataclass
class _Built:
    instances: dict
    binding: dict
    boundaries: dict
    boundary_binding: dict
    order: list = field(default_factory=list)


def _instantiate(parsed, variants, closures, schedule, limits, diagnostics) -> _Built:
    by_key: dict[str, _Instance] = {}
    binding: dict[tuple, _Instance] = {}
    boundary_keys: dict[str, _BoundaryInstance] = {}
    boundary_binding: dict[tuple, _BoundaryInstance] = {}
    for template in schedule:
        leaf = parsed.graph.leaves[template]
        for variant in variants:
            if template not in closures[variant.case_id]:
                continue
            uses = _resolve_tokens(leaf.call.uses, leaf.forwards, parsed.subject["id"])
            tree, reads = _evaluate_inputs(parsed, leaf, variant, binding)
            if _contains_unresolved(tree):
                diagnostics.add(
                    "reference.invalid",
                    f"Call {leaf.path!r} has an input that is not provided.",
                    leaf.call.location,
                )
                return _Built({}, {}, {}, {})
            preds = _pred_tokens(parsed, template, variant, binding)
            repeat_tag = variant.repeat_index if variant.repeat_count > 1 else None
            material = {
                "path": template,
                "inputs": _identity(tree),
                "uses": uses,
                "preds": preds,
            }
            if repeat_tag is not None:
                material["repeat"] = repeat_tag
            token = hashlib.sha256(_canonical(material).encode()).hexdigest()
            instance = by_key.get(token)
            if instance is None:
                if len(by_key) >= limits.max_nodes:
                    diagnostics.add("graph.limit", "Instantiation exceeds the node limit.", leaf.call.location)
                    return _Built({}, {}, {}, {})
                instance = _Instance(token, template, tree, uses, repeat_tag, _matrix_projection(reads, tree), reads, "")
                by_key[token] = instance
            binding[(template, variant.id)] = instance
    # Boundaries are named only after every selected leaf is bound. Their
    # inputs then point at those instances, never at a logical call id.
    for boundary in parsed.graph.boundaries.values():
        for variant in variants:
            if not any(path in closures[variant.case_id] for path in boundary.leaves):
                continue
            if not _bind_boundary(
                parsed, boundary, variant, boundary_keys, boundary_binding, binding, diagnostics,
            ):
                return _Built({}, {}, {}, {})
    _assign_names(by_key.values())
    _assign_boundary_names(boundary_keys.values())
    built = _Built(by_key, binding, boundary_keys, boundary_binding)
    built.order = _instance_order(parsed, built)
    return built


def _bind_boundary(parsed, boundary, variant, keys, boundary_binding, leaf_binding, diagnostics) -> bool:
    """Record one boundary from leaves that this variant has already bound."""
    uses = _resolve_tokens(boundary.call.uses, boundary.forwards, parsed.subject["id"])
    tree, reads = _evaluate_call(
        parsed, boundary.call, parent_scope(boundary.path), variant, leaf_binding, boundary.module.inputs,
    )
    if _contains_unresolved(tree):
        diagnostics.add(
            "reference.invalid",
            f"Call {boundary.path!r} has an input that is not provided.",
            boundary.call.location,
        )
        return False
    repeat_tag = variant.repeat_index if variant.repeat_count > 1 else None
    # Each leaf's token already incorporates data and control predecessors.
    # A boundary can be shared only when the same leaves supply its results.
    members = [leaf_binding[(path, variant.id)].token for path in boundary.leaves]
    material = {"path": boundary.path, "inputs": _identity(tree), "uses": uses, "members": members}
    if repeat_tag is not None:
        material["repeat"] = repeat_tag
    token = hashlib.sha256(_canonical(material).encode()).hexdigest()
    instance = keys.get(token)
    if instance is None:
        instance = _BoundaryInstance(
            token, boundary.path, tree, uses, repeat_tag, _matrix_projection(reads, tree),
        )
        keys[token] = instance
    boundary_binding[(boundary.path, variant.id)] = instance
    return True


def _evaluate_inputs(parsed, leaf, variant, binding):
    return _evaluate_call(parsed, leaf.call, leaf.boundary, variant, binding, leaf.capability.inputs)


def _evaluate_call(parsed, call, scope: str, variant, binding, ports=None):
    """Evaluate provided inputs, then fill only the keys that are still absent.

    An explicit value, including 0, false, an empty collection or null, wins
    over a default. An optional input with no default stays absent.
    """
    reads = {"parameters": [], "resources": [], "matrix": {}}
    trees = []
    for name, expr in call.inputs.items():
        trees.append((name, _eval_expr(parsed, expr, scope, variant, binding, reads), False))
    if ports is not None:
        for name, port in ports.items():
            if name in call.inputs or not port.has_default:
                continue
            trees.append((name, {"k": "value", "v": port.default, "origin": "default"}, True))
    return trees, reads


def _eval_expr(parsed, expr, scope: str, variant, binding, reads):
    if expr.kind == "literal":
        if expr.namespace == "parameter":
            reads["parameters"].append(expr.name)
            return {"k": "value", "v": expr.value, "parameter": expr.name}
        return {"k": "value", "v": expr.value}
    if expr.kind == "list":
        return {"k": "list", "items": [_eval_expr(parsed, item, scope, variant, binding, reads) for item in expr.items]}
    if expr.kind == "object":
        return {"k": "object", "items": [
            (key, _eval_expr(parsed, item, scope, variant, binding, reads)) for key, item in expr.items
        ]}
    if expr.namespace == "resource":
        reads["resources"].append(expr.name)
        return {"k": "resource", "id": expr.name}
    if expr.namespace == "matrix":
        value = variant.matrix_map()[expr.name]
        reads["matrix"][expr.name] = value
        return {"k": "value", "v": value, "matrix": expr.name}
    if expr.namespace == "repeat":
        return {"k": "value", "v": variant.repeat_index, "repeat": True}
    if expr.namespace == "formal":
        boundary = parsed.graph.boundaries.get(scope)
        if boundary is None:
            return {"k": "unresolved", "name": expr.name}
        kind, source = formal_source(boundary, expr.name)
        if kind == "expr":
            return _eval_expr(parsed, source, parent_scope(scope), variant, binding, reads)
        if kind == "default":
            return {"k": "value", "v": source, "origin": "default"}
        return {"k": "unresolved", "name": expr.name}
    if expr.namespace == "port":
        produced = _public_leaf(parsed, scope, expr.name, expr.port)
        if produced is None:
            return {"k": "unresolved", "name": f"{expr.name}.{expr.port}"}
        leaf_path, port_name = produced
        instance = binding.get((leaf_path, variant.id))
        if instance is None:
            return {"k": "unresolved", "name": f"{expr.name}.{expr.port}"}
        return {"k": "ref", "token": instance.token, "port": port_name, "template": leaf_path}
    return {"k": "unresolved", "name": expr.namespace or expr.kind}


def _public_leaf(parsed, scope: str, call_id: str, port: str):
    nodes = _scope_nodes(parsed, scope)
    found = nodes.get(call_id)
    if found is None:
        return None
    kind, node = found
    if kind == "leaf":
        return node.path, port
    exported = node.exports.get(port)
    if exported is None:
        return None
    return exported


def _scope_nodes(parsed, scope: str) -> dict:
    nodes = {}
    for leaf in parsed.graph.leaves.values():
        if leaf.boundary == scope:
            nodes[leaf.call.id] = ("leaf", leaf)
    for boundary in parsed.graph.boundaries.values():
        parent = boundary.path.rsplit("/", 1)[0] if "/" in boundary.path else ""
        if parent == scope:
            nodes[boundary.call.id] = ("boundary", boundary)
    return nodes


def _pred_tokens(parsed, template: str, variant, binding) -> list:
    preds = []
    for edge in parsed.graph.edges:
        if edge.target != template:
            continue
        source = binding.get((edge.source, variant.id))
        if source is None:
            continue
        preds.append([edge.kind, source.token, edge.source_port, edge.target_port, edge.pointer])
    preds.sort()
    return preds


def _contains_unresolved(trees) -> bool:
    return any(_unresolved_node(tree) for _name, tree, _default in trees)


def _unresolved_node(node) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("k") == "unresolved":
        return True
    if node.get("k") == "list":
        return any(_unresolved_node(item) for item in node["items"])
    if node.get("k") == "object":
        return any(_unresolved_node(item) for _key, item in node["items"])
    return False


def _identity(trees) -> list:
    return [[name, _identity_node(tree)] for name, tree, _default in trees]


def _identity_node(node):
    if node["k"] == "value":
        return {"value": node["v"]}
    if node["k"] == "resource":
        return {"resource": node["id"]}
    if node["k"] == "ref":
        return {"ref": node["token"], "port": node["port"]}
    if node["k"] == "list":
        return [_identity_node(item) for item in node["items"]]
    if node["k"] == "object":
        return {key: _identity_node(item) for key, item in node["items"]}
    if node["k"] == "unresolved":
        return {"unresolved": node.get("name", "")}
    return {"unknown": node.get("k", "")}


def _matrix_projection(reads, tree) -> dict:
    found = dict(reads["matrix"])
    return found


def _resolve_tokens(uses: dict, forwards: tuple, subject_id: str) -> dict:
    """Keep only tokens that reach a declared tool.

    A missing step is an unbound formal. It is not looked up by name, so a
    record tool with the same id cannot fill it. Optional slots stay absent.
    """
    resolved = {}
    for slot, token in uses.items():
        status, current = follow_tool(token, forwards)
        if status != "bound":
            continue
        if current == "subject":
            current = subject_id
        resolved[slot] = current
    return resolved


def _assign_names(instances):
    grouped: dict[str, list] = {}
    for instance in instances:
        grouped.setdefault(instance.template, []).append(instance)
    for template, group in grouped.items():
        if len(group) == 1:
            group[0].display = template
            continue
        readable: dict[str, list] = {}
        for instance in group:
            readable.setdefault(_readable(instance), []).append(instance)
        for suffix, bucket in readable.items():
            bucket.sort(key=lambda item: item.token)
            if len(bucket) == 1 and suffix:
                bucket[0].display = f"{template}@{suffix}"
                continue
            for index, instance in enumerate(bucket, start=1):
                marker = f"{suffix}#{index}" if suffix else f"#{index}"
                instance.display = f"{template}@{marker}"


def _assign_boundary_names(instances):
    _assign_names(instances)


def _readable(instance) -> str:
    parts = []
    if instance.repeat_tag is not None:
        parts.append(f"repeat={instance.repeat_tag}")
    for key in sorted(instance.matrix):
        parts.append(key + "=" + json.dumps(instance.matrix[key], sort_keys=True, separators=(",", ":")))
    return ",".join(parts)


def _by_variant(built: _Built) -> dict:
    """Map each variant to the template path of every instance it bound."""
    found: dict = {}
    for (template, variant_id), instance in built.binding.items():
        found.setdefault(variant_id, {})[template] = instance
    return found


def _instance_order(parsed, built: _Built) -> list[str]:
    display = {instance.token: instance.display for instance in built.instances.values()}
    preds = {token: set() for token in display}
    succ = {token: set() for token in display}
    variant_index = _by_variant(built)
    for edge in parsed.graph.edges:
        for templates in variant_index.values():
            target = templates.get(edge.target)
            source = templates.get(edge.source)
            if target is None or source is None:
                continue
            preds[target.token].add(source.token)
            succ[source.token].add(target.token)
    ready = sorted((display[token], token) for token, need in preds.items() if not need)
    order = []
    seen = set()
    while ready:
        _name, token = ready.pop(0)
        if token in seen:
            continue
        seen.add(token)
        order.append(display[token])
        nxt = []
        for item in succ[token]:
            preds[item].discard(token)
            if not preds[item]:
                nxt.append((display[item], item))
        ready.extend(nxt)
        ready.sort()
    return order


def _require_files(parsed, built: _Built, diagnostics: Diagnostics):
    needed = set()
    for instance in built.instances.values():
        needed.update(instance.reads["resources"])
    for boundary in built.boundaries.values():
        for _name, tree, _default in boundary.inputs:
            needed.update(_resource_ids(tree))
    for tool_id in _selected_tool_ids(parsed, built):
        body = parsed.subject if tool_id == parsed.subject["id"] else parsed.tools.get(tool_id)
        if not body or body.get("kind") != "archive":
            continue
        archive_input = body.get("input")
        if isinstance(archive_input, str):
            needed.add(archive_input)
    for name in sorted(needed):
        resource = parsed.resources.get(name)
        if resource is None or resource.form != "path" or resource.absolute is None:
            continue
        path = resource.absolute
        if resource.source_kind == "tree":
            ok = path.is_dir()
        else:
            ok = path.is_file()
        if not ok:
            diagnostics.add(
                "path.invalid",
                f"Resource {name!r} is missing or is the wrong kind of path.",
                resource.location,
            )


def _selected_tool_ids(parsed, built: _Built) -> set[str]:
    found = set()
    for instance in built.instances.values():
        found.update(instance.uses.values())
    for boundary in built.boundaries.values():
        found.update(boundary.uses.values())
    return found


def _resource_ids(node) -> set[str]:
    if node["k"] == "resource":
        return {node["id"]}
    if node["k"] == "list":
        found = set()
        for item in node["items"]:
            found |= _resource_ids(item)
        return found
    if node["k"] == "object":
        found = set()
        for _key, item in node["items"]:
            found |= _resource_ids(item)
        return found
    return set()


def _batch_membership(graph, leaf):
    """Preserve logical batch coordinates, including enclosing composite calls."""
    coordinates = []
    node = leaf
    while True:
        prefix = parent_scope(node.path)
        if node.call.batch_member:
            name, axis, index = node.call.batch_member
            coordinates.append({"group": f"{prefix}/{name}" if prefix else name,
                                "axis": axis, "index": index})
        if not prefix:
            return list(reversed(coordinates))
        node = graph.boundaries[prefix]


def _document(parsed, plan_name, chosen, variants, closures, built: _Built, *, partial: bool = False, batch=None) -> dict:
    by_display = {instance.display: instance for instance in built.instances.values()}
    token_path = {instance.token: instance.display for instance in built.instances.values()}
    needs_for = _needs_by_token(parsed, built)
    nodes = []
    for path in built.order:
        instance = by_display[path]
        leaf = parsed.graph.leaves[instance.template]
        node = {
            "path": path,
            "provider": leaf.descriptor.provider,
            "revision": leaf.descriptor.revision,
            "capability": leaf.capability.name,
            "descriptor": leaf.descriptor.path,
            "descriptor_digest": leaf.descriptor.digest,
            "implementation": "pending",
            "inputs": [_input_dict(name, tree, defaulted, token_path) for name, tree, defaulted in instance.tree],
            "outputs": list(leaf.capability.outputs),
            "uses": [
                {"slot": slot, "tool": tool, "capability": leaf.slot_caps.get(slot, ""), "status": "pending"}
                for slot, tool in instance.uses.items()
            ],
            "needs": needs_for.get(instance.token, []),
        }
        if coordinates := _batch_membership(parsed.graph, leaf):
            node["foreach"] = coordinates
        if leaf.call.location is not None:
            node["location"] = leaf.call.location.to_dict()
        if leaf.resources:
            node["resources"] = leaf.resources
        if leaf.call.exclusive:
            node["exclusive"] = list(leaf.call.exclusive)
        if leaf.call.timeout_seconds is not None:
            node["timeout_seconds"] = leaf.call.timeout_seconds
        if leaf.call.retries is not None:
            node["retries"] = leaf.call.retries
        if leaf.call.reuse is not None:
            node["reuse"] = leaf.call.reuse
        if leaf.capability.reproducible is not None:
            node["reproducible"] = leaf.capability.reproducible
        if leaf.call.specialization and "layout" in leaf.call.inputs:
            from .calculator.validation import preflight
            owner = parsed.graph.boundaries[leaf.boundary].call
            if owner.retries is not None:
                node.setdefault("retries", owner.retries)
            preflight(node, leaf.call.location)
        nodes.append(node)
    edges = _edges(parsed, built, token_path)
    tools, tool_reasons = _tools(parsed, built)
    resources, resource_reasons = _resources(parsed, built, token_path)
    parameters = _parameters(parsed, built, token_path)
    environment = _environment(parsed, [item["id"] for item in tools])
    pending = pending_items(nodes, tools, resources, environment)
    body = {
        "schema": "jforge.verification.plan-draft/1",
        "source": {
            "kind": "record",
            "name": parsed.name,
            "revision": parsed.revision,
            "path": parsed.document.path,
            "digest": parsed.document.digest,
        },
        "selection": {
            "plan": plan_name,
            "cases": list(chosen),
            **({"partial": True} if partial else {}),
            **({"batch": batch} if batch else {}),
        },
        "cases": _cases(parsed, chosen, variants, built),
        "calls": _calls(parsed, built),
        "nodes": nodes,
        "boundaries": _boundaries(parsed, built, token_path),
        "edges": edges,
        "output_maps": _output_maps(parsed, built),
        "tools": tools,
        "resources": resources,
        "parameters": parameters,
        "environment": environment,
        "pending": pending,
        "order": list(built.order),
        "execution": _execution(parsed),
    }
    if parsed.report is not None:
        body["report"] = {"status": "pending", **parsed.report}
    for node in nodes:
        names = [case["native"] for case in body["cases"]
                 if case.get("native") and case["variants"][0]["target"] == node["path"]]
        if names:
            ports = {i["port"]: i for i in node["inputs"]}
            if ports["tests"].get("value") != [] or "select" in ports:
                raise VerificationError([Diagnostic("select.invalid",
                    "Leave tests empty and omit select for a per-case pytest target.", None)])
            ports["tests"]["value"] = names
            node["inputs"].append({"port": "select", "origin": "literal", "value": True})
            if "allow_skips" in ports:
                allowed = ports["allow_skips"]["value"]
                ports["allow_skips"]["value"] = {k: allowed[k] for k in names if k in allowed}
    features = _features(parsed, chosen)
    if features:
        body["features"] = features
    feature_sets = _feature_sets(parsed, features)
    if feature_sets:
        body["feature_sets"] = feature_sets
    return body


def _input_dict(name, tree, defaulted, token_path) -> dict:
    """Serialize one input without dropping literals that sit beside references.

    A pure reference stays ``origin: reference`` with only ``ref``. A tree
    keeps its original structure in ``value``. Reference slots are objects
    ``{"$ref": ...}``, so a real null is distinct and survives a JSON round
    trip. Substituting those slots recovers the arguments from the draft.
    """
    if defaulted or (isinstance(tree, dict) and tree.get("k") == "value" and tree.get("origin") == "default"):
        return {"port": name, "origin": "default", "value": tree["v"]}
    refs = _bindings(tree, "", token_path)
    if len(refs) == 1 and refs[0][0] == "" and _single_ref(tree):
        return {"port": name, "origin": "reference", "ref": refs[0][1]}
    row = {"port": name, "origin": "literal", "value": _concrete(tree, token_path)}
    if refs:
        row["bindings"] = [{"pointer": pointer, "ref": ref} for pointer, ref in refs]
    return row


def _single_ref(node) -> bool:
    return isinstance(node, dict) and node.get("k") in {"ref", "resource"}


def _bindings(node, pointer, token_path) -> list[tuple[str, str]]:
    if not isinstance(node, dict):
        return []
    if node["k"] == "ref":
        path = token_path.get(node["token"], node.get("template", node["token"]))
        return [(pointer, f"{path}.{node['port']}")]
    if node["k"] == "resource":
        return [(pointer, f"inputs.{node['id']}")]
    if node["k"] == "list":
        found = []
        for index, item in enumerate(node["items"]):
            found.extend(_bindings(item, f"{pointer}/{index}", token_path))
        return found
    if node["k"] == "object":
        found = []
        for key, item in node["items"]:
            found.extend(_bindings(item, f"{pointer}/{key.replace('~', '~0').replace('/', '~1')}", token_path))
        return found
    return []


def _concrete(node, token_path=None):
    if node["k"] == "value":
        return node["v"]
    if node["k"] == "ref":
        path = (token_path or {}).get(node["token"], node.get("template", node["token"]))
        return {"$ref": f"{path}.{node['port']}"}
    if node["k"] == "resource":
        return {"$ref": f"inputs.{node['id']}"}
    if node["k"] == "list":
        return [_concrete(item, token_path) for item in node["items"]]
    if node["k"] == "object":
        return {key: _concrete(item, token_path) for key, item in node["items"]}
    if node["k"] == "unresolved":
        return {"$unresolved": node.get("name", "")}
    return {"$unresolved": node.get("k", "")}


def _needs_by_token(parsed, built) -> dict[str, list[str]]:
    found = {instance.token: set() for instance in built.instances.values()}
    variant_index = _by_variant(built)
    for edge in parsed.graph.edges:
        if edge.kind != "control":
            continue
        for templates in variant_index.values():
            target = templates.get(edge.target)
            source = templates.get(edge.source)
            if target is None or source is None:
                continue
            found[target.token].add(source.display)
    return {token: sorted(names) for token, names in found.items()}


def _edges(parsed, built, token_path) -> list[dict]:
    del token_path
    rows = []
    seen = set()
    index = _by_variant(built)
    for edge in parsed.graph.edges:
        for variant_id, templates in index.items():
            source = templates.get(edge.source)
            instance = templates.get(edge.target)
            if source is None or instance is None:
                continue
            row = {
                "kind": edge.kind,
                "source": source.display,
                "target": instance.display,
            }
            if edge.kind == "data":
                row["ports"] = {"source": edge.source_port, "target": edge.target_port}
            if edge.pointer:
                row["pointer"] = edge.pointer
            if edge.via:
                boundary = built.boundary_binding.get((edge.via, variant_id))
                row["via"] = boundary.display if boundary is not None and boundary.display else edge.via
            if edge.location is not None:
                row["location"] = edge.location.to_dict()
            key = (
                row["kind"], row["source"], row["target"],
                edge.source_port, edge.target_port, edge.pointer, row.get("via", ""),
            )
            if key in seen:
                continue
            seen.add(key)
            rows.append(row)
    rows.sort(key=lambda item: (
        item["target"],
        item.get("ports", {}).get("target", ""),
        item.get("pointer", ""),
        item["source"],
        item.get("ports", {}).get("source", ""),
        item["kind"],
        item.get("via", ""),
    ))
    return rows


def _tools(parsed, built):
    reasons: dict[str, list] = {}
    for instance in built.instances.values():
        for slot, tool in instance.uses.items():
            reasons.setdefault(tool, []).append({"node": instance.display, "slot": slot})
    for boundary in built.boundaries.values():
        for slot, tool in boundary.uses.items():
            reasons.setdefault(tool, []).append({"node": boundary.display or boundary.template, "slot": slot})
    ordered = []
    if parsed.subject["id"] in reasons:
        ordered.append(parsed.subject["id"])
    for name in parsed.tool_order:
        if name in reasons and name not in ordered:
            ordered.append(name)
    for name in reasons:
        if name not in ordered:
            ordered.append(name)
    tools = []
    for name in ordered:
        if name == parsed.subject["id"]:
            body = parsed.subject
            role = body.get("role", "subject")
        else:
            body = parsed.tools[name]
            role = body.get("role", "tool")
        item = {
            "id": name,
            "role": role,
            "kind": body["kind"],
            "name": body["name"],
            "status": "pending",
            "reasons": reasons[name],
        }
        for key in ("module", "entry", "package", "version", "input"):
            if key in body:
                item[key] = body[key]
        tools.append(item)
    return tools, reasons


def _resources(parsed, built, token_path):
    reasons: dict[str, list] = {}
    for instance in built.instances.values():
        for name, tree, _default in instance.tree:
            for pointer, ref in _bindings(tree, "", token_path):
                if ref.startswith("inputs."):
                    reasons.setdefault(ref.split(".", 1)[1], []).append({
                        "node": instance.display, "port": name, "pointer": pointer,
                    })
    for archive_name, body in [(parsed.subject["id"], parsed.subject), *parsed.tools.items()]:
        if body.get("kind") == "archive" and archive_name in {item["id"] for item in _tools(parsed, built)[0]}:
            reasons.setdefault(body["input"], []).append({"node": archive_name, "port": "input"})
    rows = []
    for name in parsed.resource_order:
        if name not in reasons:
            continue
        resource = parsed.resources[name]
        item = {
            "id": name,
            "form": resource.form,
            "kind": resource.kind,
            "content": "pending",
            "reasons": reasons[name],
            resource.form: resource.locator,
        }
        if resource.media_type:
            item["media_type"] = resource.media_type
        if resource.sha256:
            item["sha256"] = resource.sha256
        if resource.unpack:
            item["unpack"] = True
        for key in ("license", "size"):
            if key in resource.declared:
                item[key] = resource.declared[key]
        rows.append(item)
    return rows, reasons


def _parameters(parsed, built, token_path) -> list:
    reasons: dict[str, list] = {}
    for instance in built.instances.values():
        for name in dict.fromkeys(instance.reads["parameters"]):
            reasons.setdefault(name, []).append({"node": instance.display})
    rows = []
    for name in parsed.parameter_order:
        if name not in reasons:
            continue
        rows.append({"id": name, "value": parsed.parameters[name], "reasons": reasons[name]})
    return rows


def _environment(parsed, software_ids: list[str]) -> dict:
    body = {"status": "pending", "reasons": list(software_ids)}
    if not parsed.environment:
        body["form"] = "unspecified"
        return body
    if "recipe" in parsed.environment:
        body["form"] = "recipe"
        body["recipe"] = parsed.environment["recipe"]
        if "revision" in parsed.environment:
            body["revision"] = parsed.environment["revision"]
        return body
    body["form"] = "inline"
    for key, value in parsed.environment.items():
        body[key] = value
    return body


def _execution(parsed) -> dict:
    raw = parsed.execution
    body = {
        "require": raw.get("require", "passed"),
        "place": raw.get("place", "local"),
        "status": "pending",
    }
    for key in ("max_concurrency", "timeout_seconds", "retries", "executors", "resources"):
        if key in raw:
            body[key] = raw[key]
    return body


def _cases(parsed, chosen, variants, built) -> list:
    # Preserve the actual closure, including shared predecessors. Instance
    # display suffixes are not a reversible encoding of matrix coordinates.
    instances = {}
    for bindings in (built.binding, built.boundary_binding):
        for (path, variant_id), instance in bindings.items():
            instances.setdefault(variant_id, {})[path] = instance.display
    rows = []
    for case_id in chosen:
        case = parsed.cases[case_id]
        group = [item for item in variants if item.case_id == case_id]
        case_variants = []
        for variant in group:
            bound = instances[variant.id]
            matrix = variant.matrix_map()
            entry = {
                "key": variant_key(matrix, variant.repeat_index, variant.repeat_count > 1),
                "repeat": variant.repeat_index,
                "instances": bound,
                "target": bound[case.target],
                "observe": [
                    _observation(name, expr, spec, bound[expr.name])
                    for name, expr, spec in case.observe
                ],
                "evidence": [
                    {"ref": f"{bound[expr.name]}.{expr.port}"}
                    for expr in case.evidence
                    if expr.namespace == "port"
                ],
            }
            if matrix:
                entry["matrix"] = matrix
            case_variants.append(entry)
        row = {
            "id": case.id,
            "title": case.title,
            "target": case.target,
            "variants": case_variants,
            "observe": [
                _observation(name, expr, spec, expr.name if expr.namespace == "port" else "")
                for name, expr, spec in case.observe
            ],
            "evidence": [
                {"ref": f"{expr.name}.{expr.port}"}
                for expr in case.evidence
                if expr.namespace == "port"
            ],
        }
        for key in ("description", "tags", "feature", "criteria", "owner", "skip_allow", "native"):
            if key in case.raw:
                row[key] = case.raw[key]
        rows.append(row)
    return rows


def _observation(name, expr, spec, shown: str) -> dict:
    item = {"name": name, "from": f"{shown}.{expr.port}" if expr.namespace == "port" and shown else ""}
    for key in ("pointer", "uncertainty_pointer", "unit", "compare"):
        if key in spec:
            item[key] = spec[key]
    # Only two bounds need a combination. A single bound keeps its original
    # representation and therefore its reviewed scope digest.
    rule = item.get("compare")
    if isinstance(rule, dict) and "abs" in rule and "rel" in rule:
        item["compare"] = {"combine": "any", **rule}
    return item


def _calls(parsed, built) -> list:
    selected = set()
    for instance in built.instances.values():
        selected.add(instance.template.split("/", 1)[0])
    rows = []
    for call_id in parsed.graph.top_order:
        if call_id not in selected:
            continue
        kind = parsed.graph.top_kind.get(call_id)
        node = parsed.graph.leaves.get(call_id) or parsed.graph.boundaries.get(call_id)
        if node is None:
            continue
        row = {
            "id": call_id,
            "path": call_id,
            "type": node.call.type_name,
            "composite": kind == "boundary",
        }
        if node.call.location is not None:
            row["location"] = node.call.location.to_dict()
        rows.append(row)
    return rows


def _boundaries(parsed, built, token_path) -> list:
    rows = []
    ordered = sorted(built.boundaries.values(), key=lambda item: item.display or item.template)
    for instance in ordered:
        boundary = parsed.graph.boundaries[instance.template]
        row = {
            "path": instance.display or instance.template,
            "module": boundary.module.name,
            "revision": boundary.module.revision,
            "source": boundary.module.path,
            "digest": boundary.module.digest,
            "inputs": [_input_dict(name, tree, defaulted, token_path) for name, tree, defaulted in instance.inputs],
            "uses": [
                {"slot": slot, "tool": tool, "capability": boundary.module.tools[slot].capability, "status": "pending"}
                for slot, tool in instance.uses.items()
                if slot in boundary.module.tools
            ],
        }
        if boundary.call.location is not None:
            row["location"] = boundary.call.location.to_dict()
        if boundary.resources:
            row["resources"] = boundary.resources
        if boundary.call.exclusive:
            row["exclusive"] = list(boundary.call.exclusive)
        if boundary.call.timeout_seconds is not None:
            row["timeout_seconds"] = boundary.call.timeout_seconds
        if boundary.call.retries is not None:
            row["retries"] = boundary.call.retries
        if boundary.call.reuse is not None:
            row["reuse"] = boundary.call.reuse
        elif any(c.specialization and c.reuse for c in boundary.module.calls.values()):
            row["reuse"] = True
        rows.append(row)
    return rows


def _output_maps(parsed, built) -> list:
    exports = set()
    for (path, variant_id), instance in built.boundary_binding.items():
        for port, (leaf_path, leaf_port) in parsed.graph.boundaries[path].exports.items():
            leaf = built.binding[(leaf_path, variant_id)]
            exports.add((instance.display, port, leaf.display, leaf_port))
    return [
        {"boundary": boundary, "port": port, "source": source, "source_port": source_port}
        for boundary, port, source, source_port in sorted(exports)
    ]


def _features(parsed, chosen) -> list:
    selected = set(chosen)
    rows = []
    for name, feature in parsed.features.items():
        cases = [case_id for case_id in feature["cases"] if case_id in selected]
        if not cases:
            continue
        row = {"id": name, "title": feature["title"], "cases": cases, "status": "pending"}
        for key in ("required_outputs", "gates"):
            if key in feature:
                row[key] = feature[key]
        rows.append(row)
    return rows


def _feature_sets(parsed, features: list) -> list:
    visible = {item["id"] for item in features}
    rows = []
    for name, members in parsed.feature_sets.items():
        kept = [item for item in members if item in visible]
        if kept:
            rows.append({"id": name, "features": kept, "status": "pending"})
    return rows


def _template_order(graph) -> list[str]:
    preds = {path: set() for path in graph.leaves}
    succ = {path: set() for path in graph.leaves}
    for edge in graph.edges:
        if edge.source in preds and edge.target in preds and edge.source != edge.target:
            preds[edge.target].add(edge.source)
            succ[edge.source].add(edge.target)
    ready = sorted(path for path, need in preds.items() if not need)
    order = []
    while ready:
        path = ready.pop(0)
        order.append(path)
        nxt = []
        for item in sorted(succ[path]):
            preds[item].discard(path)
            if not preds[item]:
                nxt.append(item)
        ready.extend(nxt)
        ready.sort()
    for path in graph.leaves:
        if path not in order:
            order.append(path)
    return order


def _schedule(paths: list[str]) -> list[str]:
    return paths


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _seal(document: dict, schema_name: str) -> dict:
    payload = {key: value for key, value in document.items() if key != "digest"}
    document = dict(document)
    document["digest"] = hashlib.sha256(_canonical(payload).encode()).hexdigest()
    if schema_name == "plan-draft":
        problems = audit_plan(document)
    elif schema_name == "playlist-draft":
        problems = audit_playlist(document)
    else:
        problems = []
    if problems:
        from .errors import Diagnostic, Location
        raise VerificationError([Diagnostic(
            "plan.internal",
            "Plan draft failed its own schema: " + "; ".join(problems[:8]),
            Location(document.get("source", {}).get("path", "plan"), 1, 1),
        )])
    return document


def _fault(message: str):
    from .errors import Diagnostic, Location
    return Diagnostic("plan.internal", message, Location("plan", 1, 1))
