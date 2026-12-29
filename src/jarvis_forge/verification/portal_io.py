"""Forge's boundary to Portal V2 for one private calculator attempt."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from pathlib import Path

from jsonschema import Draft202012Validator

from .formulas import NumericBindings
from .paths import contained, relative_parts


class PortalIO:
    """Operate on bound slots. Resource handles must already be staged in the attempt."""

    def __init__(self, root: Path, *, functions=(), registry=None):
        self.root = root.resolve(strict=True)
        if not self.root.is_dir():
            raise NotADirectoryError(root)
        if registry is None:
            from jarvis_portal.v2 import create_entry_point_registry

            registry = create_entry_point_registry(on_error="raise")
        self.registry = registry
        self.evaluate = NumericBindings(functions)

    def _path(self, value):
        path, error = contained(self.root, value)
        if error or path.is_symlink() or path.resolve() != path:
            raise ValueError(f"Unsafe attempt path: {value!r}")
        return path

    def _context(self, destination=None, staged=None):
        from jarvis_portal.context import IOContext

        def resolve(name):
            path = self._path(name)
            return str(staged if path == destination else path)

        return IOContext(
            project_root=str(self.root),
            resolve_path=resolve,
            evaluate_expression=self.evaluate,
        )

    def check(self, direction, slot, names=(), *, planned=False):
        """Preflight the effective adapter before starting any expensive command."""
        if direction not in ("input", "output"):
            raise ValueError(f"Invalid IO direction: {direction}")
        def check_path(value):
            if not planned:
                self._path(value)
            elif not relative_parts(value):
                raise ValueError(f"Unsafe attempt path: {value!r}")

        spec = dict(slot)
        if direction == "input" and "source" in spec:
            check_path(spec.pop("source"))
        if not isinstance(spec.get("type"), str):
            raise ValueError(f"Missing {direction} format")
        schema = self.registry.schema_for(spec["type"], direction)
        if not schema:
            raise ValueError(f"Missing {direction} schema for {spec['type']}")
        problem = next(Draft202012Validator(schema).iter_errors(spec), None)
        if problem:
            raise ValueError(
                f"{direction} {spec.get('name')} {problem.json_path}: {problem.message}"
            )
        check_path(spec["path"])
        if direction == "output":
            keys = [var["name"] for var in spec.get("variables", [])]
            if len(keys) != len(set(keys)):
                raise ValueError(f"Duplicate field in {spec['name']}")
        for action in spec.get("actions", []):
            if "source" in action and action["source"] not in names:
                raise ValueError(f"Missing file binding for {spec['name']}")
            for var in action.get("variables", []):
                if "expression" in var:
                    try:
                        self.evaluate.check(str(var["expression"]), names)
                    except (KeyError, ValueError) as exc:
                        raise ValueError(f"{var.get('name')}: {exc}") from exc
                elif "value" not in var and "name" in var and var["name"] not in names:
                    raise ValueError(f"Missing input {var['name']} in {spec['name']}")
        return spec

    async def write(self, slot, data):
        spec = self.check("input", slot, data)
        adapter = self.registry.get(spec["type"], "input")
        dest = self._path(spec["path"])
        if dest.exists():
            raise FileExistsError(dest)
        source = self._path(slot["source"]) if "source" in slot else None
        if source is not None and not source.is_file():
            raise FileNotFoundError(source)
        for action in spec.get("actions", []):
            if "source" in action:
                bound = self._path(data[action["source"]])
                if not bound.is_file():
                    raise FileNotFoundError(bound)

        dest.parent.mkdir(parents=True, exist_ok=True)
        # Keep the adapter's logical name and path intact. The context routes
        # its writes to a private file, including writes by legacy adapters.
        with tempfile.TemporaryDirectory(dir=dest.parent) as directory:
            staged = Path(directory) / dest.name
            ctx = self._context(dest, staged)

            async def render():
                if source is not None:
                    await asyncio.to_thread(shutil.copyfile, source, staged)
                return await adapter.write_input(ctx, spec, data)

            task = asyncio.create_task(render())
            try:
                derived = await asyncio.shield(task)
            except asyncio.CancelledError:
                # A blocking adapter may still be writing on another thread.
                await asyncio.gather(task, return_exceptions=True)
                raise
            if staged.is_symlink() or not staged.is_file():
                raise ValueError(f"Input {spec['name']} was not materialized")
            # Atomic, same-filesystem publication without replacing an existing file.
            os.link(staged, self._path(spec["path"]))
            return derived

    async def read(self, slot):
        spec = self.check("output", slot)
        path = self._path(spec["path"])
        if not path.is_file():
            raise FileNotFoundError(path)
        adapter = self.registry.get(spec["type"], "output")
        values = await adapter.read_output(self._context(), spec)
        keys = [var["name"] for var in spec.get("variables", [])]
        missing = [key for key in keys if values.get(key) is None]
        if missing:
            raise ValueError(f"Missing required fields in {spec['name']}: {missing}")
        return {key: values[key] for key in keys}
