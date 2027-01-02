"""Exercise the Homebrew CLI with a local executable and a disposable Cellar."""

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis_forge import apt_profiles, build_catalog, homebrew_backend as brew, unified_profiles
from jarvis_forge.storage import digest
from jarvis_forge.cli import main
from jarvis_forge.storage import ForgeError, ForgeHome, read_json, write_json


@pytest.fixture
def setup_brew(tmp_path, monkeypatch, capsys):
    prefix = tmp_path / "brew prefix"
    (prefix / "Cellar").mkdir(parents=True)
    (prefix / "opt").mkdir()
    (prefix / "bin").mkdir()
    executable = prefix / "bin/brew"
    script = tmp_path / "brew.py"
    script.write_text("""import json, os, sys
from pathlib import Path

prefix = Path(os.environ["FAKE_BREW_PREFIX"])
installed = prefix / "installed.json"
rows = json.loads(installed.read_text())
args = sys.argv[1:]
with (prefix / "calls.jsonl").open("a") as stream:
    keys = os.environ["FAKE_BREW_CAPTURE"].split()
    print(json.dumps({"args": args, "env": {k: os.environ.get(k) for k in keys}}), file=stream)
verb, *options = args
target = options[-1].removeprefix("homebrew/core/") if options else None
if verb == "--prefix":
    print(prefix)
elif verb == "--cellar":
    print(prefix / "Cellar")
elif verb == "info":
    metadata = prefix / "formula-metadata.json"
    extra = json.loads(metadata.read_text()).get(target,{}) if metadata.exists() else {}
    print(json.dumps({"formulae": list(rows.values()) if options[-1] == "--installed"
                      else [{"name": target, "tap": "homebrew/core", "versions":{"stable":json.loads((prefix/"available.json").read_text()).get(target,"1.0")} if (prefix/"available.json").exists() else {"stable":"1.0"}, "dependencies":[], **extra}]}))
elif verb == "formulae":
    print("eigen\\ngsl\\nneeds-python\\nroot")
elif verb == "deps":
    if target == "node@24":
        print("sqlite")
        if "--include-build" in options:
            print("python-setuptools")
            print("python@3.13")
        if os.environ.get("FAKE_NODE_PYTHON_RUNTIME"):
            print("python@3.13")
    if target == "needs-python":
        print("native-library\\npython@3.14")
elif verb == "linkage":
    failures = prefix / "linkage-fail.json"
    if failures.exists() and target in json.loads(failures.read_text()):
        sys.exit("broken runtime linkage for " + target)
elif verb == "search":
    print("eigen: Linear algebra")
elif verb in {"install","upgrade","reinstall"}:
    if "--dry-run" in options:
        print("Native installation preview")
        sys.exit(0)
    if target == "node@24" and os.environ.get("FAKE_NODE_NO_BOTTLE"):
        assert "--force-bottle" in options
        sys.exit("node@24 has no bottle!")
    for name in (option.removeprefix("homebrew/core/") for option in options if not option.startswith("--")):
        assert verb != "install" or name not in rows, name
        version=json.loads((prefix/"available.json").read_text()).get(name,"1.0") if (prefix/"available.json").exists() else "1.0"
        keg = prefix / "Cellar" / name / version
        if verb=="reinstall" and keg.exists():
            import shutil
            shutil.rmtree(keg)
        (keg / "lib/pkgconfig").mkdir(parents=True)
        (keg / "INSTALL_RECEIPT.json").write_text("{}")
        (prefix / "opt" / name).unlink(missing_ok=True)
        (prefix / "opt" / name).symlink_to(keg)
        rows[name] = {"name": name, "tap": "homebrew/core",
                      "installed": ([item for item in rows.get(name,{}).get("installed",[]) if item["version"]!=version]+[{"version":version,"runtime_dependencies":[],"poured_from_bottle":not bool(os.environ.get("FAKE_NODE_SOURCE"))}])}
        repaired = prefix / "repair-rows.json"
        if repaired.exists() and name in json.loads(repaired.read_text()):
            rows[name]["installed"][-1]["runtime_dependencies"] = json.loads(repaired.read_text())[name]
        if name == "node@24":
            (keg / "bin").mkdir()
            node = keg / "bin/node"
            node.write_text(chr(10).join(["#!/bin/sh", 'if [ -n "$FAKE_NODE_RUNTIME_FAIL" ]; then echo missing-symbol >&2; exit 1; fi', "echo v24.0.0", ""]))
            node.chmod(0o755)
        failures = prefix / "linkage-fail.json"
        if (prefix / "repair-fixes-linkage").is_file() and failures.is_file():
            failures.write_text(json.dumps([item for item in json.loads(failures.read_text()) if item != name]))
        installed.write_text(json.dumps(rows))
        if os.getenv("FAKE_BREW_FAIL"):
            sys.stderr.write("simulated install failure after writing a keg\\n")
            sys.exit(7)
elif verb == "uninstall":
    import shutil
    for name in (option.removeprefix("homebrew/core/") for option in options[1:]):
        rows.pop(name,None)
        shutil.rmtree(prefix/"Cellar"/name)
        (prefix/"opt"/name).unlink(missing_ok=True)
    installed.write_text(json.dumps(rows))
elif verb != "update":
    sys.exit(f"unexpected Homebrew action: {verb}")
""")
    executable.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(script))} \"$@\"\n")
    executable.chmod(0o700)
    monkeypatch.setenv("HOME", str(tmp_path / "login"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("ZDOTDIR", raising=False)
    # Only the simulated Homebrew preset runs on this host. Keep platform
    # detection real so the generated shell checks execute in a new process.
    presets = unified_profiles.presets()
    presets["macos"]["platform"] = sys.platform
    monkeypatch.setattr(unified_profiles, "presets", lambda: presets)
    for command, fallback in (("clang", "cc"), ("clang++", "c++"), ("zsh", "zsh")):
        if not shutil.which(command, path="/usr/bin:/bin"):
            if path := shutil.which(command) or shutil.which(fallback):
                (prefix / "bin" / command).symlink_to(path)
    monkeypatch.setenv("PATH", str(prefix / "bin") + ":" + str(Path(sys.executable).parent) + ":/usr/bin:/bin")
    monkeypatch.setenv("FAKE_BREW_PREFIX", str(prefix))
    monkeypatch.setenv("FAKE_BREW_CAPTURE", " ".join([*brew.BREW_ENV, "HOMEBREW_MAKE_JOBS"]))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(brew, "_darwin", lambda: None)
    if brew.os.geteuid() == 0:
        monkeypatch.setattr(brew.os, "geteuid", lambda: 1000)

    def add(name, dependencies=()):
        keg = prefix / "Cellar" / name / "1.0"
        (keg / "lib/pkgconfig").mkdir(parents=True)
        (keg / "INSTALL_RECEIPT.json").write_text("{}")
        (prefix / "opt" / name).symlink_to(keg)
        return {"name": name, "tap": "homebrew/core", "installed": [{
            "version": "1.0", "runtime_dependencies": [
                {"full_name": dep, "pkg_version": "1.0"} for dep in dependencies
            ],
        }]}

    (prefix / "installed.json").write_text(json.dumps({
        row["name"]: row for row in (add("eigen"), add("root", ["stale", "python@3.14"]))
    }))
    home = tmp_path / "forge"

    def cli(*args, as_json=True, status=0, forge_home=None):
        result = main(["--home", str(forge_home or home), *(["--json"] if as_json else []), *args])
        captured = capsys.readouterr()
        assert result == status, captured
        return json.loads(captured.out) if as_json else captured.out

    def in_home(name):
        def invoke(*args, **kwargs):
            return cli(*args, forge_home=tmp_path/name, **kwargs)
        return invoke
    cli.in_home=in_home

    def writes():
        calls = map(json.loads, (prefix / "calls.jsonl").read_text().splitlines())
        return [call for call in calls if call["args"][0] in {"install", "uninstall", "update", "upgrade","reinstall"} and "--dry-run" not in call["args"]]

    def platform_tools(*args,**kwargs):
        drivers={'CC':shutil.which('cc'),'CXX':shutil.which('c++')}
        return {'external':True,'drivers':drivers,'tools':{}},{path:digest(Path(path)) for path in drivers.values()}
    monkeypatch.setattr(unified_profiles,'_mac_install',platform_tools)
    created = cli("profile", "create", "macos")
    assert created['id']=='macos'
    cli('profile','use','macos')
    return cli, prefix, ForgeHome(home/'profiles/macos'), writes


def test_profile_inventory_selection_and_reversible_shell(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    monkeypatch.delenv("CMAKE_PREFIX_PATH", raising=False)
    monkeypatch.delenv("PKG_CONFIG_PATH", raising=False)
    assert next(row for row in cli("profile","show")["instances"] if row["id"]=="macos")["backend"] == "homebrew"
    assert cli("env", "list")["profiles"][0]["id"] == "macos"
    assert cli("apt", "search", "eigen")["packages"][0]["name"] == "eigen"
    assert cli("apt", "show", "eigen")["installed_instances"] == []
    installed = cli("apt", "install", "eigen")
    assert installed["packages"][0]["name"] == "eigen"
    assert installed["environment_activation"] == str(home.root / "activate.sh")
    assert Path(installed["environment_activation"]).is_file()
    assert "runtime/activate.sh" in Path(installed["environment_activation"]).read_text()
    assert cli("apt", "list", "eigen")["packages"][0]["name"] == "eigen"
    active = cli("profile", "show", "macos", "--path", as_json=False).strip()
    # The alternate profile shares the same physical installation.
    alternate=cli.in_home("another-forge")
    empty = alternate("profile", "create", "macos")["activation"]
    alternate("profile","use","macos")
    assert alternate("apt", "list", "eigen")["packages"] == []
    selected = cli("profile", "use", "macos")
    assert cli("profile", "show", "macos", "--path", as_json=False).strip() == active
    assert selected["activation"]==active
    assert not writes()
    for shell in ("bash", "zsh"):
        executable = shutil.which(shell)
        if not executable:
            continue
        subprocess.run([executable, "-c", """
            set -e
            probe='import sys; print(sys.executable, sys.prefix, sys.base_prefix)'
            before=$(python -c "$probe")
            before_path=$PATH
            before_flags=$-
            source "$1"
            test "$before" = "$(python -c "$probe")"
            test "${PATH#*:}" = "$before_path"
            test "$before_flags" = "$-"
            test "$CMAKE_PREFIX_PATH" = "$3"
            test "$PKG_CONFIG_PATH" = "$3/lib/pkgconfig"
            source "$2"
            test -z "${CMAKE_PREFIX_PATH:-}"
            test -z "${PKG_CONFIG_PATH:-}"
        """, "test", active, empty, str(prefix / "Cellar/eigen/1.0")], check=True)
    cli("apt", "remove", "eigen", "--yes")
    assert cli("apt", "list", "eigen")["packages"] == []
    assert not brew.current(home)["roots"]
    assert not writes()


@pytest.mark.parametrize(("formula", "dependency"), [
    ("python@3.14", "python@3.14"), ("needs-python", "python@3.14"), ("root", "python@3.14"),
])
def test_python_policy_precedes_install(setup_brew, formula, dependency):
    cli, _, home, writes = setup_brew
    before = brew.current(home)
    result = cli("apt", "install", formula, status=2)
    assert dependency in result["error"]["message"]
    assert "Python belongs to pyenv" in result["error"]["message"]
    assert brew.current(home) == before
    assert not writes()


@pytest.mark.parametrize("cpus", [3, 48])
def test_plan_write_failure_retry_and_remove(setup_brew, monkeypatch, cpus):
    cli, prefix, home, writes = setup_brew
    monkeypatch.setattr("jarvis_forge.parallelism.available_cpus", lambda: cpus)
    before = brew.current(home)
    assert cli("apt", "install", "gsl", "--dry-run")["would_install"] == ["gsl"]
    assert cli("apt", "install", "gsl","--dry-run")["audited_dependencies"] == {"gsl": []}
    assert brew.current(home) == before
    assert not writes()
    monkeypatch.setenv("FAKE_BREW_FAIL", "1")
    error = cli("apt", "install", "gsl", "cmake", status=1)["error"]
    assert "simulated install failure" in error["message"]
    assert "Operation logs:" in error["hint"]
    assert brew.current(home) == before
    assert (prefix / "Cellar/gsl/1.0").is_dir()
    assert cli("apt", "list", "gsl")["packages"] == []
    monkeypatch.delenv("FAKE_BREW_FAIL")
    result = cli("apt", "install", "gsl", "cmake")
    assert result["would_install"] == ["cmake"]
    first, retry = writes()
    assert first["args"] == ["install", "--formula", "homebrew/core/gsl", "homebrew/core/cmake"]
    assert first["env"]["HOMEBREW_MAKE_JOBS"] == str(min(cpus, 16))
    assert retry["args"] == ["install", "--formula", "homebrew/core/cmake"]
    assert all(first["env"][k] == v for k, v in brew.BREW_ENV.items())
    assert read_json(Path(result["path"]) / "result.json")["state_committed"] is True
    assert (Path(result["path"]) / "brew.stderr.log").is_file()


def test_repair_lost_dependency_and_activation(setup_brew):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "eigen", "gsl")
    state = brew.current(home)
    adapter = Path(state["activation"]).with_name("homebrew-environment.sh")
    adapter.unlink()
    cli("profile", "show", "macos", "--path", as_json=False, status=2)
    assert cli("env", "repair", "default", "--dry-run")["changed"]
    assert not adapter.exists()
    assert cli("env", "repair", "default")["activation"] == state["activation"]
    inventory = prefix / "installed.json"
    rows = read_json(inventory)
    rows["gsl"]["installed"][0]["runtime_dependencies"] = [{"full_name": "stale", "pkg_version": "1.0"}]
    inventory.write_text(json.dumps(rows))
    repair = cli("env", "repair")
    profile = next(item for item in repair["targets"] if item["name"] == "macos")
    assert "stale" in profile["deferred_roots"]["gsl"]
    assert profile["removed"] == 1
    assert brew.current(home)["roots"] == ["eigen", "gsl"]
    assert [row["name"] for row in brew.current(home)["packages"]] == ["eigen"]
    cli("apt", "remove", "gsl", "--yes")
    assert [call["args"][0] for call in writes()] == ["install","uninstall"]


def test_permission_and_spack_only_options(setup_brew, monkeypatch):
    cli, _, _, writes = setup_brew
    monkeypatch.setattr(brew.os, "geteuid", lambda: 0)
    result = cli("apt", "install", "gsl", status=2)
    assert "ordinary Homebrew owner" in result["error"]["message"]
    assert "profile show" in cli("apt", "compilers", status=2)["error"]["hint"]
    assert "Spack cache" in cli("apt", "install", "gsl", "--cache", "only", status=2)["error"]["message"]
    assert not writes()


def test_explicit_update_and_missing_binding(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    catalog = {"platform": "darwin", "builds": [], "excluded_builds": {"root-build": ["linux"]}}
    monkeypatch.setattr(build_catalog, "update", lambda target: catalog)
    updated = cli("apt", "update")
    assert updated["backend"] == "homebrew"
    assert "build_catalog" not in updated
    assert [call["args"] for call in writes()] == [["update"]]
    (prefix / "bin/brew").unlink()
    # Login can still load the previously generated script from its evidence.
    printed = cli("profile", "show", "macos", "--path", as_json=False).strip()
    assert brew.current(home)["activation"] in Path(printed).read_text()
    listed = cli("apt", "list")
    assert listed["packages"] == []
    assert [call["args"] for call in writes()] == [["update"]]
    result = cli("apt", "install", "eigen", status=1)
    assert "Homebrew launcher" in result["error"]["message"]


def test_init_refuses_legacy_layout_without_migration(setup_brew):
    cli,_,scope,writes=setup_brew
    base=scope.root.parents[1]
    write_json(base/'apt/selection.json',{'schema_version':1,'id':'spack-default'})
    before=(base/'profiles/selection.json').read_bytes()
    assert 'Unsupported profile layout' in cli('init',status=2)['error']['message']
    assert (base/'profiles/selection.json').read_bytes()==before and not writes()


def test_missing_selected_profile_is_not_silently_replaced(setup_brew):
    cli,_,scope,writes=setup_brew
    base=scope.root.parents[1];before=(base/'profiles/selection.json').read_bytes()
    shutil.rmtree(scope.root)
    assert 'missing' in cli('apt','install','eigen',status=2)['error']['message']
    assert (base/'profiles/selection.json').read_bytes()==before and not writes()


def test_macos_first_write_creates_default_but_preview_does_not(setup_brew):
    cli,_,scope,writes=setup_brew
    base=scope.root.parents[1]
    (base/'profiles/selection.json').unlink()
    assert 'Select a profile' in cli('apt','install','eigen','--dry-run',status=2)['error']['message']
    assert not (base/'profiles/default').exists()
    result=cli('apt','install','eigen')
    assert result['backend']=='homebrew' and (base/'profiles/macos/activate.sh').is_file()
    assert apt_profiles.active_home(ForgeHome(base)).root.name=='macos' and not writes()


def test_homebrew_registration_requires_darwin(monkeypatch):
    monkeypatch.setattr(brew.sys, "platform", "linux")
    with pytest.raises(ForgeError, match="require macOS"):
        brew.discover()


def test_spack_build_step_reports_homebrew_boundary(setup_brew, tmp_path):
    from jarvis_forge.build_environment import Dependencies
    from jarvis_forge.builds import _step

    _, _, profile, writes = setup_brew
    home = ForgeHome(profile.root.parents[1])
    with pytest.raises(ForgeError, match="This build requires a Spack apt profile"):
        _step(home, {"id": "packages", "uses": "apt.install"}, {"specs": ["eigen"]}, tmp_path, tmp_path / "logs",
              {}, {}, {}, {}, {}, 1, None, None, scope=profile,
              permitted=Dependencies(home, profile, "app", [], [tmp_path]))
    assert not writes()


def test_reuse_resolves_recorded_dependencies_to_the_active_compatible_keg(setup_brew):
    cli, prefix, _, writes = setup_brew
    cli("apt", "install", "gsl")
    inventory = prefix / "installed.json"
    rows = read_json(inventory)
    rows["eigen"]["installed"][0]["runtime_dependencies"] = [{"full_name": "gsl", "pkg_version": "1.0"}]
    rows["gsl"]["installed"].append({"version": "2.0", "runtime_dependencies": []})
    inventory.write_text(json.dumps(rows))
    upgraded = prefix / "Cellar/gsl/2.0"
    upgraded.mkdir()
    (upgraded / "INSTALL_RECEIPT.json").write_text("{}")
    link = prefix / "opt/gsl"
    link.unlink()
    link.symlink_to(upgraded)
    other=cli.in_home("another-forge")
    other("profile", "create", "macos")
    other("profile","use","macos")
    selected = other("apt", "install", "eigen")["packages"]
    dependency = next(row for row in selected if row["name"] == "gsl")
    assert dependency["version"] == "2.0"
    assert dependency["automatic"]
    assert other("apt", "install", "gsl")["roots"] == ["eigen", "gsl"]
    assert [call["args"][0] for call in writes()] == ["install"]


def test_upgrade_preserves_old_keg_and_rebuild_failure_restores_owned_prefix(setup_brew,monkeypatch):
    cli,prefix,home,writes=setup_brew
    cli('apt','install','gsl')
    (prefix/'available.json').write_text(json.dumps({'gsl':'2.0'}))
    plan=cli('apt','upgrade','gsl','--dry-run')
    assert plan['changes']['upgrade'][0]['version']=='2.0' and not (prefix/'Cellar/gsl/2.0').exists()
    cli('apt','upgrade','gsl','--yes')
    assert (prefix/'Cellar/gsl/1.0').is_dir() and (prefix/'Cellar/gsl/2.0').is_dir()
    assert brew.current(home)['packages'][0]['version']=='2.0'
    sentinel=prefix/'Cellar/gsl/2.0/original';sentinel.write_text('keep')
    original=(home.root/'packages.json').read_bytes();activation=(home.root/'activate.sh').read_bytes()
    monkeypatch.setenv('FAKE_BREW_FAIL','1')
    cli('apt','install','--rebuild','gsl','--yes',status=1)
    assert sentinel.read_text()=='keep'
    assert (home.root/'packages.json').read_bytes()==original and (home.root/'activate.sh').read_bytes()==activation


def test_shared_keg_cannot_be_rebuilt_or_deleted_by_another_profile(setup_brew):
    cli,prefix,home,writes=setup_brew
    cli('apt','install','gsl')
    other=cli.in_home('another-forge')
    other('profile','create','macos');other('profile','use','macos')
    other('apt','install','gsl')
    error=other('apt','install','--rebuild','gsl','--yes',status=2)
    assert 'other profile references' in error['error']['message']
    other('apt','remove','gsl','--yes')
    assert (prefix/'Cellar/gsl/1.0').is_dir()


def test_autoremove_collects_only_owned_unreferenced_older_keg(setup_brew):
    cli,prefix,home,writes=setup_brew
    cli('apt','install','gsl')
    (prefix/'available.json').write_text(json.dumps({'gsl':'2.0'}));cli('apt','upgrade','gsl','--yes')
    preview=cli('apt','autoremove','--dry-run')
    assert [row['version'] for row in preview['changes']['remove']]==['1.0']
    cli('apt','autoremove','--yes')
    assert not (prefix/'Cellar/gsl/1.0').exists() and (prefix/'Cellar/gsl/2.0').is_dir()
    assert (prefix/'opt/gsl').resolve()==prefix/'Cellar/gsl/2.0'


def test_profile_inventory_merges_shared_tool_keg_references(setup_brew):
    cli, prefix, home, writes = setup_brew
    cli('apt', 'install', 'eigen')
    tools = home.root / 'tools'
    # Simulate a base formula referenced by both stores without installing a keg.
    write_json(tools / 'homebrew.json', read_json(home.root / 'homebrew.json'))
    write_json(tools / 'packages.json', read_json(home.root / 'packages.json'))
    before = writes()
    result = cli('apt', 'list', 'eigen')
    row, = result['packages']
    assert result['backend'] == 'homebrew'
    assert row['category'] == 'base-tool' and row['sources'] == ['tools', 'apt']
    assert row['prefix'] == str(prefix / 'Cellar/eigen/1.0')
    assert len(row['references']) == 2
    assert writes() == before


def test_node_bottle_keeps_build_python_out_of_profile(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    monkeypatch.setenv("FAKE_BREW_CAPTURE", "HOMEBREW_FORBIDDEN_FORMULAE")
    monkeypatch.setenv("HOMEBREW_FORBIDDEN_FORMULAE", "site-policy")
    result = cli("apt", "install", "node@24")
    assert [pkg["name"] for pkg in result["packages"]] == ["node@24"]
    call = writes()[-1]
    assert "--force-bottle" in call["args"]
    assert {"site-policy", "python@3.13", "python-setuptools"} <= set(
        call["env"]["HOMEBREW_FORBIDDEN_FORMULAE"].split()
    )
    monkeypatch.setenv("FAKE_NODE_PYTHON_RUNTIME", "1")
    with pytest.raises(brew.ForgeError, match="python@3.13"):
        brew._audit_install(brew.settings(home), ["node@24"])


@pytest.mark.parametrize("action", ["install", "upgrade", "reinstall"])
def test_node_bottle_policy_applies_to_preview_and_every_write(setup_brew, monkeypatch, action):
    _, prefix, home, _ = setup_brew
    monkeypatch.setenv("FAKE_BREW_CAPTURE", "HOMEBREW_FORBIDDEN_FORMULAE")
    config = brew.settings(home)
    audited = brew._audit_install(config, ["node@24"])
    for preview in (True, False):
        brew._brew_transaction(config, action, ["node@24"], audited, preview=preview)
        call = json.loads((prefix / "calls.jsonl").read_text().splitlines()[-1])
        assert "--force-bottle" in call["args"]
        assert ("--dry-run" in call["args"]) == preview
        assert {"python@3.13", "python-setuptools", "pyenv", "pip"} <= set(
            call["env"]["HOMEBREW_FORBIDDEN_FORMULAE"].split()
        )


def test_node_missing_bottle_does_not_publish_or_retry_from_source(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    monkeypatch.setenv("FAKE_NODE_NO_BOTTLE", "1")
    result = cli("apt", "install", "node@24", status=1)
    assert "no bottle" in result["error"]["message"]
    assert len(writes()) == 1 and "--force-bottle" in writes()[0]["args"]
    assert "node@24" not in json.loads((prefix / "installed.json").read_text())
    assert not brew.current(home)["packages"]


def test_node_source_installation_cannot_be_activated(setup_brew, monkeypatch):
    cli, _, home, _ = setup_brew
    monkeypatch.setenv("FAKE_NODE_SOURCE", "1")
    result = cli("apt", "install", "node@24", status=2)
    assert "official Homebrew bottle" in result["error"]["message"]
    assert not brew.current(home)["packages"]


@pytest.mark.parametrize("dependency", ["python@3.13", "python-setuptools", "pyenv"])
def test_node_reuse_audits_actual_transitive_runtime_dependencies(setup_brew, dependency):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "node@24")
    before = writes()
    path = prefix / "installed.json"
    rows = json.loads(path.read_text())
    # The formula's source metadata is safe; an installed transitive receipt is not.
    rows["node@24"]["installed"][0]["runtime_dependencies"] = [
        {"full_name": "eigen", "pkg_version": "1.0"}
    ]
    rows["eigen"]["installed"][0]["runtime_dependencies"] = [
        {"full_name": dependency, "pkg_version": "1.0"}
    ]
    path.write_text(json.dumps(rows))
    with pytest.raises(brew.UnusableKeg, match=dependency):
        brew._selected_kegs(brew.settings(home), rows, ["node@24"], roots=["node@24"])
    assert writes() == before


def native_keg(prefix, rows, name, version, dependencies=(), *, active=False, abi=None):
    keg = prefix / "Cellar" / name / version
    (keg / "lib/pkgconfig").mkdir(parents=True)
    receipt = {"source": {"versions": {"compatibility_version": abi}}}
    (keg / "INSTALL_RECEIPT.json").write_text(json.dumps(receipt))
    rows.setdefault(name, {"name": name, "tap": "homebrew/core", "installed": []})["installed"].append({
        "version": version, "poured_from_bottle": True,
        "runtime_dependencies": [{"full_name": n, "pkg_version": v} for n, v in dependencies],
    })
    if active:
        link = prefix / "opt" / name
        link.unlink(missing_ok=True)
        link.symlink_to(keg)
    if name == "node@24":
        (keg / "bin").mkdir()
        node = keg / "bin/node"
        node.write_text("#!/bin/sh\necho v24.23.0\n")
        node.chmod(0o755)
    return keg


def test_historical_certificate_receipt_reuses_updated_installed_data(setup_brew):
    cli, prefix, home, writes = setup_brew
    rows = read_json(prefix / "installed.json")
    native_keg(prefix, rows, "ca-certificates", "2026-12-03", active=True)
    native_keg(prefix, rows, "openssl@4", "4.1.1", [("ca-certificates", "2026-11-05")], active=True)
    native_keg(prefix, rows, "node@24", "24.23.0", [("openssl@4", "4.1.1")], active=True)
    write_json(prefix / "installed.json", rows)
    result = cli("apt", "install", "node@24")
    assert next(p for p in result["packages"] if p["name"] == "ca-certificates")["version"] == "2026-12-03"
    assert result["native_repairs"] == []
    assert not writes()
    assert len(brew.current(home)["runtime_checks"]) == 3


def test_stale_opt_link_is_repaired_before_node_is_published(setup_brew):
    cli, prefix, home, writes = setup_brew
    rows = read_json(prefix / "installed.json")
    old = native_keg(prefix, rows, "openssl@4", "4.0.1", active=True)
    native_keg(prefix, rows, "openssl@4", "4.1.1")
    native_keg(prefix, rows, "node@24", "24.23.0", [("openssl@4", "4.1.1")], active=True)
    write_json(prefix / "installed.json", rows)
    write_json(prefix / "available.json", {"openssl@4": "4.1.1"})
    preview = cli("apt", "install", "node@24", "--dry-run")
    assert list(preview["would_repair"]) == ["openssl@4"]
    assert (prefix / "opt/openssl@4").resolve() == old and not writes()
    result = cli("apt", "install", "node@24")
    assert (prefix / "opt/openssl@4").resolve().name == "4.1.1"
    assert [call["args"] for call in writes()] == [["reinstall", "--formula", "--force-bottle", "homebrew/core/openssl@4"]]
    assert result["native_repairs"][0]["formulae"] == ["openssl@4"]
    assert (Path(result["path"]) / "native-repairs.json").is_file()
    assert brew.environment_path(home)
    assert cli("apt", "install", "node@24")["native_repairs"] == []
    assert len(writes()) == 1


def test_failed_native_repair_preserves_profile_and_existing_keg_and_link(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "eigen")
    previous = (home.root / "packages.json").read_bytes()
    rows = read_json(prefix / "installed.json")
    old = native_keg(prefix, rows, "gsl", "1.0", active=True)
    target = native_keg(prefix, rows, "gsl", "2.0")
    (target / "original").write_text("keep")
    native_keg(prefix, rows, "app", "1.0", [("gsl", "2.0")], active=True)
    write_json(prefix / "installed.json", rows)
    write_json(prefix / "available.json", {"gsl": "2.0"})
    monkeypatch.setenv("FAKE_BREW_FAIL", "1")
    result = cli("apt", "install", "app", status=1)
    assert "simulated install failure" in result["error"]["message"]
    assert (target / "original").read_text() == "keep"
    assert (prefix / "opt/gsl").resolve() == old
    assert (home.root / "packages.json").read_bytes() == previous
    assert len(writes()) == 1


def test_startup_failure_has_one_repair_attempt_and_never_publishes(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    before = (home.root / "packages.json").read_bytes()
    monkeypatch.setenv("FAKE_NODE_RUNTIME_FAIL", "1")
    result = cli("apt", "install", "node@24", status=1)
    assert "did not restore" in result["error"]["message"]
    assert "missing-symbol" in result["error"]["message"]
    assert [call["args"][0] for call in writes()] == ["install", "reinstall"]
    assert (home.root / "packages.json").read_bytes() == before


def test_runtime_repair_refuses_kegs_referenced_by_another_profile(setup_brew):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "eigen")
    other = cli.in_home("other-forge")
    other("profile", "create", "macos")
    other("profile", "use", "macos")
    other("apt", "install", "eigen")
    write_json(prefix / "linkage-fail.json", ["eigen"])
    before = (home.root / "packages.json").read_bytes()
    result = cli("apt", "install", "eigen", status=2)
    assert "another profile references" in result["error"]["message"]
    assert (home.root / "packages.json").read_bytes() == before and not writes()


def test_runtime_repair_does_not_downgrade_a_newer_installed_keg(setup_brew):
    cli, prefix, _, writes = setup_brew
    rows = read_json(prefix / "installed.json")
    native_keg(prefix, rows, "gsl", "3.0", active=True)
    write_json(prefix / "installed.json", rows)
    write_json(prefix / "available.json", {"gsl": "2.0"})
    write_json(prefix / "linkage-fail.json", ["gsl"])
    result = cli("apt", "install", "gsl", status=2)
    assert "will not downgrade" in result["error"]["message"]
    assert not writes()


def test_incompatible_dependency_repairs_consumer_instead_of_accepting_newer_abi(setup_brew):
    cli, prefix, _, writes = setup_brew
    rows = read_json(prefix / "installed.json")
    native_keg(prefix, rows, "gsl", "2.0", active=True, abi=2)
    native_keg(prefix, rows, "app", "1.0", [("gsl", "1.0")], active=True)
    rows["app"]["installed"][0]["runtime_dependencies"][0]["compatibility_version"] = 1
    write_json(prefix / "installed.json", rows)
    result = cli("apt", "install", "app")
    assert result["native_repairs"][0]["formulae"] == ["app"]
    assert writes()[0]["args"][-1] == "homebrew/core/app"


@pytest.mark.parametrize("actual,required,expected", [
    ("2026-12-03", "2026-11-05", True), ("4.0.1", "4.1.1", False),
    ("4.1.1_1", "4.1.1", True), ("4.1.1", "4.1.1_1", False),
    ("4.1", "4.1.0", True), ("unknown-new", "unknown-old", False),
])
def test_homebrew_dependency_minimum_version_is_conservative(actual, required, expected):
    assert brew._version_at_least(actual, required) is expected


def test_missing_transitive_formula_is_installed_without_rebuilding_consumer(setup_brew):
    cli, prefix, _, writes = setup_brew
    rows = read_json(prefix / "installed.json")
    native_keg(prefix, rows, "app", "1.0", [("gsl", "2.0")], active=True)
    write_json(prefix / "installed.json", rows)
    write_json(prefix / "available.json", {"gsl": "2.0"})
    result = cli("apt", "install", "app")
    assert next(row for row in result["packages"] if row["name"] == "gsl")["version"] == "2.0"
    assert [call["args"] for call in writes()] == [["install", "--formula", "--force-bottle", "homebrew/core/gsl"]]
    assert result["native_repairs"][0]["install"] == ["gsl"]


def test_login_activation_does_not_require_a_working_brew_launcher(setup_brew):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "eigen")
    (prefix / "bin/brew").unlink()
    assert Path(brew.environment_path(home)).is_file()


def test_broken_opt_link_stops_every_handoff(setup_brew):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "eigen")
    selection = home.root.parent / "selection.json"
    before = selection.read_bytes()
    (prefix / "opt/eigen").unlink()
    row = next(row for row in cli("profile", "check", "macos", status=2)["profiles"] if row["name"] == "macos")
    assert row["status"] == "blocked" and [item["part"] for item in row["problems"]] == ["packages"]
    assert "jforge apt install eigen" in row["problems"][0]["hint"]
    assert cli("profile", "use", "macos", status=2)["error"]["problems"][0]["part"] == "packages"
    cli("profile", "show", "macos", "--path", as_json=False, status=2)
    assert cli("env", "current", "--path", as_json=False, status=2) == ""
    assert selection.read_bytes() == before


def test_activation_detects_link_changes_without_receipt_changes(setup_brew):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "eigen")
    rows = read_json(prefix / "installed.json")
    replacement = native_keg(prefix, rows, "eigen", "2.0")
    link = prefix / "opt/eigen"
    link.unlink()
    link.symlink_to(replacement)
    with pytest.raises(brew.RepairableKeg, match="no longer selects"):
        brew.environment_path(home)


def test_declared_runtime_probe_detects_real_missing_symbol_with_loader_overrides_removed(setup_brew, tmp_path, monkeypatch):
    import os

    _, prefix, _, writes = setup_brew
    rows = read_json(prefix / "installed.json")
    provider = native_keg(prefix, rows, "fixture-lib", "1.0", active=True)
    app = native_keg(prefix, rows, "fixture-app", "1.0", [("fixture-lib", "1.0")], active=True)
    native = tmp_path / "native"
    native.mkdir()
    darwin = sys.platform == "darwin"
    suffix = ".dylib" if darwin else ".so"
    newest = native / ("libfixture" + suffix)
    opt_lib = prefix / "opt/fixture-lib/lib"
    compiler = [shutil.which("cc"), *(["-dynamiclib"] if darwin else ["-shared", "-fPIC"])]
    identity = "-Wl,-install_name," + str(opt_lib / newest.name) if darwin else "-Wl,-soname," + newest.name
    source = native / "provider.c"
    source.write_text("int added_fixture_symbol(void) { return 42; }\n")
    subprocess.run([*compiler, str(source), identity,
                    "-o", str(newest)], check=True, capture_output=True)
    consumer = native / "consumer.c"
    consumer.write_text("extern int added_fixture_symbol(void); int check(void) { return added_fixture_symbol(); }\n")
    consumer_lib = app / "lib" / ("consumer" + suffix)
    runpath = [] if darwin else ["-Wl,--enable-new-dtags,-rpath," + str(opt_lib)]
    subprocess.run([*compiler, str(consumer), str(newest), *runpath, "-o", str(consumer_lib)],
                   check=True, capture_output=True)
    source.write_text("int old_fixture_symbol(void) { return 1; }\n")
    subprocess.run([*compiler, str(source), identity, "-o", str(provider / "lib" / newest.name)],
                   check=True, capture_output=True)
    (app / "bin").mkdir()
    probe = app / "bin/check-runtime"
    probe.write_text(f"#!{sys.executable}\nimport ctypes, os\nctypes.CDLL({str(consumer_lib)!r}, mode=os.RTLD_NOW)\n")
    probe.chmod(0o755)
    original = brew.read_json
    monkeypatch.setattr(brew, "read_json", lambda path: {
        "formulae": {"fixture-app": {"checks": [{"argv": ["bin/check-runtime"]}]}}
    } if Path(path).name == "homebrew_checks.json" else original(path))
    # This override could conceal the bad provider if a probe inherited it.
    monkeypatch.setenv("DYLD_LIBRARY_PATH" if darwin else "LD_LIBRARY_PATH", str(native))
    subprocess.run([sys.executable, str(probe)], check=True, capture_output=True)
    packages = brew._selected_kegs({"prefix": str(prefix), "cellar": str(prefix / "Cellar")},
                                   rows, ["fixture-app"], roots=["fixture-app"])
    with pytest.raises(brew.RepairableKeg, match="added_fixture_symbol"):
        brew._runtime_checks({"prefix": str(prefix), "cellar": str(prefix / "Cellar"),
                              "brew": str(prefix / "bin/brew")}, packages)
    assert not writes()


def test_automatic_repair_protects_shared_dependencies_that_native_reinstall_would_upgrade(setup_brew):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "gsl")
    other = cli.in_home("shared-dependency")
    other("profile", "create", "macos")
    other("profile", "use", "macos")
    other("apt", "install", "gsl")
    rows = read_json(prefix / "installed.json")
    native_keg(prefix, rows, "app", "1.0", active=True)
    write_json(prefix / "installed.json", rows)
    write_json(prefix / "linkage-fail.json", ["app"])
    write_json(prefix / "formula-metadata.json", {"app": {"dependencies": ["gsl"]}})
    write_json(prefix / "available.json", {"gsl": "2.0"})
    before = len(writes())
    result = cli("apt", "install", "app", status=2)
    assert "another profile references" in result["error"]["message"]
    assert len(writes()) == before


