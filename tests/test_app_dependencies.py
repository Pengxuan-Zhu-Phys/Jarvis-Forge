"""Check what each published app output records about its dependencies."""
from pathlib import Path
import json
import subprocess
import sys

import pytest
import yaml

from jarvis_forge import app_dependencies, build_apps, builds, spack_backend, unified_profiles as profiles
from jarvis_forge.app_dependencies import Unusable
from jarvis_forge.storage import ForgeHome, ForgeError, digest, read_json, write_json, write_text
from profile_fixtures import NativeStore, project_profile
from test_project_builds import projects


LIBRARIES = {
    "liba": ("1.0", {"libc": ["build", "link"], "tool": ["build"]}),
    "libb": ("1.0", {"libc": ["link"]}),
    "libc": ("1.0", {}),
    "tool": ("1.0", {"toollib": ["link", "run"]}),
    "toollib": ("1.0", {}),
    "unrelated": ("1.0", {}),
}


@pytest.fixture
def home(tmp_path):
    home = ForgeHome(tmp_path / "forge")
    project_profile(home)
    return home


@pytest.fixture
def scope(home):
    return ForgeHome(home.root / "profiles/default")


@pytest.fixture
def store(monkeypatch):
    store = NativeStore(LIBRARIES)
    monkeypatch.setattr(spack_backend, "transact", store.transact)
    return store


def edit(path, change):
    config = yaml.safe_load(path.read_text())
    change(config)
    path.write_text(yaml.safe_dump(config))


def request(path, *specs, step="deps"):
    """Add one package step that the recipe's CMake step consumes."""
    def change(config):
        project = next(row for row in config["steps"] if row["uses"] == "cmake.project")
        config["steps"].insert(0, {"id": step, "uses": "apt.install", "with": {"specs": list(specs)}})
        project.setdefault("needs", []).append(step)
        project["with"].setdefault("dependencies", []).append(step)
    edit(path, change)


def install(home, reference, **options):
    result = build_apps.install(home, str(reference), confirm=lambda plan: None, **options)
    assert result["status"] == "passed", result
    return result


def receipts(home):
    return {row["name"]: builds.artifact(home, row["artifact_id"]) for row in build_apps.installed(home)}


def record(home, manifest):
    return app_dependencies.load(home, manifest)


def names(rows):
    return [row["name"] for row in rows]


def test_consumer_install_leaves_its_producer_valid(home, scope, store, projects):
    producer, consumer = projects
    request(producer, "liba")
    request(consumer, "libb")
    install(home, consumer)
    found = receipts(home)  # Verifies both receipts again after the last package commit.
    tiny, app = record(home, found["tiny"]), record(home, found["consumer"])
    assert names(tiny["native"]["packages"]) == ["liba", "libc"]
    assert names(tiny["native"]["tools"]) == ["tool"]
    assert names(app["native"]["packages"]) == ["libb", "libc"] and app["native"]["tools"] == []
    libc = tiny["native"]["packages"][1]
    assert libc["uses"] == ["build", "link"] and libc["steps"] == ["deps"]
    assert app["apps"][0]["artifact_id"] == found["tiny"]["artifact_id"] and tiny["apps"] == []
    # The profile row lists everything the program can load, so packages can be protected.
    assert names(found["consumer"]["runtime_packages"]) == ["liba", "libb", "libc"]
    activation = Path(found["tiny"]["activation"]).read_text()
    assert "spack/runtime" not in activation and "deps-native-activate.sh" in activation
    before = {name: value for name, value in found.items()}
    store.transact(scope, "install", ["unrelated"])
    assert receipts(home) == before


