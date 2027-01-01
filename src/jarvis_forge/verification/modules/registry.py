"""Load builtin capabilities, extension descriptors and composite modules.

Definitions are data. The compiler does not branch on a provider name or a
function name. Builtin names come from the packaged descriptor and cannot be
shadowed by an import alias. Jarvis-Books Docs/Jarvis-Forge/MODULE_DESIGN.md.
"""

from __future__ import annotations

from importlib.resources import files
import re

from ..errors import Diagnostics, Location, VerificationError
from ..exprs import locator, parse_expr, reserved_call, walk_refs
from ..model import CallSpec, Capability, CompositeModule, Descriptor, Limits, ToolSlot
from ..paths import reject_path
from ..schemaio import validate_document
from ..yamlutil import Document, load_yaml, load_yaml_bytes
from .ports import build_port


# Public, bundled extensions need no project-local copy of a descriptor.
# Private providers still require a recipe or an explicit pinned import.
_PUBLIC_PROVIDERS = frozenset({"events"})


_SCHEMA_ID = re.compile(
    r"^(?P<provider>[A-Za-z][A-Za-z0-9_-]*)\.(?P<name>[A-Za-z][A-Za-z0-9_-]*)/"
    r"(?P<revision>[A-Za-z0-9][A-Za-z0-9._-]*)$"
)