def test_automatic_repair_reuses_a_newer_dependency_than_cached_formula_metadata(setup_brew):
    cli, prefix, _, writes = setup_brew
    rows = read_json(prefix / "installed.json")
    native_keg(prefix, rows, "gsl", "3.0", active=True)
    native_keg(prefix, rows, "app", "1.0", [("gsl", "2.0")], active=True)
    write_json(prefix / "installed.json", rows)
    write_json(prefix / "formula-metadata.json", {"app": {"dependencies": ["gsl"]}})
    write_json(prefix / "available.json", {"gsl": "2.0"})
    write_json(prefix / "linkage-fail.json", ["app"])
    (prefix / "repair-fixes-linkage").touch()
    write_json(prefix / "repair-rows.json", {"app": [{"full_name": "gsl", "pkg_version": "2.0"}]})
    result = cli("apt", "install", "app")
    assert result["native_repairs"][0]["formulae"] == ["app"]
    assert [call["args"][-1] for call in writes()] == ["homebrew/core/app"]
    assert (prefix / "opt/gsl").resolve().name == "3.0"


def references(prefix):
    return read_json(prefix / "var/jarvis-forge/metadata.json")["references"]


def test_repair_registers_the_selection_that_another_home_must_respect(setup_brew):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "gsl")
    other = cli.in_home("other-forge")
    other("profile", "create", "macos")
    other("profile", "use", "macos")
    other("apt", "install", "gsl")
    (prefix / "available.json").write_text(json.dumps({"gsl": "2.0"}))
    other("apt", "upgrade", "gsl", "--yes")
    assert cli("env", "repair", "default")["changed"]
    newer = str(prefix / "Cellar/gsl/2.0")
    assert [row["prefix"] for row in brew.current(home)["packages"]] == [newer]
    assert references(prefix)[str(home.root)] == [newer]
    error = other("apt", "install", "--rebuild", "gsl", "--yes", status=2)
    assert "other profile references" in error["error"]["message"]
    assert not cli("env", "repair", "default")["changed"]
    other("apt", "remove", "gsl", "--yes")
    other("apt", "autoremove", "--yes")
    assert (prefix / "Cellar/gsl/2.0").is_dir() and not (prefix / "Cellar/gsl/1.0").exists()
    assert Path(brew.environment_path(home)).is_file()


