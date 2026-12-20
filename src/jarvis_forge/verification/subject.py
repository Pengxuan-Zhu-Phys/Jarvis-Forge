"""Software and resource requirements of one compiled closure.

The compiler has already dropped cases, modules and branches that the
selected plan does not use. This module only reads that draft. It does not
look at the rest of the record, install software, or name a particular
package.
"""

from __future__ import annotations

from dataclasses import dataclass


NATIVE_KINDS = ("package", "app", "exclude", "environment", "profile")


@dataclass(frozen=True)
class Requirement:
    """One demand introduced by the selected closure."""

    kind: str
    name: str
    source: str
    record: str
    detail: dict

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "name": self.name,
            "source": self.source,
            "record": self.record,
            "detail": self.detail,
        }


def from_draft(draft: dict) -> list[Requirement]:
    """Requirements that this sealed draft actually retained."""
    source = draft.get("source") or {}
    record = source.get("name") or ""
    path = source.get("path") or record
    rows: list[Requirement] = []
    environment = draft.get("environment") or {}
    form = environment.get("form")
    if form == "recipe":
        rows.append(Requirement(
            "environment", environment["recipe"], f"{path}#environment", record,
            {"form": "recipe", "revision": environment.get("revision")},
        ))
    elif form == "inline":
        for spec in environment.get("packages") or []:
            rows.append(Requirement(
                "package", str(spec), f"{path}#environment/packages", record, {"spec": str(spec)},
            ))
        for app in environment.get("apps") or []:
            name, version = _app(app)
            rows.append(Requirement(
                "app", name, f"{path}#environment/apps", record, {"version": version, "spec": app},
            ))
        for name in environment.get("exclude") or []:
            rows.append(Requirement(
                "exclude", str(name), f"{path}#environment/exclude", record, {},
            ))
        if environment.get("variables"):
            rows.append(Requirement(
                "environment", "variables", f"{path}#environment/variables", record,
                {"variables": dict(environment["variables"])},
            ))
        python = environment.get("python") or {}
        if python.get("version") or python.get("modules"):
            rows.append(Requirement(
                "python", "python", f"{path}#environment/python", record,
                {"version": python.get("version"), "modules": list(python.get("modules") or [])},
            ))
            for module in python.get("modules") or []:
                rows.append(Requirement(
                    "module", str(module), f"{path}#environment/python/modules", record, {},
                ))
        if environment.get("profiles"):
            rows.append(Requirement(
                "profile", "constraint", f"{path}#environment/profiles", record,
                {"profiles": list(environment["profiles"])},
            ))
    for tool in draft.get("tools") or []:
        rows.extend(_tool(draft, tool, path, record))
    for resource in draft.get("resources") or []:
        rows.append(Requirement(
            "resource", resource["id"], f"{path}#inputs/{resource['id']}", record, dict(resource),
        ))
    return rows


def native(requirements: list[Requirement]) -> bool:
    """True when the closure needs a Forge profile or a managed environment."""
    return any(item.kind in NATIVE_KINDS for item in requirements)


def _tool(draft: dict, tool: dict, path: str, record: str) -> list[Requirement]:
    source = f"{path}#tools/{tool['id']}"
    detail = {
        key: tool[key]
        for key in ("id", "role", "kind", "version", "module", "entry", "package", "input")
        if key in tool
    }
    detail["nodes"] = [item.get("node") for item in tool.get("reasons") or [] if item.get("node")]
    kind = tool["kind"]
    rows = []
    if kind == "python" or kind == "command" and _interprets(draft, tool["id"]):
        rows.append(Requirement("python", tool["name"], source, record, detail))
        for module in python_modules(draft, tool["id"]):
            rows.append(Requirement("module", module, source, record, {"tool": tool["id"]}))
        if kind == "python" and tool.get("module"):
            rows.append(Requirement("module", tool["module"], source, record, {"tool": tool["id"]}))
    elif kind == "command":
        rows.append(Requirement("command", tool["name"], source, record, detail))
    elif kind == "package" and tool.get("package"):
        rows.append(Requirement("distribution", tool["name"], source, record, detail))
    elif kind == "package":
        rows.append(Requirement("package", tool["name"], source, record, detail))
    elif kind == "app":
        rows.append(Requirement("app", tool["name"], source, record, {"version": tool.get("version"), **detail}))
    else:
        rows.append(Requirement(kind, tool["name"], source, record, detail))
    return rows


def _interprets(draft: dict, tool_id: str) -> bool:
    for node in draft.get("nodes") or []:
        for use in node.get("uses") or []:
            if use.get("tool") == tool_id and use.get("capability") == "python-interpreter":
                return True
    return False


def python_modules(draft: dict, tool_id: str) -> list[str]:
    """Share one module inventory across planning and binding for the selected interpreter."""
    from .adapters import adapter_for

    found = []
    for node in draft.get("nodes") or []:
        if not any(use.get("tool") == tool_id and use.get("capability") == "python-interpreter" for use in node.get("uses") or []):
            continue
        adapter = adapter_for(node["capability"])
        for module in getattr(adapter, "python_modules", ()):
            if module not in found:
                found.append(module)
        for item in node.get("inputs") or []:
            if item.get("port") != "function" or not isinstance(item.get("value"), str):
                continue
            function = item["value"]
            if "." in function and all(part.isidentifier() for part in function.split(".")):
                module = function.rsplit(".", 1)[0]
                if module not in found:
                    found.append(module)
    return found


def _app(value) -> tuple[str, str | None]:
    if isinstance(value, dict):
        return str(value.get("name") or ""), value.get("version")
    text = str(value)
    name, separator, version = text.partition("@")
    return name, version if separator else None
