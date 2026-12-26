"""One batch, one backend decision. No client or host installation."""
import pytest
import yaml

from env_fixtures import Setting
from jarvis_forge import build_apps, spack_backend, toolchains, profile_entry
from jarvis_forge.storage import ForgeError, read_json
from jarvis_forge.verification import commands
from jarvis_forge.verification.delivery import create_project
from jarvis_forge.verification.migration import _dump


@pytest.mark.parametrize("order", [("alpha", "beta"), ("beta", "alpha")])
def test_opposing_variants_stop_every_entry_before_work(tmp_path, monkeypatch, order):
    setting = Setting(tmp_path, monkeypatch)
    specs = {"alpha": "liba+shared", "beta": "liba~shared"}
    calls = []

    def solve(scope, action, requests, *args, **kwargs):
        assert kwargs.get("dry_run"), "unexpected install"
        calls.append(set(requests))
        if set(specs.values()) <= set(requests):
            raise ForgeError("incompatible requests for shared")
        return setting.store.transact(scope, action, requests, *args, **kwargs)

    monkeypatch.setattr(spack_backend, "transact", solve)
    setting.software.publish(*(setting.software.card(name, packages=[spec]) for name, spec in specs.items()))
    for preview in (True, False):
        with pytest.raises(ForgeError, match="incompatible requests") as error:
            build_apps.install_all(setting.home, list(order), scope=setting.profile, dry_run=preview)
        assert {name for row in error.value.details["requests"] for name in row["required_by"]} == set(order)
    with pytest.raises(ForgeError, match="incompatible requests"):
        setting.preview(*(setting.recipe("env-" + key, apps=[key]) for key in order))

    project = create_project(tmp_path / "demo")
    data = yaml.safe_load((project / "bin/arithmetic.yaml").read_text())
    for key, spec in specs.items():
        (project / "bin" / (key + ".yaml")).write_text(_dump({
            **data, "name": key, "environment": {"packages": [spec]}}))
    playlist = project / "jarvis.forge.yaml"
    playlist.write_text(_dump({**yaml.safe_load(playlist.read_text()),
                               "records": [{"card": "bin/" + key + ".yaml"} for key in order]}))
    monkeypatch.setattr("jarvis_forge.verification.transport.prepare_inputs",
                        lambda *a, **kw: pytest.fail("download before batch check"))
    for preview in (True, False):
        result = commands.run_command(playlist, cwd=project, home=setting.home, dry_run=preview)
        assert result["exit"] != 0 and "incompatible requests" in str(result)
    assert calls == [set(specs.values())] * 5


def test_build_paths_use_only_direct_managed_prefixes(tmp_path):
    from jarvis_forge.build_environment import native_search_paths
    packages = []
    for name in ["alpha", "indirect", "external"]:
        prefix = tmp_path / name
        (prefix / "include").mkdir(parents=True)
        (prefix / "lib").mkdir()
        packages.append({"hash": name, "external": name == "external", "prefix": str(prefix)})
    (tmp_path / "alpha/lib64").symlink_to(tmp_path / "indirect/lib")
    native = {"packages": packages, "requests": [{"hash": "alpha"}, {"hash": "external"}]}
    paths = native_search_paths([{"native": native}, {"native": native}])
    assert paths["CPATH"] == paths["CMAKE_INCLUDE_PATH"] == [str(tmp_path / "alpha/include")]
    assert paths["LIBRARY_PATH"] == paths["CMAKE_LIBRARY_PATH"] == [str(tmp_path / "alpha/lib")]
    cache = {}
    toolchains.cmake_runtime_paths({}, cache, libraries=paths["LIBRARY_PATH"])
    for name in ("CMAKE_BUILD_RPATH", "CMAKE_INSTALL_RPATH"):
        assert cache[name]["value"] == str(tmp_path / "alpha/lib")
    native["requests"].append({"request": "missing", "hash": "gone"})
    with pytest.raises(ForgeError, match="missing"):
        native_search_paths([{"native": native}])


def test_tool_runtime_uses_only_verified_run_edges(tmp_path):
    from jarvis_forge.storage import digest, write_json
    root = tmp_path / "suite"
    inventory = []

    def add(name, deps=()):
        prefix = root / "pkg" / name
        (prefix / "bin").mkdir(parents=True)
        path = prefix / ".spack/spec.json"
        node = {"name": name, "hash": name + "-hash",
                "dependencies": [{"name": dep, "hash": dep + "-hash", "parameters": {"deptypes": [kind]}}
                                 for dep, kind in deps]}
        write_json(path, {"spec": {"nodes": [node]}})
        inventory.append({**node, "prefix": str(prefix)})
        return {"prefix": str(prefix), "spec_sha256": digest(path)}

    tool = add("generator", [("helper", "run"), ("builder", "build"), ("library", "link")])
    add("helper", [("interpreter", "run")])
    add("interpreter")
    write_json(root / "packages.json", {"spack": {"packages": inventory}})
    suite = {"profile": str(root), "tools": {"generator": tool}}
    assert toolchains.runtime_bins(suite) == [str(root / "pkg" / name / "bin") for name in ("helper", "interpreter")]
    write_json(root / "pkg/helper/.spack/spec.json", {"spec": {"nodes": []}})
    with pytest.raises(ForgeError, match="identity"):
        toolchains.runtime_bins(suite)


