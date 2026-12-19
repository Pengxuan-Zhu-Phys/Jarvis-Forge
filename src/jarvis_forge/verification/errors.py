"""Source locations and diagnostics for static verification."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Location:
    """A position in a project file or a packaged descriptor.

    ``path`` is project-relative or a package resource id. It is never a
    temporary absolute path, so it can participate in a semantic digest.
    """

    path: str
    line: int
    column: int
    pointer: str = ""

    def to_dict(self) -> dict:
        value = {"path": self.path, "line": self.line, "column": self.column}
        if self.pointer:
            value["pointer"] = self.pointer
        return value

    def format(self) -> str:
        return f"{self.path}:{self.line}:{self.column}"


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    location: Location | None = None
    related: tuple[Location, ...] = ()

    def to_dict(self) -> dict:
        value = {"code": self.code, "message": self.message}
        if self.location is not None:
            value["location"] = self.location.to_dict()
        if self.related:
            value["related"] = [item.to_dict() for item in self.related]
        return value

    def format(self) -> str:
        places = []
        if self.location is not None:
            places.append(self.location.format())
        places.extend(item.format() for item in self.related)
        prefix = " ".join(places)
        if prefix:
            return f"{prefix}: {self.message}"
        return self.message


class VerificationError(Exception):
    """Static compilation failed. ``diagnostics`` preserve source positions."""

    def __init__(self, diagnostics: list[Diagnostic] | tuple[Diagnostic, ...]):
        items = tuple(diagnostics)
        if not items:
            raise ValueError("VerificationError requires at least one diagnostic.")
        self.diagnostics = items
        super().__init__("\n".join(item.format() for item in items))


class Diagnostics:
    """Collect every static fault instead of stopping at the first one."""

    def __init__(self):
        self.items: list[Diagnostic] = []

    def add(self, code: str, message: str, location: Location | None = None,
            related: tuple[Location, ...] | list[Location] = ()):
        self.items.append(Diagnostic(code, message, location, tuple(related)))

    def extend(self, error: VerificationError):
        self.items.extend(error.diagnostics)

    def raise_if_any(self):
        if self.items:
            raise VerificationError(self.items)

    def __bool__(self) -> bool:
        return bool(self.items)