def test_stale_shared_reference_alone_is_repaired(setup_brew):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    table = prefix / "var/jarvis-forge/metadata.json"
    data = read_json(table)
    data["references"][str(home.root)] = []
    write_json(table, data)
    assert cli("env", "repair", "default", "--dry-run")["changed"] and references(prefix)[str(home.root)] == []
    assert cli("env", "repair", "default")["changed"]
    assert references(prefix)[str(home.root)] == [str(prefix / "Cellar/gsl/1.0")]
    assert not cli("env", "repair", "default")["changed"]


def failing_definition(monkeypatch, step="sync_definition"):
    from jarvis_forge import unified_profiles
    def fail(*args):
        raise OSError("No space left on device")
    monkeypatch.setattr(brew if step == "_remember_reference" else unified_profiles, step, fail)


@pytest.mark.parametrize("step", ["_remember_reference", "refresh_activation", "sync_definition"])
def test_native_repair_is_undone_when_the_profile_commit_fails(setup_brew, monkeypatch, step):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "eigen")
    rows = read_json(prefix / "installed.json")
    old = native_keg(prefix, rows, "gsl", "1.0", active=True)
    target = native_keg(prefix, rows, "gsl", "2.0")
    (target / "original").write_text("keep")
    native_keg(prefix, rows, "app", "1.0", [("gsl", "2.0")], active=True)
    write_json(prefix / "installed.json", rows)
    write_json(prefix / "available.json", {"gsl": "2.0"})
    state, shared = (home.root / "packages.json").read_bytes(), references(prefix)
    entry = (home.root / "activate.sh").read_bytes()
    failing_definition(monkeypatch, step)
    cli("apt", "install", "app", status=1)
    assert [call["args"][0] for call in writes()] == ["reinstall"]
    assert (target / "original").read_text() == "keep" and (prefix / "opt/gsl").resolve() == old
    assert (home.root / "packages.json").read_bytes() == state and references(prefix) == shared
    assert (home.root / "activate.sh").read_bytes() == entry
    assert not list((prefix / "var/jarvis-forge/rollback").glob("*"))
    owned = read_json(prefix / "var/jarvis-forge/metadata.json")["owned"]
    assert str(old) not in owned and str(prefix / "Cellar/app/1.0") not in owned


