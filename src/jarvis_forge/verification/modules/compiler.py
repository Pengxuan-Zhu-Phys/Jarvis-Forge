"""Expand module calls into a leaf graph.

Data edges come from references. Control edges come from ``needs`` and from
the rule that a public boundary completes before any external consumer reads
it. Names of projects, functions and analyses are ordinary strings.
Jarvis-Books Docs/Jarvis-Forge/MODULE_DESIGN.md sections 4 and 5.
"""

from __future__ import annotations

import json

from ..errors import Diagnostics, Location, VerificationError
from ..exprs import walk_refs
from ..model import Boundary, Edge, Graph, Leaf, Limits, Port
from ..modules.foreach import Expansion
from ..modules.ports import assignable, resource_port, value_problems
from ..modules.registry import Registry
from ..scope import bind_inputs, follow_tool, formal_source, parent_scope


def build_graph(calls: dict, registry: Registry, diagnostics: Diagnostics, limits: Limits, *,
                cases: list, parameters: dict, resources: dict, tool_ids: set[str]) -> Graph:
    builder = _Builder(calls, registry, diagnostics, limits, cases, parameters, resources, tool_ids)
    return builder.build()


class _Builder:
    def __init__(self, calls, registry, diagnostics, limits, cases, parameters, resources, tool_ids):
        self.calls = calls
        self.registry = registry
        self.diagnostics = diagnostics
        self.limits = limits
        self.cases = cases
        self.resources = resources
        self.tool_ids = tool_ids
        self.leaves: dict[str, Leaf] = {}
        self.boundaries: dict[str, Boundary] = {}
        self.edges: list[Edge] = []
        self.scopes: dict[str, dict] = {}
        self.matrix_sites: list[tuple[str, str, Port, Location | None]] = []
        self.halted = False
        self.expansion = Expansion(parameters, limits)

    def build(self) -> Graph:
        try:
            top = self._expand(self.calls, self.registry, "", 0, {}, {}, (), None)
        except VerificationError as exc:
            self.diagnostics.extend(exc)
            return self._make_graph({})
        self.scopes[""] = top
        if self.halted:
            return self._make_graph(top)
        self._typecheck_scope("", top, {}, {}, None)
        for path, boundary in self.boundaries.items():
            self._check_exports(boundary)
        self._control_edges()
        self._fill_entries()
        self._check_forwarded_tools()
        self._cycles()
        graph = self._make_graph(top)
        self._unreachable(graph)
        self._matrix(graph)
        self._observations(graph)
        return graph

    def _make_graph(self, top) -> Graph:
        return Graph(
            leaves=self.leaves,
            boundaries=self.boundaries,
            edges=self.edges,
            top_order=tuple(self.calls),
            top_kind={name: kind for name, (kind, _node) in top.items()},
            reverse=_reverse(self.edges),
        )

    def _expand(self, calls, registry: Registry, prefix: str, depth: int, formals, formal_ports,
                forwards: tuple, owner: object, parents=()):
        if self.halted:
            return {}
        calls = self.expansion.lower(calls, parents, self._public_references(owner))
        if owner is None:
            self.calls = calls
        nodes = {}
        for call_id, call in calls.items():
            if self.halted:
                break
            resolved = registry.resolve_type(call.type_name)
            path = f"{prefix}/{call_id}" if prefix else call_id
            where = call.location
            if resolved is None:
                self.diagnostics.add("graph.unknown-call", f"Unknown module type {call.type_name!r}.", where)
                continue
            kind, left, right = resolved
            if call.specialization:
                right = call.specialization
            elif kind == "leaf" and left.provider == "calculator":
                self.diagnostics.add("graph.private", "Import a Calculator recipe to use its steps.", where)
                continue
            if owner is not None:
                ports = right.inputs if kind == "leaf" else left.inputs
                call = bind_inputs(call, ports, formals, formal_ports)
            if kind == "leaf":
                if depth > self.limits.max_depth:
                    self.diagnostics.add("graph.limit", f"Expansion of {path} exceeds the depth limit.", where)
                    continue
                if len(self.leaves) >= self.limits.max_nodes:
                    self.diagnostics.add(
                        "graph.limit",
                        f"Expansion of {path} exceeds the node limit.",
                        where,
                    )
                    self.halted = True
                    break
                descriptor, capability = left, right
                self._check_binding(call, capability, owner, where)
                resources = _merge_resources(capability.resources, call.resources)
                leaf = Leaf(
                    path=path,
                    call=call,
                    capability=capability,
                    descriptor=descriptor,
                    depth=depth,
                    boundary=prefix,
                    resources=resources,
                    formals=formals,
                    formal_ports=formal_ports,
                    forwards=forwards,
                    slot_caps={name: slot.capability for name, slot in capability.tools.items()},
                )
                self.leaves[path] = leaf
                nodes[call_id] = ("leaf", leaf)
                self._literal_budget(call, where)
            else:
                module = left
                self._check_contract(call, module.inputs, (), module.location, where)
                self._check_composite_uses(call, module, where, owner)
                child = Registry(registry.root, self.diagnostics, registry.builtin, registry.limits)
                child.descriptors = dict(module.descriptors)
                child.modules = dict(module.modules)
                child._reserved = registry._reserved
                before = set(self.leaves)
                self._expand(
                    module.calls,
                    child,
                    path,
                    depth + 1,
                    call.inputs,
                    module.inputs,
                    forwards + (call.uses,),
                    module,
                    parents + ((call.inputs, module.inputs),),
                )
                if self.halted:
                    break
                owned = tuple(sorted(set(self.leaves) - before))
                boundary = Boundary(
                    path=path,
                    module=module,
                    call=call,
                    leaves=owned,
                    entries=(),
                    exports={},
                    depth=depth,
                    resources=call.resources,
                    formals=formals,
                    formal_ports=formal_ports,
                    forwards=forwards,
                )
                self.boundaries[path] = boundary
                nodes[call_id] = ("boundary", boundary)
        self.scopes[prefix] = nodes
        return nodes

    def _public_references(self, owner):
        if owner is not None:
            for name, (call, _port) in owner.output_from.items():
                yield call, owner.outputs[name].location
            return
        for case in self.cases:
            yield case.target, case.location
            for expr in case.evidence:
                yield expr.name, expr.location
            for _, expr, _ in case.observe:
                yield expr.name, expr.location

    def _check_binding(self, call, capability, owner, where):
        self._check_contract(call, capability.inputs, capability.one_of, capability.location, where)
        if owner is None:
            for slot, token in call.uses.items():
                if slot not in capability.tools:
                    self.diagnostics.add("graph.slot", f"Unknown tool slot {slot!r}.", where,
                                         related=[capability.location] if capability.location else [])
                elif token != "subject" and token not in self.tool_ids:
                    self.diagnostics.add("graph.slot", f"Unknown tool {token!r}.", where)
            for slot, tool in capability.tools.items():
                if tool.required and slot not in call.uses:
                    self.diagnostics.add(
                        "graph.slot",
                        f"Missing required tool slot {slot!r}.",
                        where,
                        related=[tool.location] if tool.location else [],
                    )
            return
        for slot, token in call.uses.items():
            tool = capability.tools.get(slot)
            formal = owner.tools.get(token)
            if tool is None:
                self.diagnostics.add("graph.slot", f"Unknown tool slot {slot!r}.", where,
                                     related=[capability.location] if capability.location else [])
                continue
            if formal is None:
                self.diagnostics.add(
                    "graph.slot",
                    f"Tool slot {slot!r} does not bind a formal slot of the composite module.",
                    where,
                    related=[owner.location] if owner.location else [],
                )
                continue
            if formal.capability != tool.capability:
                self.diagnostics.add(
                    "graph.slot",
                    f"Slot {slot!r} needs capability {tool.capability!r}, not {formal.capability!r}.",
                    where,
                    related=[item for item in (tool.location, formal.location) if item],
                )
        for slot, tool in capability.tools.items():
            if tool.required and slot not in call.uses:
                self.diagnostics.add(
                    "graph.slot",
                    f"Missing required tool slot {slot!r}.",
                    where,
                    related=[tool.location] if tool.location else [],
                )

    def _check_composite_uses(self, call, module, where, owner):
        for slot, token in call.uses.items():
            formal = module.tools.get(slot)
            if formal is None:
                self.diagnostics.add(
                    "graph.slot",
                    f"Unknown tool slot {slot!r}.",
                    where,
                    related=[module.location] if module.location else [],
                )
                continue
            if owner is None:
                if token != "subject" and token not in self.tool_ids:
                    self.diagnostics.add("graph.slot", f"Unknown tool {token!r}.", where)
            else:
                outer = owner.tools.get(token)
                if outer is None:
                    self.diagnostics.add(
                        "graph.slot",
                        f"Tool slot {slot!r} does not bind a formal slot of the enclosing module.",
                        where,
                        related=[owner.location] if owner.location else [],
                    )
                elif outer.capability != formal.capability:
                    self.diagnostics.add(
                        "graph.slot",
                        f"Slot {slot!r} needs capability {formal.capability!r}, not {outer.capability!r}.",
                        where,
                        related=[item for item in (formal.location, outer.location) if item],
                    )
        for slot, tool in module.tools.items():
            if tool.required and slot not in call.uses:
                self.diagnostics.add(
                    "graph.slot",
                    f"Missing required tool slot {slot!r}.",
                    where,
                    related=[tool.location] if tool.location else [],
                )

    def _check_contract(self, call, inputs, one_of, definition, where):
        """Required, unknown and exclusive inputs for a leaf or a composite call.

        An unknown key is reported on the call field. A missing required input
        is reported on the call and related to the port definition. A default
        is not invented here; evaluation applies it only when the key is absent.
        """
        provided = set(call.inputs)
        covered: set[str] = set()
        if one_of:
            satisfied = []
            for group in one_of:
                names = set(group)
                covered |= names
                if names <= provided:
                    satisfied.append(group)
                elif names & provided:
                    self.diagnostics.add(
                        "graph.exclusive",
                        f"Exclusive inputs {sorted(names)} must be supplied together.",
                        where,
                    )
            if len(satisfied) != 1:
                self.diagnostics.add(
                    "graph.exclusive",
                    "Exactly one exclusive input group must be present.",
                    where,
                    related=[definition] if definition else [],
                )
        for name, expr in call.inputs.items():
            if name not in inputs:
                self.diagnostics.add(
                    "graph.unknown-port",
                    f"Unknown input {name!r}.",
                    expr.location or where,
                    related=[definition] if definition else [],
                )
        for name, port in inputs.items():
            if name in covered or name in provided:
                continue
            if port.required and not port.has_default:
                self.diagnostics.add(
                    "graph.type",
                    f"Missing required input {name!r}.",
                    where,
                    related=[port.location] if port.location else ([definition] if definition else []),
                )

    def _typecheck_scope(self, prefix: str, nodes: dict, formals, formal_ports, parent_prefix):
        for call_id, (kind, node) in nodes.items():
            if kind == "leaf":
                self._typecheck_leaf(node, nodes, formals, formal_ports, parent_prefix)
            else:
                self._typecheck_scope(node.path, self.scopes.get(node.path, {}), node.call.inputs,
                                      node.module.inputs, prefix)
                for key, expr in node.call.inputs.items():
                    port = node.module.inputs.get(key)
                    if port is None:
                        continue
                    # Call inputs are written in this module, so formals resolve here.
                    self._check_expr(
                        expr, port, nodes, formals, formal_ports, prefix,
                        node.call.id if prefix == "" else prefix,
                    )

    def _typecheck_leaf(self, leaf: Leaf, nodes, formals, formal_ports, parent_prefix):
        for name, expr in leaf.call.inputs.items():
            port = leaf.capability.inputs.get(name)
            if port is None:
                continue
            # Matrix axes are owned by the top-level call that introduced them.
            top = leaf.path.split("/")[0]
            self._check_expr(expr, port, nodes, leaf.formals, leaf.formal_ports, leaf.boundary, top)

    def _check_expr(self, expr, port: Port, nodes, formals, formal_ports, formal_scope: str,
                    matrix_owner: str):
        if expr.kind == "literal":
            self._report(value_problems(expr.value, port, parameter=expr.namespace == "parameter"),
                         expr.location, port.location)
            return
        if expr.kind == "list":
            if port.type not in {"array", "json"}:
                self.diagnostics.add("graph.type", f"A list is not assignable to {port.type}.", expr.location,
                                     related=[port.location] if port.location else [])
                return
            item_port = port.items if port.type == "array" and port.items is not None else Port("json")
            for item in expr.items:
                self._check_expr(item, item_port, nodes, formals, formal_ports, formal_scope, matrix_owner)
            return
        if expr.kind == "object":
            if port.type == "json":
                for _key, item in expr.items:
                    self._check_expr(item, Port("json"), nodes, formals, formal_ports, formal_scope, matrix_owner)
                return
            if port.type != "object":
                self.diagnostics.add("graph.type", f"An object is not assignable to {port.type}.", expr.location,
                                     related=[port.location] if port.location else [])
                return
            seen = set()
            for key, item in expr.items:
                seen.add(key)
                child = port.properties.get(key)
                if child is None:
                    if not port.open:
                        self.diagnostics.add("graph.type", f"Unexpected property {key!r}.", item.location,
                                             related=[port.location] if port.location else [])
                    else:
                        self._check_expr(item, Port("json"), nodes, formals, formal_ports, formal_scope, matrix_owner)
                    continue
                self._check_expr(item, child, nodes, formals, formal_ports, formal_scope, matrix_owner)
            for name in port.required_properties:
                if name not in seen:
                    self.diagnostics.add("graph.type", f"Missing property {name!r}.", expr.location,
                                         related=[port.location] if port.location else [])
            return
        if expr.namespace == "resource":
            resource = self.resources.get(expr.name)
            if resource is None:
                self.diagnostics.add("reference.invalid", f"Unknown resource {expr.name!r}.", expr.location)
                return
            producer = resource_port(resource.kind, resource.media_type, resource.location)
            self._report(assignable(producer, port), expr.location, port.location, resource.location)
            return
        if expr.namespace == "repeat":
            producer = Port(type="integer", has_minimum=True, minimum=1, location=expr.location)
            self._report(assignable(producer, port), expr.location, port.location)
            return
        if expr.namespace == "matrix":
            self.matrix_sites.append((matrix_owner, expr.name, port, expr.location))
            return
        if expr.namespace == "formal":
            self._check_formal(expr, port, formal_ports, formal_scope, matrix_owner)
            return
        if expr.namespace == "port":
            produced = self._resolve_output(nodes, expr.name, expr.port, expr.location)
            if produced is None:
                return
            producer, leaf_path, leaf_port, via = produced
            self._report(assignable(producer, port), expr.location, port.location, producer.location)
            return
        self._wire_ref_edge(expr, port, nodes, formal_scope)

    def _check_formal(self, expr, port, formal_ports, formal_scope, matrix_owner):
        """Type one formal by the value its caller actually bound.

        The formal's own ``required`` flag means the caller may omit the key.
        It is not a missing output. A provided expression is checked again in
        the caller scope, and a default is checked as a present value. The
        same boundary is not read twice.
        """
        formal = (formal_ports or {}).get(expr.name)
        if formal is None:
            self.diagnostics.add("reference.invalid", f"Unknown formal input {expr.name!r}.", expr.location)
            return
        if not formal_scope:
            self.diagnostics.add(
                "reference.invalid",
                f"Formal input {expr.name!r} is not in scope.",
                expr.location,
            )
            return
        boundary = self.boundaries.get(formal_scope)
        if boundary is None:
            self.diagnostics.add(
                "reference.invalid",
                f"Formal input {expr.name!r} is not in scope.",
                expr.location,
            )
            return
        parent = parent_scope(formal_scope)
        if parent == formal_scope:
            self.diagnostics.add(
                "reference.invalid",
                f"Formal input {expr.name!r} is not in scope.",
                expr.location,
            )
            return
        kind, source = formal_source(boundary, expr.name)
        if kind == "expr":
            nodes, formals, ports = self._caller_binding(parent)
            self._check_expr(source, port, nodes, formals, ports, parent, matrix_owner)
            return
        if kind == "default":
            self._report(value_problems(source, port), expr.location, port.location, formal.location)
            return
        related = [formal.location] if formal.location else []
        if kind == "absent":
            message = f"Formal input {expr.name!r} is not provided and has no default."
        else:
            message = f"Unknown formal input {expr.name!r}."
        self.diagnostics.add("reference.invalid", message, expr.location, related=related)

    def _caller_binding(self, scope: str):
        nodes = self.scopes.get(scope, {})
        boundary = self.boundaries.get(scope) if scope else None
        if boundary is None:
            return nodes, {}, {}
        return nodes, boundary.call.inputs, boundary.module.inputs

    def _wire_ref_edge(self, expr, port, nodes, via):
        return None

    def _resolve_output(self, nodes, call_id: str, port_name: str, where: Location | None):
        found = nodes.get(call_id)
        if found is None:
            self.diagnostics.add("graph.unknown-call", f"Unknown call {call_id!r}.", where)
            return None
        kind, node = found
        if kind == "leaf":
            port = node.capability.outputs.get(port_name)
            if port is None:
                self.diagnostics.add(
                    "graph.unknown-port",
                    f"Unknown output {call_id}.{port_name}.",
                    where,
                    related=[node.capability.location] if node.capability.location else [],
                )
                return None
            return port, node.path, port_name, ""
        port = node.module.outputs.get(port_name)
        if port is None:
            self.diagnostics.add(
                "graph.unknown-port",
                f"Unknown output {call_id}.{port_name}.",
                where,
                related=[node.module.location] if node.module.location else [],
            )
            return None
        terminal = self._terminal(node, port_name, where)
        if terminal is None:
            return None
        return port, terminal[0], terminal[1], node.path

    def _terminal(self, boundary: Boundary, port_name: str, where: Location | None):
        mapped = boundary.module.output_from.get(port_name)
        if mapped is None:
            self.diagnostics.add("graph.unknown-port", f"Output {port_name!r} is not forwarded.", where)
            return None
        child_id, child_port = mapped
        child = self.scopes.get(boundary.path, {}).get(child_id)
        if child is None:
            self.diagnostics.add("graph.unknown-call", f"Output {port_name!r} forwards unknown call {child_id!r}.", where)
            return None
        kind, node = child
        if kind == "leaf":
            if child_port not in node.capability.outputs:
                self.diagnostics.add("graph.unknown-port", f"Unknown output {child_id}.{child_port}.", where,
                                     related=[node.call.location] if node.call.location else [])
                return None
            boundary.exports[port_name] = (node.path, child_port)
            return node.path, child_port
        if child_port not in node.module.outputs:
            self.diagnostics.add("graph.unknown-port", f"Unknown output {child_id}.{child_port}.", where)
            return None
        found = self._terminal(node, child_port, where)
        if found is not None:
            boundary.exports[port_name] = found
        return found

    def _check_exports(self, boundary: Boundary):
        for name, port in boundary.module.outputs.items():
            if name not in boundary.exports:
                self._terminal(boundary, name, port.location)
            exported = boundary.exports.get(name)
            if exported is None:
                continue
            leaf = self.leaves.get(exported[0])
            if leaf is None:
                continue
            producer = leaf.capability.outputs.get(exported[1])
            if producer is not None:
                self._report(assignable(producer, port), port.location, producer.location)

    def _report(self, problems, location, *related):
        extra = [item for item in related if item is not None]
        for code, message in problems:
            text = message[0].upper() + message[1:] if message else message
            if not text.endswith("."):
                text += "."
            self.diagnostics.add(code, text, location, related=extra)

    def _literal_budget(self, call, where):
        for expr in call.inputs.values():
            for ref in _literals(expr):
                try:
                    size = len(json.dumps(ref, sort_keys=True, separators=(",", ":"), allow_nan=False).encode())
                except (TypeError, ValueError):
                    continue
                if size > self.limits.max_literal:
                    self.diagnostics.add("graph.limit", "An input literal exceeds the size limit.", where)
                    return

    def _control_edges(self):
        # Data edges are recorded first. A call that needs itself is a cycle
        # before expansion, and the self-edge stays in the graph so the cycle
        # check still sees it. The scheduler never receives that edge because
        # compilation stops on the diagnostic.
        self._wire_all()
        for prefix, nodes in self.scopes.items():
            for call_id, (kind, node) in nodes.items():
                call = node.call
                if call_id in call.needs:
                    self.diagnostics.add(
                        "graph.cycle",
                        f"Dependency cycle: {node.path} -> {node.path}.",
                        call.location,
                    )
                for need in call.needs:
                    needed = nodes.get(need)
                    if needed is None:
                        self.diagnostics.add("graph.unknown-call", f"Unknown need {need!r}.", call.location)
                        continue
                    sources = _members(needed, self.leaves)
                    if kind == "leaf":
                        targets = [node.path]
                    else:
                        targets = list(self._entries_of(node))
                    for source in sources:
                        for target in targets:
                            self.edges.append(Edge(
                                "control", source, target, via=node.path if kind == "boundary" else "",
                                location=call.location,
                            ))

    def _wire_all(self):
        for leaf in self.leaves.values():
            nodes = self.scopes.get(leaf.boundary, {})
            for name, expr in leaf.call.inputs.items():
                port = leaf.capability.inputs.get(name)
                if port is None:
                    continue
                self._wire(expr, leaf.path, "", nodes, "", name, leaf.boundary)

    def _wire(self, expr, consumer: str, pointer: str, nodes, via: str, target_port: str, formal_scope: str):
        if expr.kind == "list":
            for index, item in enumerate(expr.items):
                self._wire(item, consumer, f"{pointer}/{index}", nodes, via, target_port, formal_scope)
            return
        if expr.kind == "object":
            for key, item in expr.items:
                escaped = key.replace("~", "~0").replace("/", "~1")
                self._wire(item, consumer, f"{pointer}/{escaped}", nodes, via, target_port, formal_scope)
            return
        if expr.kind != "ref":
            return
        if expr.namespace == "formal":
            self._wire_formal(expr, consumer, pointer, target_port, formal_scope)
            return
        if expr.namespace != "port":
            return
        produced = self._resolve_output(nodes, expr.name, expr.port, expr.location)
        if produced is None:
            return
        _port, leaf_path, leaf_port, crossed = produced
        edge_via = crossed or via
        self.edges.append(Edge(
            "data", leaf_path, consumer, leaf_port, target_port, pointer, edge_via, expr.location,
        ))
        if crossed:
            boundary = self.boundaries.get(crossed)
            if boundary is not None:
                for sibling in boundary.leaves:
                    if sibling == leaf_path:
                        continue
                    self.edges.append(Edge(
                        "control", sibling, consumer, via=crossed, location=expr.location,
                    ))

    def _wire_formal(self, expr, consumer, pointer, target_port, formal_scope):
        """Resolve one formal on the enclosing boundary, then walk outward.

        The same boundary is not consulted again. Each step replaces ``via``
        with the boundary just left, so the recorded edge names the outermost
        boundary that was crossed. A missing source is unresolved, never null.
        """
        boundary = self.boundaries.get(formal_scope)
        if boundary is None:
            return
        kind, source = formal_source(boundary, expr.name)
        if kind == "expr":
            parent = parent_scope(formal_scope)
            self._wire(
                source, consumer, pointer, self.scopes.get(parent, {}),
                formal_scope, target_port, parent,
            )

    def _entries_of(self, boundary: Boundary) -> list[str]:
        inside = set(boundary.leaves)
        targeted = {
            edge.target for edge in self.edges
            if edge.target in inside and edge.source in inside
        }
        return sorted(inside - targeted)

    def _fill_entries(self):
        for boundary in self.boundaries.values():
            boundary.entries = tuple(self._entries_of(boundary))

    def _check_forwarded_tools(self):
        """A required slot forwarded from an omitted formal is unbound.

        The formal name is not resolved against the record's tools. A tool
        with the same id does not fill the gap.
        """
        for leaf in self.leaves.values():
            self._check_tool_chain(leaf.call, leaf.capability.tools, leaf.forwards, leaf.boundary)
        for boundary in self.boundaries.values():
            self._check_tool_chain(
                boundary.call, boundary.module.tools, boundary.forwards, parent_scope(boundary.path),
            )

    def _check_tool_chain(self, call, tools, forwards, owner_path: str):
        for slot, token in call.uses.items():
            spec = tools.get(slot)
            if spec is None or not spec.required:
                continue
            status, resolved = follow_tool(token, forwards)
            if status != "absent":
                continue
            related = [spec.location] if spec.location else []
            formal = self._formal_tool(owner_path, resolved)
            if formal is not None and formal.location is not None:
                related.append(formal.location)
            self.diagnostics.add(
                "graph.slot",
                f"Missing required tool slot {slot!r}; formal slot {resolved!r} is not bound.",
                call.location,
                related=related,
            )

    def _formal_tool(self, path: str, name: str):
        while path:
            boundary = self.boundaries.get(path)
            if boundary is None:
                break
            slot = boundary.module.tools.get(name)
            if slot is not None:
                return slot
            path = parent_scope(path)
        return None

    def _cycles(self):
        """Iterative depth-first search. A long chain must not use the call stack."""
        adjacency: dict[str, list] = {path: [] for path in self.leaves}
        for edge in self.edges:
            if edge.source in adjacency and edge.target in adjacency:
                adjacency[edge.source].append(edge)
        color = {path: 0 for path in self.leaves}
        for start in sorted(self.leaves):
            if color[start] != 0:
                continue
            stack = [start]
            cursor = {start: 0}
            color[start] = 1
            while stack:
                path = stack[-1]
                edges = adjacency[path]
                index = cursor[path]
                if index >= len(edges):
                    color[path] = 2
                    stack.pop()
                    continue
                cursor[path] = index + 1
                edge = edges[index]
                target = edge.target
                if color.get(target) == 1:
                    loop = stack[stack.index(target):] + [target]
                    self.diagnostics.add(
                        "graph.cycle",
                        f"Dependency cycle: {' -> '.join(loop)}.",
                        edge.location,
                    )
                    continue
                if color.get(target) == 0:
                    color[target] = 1
                    cursor[target] = 0
                    stack.append(target)

    def _unreachable(self, graph: Graph):
        if not self.cases:
            return
        reachable = set()
        for case in self.cases:
            reachable |= _leaf_closure(graph, {case.target})
        for call_id, kind in graph.top_kind.items():
            members = _top_members(graph, call_id)
            if members and not members & reachable:
                node = graph.boundaries.get(call_id) or graph.leaves.get(call_id)
                where = node.call.location if node is not None else None
                self.diagnostics.add(
                    "graph.unreachable",
                    f"Call {call_id!r} is not a case target and nothing consumes it.",
                    where,
                )
        for boundary in graph.boundaries.values():
            export_leaves = {leaf for leaf, _port in boundary.exports.values()}
            if not export_leaves:
                continue
            seen = set()
            pending = list(export_leaves)
            reverse = graph.reverse
            while pending:
                path = pending.pop()
                if path in seen:
                    continue
                seen.add(path)
                for edge in reverse.get(path, []):
                    if edge.source in boundary.leaves:
                        pending.append(edge.source)
            for leaf in boundary.leaves:
                if leaf not in seen:
                    self.diagnostics.add(
                        "graph.unreachable",
                        f"Call {leaf!r} does not contribute to an exported output.",
                        self.leaves[leaf].call.location,
                    )

    def _matrix(self, graph: Graph):
        grouped: dict[tuple[str, str], list] = {}
        for owner, axis, port, where in self.matrix_sites:
            grouped.setdefault((owner, axis), []).append((port, where))
        for (owner, axis), sites in grouped.items():
            consumers = [case for case in self.cases if owner in _call_closure(graph, {case.target})]
            if not consumers:
                continue
            kinds = []
            for case in consumers:
                values = case.matrix.get(axis)
                if not values:
                    self.diagnostics.add(
                        "graph.type",
                        f"Case {case.id!r} uses {owner} but does not declare matrix axis {axis!r}.",
                        case.location,
                    )
                    continue
                element_kinds = {_json_kind(item) for item in values}
                if len(element_kinds) != 1:
                    self.diagnostics.add("graph.type", f"Matrix axis {axis!r} mixes value types.", case.location)
                    continue
                kinds.append(element_kinds.pop())
                for value in values:
                    for port, where in sites:
                        self._report(value_problems(value, port), where, port.location)
            if len(set(kinds)) > 1:
                self.diagnostics.add("graph.type", f"Matrix axis {axis!r} does not have one element type.", sites[0][1])

    def _observations(self, graph: Graph):
        from ..modules.ports import walk_pointer
        for case in self.cases:
            if case.target not in graph.top_kind and case.target not in self.calls:
                self.diagnostics.add("graph.unknown-call", f"Unknown case target {case.target!r}.", case.location)
            closure = _call_closure(graph, {case.target})
            for name, expr, spec in case.observe:
                self._observe_one(case, name, expr, spec, closure, walk_pointer)
            for expr in case.evidence:
                if expr.kind != "ref" or expr.namespace != "port":
                    self.diagnostics.add("reference.invalid", "Evidence must be one public port reference.", expr.location)
                    continue
                self._resolve_output(self.scopes.get("", {}), expr.name, expr.port, expr.location)
                if expr.name != case.target and expr.name not in closure:
                    self.diagnostics.add(
                        "graph.unreachable",
                        f"Evidence {expr.name}.{expr.port} is not produced by the case target or a predecessor.",
                        expr.location,
                    )

    def _observe_one(self, case, name, expr, spec, closure, walk_pointer):
        if expr.kind != "ref" or expr.namespace != "port":
            self.diagnostics.add("reference.invalid", f"Observation {name!r} must read one public port.", expr.location)
            return
        if expr.name != case.target and expr.name not in closure:
            self.diagnostics.add(
                "graph.unreachable",
                f"Observation {name!r} must come from the case target or one of its predecessors.",
                expr.location,
            )
        produced = self._resolve_output(self.scopes.get("", {}), expr.name, expr.port, expr.location)
        if produced is None:
            return
        port = produced[0]
        pointer = spec.get("pointer") or ""
        unit = spec.get("unit")
        if pointer:
            landed, reason = walk_pointer(port, pointer)
            if reason:
                self.diagnostics.add("reference.invalid", reason, expr.location, related=[port.location] if port.location else [])
            elif landed is not None and landed.unit and unit and landed.unit != unit:
                self.diagnostics.add("graph.unit", f"Observation unit {unit!r} is not {landed.unit!r}.", expr.location,
                                     related=[landed.location] if landed.location else [])
            if spec.get("uncertainty_pointer"):
                _landed, reason = walk_pointer(port, spec["uncertainty_pointer"])
                if reason:
                    self.diagnostics.add("reference.invalid", reason, expr.location)
        elif unit and port.unit and unit != port.unit:
            self.diagnostics.add("graph.unit", f"Observation unit {unit!r} is not {port.unit!r}.", expr.location,
                                 related=[port.location] if port.location else [])


