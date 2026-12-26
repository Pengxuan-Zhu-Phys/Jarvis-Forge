"""List declared cases statically. Native collection always requires explicit dispatch."""

from __future__ import annotations


DISCOVERERS: dict = {}


def discover(draft: dict) -> dict:
    """Static inspection for validation. Never start a test framework here."""
    declared = []
    if draft.get("schema") == "jforge.verification.playlist-draft/1":
        for member in draft.get("members") or []:
            plan = member.get("plan")
            if isinstance(plan, dict):
                declared.extend(plan.get("selection", {}).get("cases") or [])
    else:
        declared = list((draft.get("selection") or {}).get("cases") or [])
    discovered = []
    for name, finder in DISCOVERERS.items():
        discovered.extend(finder(draft, name))
    return {
        "declared": declared,
        "discovered": discovered,
        "status": "unavailable" if not DISCOVERERS else "recorded",
        "code": "" if DISCOVERERS else "discover.unavailable",
    }


def native_inventory(draft, project, runtime):
    """Collect only directly bound native trees. Never execute upstream producers."""
    from .adapters import adapter_for
    from .binding import prepare
    from .values import input_problems, resolve_inputs
    from ..storage import ForgeError

    prepared = prepare(draft, project, runtime=runtime)
    if prepared["environment"]["status"] != "verified":
        raise ForgeError(" ".join(prepared["environment"]["reasons"]))
    results = []
    for node in draft["nodes"]:
        adapter = adapter_for(node)
        if not hasattr(adapter, "inventory"):
            continue
        values, _, problem = resolve_inputs(node["inputs"], prepared["published"])
        if problem:
            raise ForgeError(f"Cannot discover {node['path']} before producing its inputs.")
        capability = prepared["builtin"].capabilities[node["capability"]]
        problems = input_problems(capability, values)
        if problems:
            raise ForgeError(problems[0]["message"])
        bound = adapter.bind_runtime(node["uses"], prepared["bindings"])
        if "diagnostic" in bound:
            raise ForgeError(bound["diagnostic"]["message"])
        call = {**bound, "inputs": values, "project": project, "process": prepared.get("processes", {}).get(node["path"], prepared["process"]),
                "variables": draft["environment"].get("variables", {}),
                "timeout": node.get("timeout_seconds") or draft["execution"].get("timeout_seconds") or 60}
        if rejected := adapter.reject(call):
            raise ForgeError(rejected["message"])
        names = adapter.inventory(call)
        declared = values["tests"]
        results.append({"instance": node["path"], "runner": node["capability"], "declared": declared,
                        "discovered": names, "missing": sorted(set(declared) - set(names)),
                        "unexpected": sorted(set(names) - set(declared))})
    return results
