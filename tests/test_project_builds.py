from pathlib import Path
import json
import os
import shlex
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from jarvis_forge import cmake, builds, build_catalog, build_checks, release_catalog
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeHome, ForgeError, digest, read_json, write_json


def fake_bootstrap(target, *args, **kwargs):
    activation = target.root / "environments/apt/activate.sh"
    activation.parent.mkdir(parents=True, exist_ok=True)
    activation.write_text(":\n")
    write_json(target.root / "spack/backend.json", {"schema_version": 1, "backend": "spack"})
    write_json(target.root / "packages.json", {
        "schema_version": 1,
        "spack": {"roots": [], "packages": []},
        "activation": str(activation),
    })


def save(path, **config):
    path.write_text(yaml.safe_dump({'schema_version': 1, 'kind': 'build', **config}, sort_keys=False))
    return path


@pytest.fixture
def home(tmp_path,request):
    if 'linux_apt' in request.fixturenames:request.getfixturevalue('linux_apt')
    value = ForgeHome(tmp_path / 'home')
    value.initialize()
    from profile_fixtures import project_profile
    project_profile(value)
    return value


@pytest.fixture
def projects(tmp_path):
    if not shutil.which('cmake'):
        pytest.skip('CMake not installed')
    source = tmp_path / 'producer-src'
    source.mkdir()
    (source / 'value.h').write_text('extern int forge_value();\n')
    (source / 'tiny.cpp').write_text('int forge_value(){return 42;}\n')
    (source / 'ForgeTinyConfig.cmake.in').write_text('add_library(ForgeTiny::Tiny SHARED IMPORTED)\nset_target_properties(ForgeTiny::Tiny PROPERTIES IMPORTED_LOCATION "${CMAKE_CURRENT_LIST_DIR}/../../../lib/libtiny${CMAKE_SHARED_LIBRARY_SUFFIX}" INTERFACE_INCLUDE_DIRECTORIES "${CMAKE_CURRENT_LIST_DIR}/../../../include")\n')
    (source / 'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.20)
project(Producer LANGUAGES CXX)
add_library(tiny SHARED tiny.cpp)
install(TARGETS tiny DESTINATION lib)
install(FILES value.h DESTINATION include)
install(FILES ForgeTinyConfig.cmake.in DESTINATION lib/cmake/ForgeTiny RENAME ForgeTinyConfig.cmake)
''')
    producer = save(tmp_path / 'producer.yaml', id='tiny-build', parameters={'cxx_standard': 17},
        sources={'tiny': {'path': str(source)}}, steps=[{'id': 'tiny', 'uses': 'cmake.project', 'with': {
            'source': '${sources.tiny}', 'cache': {'CMAKE_CXX_STANDARD': {'type': 'STRING', 'value': '${parameters.cxx_standard}'}},
            'export': {'package': 'ForgeTiny', 'version': '1.0', 'cmake_dir': 'lib/cmake/ForgeTiny', 'paths': {'LD_LIBRARY_PATH':['lib'], 'DYLD_LIBRARY_PATH':['lib']}}}}],
        outputs={'installation': {'step': 'tiny', 'publish_after': ['tiny']}})
    consumer_source = tmp_path / 'consumer-src'
    consumer_source.mkdir()
    (consumer_source / 'main.cpp').write_text('#include <value.h>\nint main(){return forge_value()==42?0:1;}\n')
    (consumer_source / 'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.20)
project(Consumer LANGUAGES CXX)
find_package(ForgeTiny CONFIG REQUIRED)
add_executable(consumer main.cpp)
target_link_libraries(consumer PRIVATE ForgeTiny::Tiny)
enable_testing()
add_test(NAME consumer-runs COMMAND consumer)
install(TARGETS consumer DESTINATION bin)
''')
    consumer = save(tmp_path / 'consumer.yaml', id='consumer-build', parameters={'cxx_standard': 17},
        sources={'consumer': {'path': str(consumer_source)}}, requires={'tiny': {'build': str(producer), 'output': 'installation', 'version': '>=1,<2'}},
        steps=[{'id': 'consumer', 'uses': 'cmake.project', 'with': {'source': '${sources.consumer}',
            'dependencies': ['requires.tiny'], 'phases': ['configure','build','test','install'], 'cache': {'CMAKE_CXX_STANDARD': {'type': 'STRING', 'value': '${parameters.cxx_standard}'}},
            'export': {'package': 'Consumer', 'version': '1.0'}}},
            {'id': 'smoke', 'uses': 'command', 'needs': ['consumer'], 'with': {'argv': ['${steps.consumer.prefix}/bin/consumer'], 'dependencies': ['consumer']}}],
        outputs={'installation': {'step': 'consumer', 'publish_after': ['smoke']}})
    return producer, consumer


def test_cmake_argv_types_and_literal_values():
    config = {'configure_preset': 'cbs-gnu', 'targets': ['CBS'], 'configuration': 'Release',
              'cache': {'FLAG': {'type': 'BOOL', 'value': True}, 'PATHS': {'type': 'STRING', 'value': ['a;b', 'c']}}}
    commands = cmake.commands(config, Path('/source path'), Path('/build path'), Path('/prefix'), jobs=8)
    assert '-DFLAG:BOOL=ON' in commands['configure']
    assert '-DPATHS:STRING=a\\;b;c' in commands['configure']
    assert commands['build'][-4:] == ['--target', 'CBS', '--config', 'Release']


@pytest.mark.parametrize("cpus", [4, 48])
def test_real_cmake_build_records_automatic_cpu_budget(home, projects, monkeypatch, cpus):
    monkeypatch.setattr("jarvis_forge.parallelism.available_cpus", lambda: cpus)
    producer, _ = projects
    result = builds.execute(home, producer)
    assert result["status"] == "passed", result
    assert result["parallelism"]["available_cpus"] == cpus
    assert result["parallelism"]["cmake_jobs"] == min(cpus, 16)
    persisted = read_json(Path(result["path"]) / "result.json")
    assert persisted["parallelism"] == result["parallelism"]
    commands = [read_json(path)["requested_argv"] for path in Path(result["path"]).rglob("command-*.json")]
    compile_command, = [argv for argv in commands if "--build" in argv]
    assert compile_command[compile_command.index("--parallel") + 1] == str(min(cpus, 16))


def test_cmake_producer_consumer_and_reuse(home, projects):
    producer, consumer = projects
    first = builds.execute(home, consumer, jobs=2)
    assert first['status'] == 'passed', first
    assert len(list((home.root / 'builds/artifacts').glob('*/manifest.json'))) == 2
    output = first['outputs']['installation']
    assert Path(output['prefix'], 'bin/consumer').is_file()
    assert output['dependencies']
    assert home.show(first['run_id'])['status'] == 'passed'
    renamed = yaml.safe_load(producer.read_text())
    renamed["id"] = "tiny"
    producer.write_text(yaml.safe_dump(renamed))
    second = builds.execute(home, consumer, jobs=2)
    assert second['status'] == 'passed', second
    assert any(n['status'] == 'reused' for n in second['nodes'].values())
    assert second["outputs"]["installation"]["dependencies"] == output["dependencies"]
    builds.artifact(home, output['artifact_id'])
    (Path(output['prefix']) / 'bin/consumer').write_text('tampered')
    with pytest.raises(ForgeError, match='modified'):
        builds.artifact(home, output['artifact_id'])


def test_resume_uses_original_recipe_and_retries_failed_check(home, projects, tmp_path):
    producer, _ = projects
    config = yaml.safe_load(producer.read_text())
    marker = tmp_path / 'allow-success'
    config['steps'].insert(0, {'id': 'preflight', 'uses': 'command', 'with': {'argv': ['true']}})
    config['steps'][1]['needs'] = ['preflight']
    config['steps'][1]['with']['dependencies'] = ['preflight']
    config['steps'].append({'id': 'check', 'uses': 'command', 'needs': ['tiny'], 'with': {
        'argv': [sys.executable, '-c', 'from pathlib import Path; assert Path(' + repr(str(marker)) + ').exists()']}})
    config['outputs']['installation']['publish_after'] = ['check']
    producer.write_text(yaml.safe_dump(config))
    first = builds.execute(home, producer)
    assert first['status'] == 'failed'
    assert first['failed_step']['id'] == 'check'
    assert not list((home.root / 'builds/artifacts').glob('*/manifest.json'))
    producer.write_text('broken original; resume must use snapshot')
    marker.touch()
    second = builds.execute(home, resume=first['run_id'], jobs=2)
    assert second['status'] == 'passed', second
    assert len([p for p in (Path(second['path']) / 'attempts').iterdir() if p.is_dir()]) == 2


def test_build_reuse_tracks_selected_profile_and_installed_dag(home, projects, monkeypatch):
    from jarvis_forge import apt_profiles, spack_backend

    producer, _ = projects
    config = yaml.safe_load(producer.read_text())
    config["steps"].insert(0, {"id": "deps", "uses": "apt.install", "with": {"specs": ["gsl"]}})
    config["steps"][1]["needs"] = ["deps"]
    config["steps"][1]["with"]["dependencies"] = ["deps"]
    producer.write_text(yaml.safe_dump(config))
    from profile_fixtures import NativeStore, project_profile
    targets = []
    store = NativeStore({"gsl": ("2.8", {})})

    def install(target, *args, **options):
        targets.append(target.root.name)
        return store.transact(target, *args, **options)

    monkeypatch.setattr(spack_backend, "transact", install)
    project_profile(home,"first")
    first = builds.execute(home, producer)
    assert first["status"] == "passed", first
    repeated = builds.execute(home, producer)
    assert repeated["outputs"]["installation"]["artifact_id"] == first["outputs"]["installation"]["artifact_id"]
    project_profile(home,"second")
    second = builds.execute(home, producer)
    assert second["status"] == "passed", second
    assert second["outputs"]["installation"]["artifact_id"] != first["outputs"]["installation"]["artifact_id"]
    store.catalog["gsl"]["build"] = "changed"
    store.deposit(apt_profiles.active_home(home), "gsl")
    changed = builds.execute(home, producer)
    assert changed["status"] == "failed" and "gsl@2.8" in changed["error"] and "replaced by another build" in changed["error"]
    assert targets == ["first", "second"]


def test_pending_apt_step_resumes_with_original_profile(home, tmp_path, monkeypatch):
    from jarvis_forge import apt_profiles, spack_backend
    from profile_fixtures import NativeStore

    monkeypatch.setattr(spack_backend, "bootstrap", fake_bootstrap)
    targets = []

    def install(target, *args, **kwargs):
        targets.append(target.root.name)
        if len(targets) == 1:
            raise ForgeError("transient package failure", code=1)
        return NativeStore({"gsl": ("2.8", {})}).transact(target, *args, **kwargs)

    monkeypatch.setattr(spack_backend, "transact", install)
    path = save(tmp_path / "apt.yaml", id="apt-build",
                steps=[{"id": "packages", "uses": "apt.install", "with": {"specs": ["gsl"]}}])
    from profile_fixtures import project_profile
    project_profile(home,"first")
    first = builds.execute(home, path)
    assert first["status"] == "failed"
    project_profile(home,"second")
    resumed = builds.execute(home, resume=first["run_id"])
    assert resumed["status"] == "passed", resumed
    assert targets == ["first", "first"]
    assert apt_profiles.active_home(home).root.name == "second"