def _merge_resources(base, override):
    if not base and not override:
        return None
    merged = dict(base or {})
    merged.update(override or {})
    return merged or None


def _literals(expr):
    if expr.kind == "literal":
        yield expr.value
    elif expr.kind == "list":
        for item in expr.items:
            yield from _literals(item)
    elif expr.kind == "object":
        for _key, item in expr.items:
            yield from _literals(item)


def _parent_scope(scope: str) -> str:
    if not scope or "/" not in scope:
        return ""
    return scope.rsplit("/", 1)[0]


def _consumer_path(builder, scope, port):
    return scope


def _consumer_from_port_check(builder, nodes):
    return None


def _members(node, leaves) -> list[str]:
    kind, value = node
    if kind == "leaf":
        return [value.path]
    return list(value.leaves)


def _top_members(graph: Graph, call_id: str) -> set[str]:
    boundary = graph.boundaries.get(call_id)
    if boundary is not None:
        return set(boundary.leaves)
    if call_id in graph.leaves:
        return {call_id}
    return set()


def _leaf_closure(graph: Graph, roots: set[str]) -> set[str]:
    pending = []
    for root in roots:
        pending.extend(_top_members(graph, root))
    seen = set()
    while pending:
        path = pending.pop()
        if path in seen or path not in graph.leaves:
            continue
        seen.add(path)
        for edge in graph.reverse.get(path, []):
            pending.append(edge.source)
        boundary = graph.leaves[path].boundary
        while boundary:
            node = graph.boundaries.get(boundary)
            if node is not None:
                pending.extend(node.leaves)
            if "/" not in boundary:
                break
            boundary = boundary.rsplit("/", 1)[0]
    return seen


def _call_closure(graph: Graph, roots: set[str]) -> set[str]:
    calls = {path.split("/", 1)[0] for path in _leaf_closure(graph, roots)}
    return calls | set(roots)


def _reverse(edges: list[Edge]) -> dict[str, list[Edge]]:
    reverse: dict[str, list[Edge]] = {}
    for edge in edges:
        reverse.setdefault(edge.target, []).append(edge)
    return reverse


def _json_kind(value: object) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return "other"