def test_incompatible_implicit_choice_retries_but_exact_binding_stays_fixed(tmp_path, monkeypatch):
    from jarvis_forge import env_plans
    setting = Setting(tmp_path, monkeypatch)
    software = setting.software
    software.publish(software.card("widget", packages=["liba"]))
    setting.install(setting.recipe("one", apps=["widget"]))
    software.publish(software.card("widget", "2.0", packages=["libb"]))
    original = env_plans.Planner._conflicts

    def conflict(planner, plans, result, driver):
        original(planner, plans, result, driver)
        for plan in plans:
            if (widget := plan.choices.get("widget")) and widget.version == "1.0":
                from jarvis_forge.build_checks import Problem
                planner.problems.append(Problem((plan.name,), "incompatible historical runtime"))

    monkeypatch.setattr(env_plans.Planner, "_conflicts", conflict)
    targets = [setting.recipe("two", packages=["libb"]), setting.recipe("three", apps=["widget"])]
    for result in (setting.preview(*targets), setting.install(*targets)):
        assert result["plans"][1]["apps"][0]["version"] == "2.0"
    with pytest.raises(ForgeError, match="incompatible historical runtime"):
        setting.preview(setting.recipe("fixed", apps=["widget@1.0"]))


def test_projection_keeps_concrete_identity_and_private_edges():
    from jarvis_forge.dependency_planning import project_lock
    nodes = {"a": {"name": "liba", "parameters": {"io": True}, "dependencies": [{"hash": "c"}]},
             "c": {"name": "libc"}, "b": {"name": "libb"}}
    lock = {"_meta": {"lockfile-version": 5}, "concrete_specs": nodes,
            "roots": [{"spec": spec, "hash": key} for spec, key in
                      [("liba", "a"), ("liba+io", "a"), ("libb", "b")]]}
    from jarvis_forge.dependency_planning import Batch
    batch = Batch(None, [{"request": "liba", "required_by": ["one"]},
                         {"request": "liba+io", "required_by": ["two"]},
                         {"request": "libb", "required_by": ["two"]}],
                  {"changes": {"install": [{"hash": key} for key in nodes]}}, lock=lock)
    assert batch.owners() == {"a": ["one", "two"], "c": ["one", "two"], "b": ["two"]}
    assert [r["hash"] for r in batch.view({"one"})["changes"]["install"]] == ["a", "c"]
    part = project_lock(lock, ["liba"])
    assert part["roots"] == [{"spec": "liba", "hash": "a"}]
    assert set(part["concrete_specs"]) == {"a", "c"}
    assert part["concrete_specs"]["a"]["parameters"]["io"]
    assert len(lock["roots"]) == 3
    with pytest.raises(ForgeError):
        project_lock(lock, ["liba~io"])
    with pytest.raises(ForgeError):
        project_lock({**lock, "concrete_specs": {"a": nodes["a"]}}, ["liba"])


def test_incomplete_records_fail_at_the_consumer(tmp_path, monkeypatch):
    setting = Setting(tmp_path, monkeypatch)
    data = read_json(setting.profile.root / "metadata.json")
    from jarvis_forge import builds
    python = {"PYTHONUSERBASE": str(tmp_path), "PYTHONNOUSERSITE": "1"}
    assert builds.safe_environment(python) == python
    assert not builds.PROFILE_ENV_KEYS.intersection(python)
    data["toolchain"]["drivers"].pop("FC", None)
    with pytest.raises(ForgeError, match="FC"):
        toolchains.spack_requirements(data["toolchain"], {})
    data["apps"] = [{"enabled": True, "name": "widget"}]
    with pytest.raises(ForgeError, match="activation"):
        profile_entry.scripts(setting.profile, data)


