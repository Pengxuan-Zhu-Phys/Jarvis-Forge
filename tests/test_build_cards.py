"""Cards and acceptance helpers added for in-place CBS and MG5+Pythia8."""

import gzip
import importlib.util
from pathlib import Path
import json


import pytest

from jarvis_forge.build_environment import Dependencies
from jarvis_forge import builds, cmake, build_sources
from jarvis_forge.storage import ForgeHome


@pytest.fixture
def home(tmp_path):
    value = ForgeHome(tmp_path / "home")
    value.initialize()
    return value


ROOT = Path(__file__).parents[1]


def _load(name, relative):
    path = ROOT / relative
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cbs_build_card_is_in_place_and_uses_the_preset_directory():
    loaded = builds.load(ROOT / "builds/cbs.yaml")
    step = next(item for item in loaded["config"]["steps"] if item["uses"] == "cmake.project")
    assert step["with"]["in_place"] is True
    assert step["with"]["binary_dir"] == "preset"
    assert step["with"]["lock"] == "source"
    assert step["with"]["configure_preset"] == "cbs-gnu"
    assert step["with"]["phases"] == ["configure", "build"]
    assert step["with"]["required_files"] == ["CBS"]
    assert builds.host_requirements(loaded["config"]) == {
        "platforms": ["linux"], "profiles": ["ubuntu24", "ubuntu26"], "apt_backend": "spack"}
    assert loaded["config"]["requires"]["root"]["build"] == "root"
    assert loaded["config"]["environment"]["outputs_off"] == ["rivet"]


def test_cbs_plan_does_not_pass_a_private_binary_dir(home):
    planned = builds.plan(home, str(ROOT / "builds/cbs.yaml"))
    commands = next(row["argv"] for row in planned["cmake_commands"] if row["build"] == "cbs")
    configure = commands["configure"]
    assert "-B" not in configure
    assert "cbs-gnu" in configure
    assert commands["build"][1:4] == ["--build", "--preset", "cbs-gnu"]


def test_mg5_card_requires_the_pythia8_variant():
    loaded = builds.load(ROOT / "builds/mg5-pythia8.yaml")
    specs = next(item["with"]["specs"] for item in loaded["config"]["steps"] if item["uses"] == "apt.install")
    assert "jforge-mg5amc@3.6.3 +pythia8" in specs
    assert "pythia8@8.316 +hepmc3 +lhapdf +gzip" in specs
    assert any("six" in row["with"]["spec"]["python"]["modules"]
               for row in loaded["config"]["steps"] if row["uses"] == "check")
    assert builds.host_requirements(loaded["config"])["platforms"] == ["linux"]


def test_cbs_build_acceptance_requires_registered_analyses():
    module = _load("cbs_acceptance", "builds/scripts/cbs_acceptance.py")
    assert module.listed_count("CBS analyses: 2 (from /src)\n\nAnalysis ID\n") == 2
    assert not module.listed_count("No ColliderBit analyses pass the validation policy.")
    assert not module.listed_count("CBS analyses: 0 (from /src)\n")


def test_mg5_acceptance_rejects_an_update_enabled_configuration(tmp_path):
    module = _load("mg5_acceptance", "builds/scripts/mg5_pythia8_acceptance.py")
    text = "\n".join([
        "auto_update = 0",
        "automatic_html_opening = False",
        "lhapdf_py3 = /opt/lhapdf-config",
        "pythia8_path = /opt/pythia8",
        "hepmc_path = /opt/hepmc3",
        "mg5amc_py8_interface_path = /opt/interface",
    ])
    assert module.configuration_errors(text) == []
    assert any("auto_update" in item for item in module.configuration_errors(text.replace("auto_update = 0", "auto_update = 7")))
    proc, launch = module.write_smoke(tmp_path)
    assert "p p > t t~" in proc.read_text()
    assert "shower=Pythia8" in launch.read_text()
    assert "set nevents 100" in launch.read_text()
    events = tmp_path / "sample.hepmc"
    events.touch()
    assert module.count_events(events) == 0
    events.write_bytes(b"HepMC::Version 2.06.11\nE 1 ...\nP 1 ...\nE 2 ...\n")
    assert module.count_events(events) == 2
    compressed = events.with_suffix(".hepmc.gz")
    compressed.write_bytes(gzip.compress(events.read_bytes()))
    assert module.count_events(compressed) == 2