def test_failed_upgrade_commit_restores_links_and_keeps_the_new_keg(setup_brew, monkeypatch):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    state, shared = (home.root / "packages.json").read_bytes(), references(prefix)
    (prefix / "available.json").write_text(json.dumps({"gsl": "2.0"}))
    failing_definition(monkeypatch)
    cli("apt", "upgrade", "gsl", "--yes", status=1)
    assert (prefix / "opt/gsl").resolve() == prefix / "Cellar/gsl/1.0"
    assert (home.root / "packages.json").read_bytes() == state and references(prefix) == shared
    assert Path(brew.environment_path(home)).is_file()
    owned = read_json(prefix / "var/jarvis-forge/metadata.json")["owned"]
    assert str(prefix / "Cellar/gsl/2.0") in owned  # The new keg stays known for retry or cleanup.


def test_restore_keeps_a_copy_when_the_backup_is_on_another_volume(setup_brew, monkeypatch):
    import errno, os
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    sentinel = prefix / "Cellar/gsl/1.0/original"
    sentinel.write_text("keep")
    rename = os.rename
    def across(source, target, *args, **kwargs):
        if "rollback" in str(source) or "rollback" in str(target):
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return rename(source, target, *args, **kwargs)
    monkeypatch.setattr(os, "rename", across)
    monkeypatch.setenv("FAKE_BREW_FAIL", "1")
    cli("apt", "install", "--rebuild", "gsl", "--yes", status=1)
    assert sentinel.read_text() == "keep"


