"""The Forge-side binding contract can run without optional scientific packages."""

import asyncio
from types import SimpleNamespace

import pytest

from jarvis_forge.verification.formulas import NumericBindings
from jarvis_forge.verification.portal_io import PortalIO


def test_numeric_bindings():
    declaration = SimpleNamespace(full_name="math.add", arity=2, supports_numpy=True)
    operators = SimpleNamespace(
        get=lambda name: declaration, call=lambda name, a, b: a + b
    )
    calc = NumericBindings({"math.add"}, registry=operators)
    data = {"seed": 4242, "delta": 1000}
    value = calc("math.add(seed, delta)", data)
    assert type(value) is int and value == 5242
    assert calc("math.add(seed, -delta) / 2", data) == 1621
    for formula in (
        "sum(seed, delta)",
        "math.add(seed)",
        "math.bad(seed)",
        "unknown - unknown",
        "seed.real",
        "seed[0]",
        "2**100",
        "str(seed)",
        "math.add(a=seed,b=delta)",
        "0.0 + True",
        "1e999",
    ):
        with pytest.raises(ValueError):
            calc(formula, data)
    with pytest.raises(ValueError, match="namespace"):
        calc("math.add(seed, 1)", dict(data, math=1))
    with pytest.raises(ValueError):
        calc("seed", {"seed": False})
    with pytest.raises(ValueError):
        NumericBindings()("math.add(seed, 1)", data)


def test_slot_preflight(tmp_path):
    def schema_for(name, direction):
        if name == "Unknown":
            return None
        return {
            "type": "object",
            "required": ["path", "name", "type"],
            "properties": {"type": {"const": "Demo"}},
            "not": {"required": ["source"]},
        }

    adapter = SimpleNamespace(write_input=lambda *_: None, read_output=lambda *_: None)
    bridge = PortalIO(tmp_path, registry=SimpleNamespace(schema_for=schema_for, get=lambda *_: adapter))
    slot = dict(name="card", type="Demo", source="original", path="run/file")
    assert "source" not in bridge.check("input", slot)
    assert slot["source"] == "original"
    bridge.check("input", dict(slot, actions=[dict(variables=[dict(value=0)])]))
    (tmp_path / "link").symlink_to(tmp_path.parent)
    for bad in (
        dict(type="Unknown"),
        dict(type="wrong"),
        dict(path="../escape"),
        dict(source="link/escape"),
        dict(source="/abs"),
        dict(path="link/file"),
        dict(actions=[dict(variables=[dict(name="missing")])]),
        dict(actions=[dict(variables=[dict(name="x", expression="unknown+1")])]),
    ):
        with pytest.raises(ValueError):
            bridge.check("input", dict(slot, **bad))
    with pytest.raises(ValueError):
        bridge.check(
            "output",
            dict(name="r", type="Demo", path="r", variables=[{"name": "a"}] * 2),
        )


def test_private_io(tmp_path, monkeypatch):
    async def write(ctx, spec, data):
        assert "source" not in spec
        path = ctx
        if data.get("partial"):
            path.write_bytes(b"partial")
            raise ValueError("incomplete output")
        assert path.read_bytes() == b"template"
        if data.get("fail"):
            raise ValueError("invalid template")
        path.write_bytes(b"rendered")
        return {"x": 4}

    async def read(ctx, spec):
        return {"x": 0, "y": False, "ignored": 42, "empty": [], "null": None}

    adapter = SimpleNamespace(write_input=write, read_output=read)
    registry = SimpleNamespace(
        get=lambda *_: adapter, schema_for=lambda *_: {"type": "object"}
    )
    bridge = PortalIO(tmp_path, registry=registry)
    monkeypatch.setattr(bridge, "_context", lambda dest=None, staged=None: staged)
    original = tmp_path / "original"
    original.write_bytes(b"template")
    slot = dict(name="card", type="Demo", source="original", path="run/input")
    with pytest.raises(ValueError, match="incomplete output"):
        asyncio.run(
            bridge.write(
                dict(name="fresh", type="Demo", path="fresh"), {"partial": True}
            )
        )
    assert not (tmp_path / "fresh").exists()
    with pytest.raises(FileNotFoundError):
        asyncio.run(
            bridge.write(dict(slot, actions=[dict(source="file")]), {"file": "absent"})
        )
    with pytest.raises(ValueError, match="invalid template"):
        asyncio.run(bridge.write(slot, {"fail": True}))
    assert not (tmp_path / "run/input").exists()
    assert original.read_bytes() == b"template"
    assert asyncio.run(bridge.write(slot, {})) == {"x": 4}
    assert original.read_bytes() == b"template"
    assert (tmp_path / "run/input").read_bytes() == b"rendered"
    with pytest.raises(FileExistsError):
        asyncio.run(bridge.write(slot, {}))

    async def cancel_during_render():
        started, finish = asyncio.Event(), asyncio.Event()

        async def blocked(ctx, spec, data):
            started.set()
            await finish.wait()
            ctx.write_bytes(b"late")
            return {}

        adapter.write_input = blocked
        operation = asyncio.create_task(bridge.write(dict(slot, path="cancelled"), {}))
        await started.wait()
        operation.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await operation
        assert not (tmp_path / "cancelled").exists()

    asyncio.run(cancel_during_render())
    out = dict(
        name="out",
        type="Demo",
        path="run/input",
        variables=[dict(name=x) for x in ("x", "y", "empty")],
    )
    assert asyncio.run(bridge.read(out)) == {"x": 0, "y": False, "empty": []}
    for key in ("null", "missing"):
        with pytest.raises(ValueError, match=key):
            asyncio.run(bridge.read(dict(out, variables=[dict(name=key)])))