def test_record_states_owner_conditions_and_inputs_without_volatile_facts(home, scope, store, projects):
    producer, _ = projects
    request(producer, "liba")
    result = install(home, producer)
    manifest = receipts(home)["tiny"]
    document = record(home, manifest)
    assert document["owner"] == {
        "home": str(home.root), "profile": "default", "profile_root": str(scope.root), "backend": "spack",
        "workspace": str(scope.root / "src/tiny-1.0"), "workspace_external": False, "app": "tiny-build",
        "output": "installation", "artifact_id": manifest["artifact_id"]}
    python = profiles.record(scope)["python"]
    assert document["conditions"]["python"] == python and {"prefix", "base_prefix", "abi"} <= set(python)
    assert document["conditions"]["cxx_standard"] == "17" and document["conditions"]["tools"]["CXX"]["path"]
    assert document["inputs"]["parameters"] == {"cxx_standard": 17}
    assert document["inputs"]["sources"]["tiny"]["sha256"]
    assert document["native"]["steps"][0]["requests"] == [
        {"request": "liba", "name": "liba", "hash": store.hash("liba")}]
    text = json.dumps(document)
    assert result["runs"][0]["run_id"] not in text and "attempts" not in text
    assert "spack.lock" not in text and '"PATH"' not in text
    receipt = app_dependencies.receipt_path(home, manifest["artifact_id"])
    assert manifest["dependency_record"] == {
        "file": "dependencies.json", "sha256": digest(receipt.with_name("dependencies.json"))}


def test_app_without_packages_still_depends_on_its_upstream_packages(home, scope, store, projects):
    producer, consumer = projects
    request(producer, "liba")
    install(home, consumer)
    app = receipts(home)["consumer"]
    document = record(home, app)
    assert document["native"] == {"steps": [], "packages": [], "tools": []}
    assert names(app["runtime_packages"]) == ["liba", "libc"]
    store.catalog["liba"]["build"] = "b"
    store.deposit(scope, "liba")
    with pytest.raises(Unusable, match="liba@1.0 .*replaced by another build") as error:
        builds.artifact(home, app["artifact_id"])
    assert error.value.state == "stale" and error.value.path == ["tiny-build@1.0", "liba@1.0"]


def test_each_output_keeps_only_the_steps_it_consumed(home, scope, store, projects, tmp_path):
    producer, _ = projects
    source = yaml.safe_load(producer.read_text())["sources"]["tiny"]["path"]

    def project(name, *needs, **options):
        return {"id": name, "uses": "cmake.project", "needs": list(needs), "with": {
            "source": "${sources.tiny}", "dependencies": [n for n in needs if n != "order"],
            "cache": {"CMAKE_CXX_STANDARD": {"type": "STRING", "value": "17"}},
            "export": {"package": "ForgeTiny", "version": "1.0"}, **options}}

    recipe = tmp_path / "several.yaml"
    recipe.write_text(yaml.safe_dump({
        "schema_version": 1, "kind": "build", "id": "several", "parameters": {"cxx_standard": 17},
        "sources": {"tiny": {"path": source}},
        "steps": [
            {"id": "first", "uses": "apt.install", "with": {"specs": ["liba"]}},
            {"id": "second", "uses": "apt.install", "with": {"specs": ["libb"]}},
            {"id": "third", "uses": "apt.install", "with": {"specs": ["unrelated"]}},
            project("one", "first"),
            # A prefix named in an option is consumed although `dependencies` omits it.
            project("two", "order", "second", cache={
                "CMAKE_CXX_STANDARD": {"type": "STRING", "value": "17"},
                "EXTRA": {"type": "PATH", "value": "${packages.liba.prefix}"}}),
            {"id": "order", "uses": "command", "needs": ["first", "one"], "with": {"argv": ["true"], "dependencies": ["first"]}},
            {"id": "check", "uses": "command", "needs": ["third"], "with": {"argv": ["true"], "dependencies": ["third"]}}],
        "outputs": {"one": {"step": "one", "publish_after": ["check"]}, "two": {"step": "two", "publish_after": ["check"]}}}))
    result = builds.execute(home, recipe)
    assert result["status"] == "passed", result
    one, two = (record(home, result["outputs"][name]) for name in ("one", "two"))
    assert [row["step"] for row in one["native"]["steps"]] == ["first"]
    assert names(one["native"]["packages"]) == ["liba", "libc"]
    assert [row["step"] for row in two["native"]["steps"]] == ["first", "second"]
    assert names(two["native"]["packages"]) == ["liba", "libb", "libc"]
    assert two["native"]["packages"][2]["steps"] == ["first", "second"]
    assert {"step": "check", "uses": "command", "dependencies": ["third"]} in one["checks"]
    assert "unrelated" not in json.dumps([one["native"], two["native"]])