def test_backup_failure_stops_before_native_changes(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "gsl")
    sentinel = prefix / "Cellar/gsl/1.0/original"
    sentinel.write_text("keep")
    def full(*args, **kwargs):
        raise OSError("No space left on device")
    monkeypatch.setattr(brew.shutil, "copytree", full)
    result = cli("apt", "install", "--rebuild", "gsl", "--yes", status=1)
    assert "back up" in result["error"]["message"]
    assert [call["args"][0] for call in writes()] == ["install"] and sentinel.read_text() == "keep"


def test_cleanup_failure_after_commit_keeps_the_new_state(setup_brew, monkeypatch):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    remove = brew.shutil.rmtree
    def stuck(path, *args, **kwargs):
        if "rollback" in str(path):
            raise OSError("Device or resource busy")
        return remove(path, *args, **kwargs)
    monkeypatch.setattr(brew.shutil, "rmtree", stuck)
    result = cli("apt", "install", "--rebuild", "gsl", "--yes")
    assert result["state_committed"] and "rollback" in result["cleanup_error"]


def test_profile_removal_releases_only_its_own_references(setup_brew):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    other = cli.in_home("other-forge")
    other("profile", "create", "macos")
    other("profile", "use", "macos")
    other("apt", "install", "gsl")
    assert len(references(prefix)) == 2
    other("profile", "remove", "macos", "--yes")
    assert set(references(prefix)) == {str(home.root)} and (prefix / "Cellar/gsl/1.0").is_dir()