def test_two_pinned_artifacts_from_one_recipe_survive_resume(home, projects, tmp_path):
    producer, _ = projects
    first = builds.execute(home, producer)["outputs"]["installation"]
    source = Path(yaml.safe_load(producer.read_text())["sources"]["tiny"]["path"])
    (source / "tiny.cpp").write_text("int forge_value(){return 43;}\n")
    config=yaml.safe_load(producer.read_text());config['steps'][0]['with']['export']['version']='2.0'
    producer.write_text(yaml.safe_dump(config))
    second = builds.execute(home, producer)["outputs"]["installation"]
    assert first["artifact_id"] != second["artifact_id"]
    marker = tmp_path / "ready"
    consumer = save(tmp_path / "pinned.yaml", id="pinned", parameters={"cxx_standard": 17},
                    requires={name: {"build": str(producer), "output": "installation", "artifact": output["artifact_id"]}
                              for name, output in (("a", first), ("b", second))},
                    steps=[{"id": "check", "uses": "command", "with": {"argv": [
                        sys.executable, "-c", "import sys; from pathlib import Path; print(*sys.argv[1:3]); assert Path(sys.argv[3]).exists()",
                        "${requires.a.prefix}", "${requires.b.prefix}", str(marker)]}}])
    result = builds.execute(home, consumer)
    assert result["status"] == "failed"
    marker.touch()
    result = builds.execute(home, resume=result["run_id"])
    assert result["status"] == "passed", result
    log, = Path(result["attempt"]).glob("*/check/stdout.log")
    assert log.read_text().strip() == f"{first['prefix']} {second['prefix']}"


def test_source_identity_hashes_linked_files_and_directories(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    file = shared / "value"
    file.write_text("first")
    (source / "linked-file").symlink_to(file)
    (source / "linked-directory").symlink_to(shared, target_is_directory=True)
    spec = {"path": str(source)}
    first = builds.source_identity(spec, tmp_path)
    file.write_text("second")
    assert builds.source_identity(spec, tmp_path) != first
    (shared / "cycle").symlink_to(source, target_is_directory=True)
    with pytest.raises(ForgeError, match="Cyclic local source directory"):
        builds.source_identity(spec, tmp_path)


def test_exported_activation_preserves_shell_options_and_failure(tmp_path):
    dependency = tmp_path / "dependency.sh"
    activation = cmake.write_environment(tmp_path / "activate.sh", scripts=[dependency])
    dependency.write_text("export JFORGE_FIXTURE=ready\n")
    command = 'set +e; set +o pipefail; source "$1"; false | true; printf "%s %s\\n" "$JFORGE_FIXTURE" "$?"; false; echo survived'
    result = subprocess.run(["bash", "-c", command, "fixture", str(activation)],
                            text=True, capture_output=True)
    assert result.returncode == 0 and result.stdout == "ready 0\nsurvived\n"
    dependency.write_text("return 9\n")
    result = subprocess.run(["bash", "-c", 'source "$1"; echo "$?"', "fixture", str(activation)],
                            text=True, capture_output=True)
    assert result.returncode == 0 and result.stdout == "9\n"
    legacy = tmp_path / "legacy.sh"
    original = "# Generated by jforge build\nset -e\nset -o pipefail\n" + activation.read_text().split("\n", 1)[1].removesuffix(" || return $?\n") + "\n"
    legacy.write_text(original)
    refreshed = cmake.runtime_activation(legacy)
    assert refreshed != legacy and legacy.read_text() == original
    assert refreshed.read_text() == activation.read_text()
    dependency.write_text("export JFORGE_FIXTURE=runtime\n")
    child = cmake.write_environment(tmp_path / "environment.sh", base={"PATH": "/private-controller"},
                                    scripts=[dependency])
    legacy.write_text("# Generated by jforge build\nset -e\nset -o pipefail\nsource " + str(child) + "\n")
    result = subprocess.run(["bash", "-c", 'export PATH=/usr/bin:/bin; source "$1"; printf "%s %s" "$PATH" "$JFORGE_FIXTURE"',
                             "fixture", str(cmake.runtime_activation(legacy))], text=True, capture_output=True)
    assert result.returncode == 0 and result.stdout == "/usr/bin:/bin runtime"


def test_controller_captures_target_pythonhome_without_using_it(tmp_path):
    activation = tmp_path / "environment.sh"
    activation.write_text('export PYTHONHOME="$HOME/target-python-for-fixture"\n')
    environment = builds.safe_environment(cmake.capture(activation))
    assert environment["PYTHONHOME"].endswith("/target-python-for-fixture")


def test_catalog_snapshot_is_published_only_after_copy_completes(tmp_path, monkeypatch):
    asset = tmp_path / "download.yaml"
    asset.write_text("verified recipe")
    destination = tmp_path / "cache" / "build.yaml"
    copy = shutil.copyfile

    def interrupted(source, target):
        target.write_bytes(b"part")
        raise OSError("interrupted copy")

    monkeypatch.setattr(shutil, "copyfile", interrupted)
    with pytest.raises(OSError, match="interrupted copy"):
        build_catalog._cache_asset(asset, destination, digest(asset), "build")
    assert not destination.exists()
    monkeypatch.setattr(shutil, "copyfile", copy)
    build_catalog._cache_asset(asset, destination, digest(asset), "build")
    assert destination.read_bytes() == asset.read_bytes()


def test_incompatible_standard_blocks_dependency(home, projects):
    producer, consumer = projects
    config = yaml.safe_load(consumer.read_text())
    config['parameters']['cxx_standard'] = 20
    consumer.write_text(yaml.safe_dump(config))
    with pytest.raises(ForgeError, match=r"consumer uses C\+\+ standard 20, but tiny uses 17"):
        builds.execute(home, consumer)
    assert not list((home.root / "runs").iterdir())


def test_cross_workflow_cycle_and_bad_dependency(tmp_path, home):
    a = save(tmp_path / 'a.yaml', id='a', requires={'b': {'build': 'b.yaml', 'output': 'installation'}}, steps=[{'id':'x','uses':'command','with':{'argv':['true']}}])
    save(tmp_path / 'b.yaml', id='b', requires={'a': {'build': 'a.yaml', 'output': 'installation'}}, steps=[{'id':'x','uses':'command','with':{'argv':['true']}}])
    with pytest.raises(ForgeError, match='cycle'):
        builds.graph(home, str(a))


def test_catalog_is_independent_and_failure_retains_cache(tmp_path, home):
    source = save(tmp_path / 'build.yaml', id='test', steps=[{'id':'x','uses':'command','with':{'argv':['true']}}])
    index = tmp_path / 'index.json'
    value = {'schema_version':1, 'requires_forge':'>=1.0.12', 'builds':[{'id':'test','revision':'r1','url':source.as_uri(),'sha256':digest(source)}]}
    index.write_text(json.dumps(value))
    build_catalog.update(home, index.as_uri())
    source.unlink()
    assert build_catalog.resolve(home, 'test').is_file()
    old = (home.root / 'builds/catalog/index.json').read_bytes()
    with pytest.raises(ForgeError):
        build_catalog.update(home, index.as_uri())
    assert (home.root / 'builds/catalog/index.json').read_bytes() == old


def test_failed_build_catalog_update_keeps_reported_download_log(tmp_path, home, monkeypatch):
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\necho 'fixture download failure' >&2\nexit 22\n")
    curl.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path) + ":/usr/bin:/bin")
    with pytest.raises(ForgeError) as error:
        build_catalog.update(home)
    logs = Path(error.value.operation_path)
    assert "fixture download failure" in (logs / "index.stderr.log").read_text()
    assert str(logs / "index.stderr.log") in str(error.value)
    assert read_json(logs / "result.json")["status"] == "failed"
    assert not list(logs.glob("staging-*"))


def test_catalog_refresh_downloads_only_supported_builds(tmp_path, home, monkeypatch):
    def row(name, platforms):
        path = tmp_path / f"{name}.yaml"
        if platforms:
            save(path, id=name, platforms=platforms,
                 steps=[{"id": "x", "uses": "command", "with": {"argv": ["true"]}}])
        else:
            path.write_text(yaml.safe_dump({"name": name, "platforms": ["linux"],
                                            "checks": {"after": {"scripts": ["missing.py"]}}}))
        return {"id": name, "revision": "r1", "url": path.as_uri(), "sha256": digest(path)}

    linux = {**row("linux-only", ["linux"]), "platforms": ["linux"]}
    mac = {**row("mac-only", ["darwin"]), "platforms": ["darwin"]}
    legacy = {**row("legacy-linux", None), "files": [
        {"path": "missing.py", "url": (tmp_path / "missing.py").as_uri(), "sha256": "a" * 64}
    ]}
    index = tmp_path / "index.json"
    write_json(index, {"schema_version": 1, "requires_forge": ">=1.1.0", "builds": [linux, mac, legacy]})
    downloaded = []
    fetch = release_catalog.fetch

    def track(url, *args):
        downloaded.append(url)
        return fetch(url, *args)

    monkeypatch.setattr(release_catalog, "fetch", track)
    result = build_catalog.update(home, index.as_uri(), platform="darwin")
    assert result["builds"] == [mac]
    assert result["excluded_builds"] == {"linux-only": ["linux"], "legacy-linux": ["linux"]}
    assert downloaded == [index.as_uri(), mac["url"], legacy["url"]]
    monkeypatch.setattr(build_catalog, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(ForgeError, match="Build linux-only requires platform linux"):
        build_catalog.acquire(home, "linux-only")
    assert len(downloaded) == 3


def test_profile_restricted_recipes_are_hidden_and_refused(tmp_path, home, monkeypatch, capsys):
    # The fixture profile uses the ubuntu24 preset.
    paths = {}

    def row(name, profiles):
        extra = {"profiles": profiles} if profiles else {}
        paths[name] = save(tmp_path / f"{name}.yaml", id=name, platforms=["linux"],
                           steps=[{"id": "x", "uses": "command", "with": {"argv": ["true"]}}], **extra)
        return {"id": name, "revision": "r1", "url": paths[name].as_uri(), "sha256": digest(paths[name]),
                "platforms": ["linux"]}

    rows = [row("any-profile", None), row("recipe-current", ["ubuntu24", "ubuntu26"]),
            row("recipe-newer", ["ubuntu26"])]
    index = tmp_path / "index.json"
    write_json(index, {"schema_version": 1, "requires_forge": ">=1.1.0", "builds": rows})
    result = build_catalog.update(home, index.as_uri(), platform="linux")
    assert [r.get("profiles") for r in result["builds"]] == [None, ["ubuntu24", "ubuntu26"], ["ubuntu26"]]
    assert [r["id"] for r in build_catalog.entries(home)] == ["any-profile", "recipe-current", "recipe-newer"]
    assert [r["id"] for r in build_catalog.visible(home)] == ["any-profile", "recipe-current"]

    assert main(["--home", str(home.root), "--json", "build", "list", "--available"]) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["builds"]] == ["any-profile", "recipe-current"]
    assert main(["--home", str(home.root), "--json", "build", "search", "recipe"]) == 0
    assert [r["id"] for r in json.loads(capsys.readouterr().out)["builds"]] == ["recipe-current"]

    monkeypatch.setattr(build_checks, "sys", SimpleNamespace(platform="linux"))
    builds.check_graph(home, builds.graph(home, "recipe-current"))
    with pytest.raises(ForgeError, match="Build recipe-newer supports profiles ubuntu26. "
                                         "Current profile is ubuntu24.") as error:
        builds.check_graph(home, builds.graph(home, "recipe-newer"))
    assert error.value.hint == "jforge profile create ubuntu26; jforge profile use ubuntu26"
    assert builds.host_requirements(builds.load(paths["recipe-newer"])["config"]) == {
        "platforms": ["linux"], "profiles": ["ubuntu26"]}

    # Reads never require a usable profile: without one every cached recipe stays listed.
    from jarvis_forge import apt_profiles

    def unavailable(base):
        raise ForgeError("No project profile is selected.")

    monkeypatch.setattr(apt_profiles, "active_home", unavailable)
    assert [r["id"] for r in build_catalog.visible(home)] == ["any-profile", "recipe-current", "recipe-newer"]


