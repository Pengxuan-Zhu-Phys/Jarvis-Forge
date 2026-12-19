"""Forge verification plans and local execution.

``compile_target`` accepts a record file, a project directory, a playlist
file, or a short record name. It returns a JSON plan draft or raises
``VerificationError``. It does not install software, import user functions,
start processes, download inputs, or write project state.

``run_target`` executes a compiled record in an already prepared local
environment. The ``validate``, ``check``, ``run``, ``status``, and
``compare`` commands call the same services.

``plan_preparation`` is the read-only inventory shared by ``check --dry-run``,
``run --dry-run`` and ``project install``. It does not install
software or switch the saved profile.

Jarvis-Books Docs/Jarvis-Forge/VERIFICATION_LEDGER.md batches A1 through B3.
"""

from .delivery import create_project, fetch_project
from .errors import Diagnostic, Location, VerificationError
from .evidence import read_result
from .model import Limits
from .planning import compile_target
from .preparation import plan_preparation
from .resume import resume_run
from .run import execute_plan, run_target
from .scaffold import create_local_project
from .schemaio import execution_schema_texts, schema_texts
from .validity import assess

__all__ = [
    "Diagnostic",
    "Limits",
    "Location",
    "VerificationError",
    "assess",
    "compile_target",
    "create_local_project",
    "create_project",
    "execute_plan",
    "execution_schema_texts",
    "fetch_project",
    "plan_preparation",
    "read_result",
    "resume_run",
    "run_target",
    "schema_texts",
]