@pytest.mark.parametrize("app,program", [("gambit", "gambit"), ("cbs", "CBS")])
def test_gambit_and_cbs_use_versioned_profile_sources(home, tmp_path, app, program):
    scope = ForgeHome(home.root / "profiles/ubuntu24")
    graph = builds.graph(home, ROOT / "builds" / (app + ".yaml"))
    node = graph["nodes"][graph["root"]]
    spec = next(iter(node["config"]["sources"].values()))
    source = build_sources.location(scope, spec)
    version = spec["shared"]["version"]
    assert source == scope.root / f"sources/gambit-{version}"
    assert spec["url"].endswith("/" + spec["subdir"].removeprefix("gambit-"))
    assert not source.exists()
    other = builds.load(ROOT / "builds" / ("cbs.yaml" if app == "gambit" else "gambit.yaml"))
    other_spec = next(iter(other["config"]["sources"].values()))
    # Different snapshots must never collide, identical pins may share a build tree.
    assert (source == build_sources.location(scope, other_spec)) == (spec["sha256"] == other_spec["sha256"])
    assert "source" not in node["parameters"]
    step = next(s for s in node["ordered"] if s["uses"] == "cmake.project")
    options = step["with"]
    assert options["in_place"] and options["lock"] == "source"
    assert options["configure_preset"] == options["build_preset"] == app + "-gnu"
    assert options["required_files"] == [program]
    assert options["native_search_paths"] is True
    argv = cmake.commands(options, source, source / "build", source)
    assert "-B" not in argv["configure"] and "--fresh" not in argv["configure"]
    assert argv["build"][1:4] == ["--build", "--preset", app + "-gnu"]
    assert not any(str(source / "build") == arg for arg in argv["build"])
    assert graph["nodes"][node["requirements"]["root"]]["config"]["id"] == "root"


def test_preset_user_include_and_first_parent_precedence(tmp_path):
    (tmp_path / "CMakePresets.json").write_text(json.dumps({"version": 4, "configurePresets": [
        {"name": "first", "hidden": True, "binaryDir": "${sourceDir}/build"},
        {"name": "second", "hidden": True, "binaryDir": "${sourceDir}/wrong"},
    ]}))
    (tmp_path / "CMakeUserPresets.json").write_text(json.dumps({"version": 4,
        "include": ["CMakePresets.json"], "configurePresets": [
            {"name": "local", "inherits": ["first", "second"]}]}))
    assert cmake.preset_binary_dir(tmp_path, "local") == tmp_path / "build"


def test_shared_preset_cache_reconfigures_after_switch_or_manual_change(home, tmp_path, monkeypatch):
    source = tmp_path / "checkout"
    source.mkdir()
    build = source / "build"
    (source / "CMakePresets.json").write_text(json.dumps({"version": 3, "configurePresets": [
        {"name": name, "binaryDir": "${sourceDir}/build"} for name in ("cbs-gnu", "gambit-gnu")
    ]}))
    calls = []
    def run(argv, cwd, script, logs, number, timeout, **kwargs):
        calls.append(argv)
        if "--build" not in argv:
            (build / "CMakeCache.txt").write_text("PRESET:STRING=" + argv[argv.index("--preset") + 1] + "\n")
    monkeypatch.setattr(builds, "run_command", run)
    monkeypatch.setattr(cmake, "capture", lambda *a, **k: {})
    def execute(preset, index):
        logs = tmp_path / str(index)
        logs.mkdir()
        return builds._step(home, {"id": "project", "uses": "cmake.project"}, {
            "source": str(source), "configure_preset": preset, "build_preset": preset,
            "binary_dir": "preset", "in_place": True, "lock": "source", "phases": ["configure", "build"],
        }, tmp_path / "work", logs, {}, {}, {"cxx_standard": "unspecified"}, {}, {}, 2,
            lambda *a, **k: None, None, scope=home, permitted=Dependencies(home, home, "project", [], [source]))
    for index, preset in enumerate(("cbs-gnu", "gambit-gnu", "cbs-gnu", "cbs-gnu")):
        execute(preset, index)
    configure = [argv for argv in calls if "--build" not in argv]
    assert [argv[argv.index("--preset") + 1] for argv in configure] == ["cbs-gnu", "gambit-gnu", "cbs-gnu"]
    (build / "CMakeCache.txt").write_text("PRESET:STRING=external-change\n")
    execute("cbs-gnu", 4)
    assert len([argv for argv in calls if "--build" not in argv]) == 4
    assert all("--fresh" not in argv and "-B" not in argv for argv in calls)


