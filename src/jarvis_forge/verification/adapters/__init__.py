"""Local module adapters registered by capability name.

The scheduler asks this table for an adapter. It does not branch on a
function name, a case id, or a project name.
"""

from __future__ import annotations

from .assert_equal import AssertEqual
from .command_run import CommandJson, CommandRun
from .json_select import JsonSelect
from .native import CTest, Pytest
from .package_inspect import PackageInspect
from .python_call import PythonCall


ADAPTERS = {
    CTest.capability: CTest(),
    Pytest.capability: Pytest(),
    AssertEqual.capability: AssertEqual(),
    CommandJson.capability: CommandJson(),
    CommandRun.capability: CommandRun(),
    JsonSelect.capability: JsonSelect(),
    PackageInspect.capability: PackageInspect(),
    PythonCall.capability: PythonCall(),
}


def adapter_for(capability: str):
    return ADAPTERS.get(capability)
