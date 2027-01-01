"""Local module adapters registered by capability name.

The scheduler asks this table for an adapter. It does not branch on a
function name, a case id, or a project name.
"""

from __future__ import annotations

from .assert_equal import AssertEqual
from .calculator import Calculator, Gather
from .command_run import CommandJson, CommandRun
from .json_select import JsonSelect
from .native import CTest, Pytest
from .package_inspect import PackageInspect
from .python_call import PythonCall
from .extension import Extension
from . import checker, tasks


ADAPTERS = {
    "checker.run": Extension(checker.execute),
    "suite.step": Extension(tasks.suite_step),
    "performance.run": Extension(tasks.measure),
    "software.entry": Extension(tasks.entry),
    "bench.step": Extension(tasks.bench_step),
    CTest.capability: CTest(),
    Pytest.capability: Pytest(),
    AssertEqual.capability: AssertEqual(),
    CommandJson.capability: CommandJson(),
    CommandRun.capability: CommandRun(),
    JsonSelect.capability: JsonSelect(),
    PackageInspect.capability: PackageInspect(),
    PythonCall.capability: PythonCall(),
}


_extensions = {}


def _install_providers():
    from pathlib import Path
    from .collider import ADAPTERS as collider
    from .events import ADAPTERS as events
    register_provider(Path(__file__).parents[1] / "descriptors/events.yaml", events)
    register_provider(Path(__file__).parents[1] / "descriptors/collider.yaml", collider)
    register_provider(Path(__file__).parents[1] / "descriptors/calculator.yaml",
                      {"step": Calculator(), "gather": Gather()})


def register_provider(path, adapters):
    """Register a trusted, installed provider. A project can only reference its exact bytes."""
    from ..errors import Diagnostics
    from ..modules.registry import _build_descriptor
    from ..schemaio import validate_document
    from ..yamlutil import load_yaml
    diagnostics = Diagnostics()
    doc = load_yaml(path, logical_path=path.name)
    if not validate_document(doc, "descriptor", diagnostics):
        raise ValueError("Invalid extension descriptor.")
    desc = _build_descriptor(doc, path.name, diagnostics)
    if (diagnostics or desc.provider == "forge" or set(desc.capabilities) != set(adapters)
            or any(not all(callable(getattr(adapter, method, None)) for method in
                           ("implementation", "bind_runtime", "reject", "execute")) for adapter in adapters.values())):
        raise ValueError("An extension must implement its complete descriptor.")
    key = (desc.provider, desc.revision)
    if key in _extensions:
        raise ValueError("Provider revision already registered.")
    _extensions[key] = (desc, dict(adapters))


def _extension(node):
    provider = node["provider"]
    entry = _extensions.get((provider, node["revision"]))
    if entry and entry[0].digest == node["descriptor_digest"]:
        return entry
    return None, {}


def descriptor_for(node, builtin):
    return builtin if node["provider"] == "forge" else _extension(node)[0]


def adapter_for(node):
    if isinstance(node, str):
        return ADAPTERS.get(node)
    if node["provider"] == "forge":
        return ADAPTERS.get(node["capability"])
    return _extension(node)[1].get(node["capability"])


_install_providers()