@pytest.mark.parametrize("profiles,platforms,message", [
    (["ubuntu20"], ["linux"], "Invalid build at profiles"),
    (["ubuntu24", "ubuntu24"], ["linux"], "Invalid build at profiles"),
    (["macos"], ["linux"], "lists profiles outside its supported platforms"),
])
def test_recipe_profiles_are_built_in_names_on_supported_platforms(tmp_path, profiles, platforms, message):
    path = save(tmp_path / "bad.yaml", id="bad", platforms=platforms, profiles=profiles,
                steps=[{"id": "x", "uses": "command", "with": {"argv": ["true"]}}])
    with pytest.raises(ForgeError, match=message):
        builds.load(path)


def test_build_cli_read_only_show_and_retired_plan(tmp_path,capsys):
    path=save(tmp_path/'flow.yaml',id='test',steps=[{'id':'x','uses':'command','with':{'argv':['true']}}])
    absent=tmp_path/'absent'
    assert main(['--home',str(absent),'build','show',str(path),'--json'])==0
    assert json.loads(capsys.readouterr().out)['build']['id']=='test'
    for old in ('plan','validate','run','resume','artifacts','env'):
        assert main(['--home',str(absent),'build',old,'--json'])==2
        assert json.loads(capsys.readouterr().out)['error']['hint']
    assert not absent.exists()


def test_duplicate_yaml_rejected(tmp_path):
    path = tmp_path / 'bad.yaml'
    path.write_text('id: a\nid: b\n')
    with pytest.raises(ForgeError, match='Duplicate'):
        builds.load(path)


def test_root_recipe_validates_and_contains_manual_build_fixes(tmp_path):
    path = Path(__file__).parents[1] / 'builds/root.yaml'
    if not path.exists():
        pytest.skip('Independent Release recipe sources not included in distribution')
    value = builds.load(path)['config']
    root = next(s for s in value['steps'] if s['uses'] == 'cmake.project')['with']
    assert 'packages.libmd.prefix' in str(root['paths']['LIBRARY_PATH'])
    assert 'packages.fontconfig.prefix' in str(root['paths']['CPATH'])
    assert 'packages.mesa-glu.prefix' in str(root['paths']['CPATH'])
    assert 'packages.openssl.prefix' in str(root['export']['paths']['LD_LIBRARY_PATH'])
    assert root['cache']['CMAKE_INSTALL_RPATH_USE_LINK_PATH']['value'] is True
    assert root['paths']['CMAKE_INCLUDE_PATH'] == root['paths']['CPATH']
    assert root['paths']['CMAKE_LIBRARY_PATH'] == root['paths']['LIBRARY_PATH']
    assert 'packages.openssl.prefix' in str(root['paths']['LD_LIBRARY_PATH'])
    assert root['cache']['OPENSSL_ROOT_DIR']['value'] == '${packages.openssl.prefix}'
    assert value['outputs']['installation']['publish_after'] == ['ROOT.command-2']
    assert builds.plan(ForgeHome(tmp_path/'unused'), str(path))['cmake_commands']


def test_artifact_runtime_works_in_a_fresh_child_environment(home, projects, tmp_path):
    _, consumer = projects
    result = builds.execute(home, consumer, jobs=2)
    assert result['status'] == 'passed', result
    output = result['outputs']['installation']
    activated=cmake.capture(Path(output['activation']),environment=cmake.capture(home.root/'profiles/default/activate.sh'))
    import subprocess
    completed = subprocess.run([output['prefix']+'/bin/consumer'],env=activated)
    assert completed.returncode == 0


def test_large_download_retries_partial_transfer(tmp_path, monkeypatch):
    from jarvis_forge import downloads
    import subprocess
    calls=[]
    def fake_run(argv, **kwargs):
        calls.append(argv)
        target=Path(argv[argv.index('--output')+1])
        target.write_bytes(b'first' if len(calls)==1 else b'complete')
        return subprocess.CompletedProcess(argv,18 if len(calls)==1 else 0)
    monkeypatch.setattr(downloads.subprocess,'run',fake_run)
    monkeypatch.setattr(downloads.shutil,'which',lambda name: '/usr/bin/curl' if name=='curl' else None)
    downloads.fetch('https://example.org/source.tar.gz',tmp_path/'archive',tmp_path/'download',timeout=7200)
    assert len(calls)==2 and '--continue-at' in calls[1]


def test_download_progress_uses_total_size_after_resuming(tmp_path, monkeypatch):
    import shlex
    from jarvis_forge import downloads

    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " - \"$@\" <<'PY'\n"
        "from pathlib import Path\n"
        "import sys\n"
        "args = sys.argv[1:]\n"
        "target = Path(args[args.index('--output') + 1])\n"
        "headers = Path(args[args.index('--dump-header') + 1])\n"
        "if '--continue-at' not in args:\n"
        "    headers.write_bytes(b'HTTP/1.1 302 Found\\r\\nContent-Length: 2\\r\\n\\r\\n'"
        " b'HTTP/2 200\\r\\nContent-Length: 10\\r\\n\\r\\n')\n"
        "    target.write_bytes(b'abcde')\n"
        "    print('interrupted', file=sys.stderr)\n"
        "    sys.exit(18)\n"
        "headers.write_bytes(b'HTTP/2 206\\r\\nContent-Length: 5\\r\\nContent-Range: bytes 5-9/10\\r\\n\\r\\n')\n"
        "with target.open('ab') as out: out.write(b'fghij')\n"
        "print('resumed', file=sys.stderr)\n"
        "PY\n"
    )
    curl.chmod(0o700)
    monkeypatch.setattr(downloads.shutil, "which", lambda name: str(curl) if name == "curl" else None)
    sizes = []
    target = tmp_path / "archive"
    downloads.fetch("https://example.org/source.tar.gz", target, tmp_path / "download",
                    timeout=7200, progress=lambda done, total: sizes.append((done, total)))
    assert target.read_bytes() == b"abcdefghij"
    assert (5, 10) in sizes and sizes[-1] == (10, 10)
    assert (tmp_path / "download.stderr.log").read_text() == "interrupted\nresumed\n"


def test_compact_library_and_calculator_cards_share_installation(home, projects, tmp_path):
    producer, consumer = projects
    library=tmp_path/'library'; library.mkdir()
    template=yaml.safe_load(producer.read_text())
    (library/'tiny.yaml').write_text(yaml.safe_dump({'Library':{'name':'Tiny','version':'1.0','workflow':template}}))
    consumer_source=yaml.safe_load(consumer.read_text())['sources']['consumer']['path']
    compact=tmp_path/'compact.yaml'
    compact.write_text(yaml.safe_dump({'Workflow':{'name':'combined'},
        'LibDeps':{'Modules':[{'name':'Tiny','recipe':'tiny','version':'1.0'}]},
        'Calculators':{'Modules':[{'name':'Consumer','path':consumer_source,'required_modules':['Tiny'],
            'installation':{'cmake':{'options':{'CMAKE_BUILD_TYPE':'Release'}}},
            'execution':{'commands':[['${path}/bin/consumer']]}}]}}))
    loaded=builds.load(compact)
    assert loaded['config']['parameters']['cxx_standard']==17
    assert 'installation' in loaded['config']['outputs']
    assert loaded['card_sources']
    result=builds.execute(home,compact,jobs=2)
    assert result['status']=='passed',result
    assert Path(result['outputs']['installation']['prefix'],'bin/consumer').is_file()


def test_compact_root_overrides_and_default_provenance():
    path=Path(__file__).parents[1]/'builds/root.yaml'
    if not path.exists(): pytest.skip('Independent recipe checkout needed')
    loaded=builds.load(path)
    raw=loaded['raw_config']
    root=raw['build']
    assert 'libbsd' in raw['dependencies']
    assert root['source']['sha256']
    options = root['cmake']['options']
    assert options['all'] is True
    assert options['Python3_EXECUTABLE']['value'] == '${python}'
    assert options['fcgi'] is False and options['dcache'] is False and options['cuda'] is False
    assert options['qt6web'] is False and options['tmva-gpu'] is False and options['tmva-cudnn'] is False
    assert 'fail-on-missing' not in options and 'xrootd' not in options
    assert 'recipe' not in root and 'home' not in str(raw.keys())
    effective=next(s for s in loaded['ordered'] if s['uses']=='cmake.project')['with']
    assert effective['cache']['CMAKE_BUILD_TYPE']['value']=='Release'
    assert loaded['sha256'] != loaded['raw_sha256']
    assert raw['checks']['before']['python']['modules'] == ['numpy']
    assert raw['checks']['after']['python']['modules'] == ['ROOT']
    assert not any('<<' in str(value) for value in raw['checks'].values())
    assert any(p.get('path') == 'scripts/root_acceptance.py' for p in loaded['card_sources'])


def test_hep_style_process_log_preserves_paths_and_is_plain(tmp_path):
    from datetime import datetime
    from jarvis_forge.build_logging import ProcessLog, format_record
    message='/a/very long path/file.yaml'
    text=format_record(message,timestamp=datetime(2026,11,5,10,20,30,123456))
    assert text.startswith('\n·•· Jarvis-Forge.Build \n\t-> 11-05 10:20:30.123 - [INFO] >>> \n')
    assert message in text and '\x1b' not in text
    log=tmp_path/'build.log'; seen=[]
    ProcessLog(log,'Jarvis-Forge.Checker',seen.append)('check passed')
    assert '·•· Jarvis-Forge.Checker' in log.read_text()
    assert len(seen)==1


def test_self_contained_release_card_can_be_edited_offline(home,tmp_path):
    source=Path(__file__).parents[1]/'builds'
    if not source.exists(): pytest.skip('Recipe checkout required')
    from tools.build_project_assets import build
    assets=tmp_path/'assets'
    built=build('compact-v1',assets,source=source,base_url=assets.as_uri())
    assert built['libraries']==[]
    build_catalog.update(home, (assets/'builds.json').as_uri(), platform="linux")
    cached=build_catalog.resolve(home,'root-build')
    editable=tmp_path/'my-root.yaml'; build_catalog.copy_bundle(cached, editable, home=home)
    config=yaml.safe_load(editable.read_text())
    config['build']['cmake']['options'].update({'CMAKE_BUILD_TYPE':'Debug','CMAKE_CXX_STANDARD':20})
    editable.write_text(yaml.safe_dump(config))
    shutil.rmtree(assets)
    expanded=builds.load(editable,home=home)
    root=next(s for s in expanded['ordered'] if s['uses']=='cmake.project')['with']
    assert root['cache']['CMAKE_BUILD_TYPE']=={'type':'STRING','value':'Debug'}
    assert expanded['config']['parameters']['cxx_standard']==20
    assert expanded['config']['sources']['ROOT']['sha256']


def test_standard_and_companion_checks_run_and_resume_frozen_script(home, tmp_path):
    marker = tmp_path / 'allow-success'
    script = tmp_path / 'acceptance.py'
    content = 'from pathlib import Path\nimport sys\nprint("companion check")\nassert Path(sys.argv[1]).is_file()\n'
    script.write_text(content)
    card = tmp_path / 'card.yaml'
    card.write_text(yaml.safe_dump({'name': 'checks-only', 'checks': {'after': {
        'python': {'version': '>=3.10', 'modules': ['json']},
        'scripts': [{'path': 'acceptance.py', 'args': [str(marker)]}]}}}))
    first = builds.execute(home, card)
    assert first['status'] == 'failed', first
    assert list(Path(first['attempt']).rglob('checks.json'))
    assert list(Path(first['attempt']).rglob('scripts/acceptance.py'))[0].read_text() == content
    script.write_text('raise RuntimeError("original must not run")')
    card.write_text('invalid original yaml')
    marker.touch()
    resumed = builds.execute(home, resume=first['run_id'])
    assert resumed['status'] == 'passed', resumed
    assert 'companion check' in ''.join(p.read_text() for p in Path(resumed['attempt']).rglob('stdout.log'))