def package(name, *edges):
    return {"name": name, "version": "1", "hash": name, "prefix": "/store/" + name, "node": {"dependencies": [
        {"name": target, "hash": target, "parameters": {"deptypes": list(types), "virtuals": []}} for target, types in edges]}}


def test_closure_separates_tools_and_stops_on_an_incomplete_graph():
    rows = [package("app", ("lib", ["link"]), ("old-tool", ["build"]), ("both", ["build"])),
            package("lib", ("both", ["run"]), ("app", ["build"])), package("both")]
    nodes, tools = app_dependencies.closure(rows, ["app"])
    assert [(row["name"], row["uses"]) for row in nodes] == [
        ("app", ["build", "requested"]), ("both", ["build", "run"]), ("lib", ["link"])]
    # A binary package names tools that were never installed here.
    assert tools == [{"name": "old-tool", "hash": "old-tool", "types": ["build"]}]
    with pytest.raises(ForgeError, match="both.*needed by lib@1.*missing"):
        app_dependencies.closure(rows[:2], ["app"])
    with pytest.raises(ForgeError, match="needed by the request, is missing"):
        app_dependencies.closure(rows, ["other"])
    del rows[0]["node"]["dependencies"][0]["parameters"]["deptypes"]
    with pytest.raises(ForgeError, match="app@1 has an untyped dependency on lib"):
        app_dependencies.closure(rows, ["app"])


def test_historical_build_tool_is_not_the_native_root_with_the_same_name(home, scope, store, projects):
    producer, consumer = projects
    request(producer, "liba")
    request(consumer, "tool")
    install(home, consumer)
    found = receipts(home)
    assert names(record(home, found["tiny"])["native"]["tools"]) == ["tool"]
    assert names(record(home, found["consumer"])["native"]["packages"]) == ["tool", "toollib"]
    # Replacing the tool breaks the app that requested it, not the app it once helped to build.
    store.catalog["tool"]["build"] = "b"
    store.deposit(scope, "tool")
    builds.artifact(home, found["tiny"]["artifact_id"])
    with pytest.raises(Unusable, match="tool@1.0"):
        builds.artifact(home, found["consumer"]["artifact_id"])


@pytest.mark.parametrize("change,message", [
    ("missing", "dependency record .* is missing"),
    ("modified", "dependency record .* was modified"),
    ("foreign", "belongs to another installation"),
    ("unpinned", "dependency record .* is missing"),
])
def test_missing_or_foreign_record_makes_the_output_unusable(home, store, projects, change, message):
    producer, _ = projects
    request(producer, "liba")
    install(home, producer)
    manifest = receipts(home)["tiny"]
    receipt = app_dependencies.receipt_path(home, manifest["artifact_id"])
    file = receipt.with_name("dependencies.json")
    document = read_json(file)
    if change == "missing":
        file.unlink()
    elif change == "modified":
        document["native"]["packages"] = []
        write_json(file, document)
    elif change == "foreign":
        document["owner"]["profile"] = "another"
        write_json(file, document)
        write_json(receipt, {**manifest, "dependency_record": {"file": "dependencies.json", "sha256": digest(file)}})
    else:
        write_json(receipt, {key: value for key, value in manifest.items() if key != "dependency_record"})
    with pytest.raises(Unusable, match=message) as error:
        builds.artifact(home, manifest["artifact_id"])
    assert error.value.state == "broken"


