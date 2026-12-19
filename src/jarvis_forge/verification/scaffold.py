"""Create the local arithmetic project from the record contract.

This is the local half of project creation. It writes two YAML files and
does not fetch, install, or overwrite an existing directory.
Jarvis-Books Docs/Jarvis-Forge/RECORD_DESIGN.md sections 2 and 3.
"""

from __future__ import annotations

from pathlib import Path

from .errors import Diagnostic, Location, VerificationError


ARITHMETIC_RECORD = """\
schema_version: 1
kind: record
name: arithmetic
revision: "1.0.0"
title: Integer addition
default: daily
subject: {id: runtime, kind: command, name: python3}
environment:
  python: {version: ">=3.11"}
parameters: {left: 1, right: 2, expected: 3}
modules:
  sum:
    type: python.call
    uses: {python: subject}
    inputs:
      function: operator.add
      args: ["${parameters.left}", "${parameters.right}"]
  verify:
    type: assert.equal
    inputs:
      actual: "${sum.result}"
      expected: "${parameters.expected}"
cases:
  addition:
    title: Adding 1 and 2 returns 3
    target: verify
    observe:
      value: {from: "${sum.result}", unit: "1", compare: record}
plans:
  check: [addition]
  daily: [addition]
execution: {require: passed}
"""


PLAYLIST = """\
schema_version: 1
kind: playlist
name: validation
revision: "1.0.0"
title: Function checks
records:
  - card: bin/arithmetic.yaml
    plan: daily
"""


def create_local_project(directory) -> Path:
    """Create ``jarvis.forge.yaml`` and ``bin/arithmetic.yaml``.

    ``directory`` must not already exist. A file or directory at that path
    is left untouched and reported as ``project.exists``.
    """
    target = Path(directory).absolute()
    if target.exists() or target.is_symlink():
        raise VerificationError([Diagnostic(
            "project.exists",
            f"Refusing to overwrite existing directory {target.name!r}.",
            Location(str(target), 1, 1),
        )])
    target.mkdir(parents=True)
    (target / "bin").mkdir()
    for name in ("modules", "data", "deps"):
        (target / name).mkdir()
    (target / "jarvis.forge.yaml").write_text(PLAYLIST, encoding="utf-8")
    (target / "bin" / "arithmetic.yaml").write_text(ARITHMETIC_RECORD, encoding="utf-8")
    return target
