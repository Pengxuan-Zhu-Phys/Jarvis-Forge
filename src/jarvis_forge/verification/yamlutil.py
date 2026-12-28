"""Strict UTF-8 YAML for verification documents.

The loader keeps JSON types distinct: a missing key is not null, ``0`` is not
``false``, and plain ``yes`` / ``on`` are not booleans. Revisions and version
strings must be quoted. Duplicate keys, merge keys, custom tags, cyclic
aliases and non-finite numbers are rejected with a source location.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import hashlib
import re

import yaml

from .errors import Diagnostic, Diagnostics, Location, VerificationError


_QUOTED_KEYS = {"revision", "version"}
_NON_FINITE = re.compile(r"^[+-]?(?:\.inf|\.nan)$", re.IGNORECASE)
_LEGAL_INT = re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$")
_LEGAL_FLOAT = re.compile(
    r"^[-+]?(?:(?:0|[1-9][0-9]*)(?:\.[0-9]+)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?$"
)
# A plain token that looks numeric but is not one JSON number: 1e2e3, 1e, 1.
_BAD_NUMBER = re.compile(
    r"^[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]*)(?:[eE][-+]?[0-9]*)+$"
    r"|^[-+]?[0-9]+\.$"
)
_DEFAULT_YAML_DEPTH = 64
_DEFAULT_YAML_NODES = 100_000
_ALLOWED_TAGS = {
    "?",
    "tag:yaml.org,2002:map",
    "tag:yaml.org,2002:seq",
    "tag:yaml.org,2002:str",
    "tag:yaml.org,2002:int",
    "tag:yaml.org,2002:float",
    "tag:yaml.org,2002:bool",
    "tag:yaml.org,2002:null",
}


class StrictLoader(yaml.SafeLoader):
    """Safe YAML 1.1 subset whose scalars match the JSON data model."""


StrictLoader.yaml_implicit_resolvers = {}
StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:null",
    re.compile(r"^(?:null|Null|NULL|~)$"),
    list("nN~"),
)
StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|false|True|False)$"),
    list("tfTF"),
)
StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:int",
    re.compile(r"^[-+]?(?:0|[1-9][0-9]*)$"),
    list("-+0123456789"),
)
StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    _LEGAL_FLOAT,
    list("-+0123456789."),
)


@dataclass
class Document:
    path: str
    text: str
    digest: str
    data: object
    locations: dict[str, tuple[int, int]]

    def locate(self, pointer: str = "") -> Location | None:
        found = self.locations.get(pointer)
        if found is None and pointer:
            parent = pointer.rsplit("/", 1)[0]
            found = self.locations.get(parent)
            pointer = parent
        if found is None:
            found = self.locations.get("")
            pointer = ""
        if found is None:
            return None
        return Location(self.path, found[0], found[1], pointer)


def _span(node) -> tuple[int, int]:
    mark = node.start_mark
    return mark.line + 1, mark.column + 1


def _pointer(parent: str, key: str) -> str:
    escaped = key.replace("~", "~0").replace("/", "~1")
    return f"{parent}/{escaped}"


def load_yaml(path: Path, *, logical_path: str | None = None, limits=None) -> Document:
    """Read one YAML document. ``logical_path`` is stored instead of ``path``."""
    logical = logical_path or path.name
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise VerificationError([diagnostics_item(
            "yaml.read", f"Cannot read YAML file: {exc.strerror or exc}", logical)]) from exc
    return load_yaml_bytes(raw, logical, limits=limits)


def load_yaml_bytes(raw: bytes, logical: str, limits=None, *, quoted_keys=_QUOTED_KEYS) -> Document:
    """Parse YAML bytes. ``logical`` is the only path stored on the document."""
    diagnostics = Diagnostics()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise VerificationError([diagnostics_item(
            "yaml.encoding", "YAML must be UTF-8 without a byte-order mark.", logical)])
    try:
        text = raw.decode("utf-8")
    except UnicodeError as exc:
        raise VerificationError([diagnostics_item(
            "yaml.encoding", f"YAML must be UTF-8: {exc}", logical)]) from exc
    control = _control_index(text)
    if control is not None:
        line, column = _line_column(text, control)
        raise VerificationError([Diagnostic(
            "yaml.control",
            "YAML contains a forbidden control character.",
            Location(logical, line, column),
        )])
    max_depth = _limit(limits, "max_yaml_depth", _DEFAULT_YAML_DEPTH)
    max_nodes = _limit(limits, "max_yaml_nodes", _DEFAULT_YAML_NODES)
    loader = None
    counter = [0]
    try:
        try:
            loader = StrictLoader(text)
            loader.quoted_keys = quoted_keys
        except yaml.reader.ReaderError as exc:
            raise _control_error(exc, logical, text) from None
        loader.name = logical
        try:
            node = loader.get_single_node()
        except yaml.reader.ReaderError as exc:
            raise _control_error(exc, logical, text) from None
        except RecursionError:
            raise VerificationError([diagnostics_item(
                "yaml.limit", "YAML nesting exceeds the limit.", logical)]) from None
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            line = mark.line + 1 if mark is not None else 1
            column = mark.column + 1 if mark is not None else 1
            problem = getattr(exc, "problem", None) or "YAML syntax is not valid."
            raise VerificationError([Diagnostic(
                "yaml.syntax", problem, Location(logical, line, column))]) from exc
        if node is None:
            raise VerificationError([diagnostics_item(
                "yaml.empty", "YAML document is empty.", logical)])
        locations: dict[str, tuple[int, int]] = {}
        stack: set[int] = set()
        try:
            data = _construct(
                loader, node, "", locations, stack, logical, diagnostics,
                depth=1, counter=counter, max_depth=max_depth, max_nodes=max_nodes,
            )
        except _Budget as exc:
            raise VerificationError([Diagnostic(
                "yaml.limit", "YAML expansion exceeds the limit.", exc.location)]) from None
        except RecursionError:
            raise VerificationError([diagnostics_item(
                "yaml.limit", "YAML nesting exceeds the limit.", logical)]) from None
        except yaml.YAMLError as exc:
            raise VerificationError([diagnostics_item(
                "yaml.tag", "Unsupported YAML tag.", logical)]) from exc
    finally:
        if loader is not None:
            loader.dispose()
    diagnostics.raise_if_any()
    return Document(logical, text, hashlib.sha256(raw).hexdigest(), data, locations)


def dumps_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Budget(Exception):
    def __init__(self, location: Location):
        self.location = location


def _limit(limits, name: str, default: int) -> int:
    if limits is None:
        return default
    value = getattr(limits, name, default)
    return value if isinstance(value, int) and value >= 0 else default


def _control_index(text: str) -> int | None:
    """Index of a character YAML 1.1 refuses to print.

    Tab, line feed and carriage return stay. U+0085 is a line break, so it
    stays too. The other C1 controls and the noncharacters U+FFFE and U+FFFF
    are rejected before the loader reads them.
    """
    for index, char in enumerate(text):
        code = ord(char)
        if code in {9, 10, 13, 0x85}:
            continue
        if code < 32 or code == 127:
            return index
        if 0x80 <= code <= 0x9F or code in {0xFFFE, 0xFFFF}:
            return index
    return None


def _control_error(exc, logical: str, text: str) -> VerificationError:
    position = getattr(exc, "position", 0)
    if not isinstance(position, int) or position < 0 or position > len(text):
        position = 0
    line, column = _line_column(text, position)
    return VerificationError([Diagnostic(
        "yaml.control",
        "YAML contains a forbidden control character.",
        Location(logical, line, column),
    )])


def _line_column(text: str, index: int) -> tuple[int, int]:
    line = text.count("\n", 0, index) + 1
    previous = text.rfind("\n", 0, index)
    column = index + 1 if previous < 0 else index - previous
    return line, column


def _construct(loader, node, pointer, locations, stack, logical, diagnostics, *,
               depth, counter, max_depth, max_nodes):
    # This PyYAML composes aliases as another reference to the anchored node.
    # A repeated id is either a legal second use or a cycle. Cycles are the
    # nodes still on the stack; finished nodes may be reused. Every visit,
    # including an alias expansion, counts toward the node budget.
    location = Location(logical, *_span(node), pointer)
    if depth > max_depth or counter[0] >= max_nodes:
        raise _Budget(location)
    counter[0] += 1
    if id(node) in stack:
        diagnostics.add("yaml.cycle", "YAML alias cycle is not allowed.",
                        Location(logical, *_span(node), pointer))
        return None
    if node.tag not in _ALLOWED_TAGS:
        diagnostics.add("yaml.tag", f"Custom YAML tag is not allowed: {node.tag}",
                        Location(logical, *_span(node), pointer))
        return None
    stack.add(id(node))
    locations[pointer] = _span(node)
    try:
        if isinstance(node, yaml.ScalarNode):
            return _scalar(loader, node, pointer, logical, diagnostics)
        if isinstance(node, yaml.SequenceNode):
            return [_construct(
                loader, child, f"{pointer}/{index}", locations, stack, logical, diagnostics,
                depth=depth + 1, counter=counter, max_depth=max_depth, max_nodes=max_nodes,
            ) for index, child in enumerate(node.value)]
        if isinstance(node, yaml.MappingNode):
            return _mapping(
                loader, node, pointer, locations, stack, logical, diagnostics,
                depth=depth, counter=counter, max_depth=max_depth, max_nodes=max_nodes,
            )
    finally:
        stack.discard(id(node))
    diagnostics.add("yaml.tag", f"Unsupported YAML node {type(node).__name__}.",
                    Location(logical, *_span(node), pointer))
    return None


def _scalar(loader, node, pointer, logical, diagnostics):
    if node.tag.startswith("!") or (node.tag not in {"?", ""} and not node.tag.startswith("tag:yaml.org,2002:")):
        diagnostics.add("yaml.tag", f"Custom YAML tag is not allowed: {node.tag}",
                        Location(logical, *_span(node), pointer))
        return None
    # The composer tags unresolved plain scalars as strings. An empty plain
    # scalar is null, and plain .nan / .inf are rejected. Quoted text, including
    # "1" and ".inf", stays text and is not resolved again.
    plain = node.style in {None, ""}
    if plain and node.value == "":
        return None
    if plain and _NON_FINITE.match(node.value.strip()):
        diagnostics.add("yaml.non-finite", "Non-finite numbers are not allowed.",
                        Location(logical, *_span(node), pointer))
        return None
    if plain and _BAD_NUMBER.fullmatch(node.value) and not _LEGAL_FLOAT.fullmatch(node.value):
        diagnostics.add("yaml.number", "Malformed number.",
                        Location(logical, *_span(node), pointer))
        return None
    if node.tag == "tag:yaml.org,2002:str":
        return node.value
    try:
        tag = loader.resolve(yaml.ScalarNode, node.value, (True, False))
    except yaml.YAMLError as exc:
        diagnostics.add("yaml.tag", f"Unsupported YAML scalar: {exc}",
                        Location(logical, *_span(node), pointer))
        return None
    if tag == "tag:yaml.org,2002:null":
        return None
    if tag == "tag:yaml.org,2002:bool":
        return node.value in {"true", "True"}
    if tag == "tag:yaml.org,2002:int":
        return int(node.value, 10)
    if tag == "tag:yaml.org,2002:float":
        try:
            value = float(node.value)
        except ValueError:
            diagnostics.add("yaml.number", "Malformed number.",
                            Location(logical, *_span(node), pointer))
            return None
        if value != value or value in {float("inf"), float("-inf")}:
            diagnostics.add("yaml.non-finite", "Non-finite numbers are not allowed.",
                            Location(logical, *_span(node), pointer))
            return None
        return value
    if tag != "tag:yaml.org,2002:str":
        diagnostics.add("yaml.tag", f"Custom YAML tag is not allowed: {node.tag}",
                        Location(logical, *_span(node), pointer))
        return None
    return node.value


def _mapping(loader, node, pointer, locations, stack, logical, diagnostics, *,
             depth, counter, max_depth, max_nodes):
    result = {}
    for key_node, value_node in node.value:
        if not isinstance(key_node, yaml.ScalarNode):
            # A nested key is still part of the document tree. Count it before
            # rejecting it, so a deep key cannot skip the expansion budget.
            _construct(
                loader, key_node, pointer, locations, stack, logical, diagnostics,
                depth=depth + 1, counter=counter, max_depth=max_depth, max_nodes=max_nodes,
            )
            diagnostics.add("yaml.key", "YAML mapping keys must be strings.",
                            Location(logical, *_span(key_node), pointer))
            continue
        key = _scalar(loader, key_node, pointer, logical, diagnostics)
        if not isinstance(key, str):
            diagnostics.add("yaml.key", f"YAML mapping key must be a string, got {type(key).__name__}.",
                            Location(logical, *_span(key_node), pointer))
            continue
        if key == "<<":
            diagnostics.add("yaml.merge", "YAML merge keys are not allowed.",
                            Location(logical, *_span(key_node), pointer))
            continue
        child = _pointer(pointer, key)
        if key in result:
            diagnostics.add("yaml.duplicate-key", f"Duplicate YAML key: {key}",
                            Location(logical, *_span(key_node), child))
            continue
        if key in loader.quoted_keys and isinstance(value_node, yaml.ScalarNode) and value_node.style is None:
            diagnostics.add(
                "yaml.unquoted-revision",
                f"{key} must be a quoted string.",
                Location(logical, *_span(value_node), child),
            )
        locations[child] = _span(key_node)
        result[key] = _construct(
            loader, value_node, child, locations, stack, logical, diagnostics,
            depth=depth + 1, counter=counter, max_depth=max_depth, max_nodes=max_nodes,
        )
    return result


def diagnostics_item(code: str, message: str, path: str) -> Diagnostic:
    return Diagnostic(code, message, Location(path, 1, 1))
