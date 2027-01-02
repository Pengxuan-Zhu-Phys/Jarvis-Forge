"""Bind an explicitly selected YAML invocation to the installed command tree.

Values go through Click's parameter conversion, never through a shell or a
second argv parser. In particular a YAML argument beginning with '-' is data.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

from .storage import ForgeError


@dataclass(frozen=True)
class Request:
    path: str
    digest: str
    data: dict


current: ContextVar[Request | None] = ContextVar("forge_cli_request", default=None)


def read(args):
    """Consume only the explicit config selector, respecting the argv boundary."""
    before = args[:args.index("--")] if "--" in args else args
    positions = [i for i, arg in enumerate(before) if arg == "--config" or arg.startswith("--config=")]
    if not positions:
        return None, args
    if len(positions) != 1:
        raise ForgeError("Choose one --config file.")
    start = positions[0]
    end = start + 1
    if before[start] == "--config":
        if end == len(before) or before[end].startswith("-"):
            raise ForgeError("--config requires a YAML file.")
        name = before[end]
        end += 1
    else:
        name = before[start].split("=", 1)[1]
    args = args[:start] + args[end:]
    if any(flag in before for flag in ("--help", "-h", "--version", "-v", "-V")):
        return None, args
    from .verification.errors import VerificationError
    from .verification.yamlutil import load_yaml_bytes
    try:
        with Path(name).open("rb") as stream:
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ForgeError(f"{name}: CLI configuration exceeds 1 MiB.")
        doc = load_yaml_bytes(raw, name, quoted_keys=())
    except (OSError, VerificationError, ValueError) as exc:
        raise ForgeError(f"Cannot read CLI configuration {name}: {exc}") from exc
    if not isinstance(doc.data, dict):
        raise ForgeError(f"{name}: expected a mapping with command, args and options.")
    return Request(name, doc.digest, doc.data), args


def _flags(cmd):
    return {flag: p for p in cmd.params if not getattr(p, "hidden", False)
            for flag in p.opts if flag.startswith("-")}


def _route(root, args):
    """Locate subcommands without executing any callbacks, including group setup."""
    route = [root]
    pos = 0
    while pos < len(args) and getattr(route[-1], "commands", None):
        cmd = route[-1]
        token = args[pos]
        if token == "--":
            break
        if token.startswith("-"):
            key, eq, _ = token.partition("=")
            param = _flags(cmd).get(key)
            pos += 2 if param and not param.is_flag and not eq else 1
            continue
        if token not in cmd.commands:
            break
        route.append(cmd.commands[token])
        pos += 1
    return route


def select_command(root, args, request):
    data = request.data
    unexpected = set(data) - {"command", "args", "options", "globals"}
    if unexpected:
        raise ForgeError(f"{request.path}: unknown field {sorted(unexpected)[0]!r}.")
    name = data.get("command")
    if not isinstance(name, str) or not name.split():
        raise ForgeError(f"{request.path}: set command to a jforge command name.")
    path = name.split()
    node = root
    for word in path:
        node = getattr(node, "commands", {}).get(word)
        if node is None or node.hidden:
            raise ForgeError(f"{request.path}: unknown public command {name!r}.")
    if getattr(node, "commands", None):
        raise ForgeError(f"{request.path}: choose a subcommand of {name}.")
    # Keep explicit root switches (especially the software --profile) at root.
    i = 0
    while i < len(args):
        key, eq, _ = args[i].partition("=")
        param = _flags(root).get(key)
        if param is None:
            break
        i += 2 if not param.is_flag and not eq else 1
    if i < len(args) and args[i] in root.commands:
        if _route(root, args)[-1] is not node:
            raise ForgeError(f"{request.path}: command {name!r} does not match the CLI.")
        return args
    return [*args[:i], *path, *args[i:]]


def _value(param, value, label):
    if param.is_flag:
        if type(value) is not bool:
            raise ForgeError(f"{label} requires true or false.")
        return value
    values = value if isinstance(value, list) else [value]
    if isinstance(value, list) and not param.multiple:
        raise ForgeError(f"{label} accepts one value.")
    if not values or not all(type(v) in (int, float, str) for v in values):
        raise ForgeError(f"{label} requires a value or a nonempty list of values.")
    # Let the command's type, range and path validators see the same input as argv.
    converted = [str(v) for v in values]
    return converted if param.multiple else converted[0]


def defaults(root, args, request):
    """Check capabilities before any side effect. A preview can never fall through."""
    before = args[:args.index("--")] if "--" in args else args
    if not request and "--dry-run" not in before:
        return {}
    route = _route(root, before)
    leaf = route[-1]
    options = _flags(leaf)
    # Click can resume subcommand parsing after a group's "--". Its root
    # preview switch alone says nothing about that subcommand's capabilities.
    if "--dry-run" in before and (getattr(leaf, "commands", None) or "--dry-run" not in options):
        command = " ".join(cmd.name for cmd in route[1:])
        parent = route[-2] if len(route) > 1 else None
        hint = f"jforge {command} -h"
        if leaf.name == "run" and parent and "plan" in parent.commands:
            hint = "jforge " + " ".join([*(cmd.name for cmd in route[1:-1]), "plan", "-h"])
        raise ForgeError(f"jforge {command} does not support --dry-run. Nothing was executed.",
                         hint=hint)
    maps = [{}]
    for cmd in route[1:]:
        maps.append(maps[-1].setdefault(cmd.name, {}))
    if not request:
        maps[-1][options["--dry-run"].name] = True
        return maps[0]
    if [cmd.name for cmd in route[1:]] != request.data["command"].split():
        raise ForgeError(f"{request.path}: cannot resolve the requested command.")
    # Canonical names outrank compatibility aliases (e.g. the old test
    # --profile selector must not shadow the global software profile in YAML).
    flags = {}
    for index, cmd in enumerate(route):
        for key, param in _flags(cmd).items():
            if key == param.opts[0] or key not in flags:
                flags[key] = (index, param)
    for section in ("globals", "options"):
        items = request.data.get(section, {})
        if not isinstance(items, dict):
            raise ForgeError(f"{request.path}: {section} must be a mapping.")
        for key, value in items.items():
            label = f"{request.path}: {section}.{key}"
            flag = "--" + key.replace("_", "-")
            binding = flags.get(flag)
            if section == "globals":
                binding = (0, _flags(root)[flag]) if flag in _flags(root) else None
            if not binding or flag in {"--config", "--version"}:
                raise ForgeError(f"{label} is not a command option.")
            index, param = binding
            if flag in {"--yes", "--dry-run"}:
                if flag not in options:
                    raise ForgeError(f"{label} is not supported by this command.")
                index, param = len(route) - 1, options[flag]
            if param.name in maps[index]:
                raise ForgeError(f"{label} specifies the same option twice.")
            maps[index][param.name] = _value(param, value, label)
    positional = request.data.get("args", [])
    if not isinstance(positional, list) or not all(type(v) in (str, int, float) for v in positional):
        raise ForgeError(f"{request.path}: args must be a list of positional arguments.")
    remaining = [str(v) for v in positional]
    for param in leaf.params:
        if param.opts[0].startswith("-") or not remaining:
            continue
        if param.nargs == -1:
            maps[-1][param.name], remaining = remaining, []
        else:
            maps[-1][param.name] = remaining.pop(0)
    if remaining:
        raise ForgeError(f"{request.path}: too many positional arguments.")
    # Match aliases by their parameter identity. Reject contradictory switches
    # instead of letting argv order decide whether the command should execute.
    overrides = {}
    consumed = []
    for i, token in enumerate(before):
        flag, eq, value = token.partition("=")
        if flag not in flags:
            continue
        index, param = flags[flag]
        if not param.is_flag:
            continue
        if eq:
            if value not in ("true", "false") or param.name not in maps[index]:
                raise ForgeError(f"Use {flag}=true or {flag}=false only for a configured switch.")
            consumed.append(i)
        enabled = not eq or value == "true"
        if overrides.setdefault((index, param.name), enabled) != enabled:
            raise ForgeError(f"Conflicting values for {param.opts[0]}. Nothing was executed.")
        if eq:
            maps[index][param.name] = enabled
    for i in reversed(consumed):
        del args[i]
    for flag in ("--dry-run", "--yes"):
        if flag in options:
            param = options[flag]
            if maps[-1].get(param.name) or flag in before:
                maps[-1][param.name] = True
                maps[0][_flags(root)[flag].name] = True
    return maps[0]


def receipt():
    """Record the final typed arguments, including CLI overrides, separately from evidence."""
    request = current.get()
    if request is None:
        return None
    try:
        from typer._click.globals import get_current_context
    except ImportError:
        from click import get_current_context
    ctx = get_current_context(silent=True)
    if ctx is None:
        return None
    values = {}
    scope = request.data["command"].split()
    while ctx:
        for p in ctx.command.params:
            if p.name not in ctx.params or p.name == "config_file":
                continue
            value = ctx.params[p.name]
            if value is None or getattr(p, "hidden", False):
                continue
            key = p.opts[0].lstrip("-")
            if not ctx.parent and key in {"version", "yes", "dry-run"}:
                continue
            if ctx.parent and key in ("dry-run", "yes"):
                value = value or ctx.find_root().params.get(key.replace("-", "_"), False)
            if isinstance(value, (list, tuple)):
                value = [str(v) for v in value]
            if isinstance(value, Path):
                value = str(value)
            values.setdefault(" ".join(scope) if scope else "global", {})[key] = value
        if scope:
            scope.pop()
        ctx = ctx.parent
    return {"file": request.path, "sha256": request.digest,
            "command": request.data["command"], "parameters": values}