@pytest.mark.parametrize("change,state,message", [
    ("library", "broken", "library of libc@1.0 is missing or modified"),
    ("prefix", "broken", "libc@1.0 is missing"),
    ("record", "broken", "libc@1.0 lost its native installation record"),
    ("rebuilt", "stale", "libc@1.0 .*replaced by another build"),
    ("python", "stale", "The profile now uses Python 9.9"),
])
def test_changed_dependency_is_reported_with_its_reason(home, scope, store, projects, change, state, message):
    import shutil

    producer, _ = projects
    request(producer, "liba")
    install(home, producer)
    prefix = scope.root / "pkg/libc-1.0"
    if change == "library":
        library = prefix / "lib/liblibc.so"
        library.write_text("x" * library.stat().st_size)  # Same path and size, different content.
    elif change == "prefix":
        shutil.rmtree(prefix)
    elif change == "record":
        (prefix / ".spack/spec.json").unlink()
    elif change == "rebuilt":
        store.catalog["libc"]["build"] = "b"
        store.deposit(scope, "libc")
    else:
        data = profiles.record(scope)
        data["python"].update(version="9.9", prefix="/elsewhere")
        write_json(scope.root / "metadata.json", data)
    row, = profiles.record(scope)["apps"]
    with pytest.raises(Unusable, match=message) as error:
        builds.artifact(home, row["artifact_id"])
    assert error.value.state == state


def test_rewritten_identical_files_stay_valid(home, scope, store, projects):
    producer, _ = projects
    request(producer, "liba")
    install(home, producer)
    for name in ("liba", "libc"):
        store.deposit(scope, name)  # New timestamps, same content.
    receipts(home)


