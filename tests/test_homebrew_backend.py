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
    print(json.dumps({"formulae": list(rows.values()) if options[-1] == "--installed"
                      else [{"name": target, "tap": "homebrew/core", "versions":{"stable":json.loads((prefix/"available.json").read_text()).get(target,"1.0")} if (prefix/"available.json").exists() else {"stable":"1.0"}, "dependencies":[]}]}))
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


def test_profile_inventory_selection_and_reversible_shell(setup_brew):
    cli, prefix, home, writes = setup_brew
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
    cli("profile", "show", "macos", "--path", as_json=False)
    assert cli("env", "repair", "apt", "--dry-run")["changed"]
    assert not adapter.exists()
    assert cli("env", "repair", "apt")["activation"] == state["activation"]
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
    result = cli("apt", "list", status=1)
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
    from jarvis_forge.builds import _step

    _, _, profile, writes = setup_brew
    home = ForgeHome(profile.root.parents[1])
    with pytest.raises(ForgeError, match="This build requires a Spack apt profile"):
        _step(home, {"uses": "apt.install"}, {"specs": ["eigen"]}, tmp_path, tmp_path / "logs",
              {}, {}, {}, {}, {}, 1, None, None)
    assert not writes()


def test_reuse_preserves_recorded_dependency_version(setup_brew):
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
    assert dependency["version"] == "1.0"
    assert dependency["automatic"]
    assert other("apt", "install", "gsl", status=2)["error"]["message"].endswith("keg of 'gsl'.")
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
