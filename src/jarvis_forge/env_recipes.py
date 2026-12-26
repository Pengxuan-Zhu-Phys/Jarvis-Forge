"""Read one environment recipe and turn it into a checked request.

A recipe says what a user needs: native packages, apps, excluded apps and plain
variables. Reading it runs no command, opens no connection and writes nothing.
Every problem names its source, line and field, and all of them are reported at
once. Package specs, app names and versions follow the rules of apt and build.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import hashlib
import json
import math
from pathlib import Path
import re

from .build_names import app_name
from .storage import ForgeError, fingerprint

FILE = "env.yaml"
NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
MAX_NAME_LENGTH = 64
RESERVED = ("default", "apt")
APP = re.compile(r"[a-z0-9][a-z0-9_.-]{0,100}")
VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PARAMETER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
INTEGER = re.compile(r"[-+]?(?:0|[1-9][0-9]*)")
CONTROL = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\x85  ]")
FIELDS = ("schema_version", "kind", "name", "description", "profiles", "packages", "apps", "exclude", "variables")
APP_FIELDS = ("name", "version", "set")
MAXIMUM_SIZE = 64 * 1024
MAXIMUM_NODES = 4096
STANDARD = "tag:yaml.org,2002:"
# Zsh ties lowercase arrays such as `path` to these names, so case does not count.
CONTROLLED = (
    "HOME", "SHELL", "PWD", "OLDPWD", "*PATH", "PYTHON*", "PYENV_*", "VIRTUAL_ENV", "CONDA_*", "LD_*", "DYLD_*",
    "CC", "CXX", "FC", "F77", "F90", "CPP", "BASH_*", "BASHOPTS", "BASHRCSOURCED", "ENV", "ZDOTDIR", "SHELLOPTS", "IFS",
    "PROMPT*", "PS[0-9]", "RPROMPT*", "RPS[0-9]", "SPROMPT", "ARGV", "STATUS", "PIPESTATUS", "OPT*", "REPLY",
    "UID", "EUID", "GID", "EGID", "PPID", "SHLVL", "LINENO", "RANDOM", "SECONDS", "FUNCNAME", "FUNCTIONS", "ALIASES",
    "COMMANDS", "SIGNALS", "JFORGE_*", "_JFORGE_*", "SPACK_*", "HOMEBREW_*",
    # Apps and tools of Forge set these themselves.
    "ROOTSYS", "ROOT_DIR", "EIGEN3_ROOT", "EIGEN3_INCLUDE_DIR", "EIGEN3_DIR", "FONTCONFIG_FILE",
)


@dataclass(frozen=True)
class Recipe:
    """One checked request. `digest` covers the text, `identity` only what it asks for."""

    name: str
    description: str
    profiles: tuple
    packages: tuple
    apps: tuple
    exclude: tuple
    variables: dict
    origin: str
    text: str
    lines: dict

    @property
    def digest(self):
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    @property
    def request(self):
        """The requirements in one normal form; lists that set an order keep it."""
        return {
            "profiles": sorted(self.profiles),
            "packages": list(self.packages),
            "apps": [dict(row) for row in self.apps],
            "exclude": sorted(self.exclude),
            "variables": dict(sorted(self.variables.items())),
        }

    @property
    def identity(self):
        return fingerprint(self.request)

    def problem(self, field, message):
        """Locate one later finding, such as an unknown package, in this recipe."""
        return _row(self.origin, self.lines, field, message)


def _row(origin, lines, field, message):
    place = field
    while place and place not in lines:  # A missing field is reported at its parent.
        place = re.sub(r"(?:\.[^.\[]*|\[\d+\]|^[^.\[]+)$", "", place)
    return {"source": origin, "field": field, "line": lines.get(place, 1), "message": message}


def report(rows, hint=None):
    """Raise one error for all findings; return when there is none."""
    if not rows:
        return
    lines = [f"{row['source']}:{row['line']}: " + (f"{row['field']}: " if row["field"] else "") + row["message"]
             for row in rows]
    if len(lines) > 1:
        lines.insert(0, f"{len(rows)} problems in this environment recipe.")
    raise ForgeError("\n".join(lines), hint=hint, details={"problems": rows})


class _Reader:
    """Build plain values from the YAML nodes and remember the line of each field."""

    def __init__(self, origin):
        self.origin, self.lines, self.rows, self.count = origin, {}, [], 0
        self.active = set()

    def refuse(self, field, message):
        self.rows.append(_row(self.origin, self.lines, field, message))

    def value(self, node, field=""):
        self.lines.setdefault(field, node.start_mark.line + 1)
        self.count += 1
        if self.count > MAXIMUM_NODES:
            report([_row(self.origin, self.lines, field, "The recipe is too large after its aliases are expanded.")])
        if not node.tag.startswith(STANDARD):
            return self.refuse(field, f"The YAML tag {node.tag} is not allowed.")
        if id(node) in self.active:
            return self.refuse(field, "This alias refers to itself.")
        self.active.add(id(node))
        try:
            if node.id == "mapping" and node.tag == STANDARD + "map":
                return self._mapping(node, field)
            if node.id == "sequence" and node.tag == STANDARD + "seq":
                return [self.value(item, f"{field}[{index}]") for index, item in enumerate(node.value)]
            if node.id == "scalar":
                return self._scalar(node, field)
            return self.refuse(field, f"The YAML tag {node.tag} is not allowed.")
        finally:
            self.active.discard(id(node))

    def _mapping(self, node, field):
        result = {}
        for key, value in node.value:
            if key.tag == STANDARD + "merge":
                self.refuse(field, "YAML merge keys (<<) are not allowed.")
                continue
            if key.id != "scalar" or key.tag != STANDARD + "str":
                self.lines.setdefault(field, key.start_mark.line + 1)
                self.refuse(field, "Keys must be strings.")
                continue
            name = key.value
            place = f"{field}.{name}" if field else name
            if name in result:
                self.lines[place] = key.start_mark.line + 1
                self.refuse(place, "This field is given twice.")
                continue
            self.lines[place] = key.start_mark.line + 1
            result[name] = self.value(value, place)
        return result

    def _scalar(self, node, field):
        kind = node.tag.removeprefix(STANDARD)
        if kind == "str":
            return node.value
        if kind == "null":
            return None
        if kind == "int" and INTEGER.fullmatch(node.value):
            return int(node.value)
        if kind == "bool" and node.value.lower() in {"true", "false"}:
            return node.value.lower() == "true"
        if kind == "float":
            try:
                number = float(node.value)
            except ValueError:
                number = math.nan
            if math.isfinite(number):
                return number
        # YAML reads 010 as 8, 1:30 as 90 and 2026-01-01 as a date.
        return _Ambiguous(node.value)


class _Ambiguous(str):
    """A plain word that YAML would silently turn into something else."""


def _document(text, origin):
    import yaml  # The readers of installed environments also run in a plain Python.

    if isinstance(text, bytes):
        if len(text) > MAXIMUM_SIZE:
            raise ForgeError(f"Environment recipe is too large: {origin}")
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ForgeError(f"Environment recipe is not UTF-8 text: {origin}") from exc
    if len(text.encode("utf-8")) > MAXIMUM_SIZE:
        raise ForgeError(f"Environment recipe is too large: {origin}")
    try:
        documents = list(yaml.compose_all(text, Loader=yaml.SafeLoader))
    except (yaml.YAMLError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        place = f"{origin}:{mark.line + 1}" if mark else origin
        raise ForgeError(f"Cannot read environment recipe {place}: {getattr(exc, 'problem', None) or exc}") from exc
    if len(documents) > 1:
        raise ForgeError(f"An environment recipe holds one document: {origin}")
    return text, (documents[0] if documents else None)


def controlled(name):
    """Tell whether Forge, a shell, Python or a loader owns this variable."""
    return any(fnmatchcase(name.upper(), pattern) for pattern in CONTROLLED)


def is_path(reference):
    """Separators, a leading dot or tilde and a YAML suffix always mean a path."""
    text = str(reference)
    return "/" in text or "\\" in text or text.startswith((".", "~")) or text.lower().endswith((".yaml", ".yml"))


def check_name(name):
    """Return why a text cannot name an environment, or None."""
    if not isinstance(name, str) or len(name) > MAX_NAME_LENGTH or not NAME.fullmatch(name):
        return f"Use lowercase letters, digits and single hyphens, starting with a letter (at most {MAX_NAME_LENGTH})."
    if name in RESERVED:
        return f"{name} is reserved by Forge."
    return None


class _Checker:
    def __init__(self, reader, data):
        self.reader, self.data = reader, data
        self.refuse = reader.refuse

    def known(self, data, allowed, field=""):
        for key in data:
            if key not in allowed:
                self.refuse(f"{field}.{key}" if field else key, "Unknown field. Use " + ", ".join(allowed) + ".")

    def text(self, value, field):
        if isinstance(value, _Ambiguous) or isinstance(value, (int, float)):
            return self.refuse(field, "Must be a string. Quote this value.")
        if not isinstance(value, str) or not value.strip():
            return self.refuse(field, "Must be a non-empty string.")
        if CONTROL.search(value):
            return self.refuse(field, "Must fit on one line without control characters.")
        return value

    def items(self, field):
        value = self.data.get(field)
        if field not in self.data:
            return []
        if not isinstance(value, list):
            self.refuse(field, "Must be a list.")
            return []
        return value

    def unique(self, values, field, convert=lambda value: value):
        result = []
        for index, value in enumerate(values):
            place = f"{field}[{index}]"
            value = self.text(value, place)
            if value is None:
                continue
            value = convert(value)
            if value in result:
                self.refuse(place, f"{value} is already listed.")
            else:
                result.append(value)
        return result

    def app(self, value, field):
        if isinstance(value, dict):
            self.known(value, APP_FIELDS, field)
            if "name" not in value:
                return self.refuse(field + ".name", "Required field is missing.")
            name, version = self.text(value["name"], field + ".name"), None
            if "version" in value:
                version = self.text(value["version"], field + ".version")
                if version is None:
                    return None
            chosen = value.get("set", {})
            places = {"name": field + ".name", "version": field + ".version"}
        else:
            text = self.text(value, field)
            if text is None:
                return None
            name, separator, version = text.partition("@")
            version, chosen = version if separator else None, {}
            places = {"name": field, "version": field}
        if name is None:
            return None
        if not APP.fullmatch(app_name(name)):
            return self.refuse(places["name"], f"{name!r} is not an app name. A recipe cannot name a path or command.")
        if version is not None:
            from packaging.version import InvalidVersion, Version

            try:
                Version(version)
            except InvalidVersion:
                return self.refuse(places["version"], f"{version!r} is not one exact version of {name}.")
        return {"name": app_name(name), "version": version, "set": self.parameters(chosen, field + ".set")}

    def parameters(self, chosen, field):
        if not isinstance(chosen, dict):
            self.refuse(field, "Must map build parameters to values.")
            return {}
        result = {}
        for key, value in chosen.items():
            place = f"{field}.{key}"
            if not PARAMETER.fullmatch(key):
                self.refuse(place, "This is not a parameter name.")
            elif isinstance(value, _Ambiguous):
                self.refuse(place, "Quote this value.")
            elif not isinstance(value, (str, int, float, bool)) or isinstance(value, str) and CONTROL.search(value):
                self.refuse(place, "Must be one string, number or boolean value.")
            else:
                result[key] = value
        return dict(sorted(result.items()))

    def variables(self):
        value = self.data.get("variables", {})
        if not isinstance(value, dict):
            self.refuse("variables", "Must map variable names to values.")
            return {}
        result = {}
        for key, item in value.items():
            place = f"variables.{key}"
            if not VARIABLE.fullmatch(key):
                self.refuse(place, "This is not a shell variable name.")
            elif controlled(key):
                self.refuse(place, "Forge, Python, the shell or a program loader controls this variable.")
            elif isinstance(item, (_Ambiguous, bool, float)):
                self.refuse(place, "Must be a string or an integer. Quote this value.")
            elif not isinstance(item, (str, int)):
                self.refuse(place, "Must be a string or an integer.")
            elif CONTROL.search(str(item)):
                self.refuse(place, "Must fit on one line without control characters.")
            else:
                result[key] = str(item)
        return result


def parse(text, origin, *, builtin=False, official=False):
    """Check one recipe text. Only Forge itself writes the `default` recipe."""
    from .unified_profiles import presets

    text, node = _document(text, origin)
    reader = _Reader(str(origin))
    data = reader.value(node) if node is not None else None
    if not isinstance(data, dict):
        report(reader.rows or [_row(str(origin), reader.lines, "", "The recipe must be a mapping of fields.")])
    check = _Checker(reader, data)
    check.known(data, FIELDS)
    if type(data.get("schema_version", 1)) is not int or data.get("schema_version", 1) != 1:
        reader.refuse("schema_version", "Only schema version 1 is supported.")
    if data.get("kind") != "environment":
        reader.refuse("kind", "Must be environment.")
    name = data.get("name")
    if "name" not in data:
        reader.refuse("name", "Required field is missing.")
    elif not (builtin and name == "default") and (reason := check_name(name)):
        reader.refuse("name", reason)
    description = ""
    if data.get("description") is not None:
        description = check.text(data["description"], "description") or ""
    known = presets()
    selected = check.unique(check.items("profiles"), "profiles")
    for index, value in enumerate(check.items("profiles")):
        if isinstance(value, str) and value not in known:
            reader.refuse(f"profiles[{index}]", f"{value} is not a built-in profile. Use " + ", ".join(known) + ".")
    if "profiles" in data and data["profiles"] == []:
        reader.refuse("profiles", "List at least one profile, or leave the field out.")
    elif official and "profiles" not in data:
        reader.refuse("profiles", "An official recipe lists its supported profiles.")
    packages = check.unique(check.items("packages"), "packages", str.strip)
    apps = []
    for index, value in enumerate(check.items("apps")):
        if row := check.app(value, f"apps[{index}]"):
            if any(other["name"] == row["name"] for other in apps):
                reader.refuse(f"apps[{index}]", f"{row['name']} is already listed. Choose one version of it.")
            else:
                apps.append(row)
    excluded = check.unique(check.items("exclude"), "exclude", app_name)
    for index, value in enumerate(check.items("exclude")):
        if not isinstance(value, str):
            continue
        if not APP.fullmatch(app_name(value)):
            reader.refuse(f"exclude[{index}]", f"{value!r} is not an app name.")
        elif any(row["name"] == app_name(value) for row in apps):
            reader.refuse(f"exclude[{index}]", f"{value} is also listed in apps.")
    variables = check.variables()
    if not (reader.rows or builtin or packages or apps or variables):
        reader.refuse("", "List at least one package, app or variable.")
    report(reader.rows)
    return Recipe(name, description, tuple(selected), tuple(packages), tuple(apps), tuple(excluded), variables,
                  str(origin), text, reader.lines)


def source_file(reference):
    """Return the recipe file that a path names: the file itself, or DIR/env.yaml."""
    path = Path(reference).expanduser().absolute()
    file = path / FILE if path.is_dir() else path
    if not file.is_file():
        raise ForgeError(
            f"No environment recipe at {file}." if path.is_dir() else f"No {FILE} or recipe file at {path}.",
            hint="A path never falls back to the official catalog. Use a plain name for an official environment.",
        )
    return Path(file.parent.resolve() / file.name)


def load(reference, **options):
    file = source_file(reference)
    try:
        with file.open("rb") as stream:
            content = stream.read(MAXIMUM_SIZE + 1)
    except OSError as exc:
        raise ForgeError(f"Cannot read environment recipe {file}: {exc}") from exc
    return parse(content, file, **options)


def packages(recipe, backend):
    """Map each direct package spec to its name, after the checks that apt itself makes."""
    from . import homebrew_backend, spack_backend

    result, rows = {}, []
    for index, spec in enumerate(recipe.packages):
        try:
            if backend == "spack":
                name = spack_backend.name_of(spec)
                if name in spack_backend.PYTHON_PACKAGES:
                    raise ForgeError("Select Python with pyenv. An environment never installs it.")
            else:
                name = homebrew_backend._formula(spec)
                homebrew_backend._forbid_python(name, spec)
        except ForgeError as exc:
            rows.append(recipe.problem(f"packages[{index}]", str(exc)))
            continue
        if name in result.values():
            rows.append(recipe.problem(f"packages[{index}]", f"{name} is already listed with another spec."))
        else:
            result[spec] = name
    report(rows)
    return result


def dump(document):
    """Write YAML that the same parser accepts. JSON scalars need no shell or YAML quoting rules."""
    lines = []
    for key in FIELDS:
        value = document.get(key)
        if value in (None, "", [], (), {}):
            continue
        if isinstance(value, dict):
            lines += [f"{key}:", *(f"  {name}: {json.dumps(item, ensure_ascii=False)}" for name, item in value.items())]
        elif isinstance(value, (list, tuple)):
            lines += [f"{key}:", *(f"  - {json.dumps(_plain(item), ensure_ascii=False)}" for item in value)]
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False) if key == 'description' else value}")
    return "\n".join(lines) + "\n"


def _plain(item):
    if not isinstance(item, dict):
        return item
    row = {key: value for key, value in item.items() if value not in (None, {})}
    return row["name"] if set(row) == {"name"} else row


def default(package_specs, apps):
    """Describe the direct requests of a profile as its generated `default` recipe."""
    text = "# Written by jforge from the direct apt and build requests of this profile.\n" + dump({
        "schema_version": 1,
        "kind": "environment",
        "name": "default",
        "packages": list(package_specs),
        "apps": [{"name": row["name"], "version": row.get("version"), "set": row.get("set") or {}} for row in apps],
    })
    return parse(text, "default", builtin=True)
