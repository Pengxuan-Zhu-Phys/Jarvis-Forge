"""In-memory shapes for definitions, expressions and the static graph.

These objects are the compiler's working form. They are not the serialized
plan. Jarvis-Books Docs/Jarvis-Forge/MODULE_DESIGN.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .errors import Location
from .yamlutil import Document


@dataclass
class Port:
    """One input or output contract after named schemas have been expanded."""

    type: str
    required: bool = True
    nullable: bool = False
    has_default: bool = False
    default: object = None
    items: Port | None = None
    properties: dict[str, Port] = field(default_factory=dict)
    required_properties: tuple[str, ...] = ()
    schema_id: str | None = None
    unit: str | None = None
    enum: tuple | None = None
    has_minimum: bool = False
    minimum: float | None = None
    has_maximum: bool = False
    maximum: float | None = None
    media_type: str | None = None
    kind: str | None = None
    open: bool = False
    location: Location | None = None


@dataclass
class Expr:
    """A call input after references have been classified.

    ``kind`` is ``literal``, ``list``, ``object`` or ``ref``. A ref's
    namespace is ``parameter``, ``resource``, ``matrix``, ``repeat``,
    ``formal``, ``gather`` or ``port``. An expanded parameter item retains its
    source name on the literal so that plan provenance includes the list.
    """

    kind: str
    value: object = None
    items: tuple = ()
    namespace: str = ""
    name: str = ""
    port: str = ""
    location: Location | None = None
    selectors: tuple[str | int, ...] = ()


@dataclass
class ToolSlot:
    capability: str
    required: bool
    location: Location | None = None


@dataclass
class Capability:
    name: str
    inputs: dict[str, Port]
    outputs: dict[str, Port]
    tools: dict[str, ToolSlot]
    one_of: tuple[tuple[str, ...], ...]
    resources: dict | None
    reproducible: bool | None
    location: Location | None = None


@dataclass
class Descriptor:
    provider: str
    revision: str
    path: str
    digest: str
    capabilities: dict[str, Capability]
    schema_bodies: dict = field(default_factory=dict)
    location: Location | None = None


@dataclass
class CallSpec:
    """One module invocation as written, before composite expansion."""

    id: str
    type_name: str
    inputs: dict[str, Expr]
    uses: dict[str, str]
    needs: tuple[str, ...]
    resources: dict | None
    exclusive: tuple[str, ...]
    timeout_seconds: float | None
    retries: int | None
    reuse: bool | None
    location: Location | None
    scope: str
    foreach: tuple[str, Expr] | None = None
    batch_member: tuple[str, str, int] | None = None
    specialization: Capability | None = None


@dataclass
class CompositeModule:
    name: str
    revision: str
    path: str
    digest: str
    inputs: dict[str, Port]
    outputs: dict[str, Port]
    output_from: dict[str, tuple[str, str]]
    tools: dict[str, ToolSlot]
    calls: dict[str, CallSpec]
    imports: dict
    descriptors: dict = field(default_factory=dict)
    modules: dict = field(default_factory=dict)
    location: Location | None = None


@dataclass
class ResourceDecl:
    id: str
    form: str
    locator: str
    kind: str
    source_kind: str
    media_type: str | None
    sha256: str | None
    unpack: bool
    declared: dict
    location: Location | None
    absolute: object = None


@dataclass
class Edge:
    kind: str
    source: str
    target: str
    source_port: str = ""
    target_port: str = ""
    pointer: str = ""
    via: str = ""
    location: Location | None = None


@dataclass
class Leaf:
    path: str
    call: CallSpec
    capability: Capability
    descriptor: Descriptor
    depth: int
    boundary: str
    resources: dict | None
    formals: dict[str, Expr]
    formal_ports: dict[str, Port]
    # Call-site uses of each enclosing boundary, innermost last.
    forwards: tuple[dict[str, str], ...]
    slot_caps: dict[str, str]


@dataclass
class Boundary:
    path: str
    module: CompositeModule
    call: CallSpec
    leaves: tuple[str, ...]
    entries: tuple[str, ...]
    exports: dict[str, tuple[str, str]]
    depth: int
    resources: dict | None
    formals: dict[str, Expr]
    formal_ports: dict[str, Port]
    forwards: tuple[dict[str, str], ...]


@dataclass
class Graph:
    leaves: dict[str, Leaf]
    boundaries: dict[str, Boundary]
    edges: list[Edge]
    top_order: tuple[str, ...]
    top_kind: dict[str, str]
    reverse: dict[str, list[Edge]]


@dataclass(frozen=True)
class Limits:
    """Expansion budgets. Projects cannot raise these; callers can lower them."""

    max_depth: int = 16
    max_nodes: int = 4096
    max_variants: int = 4096
    max_literal: int = 1024 * 1024
    max_yaml_depth: int = 64
    max_yaml_nodes: int = 100_000


@dataclass
class ParsedRecord:
    root: object
    document: Document
    name: str
    revision: str
    graph: Graph
    parameters: dict
    parameter_order: tuple[str, ...]
    resources: dict[str, ResourceDecl]
    resource_order: tuple[str, ...]
    subject: dict
    tools: dict
    tool_order: tuple[str, ...]
    environment: dict | None
    cases: dict
    case_order: tuple[str, ...]
    plans: dict
    features: dict
    feature_sets: dict
    execution: dict
    report: dict | None
    default: str