def test_missing_integrations_are_lazy(tmp_path, monkeypatch):
    """Artifact-only plans and built-in arithmetic do not resolve optional packages."""
    from jarvis_forge.verification.calculator import providers, validation

    def missing(name):
        raise providers.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(providers.metadata, "version", missing)
    step = {"input": [], "output": [{"name": "out", "kind": "file", "path": "out"}],
            "command": [{"tool": "program", "cwd": "."}], "data": {}}
    assert validation.validate(step, {"tools": ["program"]}, tmp_path) is None
    assert validation.providers(step) == {}
    assert NumericBindings()("x + 1", {"x": 1}) == 2
    with pytest.raises(providers.ProviderError, match="Jarvis-Operas") as err:
        NumericBindings({"math.add"})("math.add(x, 1)", {"x": 1})
    assert err.value.code == "software.missing"
    with pytest.raises(providers.ProviderError, match="Jarvis-HEP-Portal") as err:
        PortalIO(tmp_path)
    assert "Jarvis-Forge[calculator]" in str(err.value)


def test_provider_api_floor_and_import_errors(monkeypatch):
    """Check version precedence, incomplete installations and missing interfaces."""
    from jarvis_forge.verification.calculator import providers

    provider = providers.Provider("Example-Distribution", "example", "1.2")
    for old in ("1.1.9", "1.2rc1", "invalid"):
        monkeypatch.setattr(providers.metadata, "version", lambda name: old)
        with pytest.raises(providers.ProviderError, match="requires version >= 1.2") as err:
            provider.load()
        assert err.value.code == "software.incompatible"
    monkeypatch.setattr(providers.metadata, "version", lambda name: "1.2")
    monkeypatch.setattr(providers, "import_module", lambda name: SimpleNamespace(factory=None))
    with pytest.raises(providers.ProviderError, match="factory"):
        provider.load(attribute="factory")

    def broken(name):
        raise ModuleNotFoundError("missing transitive package")

    monkeypatch.setattr(providers, "import_module", broken)
    with pytest.raises(providers.ProviderError, match="missing transitive package"):
        provider.load()


def test_effective_adapter_contract(tmp_path):
    """The current direction, method, schema and action matter even at a matching version."""
    from jarvis_forge.verification.calculator.providers import ProviderError

    adapter = SimpleNamespace(write_input=lambda *_: None)
    schema = {"type": "object", "properties": {
        "actions": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                    "properties": {"type": {"const": "Paint"}, "count": {"type": "integer"}}}}}}
    registry = SimpleNamespace(get=lambda *_: adapter, schema_for=lambda *_: schema)
    io = PortalIO(tmp_path, registry=registry)
    slot = {"name": "x", "type": "Custom", "path": "file"}
    io.check("input", dict(slot, actions=[{"type": "Paint"}]))
    with pytest.raises(ProviderError, match="read_output"):
        io.check("output", slot)
    for action in ({"type": "Paint", "mode": "fast"}, {"type": "Wash"}):
        with pytest.raises(ProviderError, match="Custom.*" + action["type"]):
            io.check("input", dict(slot, actions=[action]))
    with pytest.raises(ValueError, match="count") as err:
        io.check("input", dict(slot, actions=[{"type": "Paint", "count": "bad"}]))
    assert not isinstance(err.value, ProviderError)
    registry.schema_for = lambda *_: None
    with pytest.raises(ProviderError, match="missing schema"):
        io.check("input", slot)


def test_preflight_dependency_diagnostic(tmp_path, monkeypatch):
    """Report the step and slot before an external command can run."""
    from jarvis_forge.verification.calculator import providers, validation
    from jarvis_forge.verification.errors import Location, VerificationError

    def missing(name):
        raise providers.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(providers.metadata, "version", missing)
    before = set(tmp_path.iterdir())
    monkeypatch.chdir(tmp_path)
    step = {"input": [{"type": "Custom", "name": "card", "path": "file"}], "output": [],
            "command": [{"tool": "tool", "cwd": "."}], "data": {}}
    node = {"path": "produce", "inputs": [
        {"port": "step", "value": step}, {"port": "layout", "value": {"tools": ["tool"]}}]}
    location = Location("recipes/custom.yaml", 4, 1)
    with pytest.raises(VerificationError) as err:
        validation.preflight(node, location)
    diagnostic, = err.value.diagnostics
    assert diagnostic.code == "software.missing" and diagnostic.location == location
    assert "produce: input.card:" in diagnostic.message and "Jarvis-Forge[calculator]" in diagnostic.message
    assert set(tmp_path.iterdir()) == before