def test_reselection_keeps_owners_and_refuses_default(tmp_path, monkeypatch):
    from jarvis_forge import dependency_planning as planning
    setting = Setting(tmp_path, monkeypatch)
    setting.install(setting.recipe("older", packages=["liba"]))
    before = spack_backend.current(setting.profile)
    root, = planning.reselection(setting.profile, before, ["liba+shared"], ["liba"])
    assert any("older" in path for path in root["retained_by"])
    selected = dict(root, selected_hash="new")
    candidate = dict(root, hash="new", external=False)
    protected = {root["prefix"]: root["hash"]}
    with pytest.raises(ForgeError, match="older"):
        planning.check_prefixes([candidate], protected, [selected])
    free = dict(selected, retained_by=[])
    planning.check_prefixes([candidate], protected, [free])
    for other in ([], [dict(free, hash="stale")], [dict(free, selected_hash="changed")]):
        with pytest.raises(ForgeError, match="active package"):
            planning.check_prefixes([candidate], protected, other)
    for invalid in [dict(before, environment_roots=[]), dict(before, roots=["liba", "liba@1"])]:
        with pytest.raises(ForgeError, match="environment-only"):
            planning.reselection(setting.profile, invalid, ["liba+shared"], ["liba"])
    with pytest.raises(ForgeError, match="environment-only"):
        planning.reselection(setting.profile, before, ["libb"], ["liba"])


def test_stale_or_unplanned_step_never_replays(tmp_path, monkeypatch):
    from jarvis_forge import dependency_planning as planning
    setting = Setting(tmp_path, monkeypatch)
    scope = setting.profile
    before = spack_backend.current(scope)
    batch = planning.solve(scope, [("liba", "one"), ("liba", "two")])
    assert batch.requests == [{"request": "liba", "required_by": ["one", "two"]}]
    batch.lock = {"roots": [{"spec": "liba", "hash": "a"}], "concrete_specs": {"a": {"name": "liba"}}}
    with pytest.raises(ForgeError, match="requirements changed"):
        with batch.executing():
            assert planning.current() is batch
            batch.step(scope, before, ["liba"], ["liba+shared"])
    assert planning.current() is None
    (scope.root / "spack/spack.lock").write_text("{}")
    with pytest.raises(ForgeError, match="lock changed"):
        batch.step(scope, before, ["liba"], ["liba"])
    with pytest.raises(ForgeError, match="lock changed"):
        batch.can_resume(scope, ["liba"], {"requests": []}, scoped=True)


def test_cause_does_not_propagate_to_independent_app():
    from jarvis_forge.verification.preparation import _actions_from_plan
    from jarvis_forge.verification.subject import Requirement
    report = {"error": "missing resource", "problems": [
        {"message": "missing resource", "path": ["sample", "client", "library"]}]}
    apps = [Requirement("app", name, name, "demo", {}) for name in ["client", "other"]]
    rows = _actions_from_plan({"source": {"name": "demo"}}, report, [], apps, [], "sample", "demo")
    _, blocked, other = rows
    assert blocked["code"] == "planner.upstream" and "missing resource" in blocked["reason"]
    assert other["code"] == "planner.unevaluated" and "missing resource" not in other["reason"]


def test_command_library_paths_follow_only_recorded_runtime_edges(tmp_path, monkeypatch):
    from jarvis_forge.verification import binding
    monkeypatch.setattr(binding.sys, "platform", "linux")
    nodes = {}
    for name in ("command", "plugin", "runtime", "build", "external", "other"):
        prefix = tmp_path / name
        (prefix / "lib64").mkdir(parents=True)
        nodes[name] = {"prefix": str(prefix), "hash": name, "external": name == "external",
                       "library_directories": {"lib64": {"target": "lib64"}},
                       "libraries": {"lib64/libexample.so": {}} if name != "command" else {}}
    nodes["command"]["dependencies"] = [
        {"hash": "build", "types": ["build"]}, {"hash": "plugin", "types": ["run"]},
        {"hash": "external", "types": ["link"]}]
    nodes["plugin"]["dependencies"] = [{"hash": "runtime", "types": ["build", "link"]}]
    scope = {"bundles": [{"name": "set", "nodes": list(nodes.values())}]}
    assert binding._runtime_libraries(scope, "set", nodes["command"]) == [
        str(tmp_path / name / "lib64") for name in ("plugin", "runtime")]
    assert binding._runtime_libraries(scope, "set", {"name": "legacy"}) == []