def test_failed_standard_preflight_stops_downstream(home, tmp_path):
    card = tmp_path / 'card.yaml'
    script = tmp_path / 'never.py'
    script.write_text('raise RuntimeError("must never run")')
    card.write_text(yaml.safe_dump({'name': 'preflight', 'checks': {
        'before': {'python': {'modules': ['forge_absent_657194']}},
        'after': {'scripts': ['never.py']}}}))
    result = builds.execute(home, card)
    assert result['status'] == 'failed'
    assert 'forge_absent_657194' in result['error']
    assert len(list(Path(result['attempt']).rglob('command-*.json'))) <= 1


def test_cmake_uses_the_python_development_files_checked_in_preflight(home, tmp_path):
    from jarvis_forge.standard_checks import probe

    if not shutil.which("cmake") or not shutil.which("cc"):
        pytest.skip("CMake and a C compiler are required")
    python = probe({"python": {"development": True}})["python"]
    if not python["development"]:
        pytest.skip("Python development files are required")
    source = tmp_path / "project"
    source.mkdir()
    (source / "CMakeLists.txt").write_text(
        'cmake_minimum_required(VERSION 3.20)\n'
        'project(CheckPython LANGUAGES C)\n'
        'find_package(Python3 REQUIRED COMPONENTS Interpreter Development)\n'
        'file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/python.txt" "${Python3_INCLUDE_DIRS}\\n${Python3_LIBRARIES}\\n")\n'
        'install(FILES "${CMAKE_CURRENT_BINARY_DIR}/python.txt" DESTINATION .)\n'
    )
    card = tmp_path / "python.yaml"
    card.write_text(yaml.safe_dump({
        "name": "check-python",
        "build": {"name": "CheckPython", "version": "1.0", "source": str(source),
                  "cmake": {"options": {"Python3_EXECUTABLE": {"type": "FILEPATH", "value": "${python}"}}}},
        "checks": {"before": {"python": {"development": True}}},
    }))
    result = builds.execute(home, card)
    assert result["status"] == "passed", result
    output = next(iter(result["outputs"].values()))
    include, library = (Path(output["prefix"]) / "python.txt").read_text().splitlines()
    assert Path(include).resolve() == Path(python["header"]).parent.resolve()
    assert Path(library).resolve() == Path(python["library"]).resolve()
    cache, = Path(result["attempt"]).rglob("cmake-cache.json")
    configured = read_json(cache)
    assert configured["Python3_INCLUDE_DIR"] == str(Path(python["header"]).parent)
    assert configured["Python3_LIBRARY"] == python["library"]


def test_release_script_update_gets_distinct_snapshot_and_rejects_tampering(home, tmp_path):
    from tools.build_project_assets import build
    source = tmp_path / 'source'; source.mkdir()
    script = source / 'acceptance.py'; script.write_text('print("one")\n')
    card = source / 'test.yaml'
    card.write_text(yaml.safe_dump({'name': 'release-test', 'checks': {'after': {'scripts': ['acceptance.py']}}}))
    def release(revision):
        assets = tmp_path / revision
        build(revision, assets, source=source, base_url=assets.as_uri())
        build_catalog.update(home, (assets / 'builds.json').as_uri())
        return build_catalog.resolve(home, 'release-test'), assets
    first, _ = release('one')
    original_sha = builds.load(first)['sha256']
    script.write_text('print("two")\n')
    second, assets = release('two')
    assert first.parent != second.parent
    assert digest(first) == digest(second)
    assert builds.load(second)['sha256'] != original_sha
    assert (first.parent / 'acceptance.py').read_text() == 'print("one")\n'
    editable = tmp_path / 'editable/card.yaml'
    build_catalog.copy_bundle(second, editable)
    assert (editable.parent / 'acceptance.py').read_text() == 'print("two")\n'
    shutil.rmtree(assets)
    assert builds.load(editable)['config']['id'] == 'release-test'
    (second.parent / 'acceptance.py').write_text('tampered')
    with pytest.raises(ForgeError, match='companion script'):
        build_catalog.resolve(home, 'release-test')


def test_release_rejects_bad_companion_checksum_and_keeps_index(home, tmp_path):
    from tools.build_project_assets import build
    source = tmp_path / 'source'; source.mkdir()
    (source / 'test.py').write_text('print("test")')
    (source / 'test.yaml').write_text(yaml.safe_dump({'name':'test','checks':{'after':{'scripts':['test.py']}}}))
    assets = tmp_path / 'assets'
    index = build('test', assets, source=source, base_url=assets.as_uri())
    url = (assets / 'builds.json').as_uri()
    build_catalog.update(home, url)
    original = (home.root / 'builds/catalog/index.json').read_bytes()
    companion = index['builds'][0]['files'][0]
    next(assets.glob('*.py')).write_text('tampered')
    with pytest.raises(ForgeError, match='script SHA-256 mismatch'):
        build_catalog.update(home, url)
    assert (home.root / 'builds/catalog/index.json').read_bytes() == original
    companion['path'] = '../outside.py'
    (assets / 'builds.json').write_text(json.dumps(index))
    with pytest.raises(ForgeError, match='relative Python'):
        build_catalog.update(home, url)


def test_fetch_bundle_refuses_script_collision_before_writing_yaml(tmp_path):
    source = tmp_path / 'source'; source.mkdir()
    (source / 'test.py').write_text('print("expected")')
    card = source / 'test.yaml'
    card.write_text(yaml.safe_dump({'name':'test','checks':{'after':{'scripts':['test.py']}}}))
    output = tmp_path / 'editable/test.yaml'; output.parent.mkdir()
    (output.parent / 'test.py').write_text('print("user content")')
    with pytest.raises(ForgeError, match='Refusing to overwrite'):
        build_catalog.copy_bundle(card, output)
    assert not output.exists()
    assert 'user content' in (output.parent / 'test.py').read_text()


@pytest.mark.parametrize('relative', ['../outside.py', '/tmp/outside.py', 'scripts/check.sh'])
def test_invalid_companion_paths_rejected(tmp_path, relative):
    card = tmp_path / 'card.yaml'
    card.write_text(yaml.safe_dump({'name':'test','checks':{'after':{'scripts':[relative]}}}))
    with pytest.raises(ForgeError, match='relative'):
        builds.load(card)


def test_compact_command_cwd_and_hep_command_mappings(home,tmp_path):
    path=tmp_path/'commands.yaml'
    path.write_text(yaml.safe_dump({'Workflow':{'name':'commands'},'Calculators':{'Modules':[{
        'name':'Echo','path':'&J','execution':{'commands':[
            [sys.executable,'-c',"from pathlib import Path; Path('nested').mkdir(exist_ok=True)"],
            'cd nested',
            {'cmd':[sys.executable,'-c',"from pathlib import Path; Path('done').write_text('yes')"]}
        ]}}]}}))
    result=builds.execute(home,path)
    assert result['status']=='passed',result
    assert (tmp_path/'nested/done').read_text()=='yes'


def test_show_compact_card_does_not_require_library_download(tmp_path,capsys):
    path=tmp_path/'root.yaml'
    path.write_text('Workflow:\n  name: root-build\nLibDeps:\n  Modules:\n    - name: ROOT\n      recipe: root\n      version: "6.40.04"\n')
    home=tmp_path/'absent'
    assert main(['--home',str(home),'build','show',str(path)])==0
    shown=capsys.readouterr().out
    assert 'ROOT' in shown and '6.40.04' in shown and 'recipe: root' in shown
    assert 'steps:' not in shown and 'LibDeps:' not in shown
    assert not home.exists()