class Registry:
    """Descriptors and composite modules visible in one scope."""

    def __init__(self, root, diagnostics: Diagnostics, builtin: Descriptor | None = None,
                 limits: Limits | None = None):
        self.root = root
        self.diagnostics = diagnostics
        self.builtin = builtin
        self.limits = limits or Limits()
        self.descriptors: dict[str, Descriptor] = {}
        self.modules: dict[str, CompositeModule] = {}
        self._stack: list[str] = []
        self._reserved = _reserved_aliases(builtin)

    @classmethod
    def open(cls, root, diagnostics: Diagnostics) -> Registry:
        builtin = _load_builtin(diagnostics)
        return cls(root, diagnostics, builtin)

    def load_imports(self, imports: dict, document: Document, pointer: str):
        for alias, spec in imports.items():
            where = document.locate(f"{pointer}/{alias}")
            if alias in self._reserved or alias in self.descriptors or alias in self.modules:
                self.diagnostics.add(
                    "schema.invalid",
                    f"Import alias {alias!r} conflicts with a builtin or another import.",
                    where,
                )
                continue
            if "descriptor" in spec:
                self._load_descriptor(alias, spec, where)
            else:
                self._load_module(alias, spec, where)

    def resolve_type(self, type_name: str):
        """Return ``("leaf", descriptor, capability)`` or ``("composite", module)``."""
        if self.builtin is not None and type_name in self.builtin.capabilities:
            return "leaf", self.builtin, self.builtin.capabilities[type_name]
        if "." in type_name:
            alias, _, name = type_name.partition(".")
            if alias in _PUBLIC_PROVIDERS and alias not in self.descriptors and alias not in self.modules:
                packaged = _load_packaged(alias, self.diagnostics)
                if packaged is not None:
                    self.descriptors[alias] = packaged
            descriptor = self.descriptors.get(alias)
            if descriptor is None or name not in descriptor.capabilities:
                return None
            return "leaf", descriptor, descriptor.capabilities[name]
        module = self.modules.get(type_name)
        if module is None:
            return None
        return "composite", module, None

    def resolve_schema(self, schema_id: str, where: Location | None):
        match = _SCHEMA_ID.fullmatch(schema_id)
        if match is None:
            self.diagnostics.add("schema.invalid", f"Schema id {schema_id} is malformed.", where)
            return None
        for descriptor in self.descriptors.values():
            found = descriptor.schema_bodies.get(schema_id)
            if found is not None:
                body, location = found
                return schema_id, body, location
        if self.builtin is not None:
            found = self.builtin.schema_bodies.get(schema_id)
            if found is not None:
                body, location = found
                return schema_id, body, location
        self.diagnostics.add("schema.invalid", f"Schema {schema_id} is not provided by a visible import.", where)
        return None

    def _load_descriptor(self, alias: str, spec: dict, where: Location | None):
        logical = spec.get("descriptor")
        path = reject_path(self.diagnostics, self.root, logical, where, label="Descriptor path")
        if path is None:
            return
        if logical in self._stack:
            self.diagnostics.add(
                "graph.import-cycle",
                f"Descriptor import cycle: {' -> '.join(self._stack + [logical])}.",
                where,
            )
            return
        if self._over_import_depth(where):
            return
        if not path.is_file():
            self.diagnostics.add("schema.invalid", f"Descriptor file is missing: {logical}.", where)
            return
        self._stack.append(logical)
        try:
            document = load_yaml(path, logical_path=logical, limits=self.limits)
        except VerificationError as exc:
            self.diagnostics.extend(exc)
            return
        finally:
            if self._stack and self._stack[-1] == logical:
                self._stack.pop()
        if not validate_document(document, "descriptor", self.diagnostics):
            return
        data = document.data
        if data.get("provider") != spec.get("provider") or data.get("revision") != spec.get("revision"):
            self.diagnostics.add(
                "schema.invalid",
                "Descriptor provider or revision does not match the import.",
                document.locate(""),
                related=[where] if where else [],
            )
        descriptor = _build_descriptor(document, logical, self.diagnostics)
        if descriptor is not None:
            self.descriptors[alias] = descriptor

    def _load_module(self, alias: str, spec: dict, where: Location | None):
        logical = spec.get("path")
        path = reject_path(self.diagnostics, self.root, logical, where, label="Module path")
        if path is None:
            return
        if logical in self._stack:
            self.diagnostics.add(
                "graph.import-cycle",
                f"Module import cycle: {' -> '.join(self._stack + [logical])}.",
                where,
            )
            return
        if self._over_import_depth(where):
            return
        if not path.is_file():
            self.diagnostics.add("schema.invalid", f"Module file is missing: {logical}.", where)
            return
        self._stack.append(logical)
        try:
            document = load_yaml(path, logical_path=logical, limits=self.limits)
        except VerificationError as exc:
            self.diagnostics.extend(exc)
            return
        finally:
            if self._stack and self._stack[-1] == logical:
                self._stack.pop()
        from ..calculator.recipe import lower, specialize, STEP
        recipe = isinstance(document.data, dict) and document.data.get("kind") == "calculator"
        if recipe:
            try:
                document = lower(document)
            except (ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
                self.diagnostics.add("schema.invalid", f"Invalid Calculator {logical}: {exc}", document.locate(""))
                return
        if not validate_document(document, "module", self.diagnostics):
            return
        data = document.data
        if data.get("revision") != spec.get("revision"):
            self.diagnostics.add(
                "schema.invalid",
                "Module revision does not match the import.",
                document.locate("/revision"),
                related=[where] if where else [],
            )
        # A composite sees the builtin capabilities and its own imports only.
        local = Registry(self.root, self.diagnostics, self.builtin, self.limits)
        local._stack = list(self._stack)
        local._stack.append(logical)
        local.load_imports(data.get("imports") or {}, document, "/imports")
        if recipe:
            descriptor = _load_packaged("calculator", self.diagnostics)
            if descriptor is None:
                return
            local.descriptors["calculator"] = descriptor
        module = _build_module(document, logical, local, self.diagnostics)
        if module is not None:
            if recipe:
                for key, call in module.calls.items():
                    base = descriptor.capabilities[call.type_name.partition(".")[2]]
                    if call.type_name == STEP:
                        base = specialize(base, data["modules"][key]["inputs"]["layout"])
                    call.specialization = base
            self.modules[alias] = module

    def _import_depth(self) -> int:
        """How many imports already enclose this load.

        The registry that loads a nested import carries its ancestors on
        ``_stack``. An empty stack is the first import and stays within a
        zero depth budget; the next import does not.
        """
        return len(self._stack)

    def _over_import_depth(self, where: Location | None) -> bool:
        if self._import_depth() <= self.limits.max_depth:
            return False
        self.diagnostics.add("graph.limit", "Import expansion exceeds the depth limit.", where)
        return True


def _load_builtin(diagnostics: Diagnostics) -> Descriptor | None:
    return _load_packaged("forge", diagnostics)


def _load_packaged(name: str, diagnostics: Diagnostics) -> Descriptor | None:
    logical = f"jarvis_forge/verification/descriptors/{name}.yaml"
    try:
        raw = files("jarvis_forge").joinpath(f"verification/descriptors/{name}.yaml").read_bytes()
    except OSError as exc:
        diagnostics.add("schema.invalid", f"Builtin descriptor is missing: {exc}.", None)
        return None
    try:
        document = load_yaml_bytes(raw, logical)
    except VerificationError as exc:
        diagnostics.extend(exc)
        return None
    if not validate_document(document, "descriptor", diagnostics):
        return None
    return _build_descriptor(document, logical, diagnostics)


def _reserved_aliases(descriptor: Descriptor | None) -> set[str]:
    reserved = {"forge"}
    if descriptor is None:
        return reserved
    reserved.add(descriptor.provider)
    for name in descriptor.capabilities:
        reserved.add(name)
        reserved.add(name.split(".", 1)[0])
    return reserved


def _build_descriptor(document: Document, logical: str, diagnostics: Diagnostics) -> Descriptor | None:
    data = document.data
    schemas = data.get("schemas") or {}
    schema_bodies = {}
    for name, fields in schemas.items():
        if not isinstance(fields, dict) or "revision" not in fields:
            continue
        schema_id = f"{data['provider']}.{name}/{fields['revision']}"
        body = {key: value for key, value in fields.items() if key != "revision"}
        schema_bodies[schema_id] = (body, document.locate(f"/schemas/{name}"))
    holder = Registry(None, diagnostics, None)
    holder.builtin = Descriptor(
        provider=data["provider"],
        revision=data["revision"],
        path=logical,
        digest=document.digest,
        capabilities={},
        schema_bodies=schema_bodies,
    )

    def resolve_schema(schema_id: str, where: Location | None):
        found = schema_bodies.get(schema_id)
        if found is None:
            diagnostics.add("schema.invalid", f"Schema {schema_id} is not declared by this descriptor.", where)
            return None
        body, location = found
        return schema_id, body, location

    capabilities = {}
    for name, raw in data["capabilities"].items():
        where = document.locate(f"/capabilities/{name}")
        capability = _build_capability(name, raw, where, document, resolve_schema, diagnostics)
        if capability is not None:
            capabilities[name] = capability
    return Descriptor(
        provider=data["provider"],
        revision=data["revision"],
        path=logical,
        digest=document.digest,
        capabilities=capabilities,
        schema_bodies=schema_bodies,
        location=document.locate(""),
    )


def _build_capability(name, raw, where, document, resolve_schema, diagnostics: Diagnostics) -> Capability | None:
    inputs = {}
    for port_name, port_raw in (raw.get("inputs") or {}).items():
        port = build_port(
            port_raw,
            document.locate(f"/capabilities/{name}/inputs/{port_name}"),
            diagnostics,
            resolve_schema=resolve_schema,
            role="input",
        )
        if port is not None:
            inputs[port_name] = port
    outputs = {}
    for port_name, port_raw in raw["outputs"].items():
        port = build_port(
            port_raw,
            document.locate(f"/capabilities/{name}/outputs/{port_name}"),
            diagnostics,
            resolve_schema=resolve_schema,
            role="output",
        )
        if port is not None:
            outputs[port_name] = port
    tools = {}
    for slot, slot_raw in (raw.get("tools") or {}).items():
        tools[slot] = ToolSlot(
            capability=slot_raw["capability"],
            required=slot_raw.get("required", True),
            location=document.locate(f"/capabilities/{name}/tools/{slot}"),
        )
    groups = tuple(tuple(group) for group in raw.get("one_of") or ())
    covered: set[str] = set()
    for group in groups:
        names = set(group)
        if names & covered:
            diagnostics.add("graph.exclusive", f"Capability {name} repeats a port inside one_of.", where)
        if not names <= set(inputs):
            diagnostics.add("graph.exclusive", f"Capability {name} names an unknown one_of port.", where)
        covered |= names
        for port_name in names:
            port = inputs.get(port_name)
            if port is not None and (port.required or port.has_default):
                diagnostics.add(
                    "schema.invalid",
                    f"one_of port {port_name!r} must be optional and have no default.",
                    port.location,
                )
    return Capability(
        name=name,
        inputs=inputs,
        outputs=outputs,
        tools=tools,
        one_of=groups,
        resources=raw.get("resources"),
        reproducible=raw.get("reproducible"),
        location=where,
    )


def _build_module(document: Document, logical: str, registry: Registry,
                  diagnostics: Diagnostics) -> CompositeModule | None:
    data = document.data
    inputs = {}
    for name, raw in (data.get("inputs") or {}).items():
        port = build_port(
            raw,
            document.locate(f"/inputs/{name}"),
            diagnostics,
            resolve_schema=registry.resolve_schema,
            role="input",
        )
        if port is not None:
            inputs[name] = port
    outputs = {}
    output_from = {}
    for name, raw in data["outputs"].items():
        where = document.locate(f"/outputs/{name}")
        port = build_port(raw, where, diagnostics, resolve_schema=registry.resolve_schema, role="output")
        if port is None:
            continue
        parsed = parse_expr(raw.get("from"), locator(document, f"/outputs/{name}/from"), "composite", diagnostics)
        if parsed.kind != "ref" or parsed.namespace != "port":
            diagnostics.add("schema.invalid", f"Output {name!r} must forward one internal port.", where)
        else:
            output_from[name] = (parsed.name, parsed.port)
        outputs[name] = port
    tools = {
        slot: ToolSlot(raw["capability"], raw.get("required", True), document.locate(f"/tools/{slot}"))
        for slot, raw in (data.get("tools") or {}).items()
    }
    calls = parse_call_map(data["modules"], document, "/modules", "composite", diagnostics)
    return CompositeModule(
        name=data["name"],
        revision=data["revision"],
        path=logical,
        digest=document.digest,
        inputs=inputs,
        outputs=outputs,
        output_from=output_from,
        tools=tools,
        calls=calls,
        imports=data.get("imports") or {},
        descriptors=dict(registry.descriptors),
        modules=dict(registry.modules),
        location=document.locate(""),
    )


def parse_call_map(modules: dict, document: Document, pointer: str, scope: str,
                   diagnostics: Diagnostics) -> dict[str, CallSpec]:
    calls = {}
    for name, raw in modules.items():
        where = document.locate(f"{pointer}/{name}")
        if reserved_call(name):
            diagnostics.add("schema.invalid", f"Call id {name!r} is reserved.", where)
            continue
        inputs = {
            key: parse_expr(value, locator(document, f"{pointer}/{name}/inputs/{key}"), scope, diagnostics)
            for key, value in (raw.get("inputs") or {}).items()
        }
        foreach = None
        if "foreach" in raw:
            axis, values = next(iter(raw["foreach"].items()))
            locate = locator(document, f"{pointer}/{name}/foreach/{axis}")
            foreach = (axis, parse_expr(values, locate, scope, diagnostics))
        calls[name] = CallSpec(
            id=name,
            type_name=raw["type"],
            inputs=inputs,
            uses=dict(raw.get("uses") or {}),
            needs=tuple(raw.get("needs") or ()),
            resources=raw.get("resources"),
            exclusive=tuple(raw.get("exclusive") or ()),
            timeout_seconds=raw.get("timeout_seconds"),
            retries=raw.get("retries"),
            reuse=raw.get("reuse"),
            location=where,
            scope=scope,
            foreach=foreach,
        )
    return calls


def output_refs(module: CompositeModule):
    for expr in _unused(module):
        yield expr


def _unused(_module: CompositeModule):
    return ()


def iter_call_refs(call: CallSpec):
    for expr in call.inputs.values():
        yield from walk_refs(expr)