def test_dependency_changed_during_the_build_is_not_published(home, scope, store, projects):
    producer, _ = projects
    request(producer, "liba")
    record_file = scope.root / "pkg/libc-1.0/.spack/spec.json"
    edit(producer, lambda config: (
        config["steps"].append({"id": "drift", "uses": "command", "needs": ["tiny"], "with": {
            "argv": [sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write(' ')", str(record_file)]}}),
        config["outputs"]["installation"].update(publish_after=["drift"])))
    result = build_apps.install(home, str(producer), confirm=lambda plan: None)
    assert result["status"] == "failed"
    assert "The packages of step deps changed during this build" in result["error"] and "libc@1.0" in result["error"]
    assert not list((home.root / "builds/artifacts").glob("*/manifest.json"))
    assert build_apps.installed(home) == []


def test_upstream_rebuilt_at_the_same_path_is_not_the_recorded_upstream(home, store, projects):
    producer, consumer = projects
    request(producer, "liba")
    install(home, consumer)
    app = next(row for row in build_apps.installed(home) if row["name"] == "consumer")
    tiny = receipts(home)["tiny"]
    receipt = app_dependencies.receipt_path(home, tiny["artifact_id"])
    write_json(receipt, {**read_json(receipt), "run_id": "another"})
    with pytest.raises(Unusable, match="tiny-build@1.0 was rebuilt after consumer-build") as error:
        builds.artifact(home, app["artifact_id"])
    assert error.value.state == "stale" and error.value.path == ["tiny-build@1.0"]
    receipt.unlink()
    with pytest.raises(Unusable, match="no longer installed") as error:
        builds.artifact(home, app["artifact_id"])
    assert error.value.state == "broken"


def test_receipt_cycle_is_detected(home, projects, monkeypatch):
    producer, _ = projects
    install(home, producer)
    row, = build_apps.installed(home)
    monkeypatch.setattr(app_dependencies, "check", lambda home, value, visit: visit(value["artifact_id"]))
    with pytest.raises(Unusable, match="form a cycle"):
        builds.artifact(home, row["artifact_id"])


def test_two_builds_of_one_library_do_not_meet_in_a_consumer(home, scope, store, projects):
    producer, consumer = projects
    request(producer, "libc")
    install(home, producer)
    store.catalog["libc"]["version"] = "2.0"  # The old version stays installed beside it.
    request(consumer, "libb")
    result = build_apps.install(home, str(consumer), confirm=lambda plan: None)
    assert result["status"] == "failed"
    assert "Conflicting dependency instances for libc" in result["error"]
    assert "tiny-build uses 1.0" in result["error"] and "uses 2.0" in result["error"]
    receipts(home)


@pytest.mark.parametrize("shell", [["bash", "--noprofile", "--norc"], ["zsh", "-f"]])
def test_app_activation_loads_only_its_own_packages_in_a_real_shell(home, scope, store, projects, shell):
    import shutil

    executable = shutil.which(shell[0])
    if not executable:
        pytest.skip(shell[0] + " is not installed")
    producer, _ = projects
    store.transact(scope, "install", ["unrelated"])
    request(producer, "liba")
    install(home, producer)
    activation = receipts(home)["tiny"]["activation"]

    def load():
        result = subprocess.run([executable, *shell[1:], "-c", '. "$1" && env', "fixture", activation], text=True, capture_output=True,
                                env={"PATH": "/usr/bin:/bin", "JFORGE_PROFILE_INSTANCE": "default"})
        assert result.returncode == 0, result.stderr
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    loaded = load()
    assert loaded["LIBA_DIR"] == str(scope.root / "pkg/liba-1.0") and "UNRELATED_DIR" not in loaded
    assert "unrelated" not in loaded["CMAKE_PREFIX_PATH"] and "TOOL_DIR" not in loaded
    store.transact(scope, "install", ["libb"])
    assert load() == loaded


def test_failed_rebuild_restores_the_dependency_record(home, scope, store, projects):
    producer, _ = projects
    request(producer, "liba")
    install(home, producer)
    receipt = app_dependencies.receipt_path(home, receipts(home)["tiny"]["artifact_id"])
    before = {file.name: file.read_bytes() for file in receipt.parent.iterdir()}
    store.before_publish = lambda scope: (_ for _ in ()).throw(ForgeError("package failure", code=1))
    failed = build_apps.install(home, "tiny", rebuild=True, confirm=lambda plan: None)
    assert failed["status"] == "failed" and "package failure" in failed["error"]
    assert {file.name: file.read_bytes() for file in receipt.parent.iterdir()} == before
    receipts(home)


DEMO = {"jfdemo-pkg": ("1.0", {})}


@pytest.fixture
def linked(home, scope, monkeypatch, tmp_path, projects):
    """A real shared library behind its loader-name link, and an app that loads it through that link."""
    import shutil
    from test_project_builds import save
    compiler = shutil.which("cc")
    if not compiler:
        pytest.skip("No C compiler")
    store = NativeStore(DEMO)
    monkeypatch.setattr(spack_backend, "transact", store.transact)
    darwin = sys.platform == "darwin"
    real, soname, dev = (("libjfdemo.1.0.dylib", "libjfdemo.1.dylib", "libjfdemo.dylib") if darwin
                         else ("libjfdemo.so.1.0", "libjfdemo.so.1", "libjfdemo.so"))
    code = tmp_path / "jfdemo.c"
    code.write_text("int jfdemo_value(void){return 7;}\n")

    def library(scope_):
        lib = Path(store.row(scope_, "jfdemo-pkg")["prefix"]) / "lib"
        if (lib / real).is_file():
            return
        flags = (["-dynamiclib", "-install_name", "@rpath/" + soname] if darwin
                 else ["-shared", "-fPIC", "-Wl,-soname," + soname])
        subprocess.run([compiler, *flags, "-o", str(lib / real), str(code)], check=True)
        (lib / soname).symlink_to(real)
        (lib / dev).symlink_to(soname)
    store.before_publish = library
    source = tmp_path / "linked-src"
    source.mkdir()
    (source / "main.c").write_text("int jfdemo_value(void);\nint main(void){return jfdemo_value()==7?0:1;}\n")
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(Linked LANGUAGES C)\n"
        "find_library(JFDEMO jfdemo REQUIRED)\nadd_executable(linked main.c)\n"
        "target_link_libraries(linked PRIVATE ${JFDEMO})\n"
        "set_target_properties(linked PROPERTIES INSTALL_RPATH_USE_LINK_PATH TRUE)\n"
        "install(TARGETS linked DESTINATION bin)\n")
    recipe = save(tmp_path / "linked.yaml", id="linked-build", sources={"linked": {"path": str(source)}},
                  steps=[{"id": "linked", "uses": "cmake.project", "with": {
                      "source": "${sources.linked}", "export": {"package": "Linked", "version": "1.0"}}}],
                  outputs={"installation": {"step": "linked", "publish_after": ["linked"]}})
    request(recipe, "jfdemo-pkg")
    install(home, recipe)
    lib = Path(store.row(scope, "jfdemo-pkg")["prefix"]) / "lib"
    program = scope.root / "apps/linked-1.0/bin/linked"
    return lib, program, real, soname, dev


def test_link_diagnostic_identifies_the_changed_hop_behind_an_alias(tmp_path):
    prefix = tmp_path / "pkg"
    lib = prefix / "lib"
    lib.mkdir(parents=True)
    record = prefix / ".spack/spec.json"
    write_json(record, {})
    node = dict(name="fixture", version="1", prefix=str(prefix), external=False, record_sha256=digest(record))
    (lib / "libfoo.so.1.0").write_text("data")
    changed = lib / "libfoo.so.1"
    changed.symlink_to("libfoo.so.1.0")
    (lib / "libfoo.so").symlink_to("libfoo.so.1")
    node["libraries"], node["library_links"], node["library_directories"] = app_dependencies._libraries(node)
    app_dependencies.check_package(node)
    changed.unlink()
    with pytest.raises(Unusable) as error:
        app_dependencies.check_package(node)
    assert str(changed) in str(error.value)


def loads(program):
    """A new process, so nothing the loader cached earlier counts."""
    return subprocess.run([str(program)], capture_output=True).returncode == 0


def state(home):
    row, = build_apps.installed(home)
    return row["status"], row.get("dependency_path")


def preview(home):
    return build_apps.install(home, "linked", dry_run=True)["apps"][0]["action"]


@pytest.mark.parametrize("damage", ["removed", "dangling", "repointed", "middle-hop", "loop"])
def test_a_changed_loader_link_of_a_runtime_package_stops_reuse(home, scope, linked, capsys, damage):
    from jarvis_forge.cli import main
    lib, program, real, soname, dev = linked
    assert loads(program) and state(home) == ("ready", None) and preview(home) == "reuse"
    link = lib / soname
    link.unlink()
    if damage == "dangling":
        link.symlink_to("libjfdemo.gone")
    elif damage == "repointed":
        other = lib / ("libjfdemo.other" + Path(real).suffix)
        other.write_bytes((lib / real).read_bytes())  # Another library that still exists.
        link.symlink_to(other.name)
    elif damage == "middle-hop":
        middle = lib / ("libjfdemo.middle" + Path(real).suffix)
        middle.symlink_to(real)
        link.symlink_to(middle.name)  # Same final file, through another link.
    elif damage == "loop":
        loop = lib / ("libjfdemo.loop" + Path(real).suffix)
        loop.symlink_to(soname)
        link.symlink_to(loop.name)
    if damage in ("removed", "dangling", "loop"):
        assert not loads(program)
    status, path = state(home)
    assert status == "broken" and path == ["jfdemo-pkg@1.0"], (status, path)
    assert preview(home) != "reuse"
    assert main(["--home", str(home.root), "--json", "build", "show", "linked"]) == 0
    shown = json.loads(capsys.readouterr().out)["app"]
    assert shown["status"] == status and str(link) in shown["reason"]
    assert shown["dependency_path"] == path
    assert main(["--home", str(home.root), "profile", "show", "default", "--path"]) == 2
    capsys.readouterr()
    # Putting the original link back is enough; nothing is rebuilt.
    link.unlink(missing_ok=True)
    link.symlink_to(real)
    assert loads(program) and state(home) == ("ready", None) and preview(home) == "reuse"