def test_build_show_summarizes_root_recipe(tmp_path, capsys):
    root = Path(__file__).parents[1] / "builds/root.yaml"
    home = tmp_path / "absent"
    assert main(["--home", str(home), "build", "show", str(root)]) == 0
    shown = capsys.readouterr().out
    assert shown.splitlines()[0] == "root" and "ROOT 6.40.04" in shown
    assert "Platform: linux" in shown and "APT profile: Spack" in shown
    assert "-Dall=ON" in shown and "Off: fcgi, dcache, r, qt6web, cuda, tmva-gpu, tmva-cudnn" in shown
    assert "Required features: pyroot, roofit, opengl, mathmore, arrow, davix, vecgeom, pythia8" in shown
    assert "Apt packages (" in shown and "pythia8" in shown
    assert "name: root" not in shown and "fail-on-missing" not in shown
    assert not home.exists()
    assert main(["--home", str(home), "build", "show", str(root), "--expanded"]) == 0
    expanded = capsys.readouterr().out
    assert "steps:" in expanded and "apt.install" in expanded and "cmake.project" in expanded
    assert yaml.safe_load(expanded)["kind"]=="build"
    assert not home.exists()
    assert main(["--home", str(home), "--json", "build", "show", str(root)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["build"]["build"]["cmake"]["options"]["all"] is True
    assert payload["host_requirements"] == {"platforms": ["linux"], "apt_backend": "spack"}


def test_higgstools_recipe_patches_before_cmake_and_pins_the_bridges():
    import hashlib
    import importlib.util

    root = Path(__file__).parents[1]
    path = root / "builds/higgstools.yaml"
    loaded = builds.load(path)
    config = loaded["config"]
    steps = config["steps"]
    assert [step["id"] for step in steps] == [
        "preflight.command-1", "preflight.command-2", "HiggsTools.install",
        "HiggsTools.command-1", "HiggsTools.command-2",
    ]
    prepare, cmake_step, install, datasets = steps[1], steps[2], steps[3], steps[4]
    assert prepare["uses"] == "command" and cmake_step["uses"] == "cmake.project"
    assert install["uses"] == "command" and datasets["uses"] == "command"
    assert "${sources.HiggsTools}" in prepare["with"]["argv"]
    assert install["with"]["argv"][-2] == "${steps.HiggsTools.install.prefix}/share/HiggsTools/python"
    assert datasets["with"]["argv"][-1] == "${steps.HiggsTools.install.prefix}"
    assert "preflight.command-2" in cmake_step["needs"]
    assert "HiggsTools.install" in install["needs"]
    assert "HiggsTools.command-1" in datasets["needs"]
    assert cmake_step["with"]["export"]["activation"] == "share/HiggsTools/datasets.sh"
    assert cmake_step["with"]["export"]["version"] == "1.4.0"
    cache = cmake_step["with"]["cache"]
    assert cache["HiggsTools_BUILD_PYTHON_MODULE"]["value"] is True
    assert cache["HiggsTools_BUILD_EXAMPLES"]["value"] is False
    assert cache["HiggsTools_BUILD_TESTING"]["value"] is False
    assert "HiggsTools_USE_BUNDLED_DEPS" not in cache
    assert cache["FETCHCONTENT_FULLY_DISCONNECTED"]["value"] is True
    assert cache["PYBIND11_FINDPYTHON"]["value"] is True
    assert cache["Python_EXECUTABLE"] == {"type": "FILEPATH", "value": "${python}"}
    assert cmake_step["with"]["targets"] == ["_Higgs", "HiggsTools"]
    source = config["sources"]["HiggsTools"]
    revision = "7511781cd5fec6de230c1eaac5c4960b52244f01"
    assert source["shared"] == {"name": "higgstools", "version": "1.4.0"}
    assert source["url"] == f"https://gitlab.com/higgsbounds/higgstools/-/archive/{revision}/higgstools-{revision}.tar.gz"
    assert source["sha256"] == "a157fce44d52f37772244a8ea19de3ab595f5e0c0b0e7f17ac6964740ebbee9e"
    assert source["subdir"] == f"higgstools-{revision}"
    deps = {"rangev3", "magic_enum", "fmt", "spdlog", "json", "eigen3", "pybind11"}
    assert len(source["archives"]) == len(deps)
    for dep in deps:
        ext = "xz" if dep == "json" else "gz"
        archive = source["archives"][f"jforge/archives/{dep}.tar.{ext}"]
        assert archive["url"].startswith(("https://gitlab.com/", "https://github.com/"))
        assert len(bytes.fromhex(archive["sha256"])) == 32
        assert cache[f"FETCHCONTENT_SOURCE_DIR_{dep.upper()}"] == {
            "type": "PATH", "value": "${sources.HiggsTools}/jforge/deps/" + dep,
        }
    assert config["outputs"]["installation"]["publish_after"] == ["HiggsTools.command-2"]
    assert config["platforms"] == ["linux", "darwin"]
    assert any(item.get("path") == "scripts/higgstools_datasets.py" for item in loaded["card_sources"])
    module_path = root / "builds/scripts/higgstools_prepare.py"
    spec = importlib.util.spec_from_file_location("higgstools_prepare", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert hashlib.sha256(module.ASSIGNMENT).hexdigest() == module.ASSIGNMENT_SHA256
    assert hashlib.sha256(module.BREAKDOWN).hexdigest() == module.BREAKDOWN_SHA256
    assert module.ASSIGNMENT_SHA256 == "b05f09c3e4085baee0e331660bf7d01927f9a705b9cb25c0cec690f5d0e87b09"
    assert module.BREAKDOWN_SHA256 == "930332a764e0e6364870bfb201a437843971bc8fe7019aa94692850c803f81c8"
    dataset_path = root / "builds/scripts/higgstools_datasets.py"
    dataset_spec = importlib.util.spec_from_file_location("higgstools_datasets", dataset_path)
    datasets_module = importlib.util.module_from_spec(dataset_spec)
    dataset_spec.loader.exec_module(datasets_module)
    assert module.DATASET_ACTIVATION == datasets_module.activation_script()
    assert [(item["kind"], item["version"], item["json_count"], item["fingerprint"])
            for item in datasets_module.DATASETS] == [
        ("HBDataSet", "v1.8", 398, "sha256:e9cac66d20a131a710d5754ce0ead5f199813115865e4017aed019737ac2668f"),
        ("HSDataSet", "v1.2", 30, "sha256:46fcca620d4593f2c93f96691e0a6ab2cb9eb9bd8f4d63b2febb905acf4183bf"),
    ]


def test_higgstools_unpacks_verified_dependencies_before_cmake(tmp_path):
    import runpy
    import tarfile

    root = Path(__file__).parents[1] / "builds"
    unpack = runpy.run_path(str(root / "scripts/higgstools_prepare.py"))["_unpack_dependencies"]
    source = builds.load(root / "higgstools.yaml")["config"]["sources"]["HiggsTools"]
    cmake = tmp_path / "CMakeLists.txt"
    cmake.write_text("project(test)")
    archives = tmp_path / "jforge/archives"
    archives.mkdir(parents=True)
    with tarfile.open(archives / "rangev3.tar.gz", "w:gz") as tar:
        tar.add(cmake, arcname="upstream-version/CMakeLists.txt")
        tar.add(cmake, arcname="../outside")
    with pytest.raises(SystemExit, match="Unsafe dependency archive member"):
        unpack(tmp_path)
    assert not list((tmp_path / "jforge/deps").iterdir())
    for relative in source["archives"]:
        archive = tmp_path / relative
        with tarfile.open(archive, "w:" + archive.suffix[1:]) as tar:
            tar.add(cmake, arcname="upstream-version/CMakeLists.txt")
    unpack(tmp_path)
    unpack(tmp_path)
    for relative in source["archives"]:
        dep = Path(relative).name.split(".")[0]
        assert (tmp_path / "jforge/deps" / dep / "CMakeLists.txt").read_text() == "project(test)"


def test_higgstools_wheel_packages_prebuilt_module_without_upstream_setup(tmp_path):
    from email.parser import BytesParser
    import runpy
    import sysconfig
    import zipfile

    script = Path(__file__).parents[1] / "builds/scripts/higgstools_install.py"
    build_wheel = runpy.run_path(str(script))["build_wheel"]
    source = tmp_path / "source"
    package = source / "python/Higgs"
    for name in ("", "bounds", "predictions", "signals", "tools"):
        (package / name).mkdir(parents=True)
        (package / name / "__init__.py").touch()
    (package / "tools/Input.py").write_text("value = 1")
    (package / "Higgs.cpp").touch()
    (source / "LICENSE").write_text("fixture")
    (source / "setup.py").write_text("raise AssertionError('must not rebuild')")
    binary = tmp_path / ("_Higgs" + sysconfig.get_config_var("EXT_SUFFIX"))
    binary.write_bytes(b"prebuilt")
    wheel = build_wheel(source, binary, tmp_path / "wheels")
    assert not wheel.name.endswith("-none-any.whl")
    with zipfile.ZipFile(wheel) as z:
        assert z.read("Higgs/" + binary.name) == binary.read_bytes()
        assert {name for name in z.namelist() if name.startswith("Higgs/")} == {
            "Higgs/" + binary.name, *(p.relative_to(source / "python").as_posix() for p in package.rglob("*.py"))
        }
        metadata = BytesParser().parsebytes(z.read(next(n for n in z.namelist() if n.endswith("/METADATA"))))
        assert metadata["Version"] == "1.4.0"
        assert set(metadata.get_all("Requires-Dist")) == {"numpy", "scipy", "pandas", "requests", "matplotlib"}


def test_higgstools_dataset_install_matches_the_pin(tmp_path):
    import hashlib
    import importlib.util
    import tarfile

    spec = importlib.util.spec_from_file_location(
        "higgstools_datasets", Path(__file__).parents[1] / "builds/scripts/higgstools_datasets.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "hbdataset-test"
    (root / "neutral").mkdir(parents=True)
    (root / "neutral" / "limit.json").write_text('{"id": 1, "limit": 0.5}\n', encoding="utf-8")
    archive = tmp_path / "hb.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(root, arcname=root.name)
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    extracted = module._extract(archive, unpacked)
    inspected = module.inspect_tree(extracted)
    entry = {
        "kind": "HBDataSet", "version": "v1.8", "revision": "test",
        "url": "https://example.invalid/hb.tar.gz",
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "fingerprint": inspected["fingerprint"], "json_count": inspected["json_count"],
        "max_archive_bytes": 1024 * 1024,
        "names": ("HIGGSTOOLS_HBDATASET", "HIGGSTOOLS_HB_DATASET"),
    }
    prefix = tmp_path / "prefix"
    installed = module.install_entry(prefix, entry, archive=archive)
    assert installed == module.dataset_path(prefix, entry)
    assert module.inspect_tree(installed)["fingerprint"] == entry["fingerprint"]
    assert (installed / "VERSION").read_text(encoding="utf-8") == "v1.8\n"
    again = module.install_entry(prefix, entry, archive=archive)
    assert again == installed
    site = tmp_path / "site-packages"
    site.mkdir()
    script = prefix / "share" / "HiggsTools" / "datasets.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(module.activation_script(), encoding="utf-8")
    for shell in ("bash", "zsh"):
        if shutil.which(shell):
            output = subprocess.check_output(
                [shell, "-c", 'source "$1" && printf "%s\\n" "$JARVIS_OPERAS_HTS_DATASET_CACHE_ROOT" '
                 '"$HIGGSTOOLS_HBDATASET" "$HIGGSTOOLS_HSDATASET"', shell, str(script)],
                cwd=tmp_path, text=True,
            )
            assert output.splitlines() == [
                str(module.cache_root(prefix)), *(str(module.dataset_path(prefix, d)) for d in module.DATASETS)
            ]
    # A new installation replaces the previous interpreter defaults.
    previous = site / "higgstools-datasets.pth"
    previous.write_text(module.python_environment_line(tmp_path / "old-prefix"), encoding="utf-8")
    destination = module.install_python_environment(prefix, site_packages=site)
    assert destination == previous
    text = destination.read_text(encoding="utf-8")
    assert "old-prefix" not in text
    assert all(str(module.dataset_path(prefix, d)) in text for d in module.DATASETS)
    assert text.startswith("import os;")
    assert "HIGGSTOOLS_HBDATASET" in text and "HIGGSTOOLS_HSDATASET" in text
    assert "JARVIS_OPERAS_HTS_DATASET_CACHE_ROOT" in text
    bad = dict(entry, sha256="0" * 64)
    with pytest.raises(RuntimeError, match="SHA-256"):
        module.install_entry(tmp_path / "other", bad, archive=archive)


@pytest.mark.parametrize("name,requirements", [
    ("root", {"platforms": ["linux"], "apt_backend": "spack"}),
    ("cepc", {"platforms": ["linux"], "apt_backend": "spack"}),
    ("mg5-pythia8", {"platforms": ["linux"], "apt_backend": "spack"}),
])
def test_linux_recipe_rejected_on_macos_before_run(home, name, requirements, monkeypatch, capsys):
    path = Path(__file__).parents[1] / "builds" / f"{name}.yaml"
    monkeypatch.setattr(build_checks, "sys", SimpleNamespace(platform="darwin"))
    args = ["--home", str(home.root), "--json", "build"]
    assert builds.host_requirements(builds.load(path,home=home)['config'])==requirements
    with pytest.raises(ForgeError,match='requires platform linux'):
        builds.check_graph(home,builds.graph(home,str(path)))
    assert not list((home.root/'runs').iterdir())


def test_dependency_host_requirements_are_checked_before_parent(home, tmp_path, monkeypatch):
    child = save(tmp_path / "child.yaml", id="child", platforms=["linux"], steps=[
        {"id": "packages", "uses": "apt.install", "with": {"specs": ["gsl"]}}
    ])
    parent = save(tmp_path / "parent.yaml", id="parent",
                  requires={"child": {"build": str(child), "output": "installation"}},
                  steps=[{"id": "command", "uses": "command", "with": {"argv": ["true"]}}])
    monkeypatch.setattr(cmake, "capture", lambda *args: pytest.fail("Environment captured before compatibility checks"))
    monkeypatch.setattr(build_checks, "sys", SimpleNamespace(platform="darwin"))
    with pytest.raises(ForgeError, match="Build child requires platform linux"):
        builds.execute(home, parent)
    monkeypatch.setattr(build_checks, "sys", SimpleNamespace(platform="linux"))
    from jarvis_forge import apt_profiles
    monkeypatch.setattr(apt_profiles,'backend_name',lambda scope:'homebrew')
    with pytest.raises(ForgeError, match="Build child requires a Spack apt profile"):
        builds.execute(home,parent)
    assert not list((home.root / "runs").iterdir())


@pytest.mark.parametrize("excluded", ["tiny-build", "forgetiny"])
def test_required_output_exclusion_fails_before_build(home, projects, excluded):
    _, consumer = projects
    config = yaml.safe_load(consumer.read_text())
    config["environment"] = {"outputs_off": [excluded]}
    consumer.write_text(yaml.safe_dump(config))
    with pytest.raises(ForgeError, match="consumer excludes tiny, but needs it: consumer → tiny"):
        builds.execute(home, consumer)
    assert not list((home.root / "runs").iterdir())


def test_package_install_uses_active_apt_profile(home, tmp_path, monkeypatch, linux_apt):
    from jarvis_forge import spack_backend
    from profile_fixtures import NativeStore
    seen = {}
    monkeypatch.setattr(spack_backend, "bootstrap", fake_bootstrap)

    def install(target, action, specs, **kwargs):
        seen["root"] = target.root
        seen["action"] = action
        seen["specs"] = list(specs)
        return NativeStore({"gsl": ("2.8", {})}).transact(target, action, specs, **kwargs)

    monkeypatch.setattr(spack_backend, "transact", install)
    path = tmp_path / "deps.yaml"
    path.write_text(yaml.safe_dump({"name": "deps", "dependencies": ["gsl"], "checks": {"after": [["true"]]}}))
    result = builds.execute(home, path)
    assert result["status"] == "passed", result
    assert seen == {"root": home.root / "profiles/default", "action": "install", "specs": ["gsl"]}
    from jarvis_forge.apt_profiles import active_home
    assert active_home(home).root.name=="default"
    assert not list((home.root / "profiles").glob("spack-build-*"))


@pytest.mark.parametrize("verbose", [False, True])
def test_build_package_install_uses_apt_progress_display(home, tmp_path, monkeypatch, capfdbinary, verbose, linux_apt):
    from jarvis_forge import spack_backend
    from profile_fixtures import NativeStore
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(spack_backend, "bootstrap", fake_bootstrap)
    tree = b"==> Concretized dependency tree: gsl@2.8\n"
    status = b"[+] abcdefg gsl@2.8 /prefix\n"

    def install(target, action, specs, **kwargs):
        progress = kwargs["progress"]
        assert progress.verbose is verbose
        progress("[1/4] Resolve dependencies")
        progress("Spack concretize: concretize")
        progress.output("stdout", tree)
        progress.output("stdout", status)
        progress.installation_plan([])
        progress("[4/4] Save environment")
        return NativeStore({"gsl": ("2.8", {})}).transact(target, action, specs, **kwargs)

    monkeypatch.setattr(spack_backend, "transact", install)
    path = tmp_path / "deps.yaml"
    path.write_text(yaml.safe_dump({"name": "deps", "dependencies": ["gsl"], "checks": {"after": [["true"]]}}))
    screen = []
    result = builds.execute(home, path, verbose=verbose, progress=lambda message: screen.append(message))
    assert result["status"] == "passed", result
    output = capfdbinary.readouterr()
    assert b"[1/4] Resolve dependencies" in output.err
    assert b"[4/4] Save environment" in output.err
    assert (tree in output.err) is verbose
    assert (b"Spack concretize: concretize" in output.err) is verbose
    assert (status in output.err) is verbose
    assert not any("Spack concretize" in message or "Concretized dependency tree" in message for message in screen)
    log = next((home.root / "runs").glob("*/attempts/*/build.log"))
    recorded = log.read_text()
    assert "Jarvis-Forge.APT" in recorded and "Resolve dependencies" in recorded


def test_build_failure_shows_stage_diagnostic_and_resume_once(home, tmp_path, monkeypatch, capsys, linux_apt):
    from jarvis_forge import spack_backend

    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(spack_backend, "bootstrap", fake_bootstrap)
    message = "Remaining binary installation failed (exit 3).\n" + "Unavailable package " + "x" * 110
    operation = tmp_path / ("operation-" + "x" * 100)

    def install(target, action, specs, **kwargs):
        if kwargs.get("dry_run"):
            from profile_fixtures import NativeStore
            return NativeStore({"gsl": ("2.8", {})}).transact(target, action, specs, **kwargs)
        kwargs["progress"]("[1/4] Resolve dependencies")
        raise ForgeError(message, code=1, hint=f"Operation logs: {operation}")

    monkeypatch.setattr(spack_backend, "transact", install)
    path = tmp_path / "failure.yaml"
    path.write_text(yaml.safe_dump({"name": "sample-build", "dependencies": ["gsl"],
                                   "checks": {"before": {"python": {"version": ">=3.10"}}}}))
    argv = ["--home", str(home.root), "build", "install", str(path)]
    assert main(argv) == 1
    captured = capsys.readouterr()
    log, = (home.root / "runs").glob("*/attempts/*/build.log")
    run_id = log.parents[2].name
    assert not captured.out
    assert "[1/2] Preflight checks" in captured.err
    assert "Checks passed · Python" in captured.err
    assert "  [1/4] Resolve dependencies" in captured.err
    assert "sample · Failed at step 2/2 · Install dependencies" in captured.err
    assert captured.err.count(message) == 1
    assert f"Operation logs: {operation}" in captured.err
    assert str(log) in captured.err
    assert "jforge build install " in captured.err
    assert "[INFO]" not in captured.err and "--request" not in captured.err
    assert "Jarvis-Forge.Checker" in log.read_text() and "--request" in log.read_text()
    raw, = log.parent.glob("*/preflight.command-1/command-1.stdout.log")
    assert "Python " in raw.read_text()

    assert main([*argv, "--json"]) == 1
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert not result["ok"] and result["command"] == "build install"
    assert result["error"]["message"] == message
    assert result["error"]["hint"] == f"Operation logs: {operation}"
    assert result["runs"][0]["failed_step"]["id"] == "packages.install"
    assert "Failed at step" not in captured.err


@pytest.mark.parametrize("verbose", [False, True])
def test_build_success_keeps_command_output_for_verbose_and_logs(home, tmp_path, capfd, verbose):
    path = tmp_path / "success.yaml"
    path.write_text(yaml.safe_dump({"name": "sample-build", "checks": {"after": [
        [sys.executable, "-c", "print('raw subprocess output')"],
    ]}}))
    argv = ["--home", str(home.root), "build", "install", str(path)]
    assert main([*argv, "--verbose"] if verbose else argv) == 0
    captured = capfd.readouterr()
    assert "sample · Passed" in captured.out
    assert "Outputs: none" not in captured.out and "Nodes:" not in captured.out
    assert ("Command:" in captured.err) is verbose
    assert ("raw subprocess output" in captured.err) is verbose
    raw, = (home.root / "runs").glob("*/attempts/*/*/checks.command-1/stdout.log")
    assert raw.read_text() == "raw subprocess output\n"


def test_inline_package_archive_and_cmake_paths(home,projects,tmp_path,monkeypatch,linux_apt):
    from jarvis_forge import spack_backend
    from profile_fixtures import NativeStore
    import tarfile
    producer,_=projects
    source=Path(yaml.safe_load(producer.read_text())['sources']['tiny']['path'])
    (source/'tiny.cpp').write_text('#include <dependency.h>\nint forge_value(){return DEP_VALUE;}\n')
    archive=tmp_path/'source.tar.gz'
    with tarfile.open(archive,'w:gz') as tar:
        tar.add(source,arcname='source')
    package=home.root/'profiles/default/pkg/dep-1'
    store=NativeStore({'dep':('1',{})})
    def install(target,*args,**kwargs):
        result=store.transact(target,*args,**kwargs)
        (package/'include/dependency.h').write_text('#define DEP_VALUE 42\n')
        return result
    monkeypatch.setattr(spack_backend,'transact',install)
    path=tmp_path/'inline.yaml'
    path.write_text(yaml.safe_dump({'Workflow':{'name':'inline'},'LibDeps':{'Modules':[{
        'name':'Packages','installation':{'packages':['dep']}}]},'Calculators':{'Modules':[{
        'name':'Tiny','version':'1.0','required_modules':['Packages'],
        'installation':{'source':{'url':archive.as_uri(),'sha256':digest(archive),'subdir':'source'},
                        'cmake':{'options':{'CMAKE_CXX_STANDARD':17},'includes':['dep'],
                                 'libraries':['dep'],'runtime':['dep']}}}]}}))
    result=builds.execute(home,path,jobs=2)
    assert result['status']=='passed',result
    output=result['outputs']['installation']
    assert Path(output['prefix'],'include/value.h').is_file()
    activation=Path(output['activation']).read_text()
    assert str(package/'lib64') not in activation and str(package/'lib') in activation
    assert __import__('jarvis_forge.apt_profiles',fromlist=['active_home']).active_home(home).root.name=='default'
    assert not list((home.root/'profiles').glob('spack-build-*'))


def test_package_paths_reach_cmake_discovery_and_nested_build(home, projects, tmp_path, monkeypatch, linux_apt):
    """Reproduce ROOT's nested header/-l search failures with real compiler commands."""
    import subprocess
    from jarvis_forge import spack_backend
    from profile_fixtures import NativeStore
    producer, _ = projects
    source = Path(yaml.safe_load(producer.read_text())['sources']['tiny']['path'])
    cmakelists = source / 'CMakeLists.txt'
    cmakelists.write_text(cmakelists.read_text().replace('SHARED tiny.cpp', 'STATIC tiny.cpp'))
    dependency = builds.execute(home, producer)
    assert dependency['status'] == 'passed', dependency
    prefix = dependency['outputs']['installation']['prefix']
    store = NativeStore({'dep': ('1', {})})
    installed = home.root / 'profiles/default/pkg/dep-1'
    def install(target, *args, **kwargs):
        # No Spack search paths: Forge must provide the selected prefix itself.
        result = store.transact(target, *args, **kwargs)
        shutil.copytree(prefix, installed, dirs_exist_ok=True)
        result['selection']['modifications'] = []
        return result
    monkeypatch.setattr(spack_backend, 'transact', install)
    project = tmp_path / 'nested-source'; (project / 'nested').mkdir(parents=True)
    (project / 'CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.20)
project(NestedParent LANGUAGES CXX)
find_path(VALUE_INCLUDE value.h REQUIRED)
find_library(TINY_LIBRARY tiny REQUIRED)
find_package(ForgeTiny CONFIG REQUIRED)
add_custom_target(nested ALL
 COMMAND "${CMAKE_COMMAND}" -S "${CMAKE_CURRENT_SOURCE_DIR}/nested" -B "${CMAKE_CURRENT_BINARY_DIR}/nested"
 COMMAND "${CMAKE_COMMAND}" --build "${CMAKE_CURRENT_BINARY_DIR}/nested" --parallel 2
 VERBATIM)
install(PROGRAMS "${CMAKE_CURRENT_BINARY_DIR}/nested/raw" DESTINATION bin)
''')
    (project / 'nested/CMakeLists.txt').write_text('''cmake_minimum_required(VERSION 3.20)
project(RawNested LANGUAGES CXX)
add_executable(raw main.cpp)
# Deliberately use a bare -ltiny and no target include path, like upstream nested builds.
target_link_libraries(raw PRIVATE tiny)
''')
    (project / 'nested/main.cpp').write_text('#include <value.h>\nint main(){return forge_value()==42?0:1;}\n')
    card = tmp_path / 'nested.yaml'
    card.write_text(yaml.safe_dump({'name':'nested-build', 'dependencies':['dep'], 'build':{
        'name':'Nested', 'source':str(project), 'cmake':{
            'options':{'CMAKE_CXX_STANDARD':17}, 'includes':['dep'], 'libraries':['dep'], 'runtime':['dep']},
        'required_files':['bin/raw']}}))
    result = builds.execute(home, card, jobs=2)
    assert result['status'] == 'passed', result
    subprocess.run([result['outputs']['installation']['prefix'] + '/bin/raw'], check=True)
    report = next(Path(result['attempt']).rglob('dependency-paths.json'))
    paths = read_json(report)
    prefix = str(installed)
    assert prefix in paths['CMAKE_PREFIX_PATH']
    assert str(Path(prefix) / 'include') in paths['CPATH']
    assert str(Path(prefix) / 'lib') in paths['LIBRARY_PATH']
    assert str(Path(prefix) / 'lib') in paths['LD_LIBRARY_PATH']


def test_native_project_card_builds_and_exports_with_defaults(home,projects,tmp_path):
    producer,_=projects
    source=yaml.safe_load(producer.read_text())['sources']['tiny']['path']
    path=tmp_path/'native.yaml'
    path.write_text(yaml.safe_dump({'name':'native-build','build':{'name':'Tiny','version':'1.0','source':source},
        'checks':{'before':[['true']],'after':[['true']]}}))
    result=builds.execute(home,path,jobs=2)
    assert result['status']=='passed',result
    assert Path(result['outputs']['installation']['prefix'],'include/value.h').is_file()
    assert builds.load(path)['raw_config']['name']=='native-build'


def test_native_card_consumes_another_workflow_output(home,projects,tmp_path):
    producer,consumer=projects
    source=yaml.safe_load(consumer.read_text())['sources']['consumer']['path']
    path=tmp_path/'native-consumer.yaml'
    path.write_text(yaml.safe_dump({'name':'native-consumer',
        'requires':{'tiny':{'build':str(producer),'version':'>=1,<2'}},
        'build':{'name':'Consumer','source':source,'cmake':{'options':{'CMAKE_CXX_STANDARD':17}}},
        'checks':{'after':[['${path}/bin/consumer']]}}))
    result=builds.execute(home,path,jobs=2)
    assert result['status']=='passed',result
    assert result['outputs']['installation']['dependencies']


def workspace_release(tmp_path, projects, name="workspace-tiny"):
    import tarfile
    from tools.build_project_assets import build
    producer, _ = projects
    project = Path(yaml.safe_load(producer.read_text())['sources']['tiny']['path'])
    archive = tmp_path / 'tiny.tar.gz'
    with tarfile.open(archive, 'w:gz') as stream:
        stream.add(project, arcname='tiny')
    source = tmp_path / 'release-source'; (source / 'scripts').mkdir(parents=True)
    (source / 'scripts/accept.py').write_text('from pathlib import Path\nimport sys\nassert Path(sys.argv[1], "include/value.h").is_file()\n')
    (source / 'tiny.yaml').write_text(yaml.safe_dump({'name':name, 'build':{
        'name':'Tiny', 'version':'1.0', 'source':{'url':archive.as_uri(), 'sha256':digest(archive), 'subdir':'tiny'},
        'cmake':{'options':{'CMAKE_CXX_STANDARD':17}}, 'required_files':['include/value.h']},
        'checks':{'after':{'scripts':[{'path':'scripts/accept.py', 'args':['${path}']}]}}}))
    assets = tmp_path / 'release-assets'
    build('workspace-v1', assets, source=source, base_url=assets.as_uri())
    return assets / 'builds.json'


@pytest.mark.parametrize("fault", ["killed", "full disk"])
def test_install_continues_after_a_stopped_extraction(home, projects, tmp_path, monkeypatch, capsys, fault):
    """The same install command works again. Nobody has to delete a partial source tree."""
    from jarvis_forge import downloads
    index = workspace_release(tmp_path, projects)
    build_catalog.update(home, index.as_uri())
    directory = tmp_path / "tiny"
    assert main(["--home", str(home.root), "build", "fetch", "workspace-tiny", str(directory), "--json"]) == 0
    install = ["--home", str(home.root), "build", "install", str(directory), "--json"]

    def full(*_):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(downloads.shutil, "copyfileobj", full if fault == "full disk" else lambda *_: os._exit(9))
        if fault == "full disk":
            assert main(install) == 1
        else:
            child = os.fork()
            if not child:
                try:
                    main(install)
                finally:
                    os._exit(1)
            assert os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 9
    capsys.readouterr()
    assert not (directory / "src/Tiny").exists()
    assert main(install) == 0, capsys.readouterr().out
    assert (directory / "install/include/value.h").is_file()
    assert not list((directory / "src/.unpack").glob("*-extract-*"))


def test_release_workspace_keeps_download_source_build_install_and_activation(home, projects, tmp_path, monkeypatch, capsys):
    index = workspace_release(tmp_path, projects, name="workspace-tiny-build")
    monkeypatch.chdir(tmp_path)
    update = build_catalog.update
    calls = []
    def acquire_release(target):
        calls.append('download')
        return update(target, index.as_uri())
    monkeypatch.setattr(build_catalog, 'update', acquire_release)
    directory = tmp_path / 'workspace-tiny'
    assert main(['--home',str(home.root),'build','fetch','workspace-tiny',str(directory),'--json']) == 0
    fetched = json.loads(capsys.readouterr().out)
    assert fetched['workspace'] == str(directory)
    assert calls == ['download']
    assert (directory / 'scripts/accept.py').is_file()
    assert builds.plan(home, "workspace-tiny-build")["workspace"] == str(directory)
    planned=builds.plan(home,str(directory))
    assert planned['workspace']==str(directory)
    script = directory / "scripts/accept.py"
    script.write_text(script.read_text() + "print('edited workspace script')\n")
    assert main(["--home", str(home.root), "build", "fetch", "workspace-tiny",str(directory), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["workspace"]==str(directory)
    assert "edited workspace script" in script.read_text()
    assert main(['--home',str(home.root),'build','install',str(directory),'--json']) == 0
    result = json.loads(capsys.readouterr().out)
    prefix = Path(result['apps'][0]['prefix'])
    instance=directory
    assert prefix==directory/'install'
    assert not (directory/'instances').exists()
    assert (instance / 'src/Tiny/tiny/CMakeLists.txt').is_file()
    assert (instance / 'build/Tiny.install/CMakeCache.txt').is_file()
    assert (instance / 'install/include/value.h').is_file()
    assert list((home.root/'cache/downloads').glob('*.tar.gz'))
    assert (directory / 'runs' / result['runs'][0]['run_id']).resolve() == home.run_path(result['runs'][0]['run_id']).resolve()
    assert cmake.capture(directory / 'activate.sh')['CMAKE_PREFIX_PATH'].split(':')[0] == str(prefix)
    assert main(["--home", str(home.root), "build", "show", "workspace-tiny", "--path"]) == 0
    assert capsys.readouterr().out.strip()==str(prefix)
    original = (directory / 'activate.sh').read_bytes()
    current = read_json(directory / 'metadata.json')
    identity = builds.artifact(home, current['artifact_id'])['instance']
    assert read_json(instance / 'metadata.json')['instance'] == identity
    from jarvis_forge.build_workspace import create
    other = tmp_path / 'other-workspace'
    create(home, build_catalog.resolve(home, "workspace-tiny", local_workspaces=False), other)
    separate = builds.execute(home, str(other))
    assert separate['status'] == 'passed', separate
    assert separate['outputs']['installation']['prefix'] != str(prefix)
    assert Path(separate['outputs']['installation']['prefix']).is_relative_to(other)
    (directory / 'scripts/accept.py').write_text('raise RuntimeError("acceptance failed")\n')
    failed = builds.execute(home, str(directory))
    assert failed['status'] == 'failed'
    assert not (directory/'instances').exists()
    assert (directory / 'activate.sh').read_bytes() == original
    assert read_json(directory/'metadata.json')['artifact_id']==current['artifact_id']
    builds.artifact(home, current['artifact_id'])
    assert calls == ['download']  # Local workspaces remain usable without the Release service.


def test_workspace_build_activates_in_the_calling_shell(home, projects, tmp_path, capsys):
    build_catalog.update(home, workspace_release(tmp_path, projects).as_uri())
    assert main(["shell-init"]) == 0
    hook = capsys.readouterr().out
    launcher = tmp_path / "jforge"
    source = Path(__file__).resolve().parents[1] / "src"
    launcher.write_text("#!/bin/sh\n"
                        f"export PYTHONPATH={shlex.quote(str(source))}\n"
                        f"exec {shlex.quote(sys.executable)} -m jarvis_forge \"$@\"\n")
    launcher.chmod(0o700)
    workspace = tmp_path / "activated workspace"
    command = r'''
export PATH="$1:$5:$PATH" JFORGE_HOME="$2"
eval "$4"
check='import sys; print(sys.executable, sys.prefix, sys.base_prefix)'
before=$(python3 -c "$check") || exit 11
flags=$-; options=$SHELLOPTS
jforge build fetch workspace-tiny "$3" || exit 12
jforge build install "$3" || exit 12
test "$flags" = "$-" && test "$options" = "$SHELLOPTS" || exit 13
test "$before" = "$(python3 -c "$check")" || exit 14
printf 'AUTO_PREFIX=%s\n' "${CMAKE_PREFIX_PATH%%:*}"
false
echo shell-survived
'''
    process = subprocess.run(["bash", "--noprofile", "--norc", "-ic", command, "test", str(tmp_path),
                              str(home.root), str(workspace), hook, str(Path(sys.executable).parent)],
                             capture_output=True, text=True, check=True)
    current = read_json(workspace / "metadata.json")
    assert f"AUTO_PREFIX={current['prefix']}" in process.stdout
    assert "shell-survived" in process.stdout
    assert "Build environment activated." in process.stderr


def test_workspace_resume_preserves_directory_and_script_snapshot(home, projects, tmp_path, monkeypatch):
    from jarvis_forge.build_workspace import create
    index = workspace_release(tmp_path, projects)
    build_catalog.update(home, index.as_uri())
    directory = tmp_path / 'workspace'
    entry = create(home, build_catalog.resolve(home, 'workspace-tiny'), directory)
    marker = tmp_path / 'allow-success'
    script = directory / 'scripts/accept.py'
    script.write_text('from pathlib import Path\nassert Path(' + repr(str(marker)) + ').exists()\n')
    first = builds.execute(home, str(directory))
    assert first['status'] == 'failed'
    assert not (directory / 'activate.sh').exists()
    instance=directory
    entry.write_text('invalid edited yaml')
    script.unlink()
    marker.touch()
    resumed = builds.execute(home, resume=first['run_id'])
    assert resumed['status'] == 'passed', resumed
    assert Path(resumed['outputs']['installation']['prefix']).is_relative_to(instance)
    assert not (directory/'instances').exists()
    assert (directory / 'activate.sh').is_file()
    assert home.show(first['run_id'])['status'] == 'passed'


def test_install_fetches_internal_workspace_and_reuses_offline(home,projects,tmp_path,monkeypatch,capsys):
    index=workspace_release(tmp_path,projects)
    update=build_catalog.update
    monkeypatch.setattr(build_catalog,'update',lambda target:update(target,index.as_uri()))
    argv=['--home',str(home.root),'build','install','workspace-tiny','--json']
    assert main(argv)==0
    first=json.loads(capsys.readouterr().out)
    monkeypatch.setattr(build_catalog,'update',lambda target:pytest.fail('Offline rerun must not download'))
    assert main(argv)==0
    second=json.loads(capsys.readouterr().out)
    assert second['apps'][0]['artifact_id']==first['apps'][0]['artifact_id'] and not second['runs']
    prefix=Path(first['apps'][0]['prefix']);header=prefix/'include/value.h'
    expected=header.read_bytes();header.unlink()
    assert main(argv)==0
    repaired=json.loads(capsys.readouterr().out)
    assert repaired['runs'] and repaired['runs'][0]['run_id']!=first['runs'][0]['run_id']
    builds.artifact(home,repaired['apps'][0]['artifact_id'])
    assert repaired['apps'][0]['prefix']==str(prefix) and header.read_bytes()==expected


def test_workspace_fetch_rejects_collisions_and_read_only_plan_stays_offline(home, tmp_path, monkeypatch, capsys):
    from jarvis_forge.build_workspace import create
    source = save(tmp_path / 'flow.yaml', id='test', steps=[{'id':'x','uses':'command','with':{'argv':['true']}}])
    destination = tmp_path / 'occupied'; destination.mkdir()
    (destination / 'activate.sh').write_text('user content')
    with pytest.raises(ForgeError, match='already contains'):
        create(home, source, destination)
    assert not (destination / 'build.yaml').exists()
    monkeypatch.setattr(build_catalog, 'update', lambda target: pytest.fail('Read-only plan must stay offline'))
    with pytest.raises(ForgeError, match='not found'):
        builds.plan(home, 'not-cached')
    assert main(["--home", str(home.root), "build", "fetch", "not-cached",
                 str(destination), "--output", str(source), "--json"]) == 2
    assert "--output" in json.loads(capsys.readouterr().out)["error"]["message"]


def test_workspace_publishes_a_safe_entry_for_an_existing_legacy_artifact(tmp_path):
    from jarvis_forge.build_workspace import publish

    legacy = tmp_path / "ROOT.install-activate.sh"
    original = "# Generated by jforge build\nset -e\nset -o pipefail\nexport ROOTSYS=fixture\n"
    legacy.write_text(original)
    write_json(tmp_path/"metadata.json",{"kind":"workspace","home":str(tmp_path)})
    publish(tmp_path, {"run_id": "build-fixture", "outputs": {"installation": {
        "artifact_id": "root-fixture", "prefix": str(tmp_path), "activation": str(legacy),
    }}})
    assert legacy.read_text() == original
    result = subprocess.run(["bash", "--noprofile", "--norc", "-ic",
        'set +e; set +o pipefail; source "$1"; false | true; printf "%s %s\\n" "$ROOTSYS" "$?"; false; echo survived',
        "fixture", str(tmp_path / "activate.sh")], text=True, capture_output=True)
    assert result.returncode == 0 and result.stdout == "fixture 0\nsurvived\n"


def test_cmake_preset_argv_omits_binary_dir_and_install_prefix():
    commands = cmake.commands(
        {"configure_preset": "cbs-gnu", "binary_dir": "preset", "in_place": True, "targets": ["CBS"]},
        Path("/source"), Path("/build"), Path("/prefix"), jobs=2)
    assert "-B" not in commands["configure"]
    assert "--preset" in commands["configure"] and "cbs-gnu" in commands["configure"]
    assert not any(item.startswith("-DCMAKE_INSTALL_PREFIX") for item in commands["configure"])
    assert commands["build"][1:3] == ["--build", "/build"]


def test_preset_binary_dir_follows_hidden_parent(tmp_path):
    source = tmp_path / "checkout"
    source.mkdir()
    (source / "CMakePresets.json").write_text(json.dumps({
        "version": 3,
        "include": ["extra.json"],
        "configurePresets": [
            {"name": "cbs-base", "hidden": True, "binaryDir": "${sourceDir}/build"},
        ],
    }))
    (source / "extra.json").write_text(json.dumps({
        "version": 3,
        "configurePresets": [{"name": "cbs-gnu", "inherits": "cbs-base"}],
    }))
    assert cmake.preset_binary_dir(source, "cbs-gnu") == (source / "build").resolve()
    with pytest.raises(ForgeError, match="not found"):
        cmake.preset_binary_dir(source, "missing")


def _inplace_source(tmp_path):
    source = tmp_path / "tool-src"
    source.mkdir()
    (source / "tool.cpp").write_text("int main(){return 0;}\n")
    (source / "CMakeLists.txt").write_text(
        "cmake_minimum_required(VERSION 3.20)\nproject(Tool LANGUAGES CXX)\nadd_executable(tool tool.cpp)\n")
    (source / "CMakePresets.json").write_text(json.dumps({
        "version": 3,
        "configurePresets": [
            {"name": "base", "hidden": True, "generator": "Unix Makefiles", "binaryDir": "${sourceDir}/build"},
            {"name": "default", "inherits": "base"},
        ],
    }))
    return source


def _inplace_card(directory, source):
    path = directory / "inplace.yaml"
    path.write_text(yaml.safe_dump({
        "name": "inplace-build",
        "build": {
            "name": "Tool", "version": "1.0", "source": str(source), "in_place": True,
            "required_files": ["build/tool"],
            "cmake": {
                "preset": "default", "binary_dir": "preset", "lock": "source",
                "targets": ["tool"], "phases": ["configure", "build"],
                "options": {"CMAKE_CXX_STANDARD": 17},
            },
        },
    }, sort_keys=False))
    return path


def test_in_place_preset_build_is_reused_until_its_program_changes(home, tmp_path):
    if not shutil.which("cmake") or not shutil.which("make"):
        pytest.skip("CMake and make are required")
    source = _inplace_source(tmp_path)
    path = _inplace_card(tmp_path, source)
    loaded = builds.load(path)
    step = next(item for item in loaded["config"]["steps"] if item["uses"] == "cmake.project")
    assert step["with"]["in_place"] is True
    assert step["with"]["binary_dir"] == "preset"
    assert step["with"]["lock"] == "source"
    assert "install" not in step["with"]["phases"]
    planned = builds.plan(home, path)
    configure = planned["cmake_commands"][0]["argv"]["configure"]
    assert "-B" not in configure
    assert planned["cmake_commands"][0]["argv"]["build"][2] == "<preset-binary-dir>"
    first = builds.execute(home, path, jobs=2)
    assert first["status"] == "passed", first
    output = first["outputs"]["installation"]
    assert Path(output["prefix"]) == source.resolve()
    assert (source / "build" / "tool").is_file()
    activation = Path(output["activation"]).read_text()
    assert str(source.resolve()) in activation
    assert "CMAKE_PREFIX_PATH" not in activation
    second = builds.execute(home, path, jobs=2)
    assert second["status"] == "passed", second
    assert all(node["status"] == "reused" for node in second["nodes"].values())
    cache = source / "build" / "CMakeCache.txt"
    cache.write_text(cache.read_text() + "\n# jforge tamper\n")
    builds.artifact(home, output["artifact_id"])
    third = builds.execute(home, path, jobs=2)
    assert third["status"] == "passed", third
    assert all(node["status"] == "reused" for node in third["nodes"].values())
    (source / "build" / "tool").unlink()
    with pytest.raises(ForgeError, match="missing or modified"):
        builds.artifact(home, output["artifact_id"])
    rebuilt = builds.execute(home, path, jobs=2)
    assert rebuilt["status"] == "passed", rebuilt
    assert (source / "build" / "tool").is_file()
    # The edited shared cache is read again only because a build really runs.
    commands = [read_json(item)["requested_argv"] for item in Path(rebuilt["attempt"]).rglob("command-*.json")]
    assert any("--preset" in argv and "--build" not in argv for argv in commands)


def test_in_place_card_rejects_the_install_phase(tmp_path):
    source = _inplace_source(tmp_path)
    path = _inplace_card(tmp_path, source)
    config = yaml.safe_load(path.read_text())
    config["build"]["cmake"]["phases"] = ["configure", "build", "install"]
    path.write_text(yaml.safe_dump(config))
    with pytest.raises(ForgeError, match="in-place"):
        builds.load(path)


def test_git_source_identity_ignores_gitignored_files(tmp_path):
    if not shutil.which("git"):
        pytest.skip("git is required")
    source = tmp_path / "src"
    source.mkdir()
    (source / "tracked.txt").write_text("one\n")
    (source / ".gitignore").write_text("build/\nignored.txt\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "Forge", "GIT_AUTHOR_EMAIL": "forge@example.com",
           "GIT_COMMITTER_NAME": "Forge", "GIT_COMMITTER_EMAIL": "forge@example.com"}
    subprocess.run(["git", "init"], cwd=source, check=True, env=env)
    subprocess.run(["git", "add", "."], cwd=source, check=True, env=env)
    subprocess.run(["git", "commit", "-m", "init"], cwd=source, check=True, env=env)
    spec = {"path": str(source)}
    first = builds.source_identity(spec, tmp_path)
    assert first["git"]["commit"] and first["git"]["dirty"] is False
    (source / "build").mkdir()
    (source / "build" / "generated").write_text("out\n")
    (source / "ignored.txt").write_text("skip\n")
    assert builds.source_identity(spec, tmp_path) == first
    (source / "tracked.txt").write_text("two\n")
    edited = builds.source_identity(spec, tmp_path)
    assert edited["sha256"] != first["sha256"] and edited["git"]["dirty"] is True
    (source / "tracked.txt").write_text("one\n")
    (source / "new.txt").write_text("extra\n")
    added = builds.source_identity(spec, tmp_path)
    assert added["sha256"] != first["sha256"]


def test_source_override_selects_another_checkout(home, projects, tmp_path):
    producer, _ = projects
    config = yaml.safe_load(producer.read_text())
    original = Path(config["sources"]["tiny"]["path"])
    other = tmp_path / "other-src"
    shutil.copytree(original, other)
    (other / "tiny.cpp").write_text("int forge_value(){return 7;}\n")
    overridden = builds.execute(home, producer, source=other)
    assert overridden["status"] == "passed", overridden
    saved = read_json(Path(overridden["path"]) / "graph.json")
    node = saved["nodes"][saved["root"]]
    assert node["config"]["sources"]["tiny"]["path"] == str(other.resolve())
    plain = builds.execute(home, producer)
    assert plain['status']=='failed' and 'Different inputs occupy' in plain['error']
    with pytest.raises(ForgeError, match="saved source"):
        builds.execute(home, resume=overridden["run_id"], source=original)


def test_source_lock_lives_in_the_git_directory(home, tmp_path):
    if not shutil.which("git"):
        pytest.skip("git is required")
    source = tmp_path / "checkout"
    source.mkdir()
    subprocess.run(["git", "init"], cwd=source, check=True)
    lock = builds.source_cmake_lock(home, source)
    assert lock.parent.parent==home.root/"locks/sources"
    assert lock.parent.name=="0001-cmake" and not (source/".git/jforge-cmake.lock").exists()
    with builds.file_lock(lock, blocking=True):
        with pytest.raises(ForgeError, match="busy"):
            with builds.file_lock(lock):
                pass
    loose = tmp_path / "loose"
    loose.mkdir()
    other = builds.source_cmake_lock(home, loose)
    assert other.is_relative_to(home.root / "locks/sources")


def test_build_dependency_plan_uses_its_active_package_console(home,tmp_path,monkeypatch,linux_apt):
    import io
    from profile_fixtures import NativeStore
    from rich.console import Console
    from rich.text import Text
    from jarvis_forge import cli, apt_cli, spack_backend
    from jarvis_forge.apt_progress import current_progress
    monkeypatch.delenv('NO_COLOR',raising=False);monkeypatch.setenv('TERM','xterm-256color')
    console=Console(file=io.StringIO(),force_terminal=True,width=90)
    monkeypatch.setattr(cli,'_console',lambda stderr=False:console)
    context=SimpleNamespace(obj=SimpleNamespace(as_json=False))
    seen=[]
    def install(target,action,specs,**kwargs):
        display=current_progress();seen.append(display)
        assert display is kwargs['progress'].display
        progress=kwargs['progress'];progress('[1/4] Resolve dependencies')
        kwargs['confirm']({'install':[{'name':'gsl','version':'2.8'}]})
        assert display.live.live.is_started and not display.closed
        progress('[3/4] Install packages')
        progress.installation_plan([dict(name='gsl',version='2.8',hash='abcdefg111',external=False,installed=False)])
        progress.output('stdout',b'[ ] abcdefg gsl@2.8 build (0s)\n')
        assert len(display.in_flight)==1
        kwargs['confirm']({'rebuild':[{'name':'gsl','version':'2.8'}]})
        assert display.live.live.is_started and len(display.in_flight)==1
        progress.output('stdout',b'[+] abcdefg gsl@2.8 /prefix (1s)\n')
        return NativeStore({'gsl':('2.8',{})}).transact(target,action,specs,**kwargs)
    monkeypatch.setattr(spack_backend,'transact',install)
    card=tmp_path/'deps.yaml';card.write_text(yaml.safe_dump({'name':'deps','dependencies':['gsl'],'checks':{'after':[['true']]}}))
    result=builds.execute(home,card,confirm=lambda plan:apt_cli._changes_confirmation(context,False,plan))
    assert result['status']=='passed',result
    assert current_progress() is None and len(seen)==1 and seen[0].closed
    assert 'Install: · gsl@2.8' in Text.from_ansi(console.file.getvalue()).plain