def test_failed_repair_restores_the_shared_references(setup_brew, monkeypatch):
    from jarvis_forge import profile_entry
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    table = prefix / "var/jarvis-forge/metadata.json"
    data = read_json(table)
    data["references"][str(home.root)] = []
    write_json(table, data)
    (home.root / "activate.sh").unlink()
    state = (home.root / "packages.json").read_bytes()
    def full(*args, **kwargs):
        raise OSError("No space left on device")
    monkeypatch.setattr(profile_entry, "write_text", full)
    cli("env", "repair", "default", status=1)
    assert references(prefix)[str(home.root)] == [] and (home.root / "packages.json").read_bytes() == state
    assert not (home.root / "activate.sh").exists()


def last_operation(home):
    return read_json(sorted((home.root / "operations").glob("*/result.json"))[-1])


def owned(prefix):
    return set(read_json(prefix / "var/jarvis-forge/metadata.json")["owned"])


def test_registry_failure_after_the_native_uninstall_is_reported_as_committed(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "gsl")
    keg = prefix / "Cellar/gsl/1.0"
    assert str(keg) in owned(prefix)
    registry, write, failed = prefix / "var/jarvis-forge/metadata.json", brew.write_json, []

    def once(path, value):
        if Path(path) == registry and not keg.exists() and not failed:
            failed.append(path)
            raise OSError(13, "Permission denied")
        return write(path, value)
    monkeypatch.setattr(brew, "write_json", once)
    result = cli("apt", "remove", "gsl", "--yes")
    assert failed and result["state_committed"] and "Permission denied" in result["cleanup_error"]
    assert result["cleanup_pending"] == {"kegs": [], "records": [str(keg)]}
    assert [row["prefix"] for row in result["physically_removed"]] == [str(keg)]
    assert "jforge apt autoremove" in result["note"]
    assert not keg.exists() and brew.current(home)["roots"] == []
    logged = last_operation(home)
    assert logged["status"] == "passed" and logged["state_committed"] and logged["cleanup_pending"] == result["cleanup_pending"]
    assert "gsl" not in (home.root / "profile.yaml").read_text().split("apps:")[0]
    cli("profile", "show", "macos", "--path", as_json=False)
    # The user installs the same keg natively; the stale record never claims it.
    (keg / "lib").mkdir(parents=True)
    (keg / "INSTALL_RECEIPT.json").write_text("{}")
    rows = read_json(prefix / "installed.json")
    rows["gsl"] = {"name": "gsl", "tap": "homebrew/core", "installed": [{"version": "1.0", "runtime_dependencies": []}]}
    (prefix / "installed.json").write_text(json.dumps(rows))
    calls = len(writes())
    retry = cli("apt", "autoremove", "--yes")
    assert retry["removed"] == [] and len(writes()) == calls
    assert keg.is_dir() and str(keg) not in owned(prefix)


