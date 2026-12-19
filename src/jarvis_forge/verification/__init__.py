"""Read-only static compiler for Forge verification projects.

``compile_target`` accepts a record file, a project directory, a playlist
file, or a short record name. It returns a JSON plan draft or raises
``VerificationError``. It does not install software, import user functions,
start processes, download inputs, or write project state.

Jarvis-Books Docs/Jarvis-Forge/VERIFICATION_LEDGER.md batch A1.
"""

from .errors import Diagnostic, Location, VerificationError
from .model import Limits
from .planning import compile_target
from .schemaio import schema_texts

__all__ = [
    "Diagnostic",
    "Limits",
    "Location",
    "VerificationError",
    "compile_target",
    "schema_texts",
]
