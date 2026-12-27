"""Profile bootstrap ownership, integrity and isolation with no network."""
from contextlib import contextmanager
import fcntl
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis_forge import bootstrap_patch, spack_backend, spack_entry, unified_profiles
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json


@pytest.fixture
def scopes(tmp_path):
    base = ForgeHome(tmp_path / "forge")
    base.initialize()
    app = ForgeHome(base.root / "profiles/ubuntu24")
    tools = ForgeHome(app.root / "tools")
    other = ForgeHome(base.root / "profiles/ubuntu26")
    for scope in (app, tools, other):
        unified_profiles._initialize_scope(base, scope)
    return app, tools, other


def test_profile_patch_is_built_once_and_verified(scopes, tmp_path, monkeypatch):
    app, tools, other = scopes
    host = tmp_path / "bin"
    host.mkdir()
    for name in ("cc", "make"):
        (host / name).symlink_to("/bin/sh")
    env = {"PATH": str(host)}
    built = []

    def build(home, op, env, binary, current, **kwargs):
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("#!/bin/sh\nexit 0\n")
        binary.chmod(0o700)
        built.append(home)

    monkeypatch.setattr(bootstrap_patch, "_build", build)

    def acquire(scope):
        return bootstrap_patch.bin_dir(scope, tmp_path, env, jobs=1, timeout=60)

    directory = acquire(tools)
    assert directory == acquire(app) == app.root / f"bootstrap/patch-{bootstrap_patch.VERSION}/bin"
    assert acquire(other).is_relative_to(other.root)
    assert built == [tools, other]
    binary = directory / "patch"
    binary.write_text("replacement")
    with pytest.raises(ForgeError, match="changed"):
        acquire(app)
    assert binary.read_text() == "replacement" and built == [tools, other]
    (host / "patch").symlink_to("/bin/sh")
    assert acquire(app) is None


def test_bootstrap_ownership_does_not_follow_symlinks_or_adopt_foreign_profiles(scopes, tmp_path):
    from jarvis_forge import bootstrap_tools as tools
    app, suite, _ = scopes
    independent = ForgeHome(tmp_path / "profiles/unmanaged/tools")
    independent.initialize()
    assert tools.profile(independent) is None
    assert tools.profile(suite) == tools.profile(app) == app
    outside = tmp_path / "outside"
    outside.mkdir()
    (app.root / "bootstrap").symlink_to(outside)
    with pytest.raises(ForgeError):
        with tools.provision(app, bootstrap_patch.SOURCE):
            pytest.fail("accepted a symbolic link")
    assert not list(outside.iterdir())


@pytest.mark.parametrize("field", ["host", "controller", "source"])
def test_bootstrap_identity_cannot_be_rebound(scopes, field):
    from jarvis_forge import bootstrap_tools as tools
    app, _, _ = scopes
    with tools.provision(app, bootstrap_patch.SOURCE) as directory:
        marker = directory / "metadata.json"
        saved = read_json(marker)
        saved["identity"][field] = {"other": True}
        write_json(marker, saved)
    with pytest.raises(ForgeError, match="Different inputs"):
        with tools.provision(app, bootstrap_patch.SOURCE):
            pytest.fail("rebound the tool")
    assert read_json(marker) == saved


def test_only_bootstrap_store_is_shared_and_locked(scopes, monkeypatch):
    app, suite, other = scopes
    monkeypatch.setattr(spack_backend, "_executable", lambda scope: Path("/spack/bin/spack"))
    stores = []
    for scope in (suite, app, other):
        args = spack_backend.command(scope, ["concretize"])
        profile = app if scope == suite else scope
        assert "--jforge-profile=" + str(profile.root) in args
        assert str(scope.root / "spack/config") in args
        assert spack_backend._process_environment(scope)["SPACK_GNUPGHOME"] == str(scope.root / "spack/gpg")
        native = scope.root / "spack/bootstrap/store"
        active = False
        bootstrap = SimpleNamespace(is_bootstrapping=lambda: active, _store_path=lambda: str(native))

        @contextmanager
        def use_store(path, extra_data=None):
            yield Path(path), extra_data

        store = SimpleNamespace(use_store=use_store)
        spack_entry.short_bootstrap_store(store, bootstrap, profile)
        with store.use_store(scope.root / "pkg") as (path, config):
            assert path == scope.root / "pkg" and config is None
        if scope != app:
            assert not (profile.root / "bootstrap").exists()
        active = True
        with store.use_store(bootstrap._store_path()) as (path, config):
            assert config["padded_length"] is False and path.name == "store"
            assert path.is_relative_to(profile.root / "bootstrap")
            with (profile.root / "bootstrap/.spack.lock").open("r+") as stream:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path.mkdir(exist_ok=True)
            stores.append(path)
        with store.use_store(native.parent / "other") as (path, config):
            assert path == native.parent / "other" and config is None
    assert stores[0] == stores[1] != stores[2]


def test_solver_checks_the_installed_module_before_reuse(scopes):
    from jarvis_forge.bootstrap_tools import solver_store
    app, _, _ = scopes
    with solver_store(app, spack_backend.ENGINE) as store:
        module = store / "solver/lib/module.so"
        module.parent.mkdir(parents=True)
        module.write_text("first")
        write_json(store / "solver/.spack/spec.json", {"spec": "solver"})
    with solver_store(app, spack_backend.ENGINE) as store:
        write_json(store / ".spack-db/index.json", {"local": "mutable"})
    module.write_text("changed")
    with pytest.raises(ForgeError, match="module.so"):
        with solver_store(app, spack_backend.ENGINE):
            pytest.fail("loaded an altered module")


def test_solver_does_not_adopt_unrecorded_files(scopes):
    from jarvis_forge.bootstrap_tools import solver_store
    app, _, _ = scopes
    with solver_store(app, spack_backend.ENGINE) as store:
        binary = store / "solver/bin/solve"
        binary.parent.mkdir(parents=True)
        binary.write_text("solver")
    (store.parent / "files.json").unlink()
    with pytest.raises(ForgeError, match="Unexpected bootstrap tool"):
        with solver_store(app, spack_backend.ENGINE):
            pytest.fail("adopted unknown files")
