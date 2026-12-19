"""Local module adapters registered by capability name.

The scheduler asks this table for an adapter. It does not branch on a
function name, a case id, or a project name.
"""

from __future__ import annotations

from .assert_equal import AssertEqual
from .command_run import CommandRun
from .json_select import JsonSelect
from .package_inspect import PackageInspect
from .python_call import PythonCall


ADAPTERS = {
    AssertEqual.capability: AssertEqual(),
    CommandRun.capability: CommandRun(),
    JsonSelect.capability: JsonSelect(),
    PackageInspect.capability: PackageInspect(),
    PythonCall.capability: PythonCall(),
}


def adapter_for(capability: str):
    return ADAPTERS.get(capability)
