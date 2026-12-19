"""Port construction and the static assignability rules.

Integer values may flow to number and to json. Booleans are not integers.
A json producer connects only to a json consumer. A json consumer accepts
every JSON value, including null. An optional output still cannot feed a
required input. Artifact values do not widen. Units and named schema ids
have to agree; nothing is converted.
Jarvis-Books Docs/Jarvis-Forge/MODULE_DESIGN.md section 3.
"""

from __future__ import annotations

from ..errors import Diagnostics, Location
from ..model import Port


_JSON_TYPES = {"boolean", "integer", "number", "string", "object", "array", "json"}
_SCALAR_TYPES = {"boolean", "integer", "number", "string"}


def json_kind(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unsupported"


def same_number(left: object, right: object) -> bool:
    """Compare JSON values without treating ``True`` as ``1``."""
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    return left == right


def build_port(data: dict, location: Location | None, diagnostics: Diagnostics, *,
               resolve_schema, stack: tuple[str, ...] = (), role: str = "input") -> Port | None:
    """Build a port. ``resolve_schema`` returns ``(schema_id, fields, location)`` or ``None``."""
    if not isinstance(data, dict):
        diagnostics.add("schema.invalid", "A port must be a mapping.", location)
        return None
    type_name = data.get("type")
    if type_name not in {"boolean", "integer", "number", "string", "object", "array", "json", "artifact"}:
        diagnostics.add("schema.invalid", "A port type is missing or unknown.", location)
        return None
    port = Port(
        type=type_name,
        required=data.get("required", True),
        nullable=data.get("nullable", False),
        unit=data.get("unit"),
        enum=tuple(data["enum"]) if "enum" in data else None,
        media_type=data.get("media_type"),
        kind=data.get("kind"),
        open=bool(data.get("open", False)),
        location=location,
    )
    if "minimum" in data:
        port.has_minimum = True
        port.minimum = data["minimum"]
    if "maximum" in data:
        port.has_maximum = True
        port.maximum = data["maximum"]
    if "required_properties" in data:
        port.required_properties = tuple(data["required_properties"])
    schema_id = data.get("schema")
    if schema_id:
        if schema_id in stack:
            diagnostics.add("schema.invalid", f"Named schema cycle: {schema_id}.", location)
            return None
        resolved = resolve_schema(schema_id, location)
        if resolved is None:
            return None
        resolved_id, fields, schema_location = resolved
        base = build_port(fields, schema_location, diagnostics, resolve_schema=resolve_schema,
                          stack=stack + (schema_id,), role=role)
        if base is None:
            return None
        if base.type != port.type:
            diagnostics.add("schema.invalid",
                            f"Port type {port.type} does not match schema {resolved_id}.", location,
                            related=[schema_location] if schema_location else [])
            return None
        port.schema_id = resolved_id
        port.properties = base.properties
        port.items = base.items
        port.required_properties = base.required_properties or port.required_properties
        port.open = base.open or port.open
        if port.enum is None:
            port.enum = base.enum
        if not port.has_minimum and base.has_minimum:
            port.has_minimum = True
            port.minimum = base.minimum
        if not port.has_maximum and base.has_maximum:
            port.has_maximum = True
            port.maximum = base.maximum
        if port.media_type is None:
            port.media_type = base.media_type
        if port.kind is None:
            port.kind = base.kind
        if port.unit is None:
            port.unit = base.unit
        elif base.unit is not None and port.unit != base.unit:
            diagnostics.add("graph.unit", f"Unit {port.unit!r} does not match schema unit {base.unit!r}.",
                            location, related=[schema_location] if schema_location else [])
    else:
        properties = data.get("properties") or {}
        built: dict[str, Port] = {}
        for name, child in properties.items():
            child_port = build_port(child, _child_location(location, name), diagnostics,
                                    resolve_schema=resolve_schema, stack=stack, role=role)
            if child_port is not None:
                built[name] = child_port
        port.properties = built
        if "items" in data:
            port.items = build_port(data["items"], location, diagnostics, resolve_schema=resolve_schema,
                                    stack=stack, role=role)
    if port.type == "artifact" and (not port.kind or not port.media_type):
        diagnostics.add("schema.invalid", "An artifact port needs kind and media_type.", location)
    if port.enum is not None:
        for item in port.enum:
            if not _value_matches_type(item, port):
                diagnostics.add("schema.invalid", f"Enum value {item!r} is not a {port.type}.", location)
                break
    if (port.has_minimum or port.has_maximum) and port.type not in {"integer", "number"}:
        diagnostics.add("schema.invalid", "minimum and maximum apply only to integer and number ports.", location)
    if port.has_minimum and port.has_maximum and port.minimum is not None and port.maximum is not None:
        if port.minimum > port.maximum:
            diagnostics.add("schema.invalid", "minimum is greater than maximum.", location)
    if port.has_default or "default" in data:
        if role != "input":
            diagnostics.add("schema.invalid", "Only inputs can declare a default.", location)
        elif port.required:
            diagnostics.add("schema.invalid", "A default is only allowed on an optional input.", location)
        else:
            port.has_default = True
            port.default = data.get("default")
            problems = value_problems(port.default, port)
            for code, message in problems:
                diagnostics.add(code, f"Default {message}", location)
    if "from" in data and role != "output":
        diagnostics.add("schema.invalid", "from is only valid on a composite output.", location)
    for name in port.required_properties:
        if name not in port.properties and not port.open:
            diagnostics.add("schema.invalid", f"Required property {name!r} is not declared.", location)
    return port


def _child_location(location: Location | None, name: str) -> Location | None:
    if location is None:
        return None
    pointer = f"{location.pointer}/{name}" if location.pointer else f"/{name}"
    return Location(location.path, location.line, location.column, pointer)


def _accepts_null(port: Port) -> bool:
    """Null is legal JSON. Concrete types accept it only when marked nullable."""
    return port.nullable or port.type == "json"


def _value_matches_type(value: object, port: Port) -> bool:
    kind = json_kind(value)
    if kind == "null":
        return _accepts_null(port)
    if port.type == "json":
        return kind in _JSON_TYPES or kind == "null"
    if port.type == "number" and kind == "integer":
        return True
    if port.type == "array" and kind == "array":
        return True
    if port.type == "object" and kind == "object":
        return True
    return kind == port.type


def value_problems(value: object, port: Port) -> list[tuple[str, str]]:
    """Return static problems for one known JSON value."""
    kind = json_kind(value)
    if kind == "null":
        if _accepts_null(port):
            return []
        return [("graph.type", "null is not allowed.")]
    if kind == "unsupported":
        return [("graph.type", "value is not JSON.")]
    if not _value_matches_type(value, port):
        return [("graph.type", f"{kind} value is not assignable to {port.type}.")]
    problems: list[tuple[str, str]] = []
    if port.enum is not None and not any(same_number(value, item) for item in port.enum):
        problems.append(("graph.type", f"value {value!r} is outside {list(port.enum)}."))
    if kind in {"integer", "number"} and not isinstance(value, bool):
        if port.has_minimum and value < port.minimum:
            problems.append(("graph.type", f"value {value} is below {port.minimum}."))
        if port.has_maximum and value > port.maximum:
            problems.append(("graph.type", f"value {value} is above {port.maximum}."))
    if port.type == "array" and isinstance(value, list) and port.items is not None:
        for index, item in enumerate(value):
            for code, message in value_problems(item, port.items):
                problems.append((code, f"item {index}: {message}"))
    if port.type == "object" and isinstance(value, dict):
        for key, item in value.items():
            child = port.properties.get(key)
            if child is None:
                if not port.open:
                    problems.append(("graph.type", f"unexpected property {key!r}."))
                elif json_kind(item) not in _JSON_TYPES and json_kind(item) != "null":
                    problems.append(("graph.type", f"property {key!r} is not JSON."))
                continue
            for code, message in value_problems(item, child):
                problems.append((code, f"property {key!r}: {message}"))
        for name in port.required_properties:
            if name not in value:
                problems.append(("graph.type", f"missing property {name!r}."))
    if port.type == "artifact":
        problems.append(("graph.type", "an artifact port needs a resource, not a literal."))
    return problems


def types_compatible(source: str, target: str) -> bool:
    if source == target:
        return True
    if target == "json" and source in _JSON_TYPES and source != "json":
        return True
    if target == "json" and source == "json":
        return True
    if source == "integer" and target == "number":
        return True
    return False


def port_from_value(value: object, location: Location | None = None) -> Port:
    """The exact type of a known scalar or scalar list."""
    kind = json_kind(value)
    if kind == "array" and isinstance(value, list) and value:
        element = port_from_value(value[0], location)
        return Port(type="array", items=element, location=location)
    port = Port(type=kind if kind in _SCALAR_TYPES | {"array", "object"} else "json", location=location)
    if kind in {"integer", "number"} and not isinstance(value, bool):
        port.has_minimum = True
        port.minimum = value
        port.has_maximum = True
        port.maximum = value
        port.enum = (value,)
    elif kind in {"boolean", "string"}:
        port.enum = (value,)
    return port


def assignable(producer: Port, consumer: Port) -> list[tuple[str, str]]:
    """Whether every value the producer can emit is accepted by the consumer."""
    problems: list[tuple[str, str]] = []
    if producer.type == "json" and consumer.type != "json":
        problems.append(("graph.type", "a json output can only connect to a json input."))
        return problems
    if producer.type == "artifact" or consumer.type == "artifact":
        if producer.type != "artifact" or consumer.type != "artifact":
            problems.append(("graph.type", "artifact ports do not connect to other types."))
            return problems
        if not producer.kind or not consumer.kind or producer.kind != consumer.kind:
            problems.append(("graph.type", "artifact kind does not match."))
        if not producer.media_type or producer.media_type != consumer.media_type:
            problems.append(("graph.type",
                             f"media type {producer.media_type!r} is not {consumer.media_type!r}."))
    elif not types_compatible(producer.type, consumer.type):
        problems.append(("graph.type", f"{producer.type} is not assignable to {consumer.type}."))
    # Missing and null are different. JSON already includes null, so a nullable
    # producer may feed a json consumer. A port that might be omitted still
    # cannot satisfy a required input.
    accepts_null = _accepts_null(consumer)
    if (not producer.required and consumer.required) or (producer.nullable and not accepts_null):
        problems.append(("graph.type", "an optional or nullable output cannot feed a required input."))
    if producer.unit or consumer.unit:
        if producer.unit != consumer.unit:
            problems.append(("graph.unit", f"unit {producer.unit!r} is not {consumer.unit!r}."))
    if consumer.schema_id and producer.schema_id != consumer.schema_id:
        problems.append(("graph.type",
                         f"schema {producer.schema_id or 'none'} is not {consumer.schema_id}."))
    if consumer.enum is not None:
        if producer.enum is None or any(
            not any(same_number(item, allowed) for allowed in consumer.enum) for item in producer.enum
        ):
            problems.append(("graph.type", "the producer can emit a value outside the consumer enum."))
    if consumer.has_minimum and (
        not producer.has_minimum or producer.minimum is None or producer.minimum < consumer.minimum
    ):
        problems.append(("graph.type", "the producer is not bounded by the consumer minimum."))
    if consumer.has_maximum and (
        not producer.has_maximum or producer.maximum is None or producer.maximum > consumer.maximum
    ):
        problems.append(("graph.type", "the producer is not bounded by the consumer maximum."))
    if consumer.type == "array" and producer.type == "array" and consumer.items is not None:
        if producer.items is None:
            problems.append(("graph.type", "the producer array does not constrain its items."))
        else:
            problems.extend(assignable(producer.items, consumer.items))
    if consumer.type in {"object", "json"} and producer.type == "object" and consumer.type == "object":
        if producer.open and not consumer.open:
            problems.append(("graph.type", "an open object cannot feed a closed object."))
        for name in consumer.required_properties:
            if name not in producer.properties and not producer.open:
                problems.append(("graph.type", f"the producer is missing property {name!r}."))
        for name, child in producer.properties.items():
            target = consumer.properties.get(name)
            if target is None:
                if not consumer.open:
                    problems.append(("graph.type", f"property {name!r} is not accepted."))
                continue
            problems.extend(assignable(child, target))
        if producer.schema_id and consumer.schema_id and producer.schema_id == consumer.schema_id:
            # Same named schema. Structural mismatches above still stand.
            pass
    return problems


def resource_port(kind: str, media_type: str | None, location: Location | None) -> Port:
    return Port(type="artifact", kind=kind, media_type=media_type, location=location)


def walk_pointer(port: Port, pointer: str) -> tuple[Port | None, str | None]:
    """Resolve a JSON pointer against a port's declared structure.

    The result is ``(port, None)`` when the pointer lands on a declared node,
    or ``(None, reason)`` when a closed structure cannot contain it.
    """
    if pointer in {"", "/"}:
        return port, None
    if not pointer.startswith("/"):
        return None, "A JSON pointer must be empty or start with '/'."
    current = port
    for raw in pointer.split("/")[1:]:
        part = raw.replace("~1", "/").replace("~0", "~")
        if current.type == "object":
            child = current.properties.get(part)
            if child is None:
                if current.open or current.type == "json":
                    return None, None
                return None, f"Pointer segment {part!r} is not a declared property."
            current = child
            continue
        if current.type == "array":
            if not part.isdigit():
                return None, f"Pointer segment {part!r} is not an array index."
            if current.items is None:
                return None, None
            current = current.items
            continue
        if current.type == "json" or current.open:
            return None, None
        return None, f"Pointer segment {part!r} does not match {current.type}."
    return current, None