@pytest.mark.parametrize('mode', ['selected', 'conflicting-request', 'conflicting-result'])
def test_cmake_uses_the_native_config_reported_by_the_selected_python(home, tmp_path, monkeypatch, mode):
    import sys
    from jarvis_forge.storage import ForgeError
    source = tmp_path / 'source'
    source.mkdir()
    (source / 'CMakePresets.json').write_text(json.dumps({'version': 3, 'configurePresets': [
        {'name': 'default', 'binaryDir': '${sourceDir}/build'}]}))
    native = tmp_path / 'native'
    other = tmp_path / 'other'
    logs = tmp_path / 'logs'
    logs.mkdir()
    calls = []
    def run(argv, cwd, script, log, number, timeout, **kwargs):
        calls.append(argv)
        directory = other if mode == 'conflicting-result' else native
        (source / 'build/CMakeCache.txt').write_text('FixtureNative_DIR:PATH=' + str(directory) + '\n')
    monkeypatch.setattr(builds, 'run_command', run)
    monkeypatch.setattr(cmake, 'capture', lambda *a, **k: {})
    cache = {'FixtureNative_DIR': {'type': 'PATH', 'value': str(other)}} if mode == 'conflicting-request' else {}
    options = {'source': str(source), 'configure_preset': 'default', 'binary_dir': 'preset',
               'in_place': True, 'phases': ['configure'], 'dependencies': ['preflight'], 'cache': cache}
    records = {'preflight': {'report': {'python': {'path': sys.executable}, 'modules': {
        'fixture': {'cmake_package': 'FixtureNative', 'cmake_dir': str(native)}}}}}
    def execute():
        return builds._step(home, {'id': 'project', 'uses': 'cmake.project'}, options,
            tmp_path / 'work', logs, {}, {'python': {'path': sys.executable}}, {'cxx_standard': 'unspecified'},
            records, {}, 2, lambda *a, **k: None, None, scope=home,
            permitted=Dependencies(home, home, 'project', [], [source]))
    if mode == 'selected':
        execute()
        assert '-DFixtureNative_DIR:PATH=' + str(native) in calls[0]
    else:
        with pytest.raises(ForgeError, match='FixtureNative_DIR'):
            execute()
        assert bool(calls) is (mode == 'conflicting-result')


def test_cbs_recipe_declares_the_full_preset_prerequisites():
    import yaml
    raw = yaml.safe_load((ROOT / 'builds/cbs.yaml').read_text())
    options = raw['build']['cmake']['options']
    features = {'WITH_ROOT', 'WITH_HDF5', 'WITH_SQLite3', 'WITH_RESTFRAMES',
                'WITH_ONNXRUNTIME', 'CBS_WITH_RIVET_CONTUR', 'CUTFLOW'}
    assert all(options[name] in (True, 'ON') for name in features)
    step = next(s for s in builds.load(ROOT / "builds/cbs.yaml")["config"]["steps"] if s["uses"] == "cmake.project")
    assert step["with"]["export"]["activation"] == "contrib/RestFrames-1.0.2/setup_RestFrames.sh"
    modules = raw['checks']['before']['python']['modules']
    assert set(modules) >= {'yaml', 'pybind11', 'numpy', 'cython', 'configobj', 'pandas', 'matplotlib'}
    assert modules['pybind11']['cmake'] == 'pybind11'
    assert raw['checks']['before']['python']['shared']
    for name in ('cbs', 'gambit'):
        card = yaml.safe_load((ROOT / 'builds' / (name + '.yaml')).read_text())
        assert 'zlib' not in card['dependencies']
        assert {'zlib-ng+compat+shared', 'pkgconf', 'patch', 'libtool', 'curl'} <= set(card['dependencies'])
    preflight = _load('cbs_platform', 'builds/scripts/cbs_preflight.py')
    assert preflight.supported('Linux', 'x86_64')
    assert not preflight.supported('Linux', 'aarch64')