def test_permission_error_before_the_native_uninstall_leaves_a_reclaimable_keg(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "gsl")
    keg = prefix / "Cellar/gsl/1.0"
    invoke, failed = brew._invoke, []

    def refuse(executable, args, **options):
        if args[0] == "uninstall" and not failed:
            failed.append(args)
            raise PermissionError(13, "Permission denied", str(keg))
        return invoke(executable, args, **options)
    monkeypatch.setattr(brew, "_invoke", refuse)
    result = cli("apt", "remove", "gsl", "--yes")
    assert result["state_committed"] and result["cleanup_pending"] == {"kegs": [str(keg)], "records": []}
    assert result["physically_removed"] == []
    assert keg.is_dir() and str(keg) in owned(prefix) and brew.current(home)["roots"] == []
    assert last_operation(home)["status"] == "passed"
    calls = len(writes())
    retry = cli("apt", "autoremove", "--yes")
    assert [row["prefix"] for row in retry["removed"]] == [str(keg)] and len(writes()) == calls + 1
    assert not keg.exists() and str(keg) not in owned(prefix)
    assert cli("apt", "autoremove", "--yes")["removed"] == [] and len(writes()) == calls + 1


def test_a_removal_that_fails_before_its_commit_changes_nothing(setup_brew, monkeypatch):
    cli, prefix, home, writes = setup_brew
    cli("apt", "install", "gsl")
    keg = prefix / "Cellar/gsl/1.0"
    before = (home.root / "packages.json").read_bytes(), references(prefix), owned(prefix)
    failing_definition(monkeypatch, "sync_definition")
    error = cli("apt", "remove", "gsl", "--yes", status=1)["error"]
    assert "No space left" in error["message"]
    assert ((home.root / "packages.json").read_bytes(), references(prefix), owned(prefix)) == before
    assert keg.is_dir() and [call["args"][0] for call in writes()] == ["install"]