def test_resume_uses_the_current_batch_root(tmp_path, monkeypatch):
    """A valid old prefix alone cannot authorize a different concrete build."""
    from jarvis_forge import app_dependencies

    setting = Setting(tmp_path, monkeypatch)
    home, profile, store = setting.home, setting.profile, setting.store
    gate = tmp_path / "ready"
    setting.software.publish(setting.software.card("primary", packages=["libc"], check=f'test -f "{gate}"'))

    def install(**options):
        return build_apps.install(home, "primary", scope=profile, confirm=lambda plan: None, **options)

    failed = install()
    assert failed["status"] == "failed" and failed["runs"][0]["failed_step"]["id"] == "check"
    original = store.row(profile, "libc")

    def solve(scope, *args, **options):
        result = store.transact(scope, *args, **options)
        if options.get("dry_run"):
            # This unconstrained request resolves to the currently installed root.
            result["lockfile"] = str(scope.root / "spack/spack.lock")
        return result

    monkeypatch.setattr(spack_backend, "transact", solve)
    store.calls.clear()
    assert install()["status"] == "failed"
    assert not any(action == "install" for action, _ in store.calls)
    store.catalog["libc"]["version"] = "2.0"
    store.transact(profile, "upgrade", ["libc"])
    assert store._ready(original)
    preview = install(dry_run=True)
    assert preview["apps"][0]["action"] == "resume"
    expected = preview["packages"]["packages"][0]["hash"]
    assert expected == store.hash("libc") != original["hash"]
    gate.touch()
    resumed = install()
    assert resumed["status"] == "passed"
    assert resumed["runs"][0]["run_id"] == failed["runs"][0]["run_id"]
    app, = build_apps.installed(home, profile)
    receipt = read_json(app_dependencies.receipt_path(home, app["artifact_id"]))
    native = app_dependencies.load(home, receipt)["native"]
    assert [row["hash"] for row in native["steps"][0]["requests"]] == [expected]
    assert [row["hash"] for row in native["packages"]] == [expected]


@pytest.mark.parametrize("record", ["isolated", "a" * 58])
def test_independent_commands_have_separate_environments_and_reopen(tmp_path, monkeypatch, record):
    from jarvis_forge.verification.managed import reopen
    from jarvis_forge.verification.planning import compile_target
    from jarvis_forge.verification.preparation import _process_groups
    from jarvis_forge.verification.subject import from_draft
    setting = Setting(tmp_path, monkeypatch)
    software = setting.software
    for name, own, other in (("primary", "liba", "libb"), ("helper", "libb", "liba")):
        card = software.card(name, packages=[own])
        folder = software.directory / (name + "-1.0-src")
        (folder / "probe").write_text(
            f'#!/bin/sh\ntest -n "${own.upper()}_DIR" && test -z "${other.upper()}_DIR"\n')
        with (folder / "CMakeLists.txt").open("a") as stream:
            stream.write("install(PROGRAMS probe DESTINATION bin)\n")
        software.publish(card)
    project = create_project(tmp_path / "demo")
    path = project / "bin/arithmetic.yaml"
    path.write_text("""schema_version: 1
kind: record
name: isolated
title: Independent commands
revision: "1.0.0"
default: daily
environment: {profiles: [ubuntu24]}
subject: {id: primary, kind: app, name: primary, entry: bin/probe}
tools:
  extra: {kind: app, name: helper, entry: bin/probe}
modules:
  producer:
    type: command.run
    uses: {program: extra}
    inputs: {argv: [produce]}
  consumer:
    type: command.run
    uses: {program: subject}
    needs: [producer]
    inputs: {argv: [consume]}
  check:
    type: assert.equal
    inputs: {actual: "${consumer.exit}", expected: 0}
cases:
  both: {title: Run both, target: check}
plans:
  daily: [both]
""".replace("name: isolated", "name: " + record))
    draft = compile_target(path, plan="daily", cwd=project)
    needs = from_draft(draft)
    assert len(_process_groups(draft, needs, "fixed")) == 1
    mixed = {**draft, "nodes": [{"uses": [use for node in draft["nodes"] for use in node["uses"]]}]}
    assert len(_process_groups(mixed, needs, None)) == 1
    preview = commands.run_command(path, cwd=project, home=setting.home, dry_run=True)
    assert preview["exit"] == 0, preview
    row = preview["payload"]["records"][0]
    names = row["environment"], row["tool_environments"]["extra"]
    assert names[0] != names[1] and all(len(name) <= 64 for name in names)
    assert names[1].endswith("-daily-extra")
    if record == "isolated":
        assert names == ("isolated-daily", "isolated-daily-extra")
    run = commands.run_command(path, cwd=project, home=setting.home)
    assert run["exit"] == 0, run
    from jarvis_forge import env_service
    from jarvis_forge.verification.managed import _compose
    primary, extra = [{"binding": env_service.bind(setting.home, setting.profile, name)}
                      for name in names]
    binding = _compose(primary, {"extra": extra})["binding"]
    assert reopen(binding, setting.home)["binding"] == binding
    with pytest.raises(ForgeError):
        reopen({**binding, "tools": {}}, setting.home)