def test_profile_build_caches_stay_under_the_profile_by_default(home, monkeypatch):
    from jarvis_forge import unified_profiles as profiles
    from profile_fixtures import project_profile
    import os
    scope = project_profile(home)
    environment = {key: value for key, value in os.environ.items() if key not in {'MPLCONFIGDIR', 'XDG_CACHE_HOME'}}
    result = profiles.build_environment(scope, profiles.record(scope), environment)
    assert result['XDG_CACHE_HOME'] == str(scope.root / 'cache')
    assert result['MPLCONFIGDIR'] == str(scope.root / 'cache/matplotlib')
    captured = builds.safe_environment(result)
    assert captured['MPLCONFIGDIR'] == result['MPLCONFIGDIR']
    explicit = profiles.build_environment(scope, profiles.record(scope), {**environment, 'MPLCONFIGDIR': '/chosen/mpl'})
    assert explicit['MPLCONFIGDIR'] == '/chosen/mpl'


@pytest.mark.parametrize('mode', ['passed', 'failed', 'empty', 'diagnostic'])
def test_cbs_startup_check_uses_the_binary_without_reinterpreting_cmake(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    module = _load('cbs_startup', 'builds/scripts/cbs_acceptance.py')
    executable = tmp_path / 'CBS'
    executable.write_text('fixture')
    monkeypatch.setattr(module.sys, 'argv', ['cbs_acceptance.py', str(tmp_path)])
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=1 if mode == 'failed' else 0,
            stdout='CBS analyses: 0\n' if mode == 'empty' else 'CBS analyses: 2 (from /src)\n',
            stderr={'failed': 'fixture startup failed', 'diagnostic': 'Error in cling::Loader:\n   Missing FileEntry for example.hh\n',
                    'passed': 'Warning in <Example>: optional data unavailable\n'}.get(mode, ''))
    monkeypatch.setattr(module.subprocess, 'run', run)
    if mode == 'passed':
        module.main()
    else:
        reason = {'failed': 'fixture startup failed', 'empty': 'no analysis entries', 'diagnostic': 'Missing FileEntry'}
        with pytest.raises(SystemExit, match=reason[mode]):
            module.main()
    assert calls == [[str(executable), '--list-analyses']]


@pytest.mark.parametrize('name', ['cbs', 'gambit'])
def test_preset_recipes_require_suite_cmake_only_in_preflight(name):
    import yaml
    raw = yaml.safe_load((ROOT / 'builds' / (name + '.yaml')).read_text())
    assert not any(spec.split('@', 1)[0] == 'cmake' for spec in raw['dependencies'])
    assert raw['checks']['before']['tools']['cmake'] == '>=3.24'
    loaded = builds.load(ROOT / 'builds' / (name + '.yaml'))['config']
    deps = next(step for step in loaded['steps'] if step['uses'] == 'apt.install')
    assert not any(spec.split('@', 1)[0] == 'cmake' for spec in deps['with']['specs'])


@pytest.mark.parametrize('name', ['cbs', 'gambit'])
def test_preset_recipes_support_only_profiles_with_cmake_3_24(name):
    # The ubuntu22 suite pins CMake 3.22, below the presets' minimum.
    from jarvis_forge.unified_profiles import presets
    from packaging.version import Version
    loaded = builds.load(ROOT / 'builds' / (name + '.yaml'))['config']
    assert loaded['profiles'] == ['ubuntu24', 'ubuntu26']
    assert builds.host_requirements(loaded) == {'platforms': ['linux'], 'profiles': ['ubuntu24', 'ubuntu26'],
                                                'apt_backend': 'spack'}
    for preset, value in presets().items():
        if value['backend'] == 'spack':
            assert (Version(value['versions']['cmake']) >= Version('3.24')) == (preset in loaded['profiles'])