def test_environment_formulae_stay_until_nobody_uses_them(setup_brew, tmp_path, monkeypatch):
    cli, prefix, home, writes = setup_brew
    for name, formula in (("first", "gsl"), ("second", "gsl")):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "env.yaml").write_text(f"kind: environment\nname: {name}\nprofiles: [macos]\npackages: [{formula}]\n")
    keg = prefix / "Cellar/gsl/1.0"
    plan, = cli("env", "install", str(tmp_path / "first"), "--dry-run")["plans"]
    assert plan["name"] == "first" and not writes() and not keg.exists()
    cli("env", "install", str(tmp_path / "first"))
    cli("env", "install", str(tmp_path / "second"))
    assert [call["args"][0] for call in writes()] == ["install"], "Both environments use one keg."
    assert str(prefix) not in (home.root / "activate.sh").read_text(), "The default environment did not ask for it."
    assert str(keg) in (home.root / "envs/first/activate.sh").read_text()
    error = cli("apt", "remove", "gsl", "--yes", status=2)["error"]
    assert {row["environment"] for row in error["blocked_by"]} == {"first", "second"}
    cli("env", "remove", "first")
    assert cli("apt", "autoremove", "--yes")["removed"] == [] and keg.is_dir()
    cli("env", "remove", "second")
    assert keg.is_dir(), "Removing an environment deletes no software."
    preview = cli("apt", "autoremove", "--dry-run")["changes"]["remove"]
    assert [(row["name"], row["version"]) for row in preview] == [("gsl", "1.0")] and keg.is_dir()
    assert [row["prefix"] for row in cli("apt", "autoremove", "--yes")["removed"]] == [str(keg)]
    assert not keg.exists() and brew.current(home)["roots"] == []


def test_formula_of_the_user_survives_the_environment_that_shared_it(setup_brew, tmp_path):
    cli, prefix, home, _ = setup_brew
    cli("apt", "install", "gsl")
    (tmp_path / "env.yaml").write_text("kind: environment\nname: study\nprofiles: [macos]\npackages: [gsl]\n")
    cli("env", "install", str(tmp_path))
    cli("env", "remove", "study")
    assert cli("apt", "autoremove", "--yes")["removed"] == []
    assert (prefix / "Cellar/gsl/1.0").is_dir() and "gsl" in brew.current(home)["roots"]
