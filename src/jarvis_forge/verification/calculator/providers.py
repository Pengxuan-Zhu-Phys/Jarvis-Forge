"""Optional Calculator integrations. Resolve only what the current step uses."""

from __future__ import annotations

from dataclasses import dataclass
from importlib import import_module, metadata
from pathlib import Path

from packaging.version import InvalidVersion, Version

from ..identity import canonical, digest_text, file_digest


class ProviderError(ValueError):
    """A dependency problem, distinct from a malformed recipe."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Provider:
    distribution: str
    module: str
    minimum: str

    def problem(self, detail, *, version=None, missing=False):
        installed = f" {version}" if version else ""
        return ProviderError(
            "software.missing" if missing else "software.incompatible",
            f"{self.distribution}{installed}: {detail}. "
            "Check the active Forge interpreter and install compatible dependencies with "
            "python -m pip install --upgrade 'Jarvis-Forge[calculator]'.",
        )

    def version(self):
        try:
            version = metadata.version(self.distribution)
        except metadata.PackageNotFoundError as exc:
            raise self.problem("not installed", missing=True) from exc
        try:
            supported = Version(version) >= Version(self.minimum)
        except (InvalidVersion, TypeError):
            supported = False
        if not supported:
            raise self.problem(f"requires version >= {self.minimum}", version=version)
        return version

    def load(self, submodule="", *, attribute=None, version=None):
        version = version or self.version()
        try:
            module = import_module(self.module + submodule)
            if attribute is None:
                return module
            api = getattr(module, attribute)
            if not callable(api):
                raise TypeError(f"{attribute} is not callable")
            return api
        except (ImportError, AttributeError, TypeError, OSError) as exc:
            raise self.problem(f"cannot load {attribute or self.module} ({exc})", version=version) from exc

    def registry(self, factory, methods, *, version, **options):
        try:
            registry = factory(**options)
            for method in methods:
                if not callable(getattr(registry, method, None)):
                    raise TypeError(f"missing {method}")
            return registry
        except Exception as exc:
            raise self.problem(f"cannot initialize the registry ({exc})", version=version) from exc

    def identity(self):
        version = self.version()
        root = Path(self.load(version=version).__file__).parent
        files = {
            p.relative_to(root).as_posix(): file_digest(p)
            for p in sorted(root.rglob("*"))
            if p.is_file() and p.suffix in {".py", ".json", ".so"}
        }
        return {"version": version, "digest": digest_text(canonical(files))}


# 1.6.0 is the first release with typed replacement and the event readers.
# Individual slots must also match the effective adapter, including adapters
# registered by third parties.
PORTAL = Provider("Jarvis-HEP-Portal", "jarvis_portal", "1.6.0")
OPERAS = Provider("Jarvis-Operas", "jarvis_operas", "1.6.1")
